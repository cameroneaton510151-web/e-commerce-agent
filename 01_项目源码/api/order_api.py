# -*- coding: utf-8 -*-
"""
订单接口 —— 全项目最核心的一块
================================
POST /api/orders                   下单（防超卖 + 防重复提交）
POST /api/orders/{order_no}/pay     支付
POST /api/orders/{order_no}/cancel  取消并回补库存
GET  /api/orders                   我的订单列表
GET  /api/orders/{order_no}         订单详情

两个核心机制（面试必问，代码里都有对应实现）：

【一】防超卖 —— 用数据库的原子 UPDATE，不靠"先查后改"
    UPDATE product SET stock = stock - N WHERE id = ? AND stock >= N
    WHERE 里的 stock >= N 让数据库的行锁来保证原子性。
    受影响行数 = 0 就说明库存不够，直接失败。
    ★ 绝对不能写成"先 SELECT 查库存，判断够不够，再 UPDATE"——并发下必然超卖。

【二】防重复下单 —— 数据库唯一索引 + 幂等键
    idempotency_key 表上有 (user_id, request_id) 的唯一索引。
    同一请求重复提交时，第二次插入会触发唯一键冲突，捕获后返回第一次的订单。
    ★ 靠数据库唯一约束而不是靠代码 if exists，才能在并发下真正防住。
"""

import time
import uuid
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

import cache_utils
from config import ORDER_TIMEOUT_MINUTES
from constants import CancelReason, IdempotencyStatus, OrderStatus, StockChangeReason
from auth import ensure_order_owner, get_current_user_id, resolve_user_id
from db import get_db
from logging_setup import get_logger
from models import IdempotencyKey, StockLog, Order, OrderItem, Product
from schemas import CreateOrderRequest, CreateOrderResponse, OrderQueryResponse

router = APIRouter(prefix="/api/orders", tags=["order"])
logger = get_logger(__name__)


def gen_order_no() -> str:
    """订单号规则：ORD + 年月日时分秒 + 6 位随机，共 23 位"""
    return "ORD" + datetime.now().strftime("%Y%m%d%H%M%S") + uuid.uuid4().hex[:6].upper()


