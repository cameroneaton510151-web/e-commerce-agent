"""单商品下单、模拟支付与取消。事务提交后再清缓存。"""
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
from services.orders import claim_order, refund_stock, recent_orders, invalidate_product_cache
from schemas import CreateOrderRequest, CreateOrderResponse, OrderQueryResponse

router = APIRouter(prefix="/api/orders", tags=["order"])
logger = get_logger(__name__)


def gen_order_no() -> str:
    return "ORD" + datetime.now().strftime("%Y%m%d%H%M%S") + uuid.uuid4().hex[:6].upper()


def _replay(db: Session, request: CreateOrderRequest) -> Optional[CreateOrderResponse]:
    """同一用户的请求编号只对应同一商品与数量。"""
    row = (
        db.query(IdempotencyKey.status, Order, OrderItem)
        .select_from(IdempotencyKey)
        .outerjoin(Order, (Order.order_no == IdempotencyKey.order_no)
                   & (Order.user_id == IdempotencyKey.user_id))
        .outerjoin(OrderItem, OrderItem.order_id == Order.id)
        .filter(IdempotencyKey.user_id == request.user_id,
                IdempotencyKey.request_id == request.request_id)
        .order_by(OrderItem.id)
        .first()
    )
    if row is None:
        return None
    status, order, detail = row
    if status != IdempotencyStatus.DONE or order is None or detail is None:
        # 旧版遗留占位须人工对账，不能清掉后重复下单。
        raise HTTPException(409, "订单正在处理中，请稍后刷新")
    if (detail.product_id, detail.quantity) != (request.product_id, request.quantity):
        raise HTTPException(409, "该请求编号已用于另一笔下单，请核对商品和数量")
    return CreateOrderResponse(
        order_no=order.order_no, total_amount=order.total_amount, status=order.status,
        expire_time=order.expire_time, is_duplicate_request=True,
    )


def _create_once(db: Session, request: CreateOrderRequest) -> CreateOrderResponse:
    """占位、条件扣库、订单、明细和流水一起提交或一起撤销。"""
    key = IdempotencyKey(user_id=request.user_id, request_id=request.request_id,
                         status=IdempotencyStatus.PROCESSING)
    db.add(key)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        previous = _replay(db, request)
        if previous is not None:
            return previous
        raise

    result = db.execute(
        update(Product)
        .where(Product.id == request.product_id, Product.is_on_sale == 1,
               Product.stock >= request.quantity)
        .values(stock=Product.stock - request.quantity, version=Product.version + 1)
        .execution_options(synchronize_session=False)
    )
    item = db.get(Product, request.product_id, populate_existing=True)
    if result.rowcount != 1:
        if item is None:
            raise HTTPException(404, "商品不存在")
        if not item.is_on_sale:
            raise HTTPException(400, "商品已下架")
        raise HTTPException(400, f"库存不足，当前只剩 {item.stock} 件")

    now = datetime.now()
    number = gen_order_no()
    expires = now + timedelta(minutes=ORDER_TIMEOUT_MINUTES)
    price = Decimal(str(item.price))
    total = price * request.quantity
    order = Order(order_no=number, user_id=request.user_id, total_amount=total,
                  status=OrderStatus.PENDING, created_at=now, expire_time=expires)
    db.add(order)
    db.flush()
    db.add(OrderItem(order_id=order.id, product_id=item.id, product_title=item.title,
                     unit_price=price, quantity=request.quantity))
    db.add(StockLog(product_id=item.id, change_qty=-request.quantity,
                    stock_before=item.stock + request.quantity, stock_after=item.stock,
                    reason=StockChangeReason.ORDER_DEDUCT, related_order_no=number))
    key.status, key.order_no = IdempotencyStatus.DONE, number
    response = CreateOrderResponse(
        order_no=number, total_amount=total, status=OrderStatus.PENDING,
        expire_time=expires, is_duplicate_request=False,
    )
    db.commit()
    return response