@router.post("", response_model=CreateOrderResponse, summary="create_order")
def create_order(
    request: CreateOrderRequest,
    db: Session = Depends(get_db),
    signed_user_id: Optional[int] = Depends(get_current_user_id),
):
    # 鉴权开启时以签名身份为准，请求体里的 user_id 不得声明成别人
    request.user_id = resolve_user_id(request.user_id, signed_user_id)

    # ---------- 第 1 步：查幂等键，命中就直接返回历史订单 ----------
    history = (
        db.query(IdempotencyKey)
        .filter(IdempotencyKey.user_id == request.user_id, IdempotencyKey.request_id == request.request_id)
        .first()
    )
    if history and history.status == IdempotencyStatus.DONE and history.order_no:
        old_order = db.query(Order).filter(Order.order_no == history.order_no).first()
        if old_order:
            logger.info("幂等命中，直接返回历史订单：user_id=%s request_id=%s order_no=%s",
                        request.user_id, request.request_id, old_order.order_no)
            return CreateOrderResponse(
                order_no=old_order.order_no,
                total_amount=old_order.total_amount,
                status=old_order.status,
                expire_time=old_order.expire_time,
                is_duplicate_request=True,
            )

    # ---------- 第 2 步：抢占幂等键（唯一索引兜底） ----------
    idempotency_record = IdempotencyKey(
        user_id=request.user_id, request_id=request.request_id, status=IdempotencyStatus.PROCESSING
    )
    try:
        db.add(idempotency_record)
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        # 只有 (user_id, request_id) 唯一键冲突才是重复请求。
        # 其他完整性错误（例如主键没自增、NOT NULL 失败）必须照实抛出，
        # 否则真实 bug 会被伪装成「订单正在处理中」，线上根本查不出来。
        duplicate = (
            db.query(IdempotencyKey)
            .filter(
                IdempotencyKey.user_id == request.user_id,
                IdempotencyKey.request_id == request.request_id,
            )
            .first()
        )
        if duplicate is None:
            raise HTTPException(status_code=500, detail=f"幂等键写入失败：{exc.orig}") from exc
        # 并发下另一个线程刚插进去，说明是重复请求
        return existing_order_response(db, request, wait_seconds=0.5)

    # ---------- 第 3 步：分布式锁，防同一用户连点 ----------
    lock_name = f"lock:order:{request.user_id}:{request.product_id}"
    lock_acquired = cache_utils.try_lock(lock_name, ttl_seconds=10, wait_seconds=3)
    if not lock_acquired:
        logger.warning("下单分布式锁未获取，判定为连点：user_id=%s product_id=%s request_id=%s",
                       request.user_id, request.product_id, request.request_id)
        return existing_order_response(db, request, wait_seconds=2.0)

    try:
        # ---------- 第 4 步：原子扣减库存（防超卖的核心） ----------
        update_stmt = (
            update(Product)
            .where(Product.id == request.product_id)
            .where(Product.stock >= request.quantity)
            .where(Product.is_on_sale == 1)
            .values(stock=Product.stock - request.quantity, version=Product.version + 1)
        )
        result = db.execute(update_stmt)
        if result.rowcount == 0:
            # 受影响行数为 0：要么商品不存在/下架，要么库存不够
            db.rollback()
            db.query(IdempotencyKey).filter(
                IdempotencyKey.user_id == request.user_id,
                IdempotencyKey.request_id == request.request_id,
            ).delete()
            db.commit()
            logger.warning("原子扣库存失败：user_id=%s product_id=%s quantity=%s",
                           request.user_id, request.product_id, request.quantity)
            item = db.query(Product).filter(Product.id == request.product_id).first()
            if not item:
                raise HTTPException(status_code=404, detail="商品不存在")
            if not item.is_on_sale:
                raise HTTPException(status_code=400, detail="商品已下架")
            raise HTTPException(
                status_code=400,
                detail=f"库存不足，当前只剩 {item.stock} 件，已被抢光",
            )

        # 查出扣减后的商品（拿标题和价格做快照）
        db.flush()
        item = db.query(Product).filter(Product.id == request.product_id).first()

        # ---------- 第 5 步：写订单主表 + 明细 + 库存流水 ----------
        unit_price = Decimal(str(item.price))
        total_amount = unit_price * request.quantity
        order_no = gen_order_no()
        expire_time = datetime.now() + timedelta(minutes=ORDER_TIMEOUT_MINUTES)

        new_order = Order(
            order_no=order_no,
            user_id=request.user_id,
            total_amount=total_amount,
            status=OrderStatus.PENDING,
            created_at=datetime.now(),
            expire_time=expire_time,
        )
        db.add(new_order)
        db.flush()  # 触发插入，拿到自增 id

        db.add(
            OrderItem(
                order_id=new_order.id,
                product_id=item.id,
                product_title=item.title,
                unit_price=unit_price,
                quantity=request.quantity,
            )
        )

        db.add(
            StockLog(
                product_id=item.id,
                change_qty=-request.quantity,
                stock_before=item.stock + request.quantity,
                stock_after=item.stock,
                reason=StockChangeReason.ORDER_DEDUCT,
                related_order_no=order_no,
            )
        )

        # ---------- 第 6 步：回填幂等键状态 ----------
        idempotency_record.status = IdempotencyStatus.DONE
        idempotency_record.order_no = order_no

        db.commit()

        logger.info("下单成功 order_no=%s user_id=%s product_id=%s quantity=%s total=%s",
                    order_no, request.user_id, item.id, request.quantity, total_amount)

        # 商品缓存失效，避免前端看到旧库存
        cache_utils.delete(f"product:{item.id}")

        return CreateOrderResponse(
            order_no=order_no,
            total_amount=total_amount,
            status=OrderStatus.PENDING,
            expire_time=expire_time,
            is_duplicate_request=False,
        )

    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"下单失败：{e}")
    finally:
        cache_utils.release_lock(lock_name)


def existing_order_response(db: Session, request: CreateOrderRequest, wait_seconds: float = 0.0) -> CreateOrderResponse:
    """并发重复请求时，等一会儿读第一次创建的订单返回"""
    if wait_seconds:
        time.sleep(wait_seconds)

    for _ in range(10):
        record = (
            db.query(IdempotencyKey)
            .filter(IdempotencyKey.user_id == request.user_id, IdempotencyKey.request_id == request.request_id)
            .first()
        )
        if record and record.status == IdempotencyStatus.DONE and record.order_no:
            old_order = db.query(Order).filter(Order.order_no == record.order_no).first()
            if old_order:
                return CreateOrderResponse(
                    order_no=old_order.order_no,
                    total_amount=old_order.total_amount,
                    status=old_order.status,
                    expire_time=old_order.expire_time,
                    is_duplicate_request=True,
                )
        time.sleep(0.1)

    raise HTTPException(status_code=409, detail="订单正在处理中，请稍后刷新")


@router.post("/{order_no}/pay", summary="pay_order")
def pay_order(
    order_no: str,
    db: Session = Depends(get_db),
    signed_user_id: Optional[int] = Depends(get_current_user_id),
):
    order_record = db.query(Order).filter(Order.order_no == order_no).first()
    if not order_record:
        raise HTTPException(status_code=404, detail="订单不存在")
    # 订单号在 url 里，任何人拿到别人的订单号都能支付，必须校验归属
    ensure_order_owner(order_record.user_id, signed_user_id)
    if order_record.status == OrderStatus.PAID:
        return {"code": 0, "message": "订单已支付，无需重复支付", "data": {"order_no": order_no}}
    if order_record.status != OrderStatus.PENDING:
        raise HTTPException(status_code=400, detail=f"当前状态 {order_record.status} 不能支付")
    if datetime.now() > order_record.expire_time:
        raise HTTPException(status_code=400, detail="订单已超时，请重新下单")

    order_record.status = OrderStatus.PAID
    order_record.paid_at = datetime.now()
    db.commit()
    logger.info("支付成功 order_no=%s user_id=%s amount=%s",
                order_no, order_record.user_id, order_record.total_amount)
    return {"code": 0, "message": "支付成功", "data": {"order_no": order_no}}


@router.post("/{order_no}/cancel", summary="cancel_order")
def cancel_order(
    order_no: str,
    db: Session = Depends(get_db),
    signed_user_id: Optional[int] = Depends(get_current_user_id),
):
    order_record = db.query(Order).filter(Order.order_no == order_no).first()
    if not order_record:
        raise HTTPException(status_code=404, detail="订单不存在")
    # 取消会影响库存与资金，归属校验必不可少
    ensure_order_owner(order_record.user_id, signed_user_id)
    if order_record.status != OrderStatus.PENDING:
        raise HTTPException(status_code=400, detail=f"当前状态 {order_record.status} 不能取消")

    # 回补库存：同样是原子更新
    detail_list = db.query(OrderItem).filter(OrderItem.order_id == order_record.id).all()
    for detail_item in detail_list:
        db.execute(
            update(Product)
            .where(Product.id == detail_item.product_id)
            .values(stock=Product.stock + detail_item.quantity, version=Product.version + 1)
        )
        current = db.query(Product).filter(Product.id == detail_item.product_id).first()
        db.add(
            StockLog(
                product_id=detail_item.product_id,
                change_qty=detail_item.quantity,
                stock_before=current.stock - detail_item.quantity,
                stock_after=current.stock,
                reason=StockChangeReason.USER_CANCEL_REFUND,
                related_order_no=order_no,
            )
        )
        cache_utils.delete(f"product:{detail_item.product_id}")

    order_record.status = OrderStatus.CANCELLED
    order_record.cancel_reason = CancelReason.USER
    db.commit()
    return {"code": 0, "message": "已取消，库存已回补", "data": {"order_no": order_no}}


@router.get("", response_model=list[OrderQueryResponse], summary="list_orders")
def list_orders(
    user_id: int,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    db: Session = Depends(get_db),
    signed_user_id: Optional[int] = Depends(get_current_user_id),
):
    user_id = resolve_user_id(user_id, signed_user_id)

    orders = (
        db.query(Order)
        .filter(Order.user_id == user_id)
        .order_by(Order.created_at.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )

    result = []
    for order in orders:
        first_item = db.query(OrderItem).filter(OrderItem.order_id == order.id).first()
        result.append(
            OrderQueryResponse(
                order_no=order.order_no,
                status=order.status,
                total_amount=order.total_amount,
                created_at=order.created_at,
                expire_time=order.expire_time,
                product_title=first_item.product_title if first_item else "",
                quantity=first_item.quantity if first_item else 0,
            )
        )
    return result


@router.get("/{order_no}", response_model=OrderQueryResponse, summary="get_order")
def get_order_detail(
    order_no: str,
    db: Session = Depends(get_db),
    signed_user_id: Optional[int] = Depends(get_current_user_id),
):
    order_record = db.query(Order).filter(Order.order_no == order_no).first()
    if not order_record:
        raise HTTPException(status_code=404, detail="订单不存在")
    # 订单详情含收货信息与金额，不允许跨用户查看
    ensure_order_owner(order_record.user_id, signed_user_id)

    first_item = db.query(OrderItem).filter(OrderItem.order_id == order_record.id).first()
    return OrderQueryResponse(
        order_no=order_record.order_no,
        status=order_record.status,
        total_amount=order_record.total_amount,
        created_at=order_record.created_at,
        expire_time=order_record.expire_time,
        product_title=first_item.product_title if first_item else "",
        quantity=first_item.quantity if first_item else 0,
    )