@router.post("", response_model=CreateOrderResponse, summary="create_order")
def create_order(
    request: CreateOrderRequest,
    db: Session = Depends(get_db),
    signed_user_id: Optional[int] = Depends(get_current_user_id),
):
    request.user_id = resolve_user_id(request.user_id, signed_user_id)
    previous = _replay(db, request)
    if previous is not None:
        return previous
    # 等待锁期间释放连接及 MySQL 的旧快照。
    db.rollback()
    lock_name = f"lock:order:{request.user_id}:{request.product_id}"
    token = cache_utils.try_lock_owned(lock_name, ttl_seconds=10, wait_seconds=3)
    if not token:
        previous = _replay(db, request)
        if previous is not None:
            return previous
        raise HTTPException(409, "订单正在处理中，请稍后刷新")
    try:
        result = _create_once(db, request)
        if not result.is_duplicate_request:
            invalidate_product_cache([request.product_id])
            logger.info("下单成功 product_id=%s quantity=%s", request.product_id, request.quantity)
        return result
    except HTTPException:
        db.rollback()
        raise
    except Exception as exc:
        db.rollback()
        logger.error("下单事务失败 product_id=%s error=%s", request.product_id, type(exc).__name__)
        raise HTTPException(500, "下单失败，请使用原请求编号重试") from None
    finally:
        cache_utils.release_lock_owned(lock_name, token)


@router.post("/{order_no}/pay", summary="pay_order")
def pay_order(
    order_no: str,
    db: Session = Depends(get_db),
    signed_user_id: Optional[int] = Depends(get_current_user_id),
):
    order = db.query(Order).filter_by(order_no=order_no).first()
    if order is None:
        raise HTTPException(404, "订单不存在")
    ensure_order_owner(order.user_id, signed_user_id)
    now = datetime.now()
    affected = db.execute(
        update(Order)
        .where(Order.id == order.id, Order.user_id == order.user_id,
               Order.status == OrderStatus.PENDING, Order.expire_time >= now)
        .values(status=OrderStatus.PAID, paid_at=now)
        .execution_options(synchronize_session=False)
    ).rowcount
    if affected == 1:
        db.commit()
        logger.info("模拟支付完成")
        return {"code": 0, "message": "支付成功", "data": {"order_no": order_no}}

    db.rollback()
    current = db.query(Order).filter_by(order_no=order_no).first()
    if current is None:
        raise HTTPException(404, "订单不存在")
    ensure_order_owner(current.user_id, signed_user_id)
    if current.status == OrderStatus.PAID:
        return {"code": 0, "message": "订单已支付，无需重复支付", "data": {"order_no": order_no}}
    if current.status == OrderStatus.PENDING and current.expire_time < now:
        raise HTTPException(400, "订单已超时，请重新下单")
    raise HTTPException(400, f"当前状态 {current.status} 不能支付")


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

    order_id = order_record.id
    try:
        if not claim_order(db, order_id, cancel_reason=CancelReason.USER):
            db.rollback()
            # 状态码保持 400（与旧实现的「当前状态不能取消」一致），只是改成由数据库
            # 的条件 UPDATE 判负，不再是先查后改的竞态判断
            raise HTTPException(status_code=400, detail="订单状态已变化（可能已被取消），请刷新后重试")

        detail_list = db.query(OrderItem).filter(OrderItem.order_id == order_id).all()
        product_ids = refund_stock(
            db,
            order_no,
            detail_list,
            stock_reason=StockChangeReason.USER_CANCEL_REFUND,
        )
        db.commit()
    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        logger.error("取消事务失败 error=%s", type(e).__name__)
        raise HTTPException(500, "取消失败，请稍后重试") from None

    invalidate_product_cache(product_ids)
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

    orders = recent_orders(db, user_id, page_size, (page - 1) * page_size)
    result = []
    for order in orders:
        first_item = order.details[0] if order.details else None
        result.append(
            OrderQueryResponse(
                order_no=order.order_no,
                status=order.status,
                total_amount=order.total_amount,
                created_at=order.created_at,
                expire_time=order.expire_time,
                cancel_reason=order.cancel_reason or "",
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
        cancel_reason=order_record.cancel_reason or "",
        product_title=first_item.product_title if first_item else "",
        quantity=first_item.quantity if first_item else 0,
    )
