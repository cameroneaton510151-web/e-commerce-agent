# -*- coding: utf-8 -*-
"""
购物车接口
-----------
POST   /api/cart/add      加入购物车（同商品累加数量）
GET    /api/cart          查看购物车
DELETE /api/cart/{product_id} 移除
"""

from decimal import Decimal
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from auth import get_current_user_id, resolve_user_id
from db import get_db
from logging_setup import get_logger
from models import Product, CartItem
from schemas import AddToCartRequest, CartItemResponse, CartResponse

router = APIRouter(prefix="/api/cart", tags=["cart"])
logger = get_logger(__name__)


@router.post("/add", summary="add_to_cart")
def add_to_cart(
    request: AddToCartRequest,
    db: Session = Depends(get_db),
    signed_user_id: Optional[int] = Depends(get_current_user_id),
):
    # 鉴权开启时以签名身份为准，请求体里的 user_id 不得声明成别人
    request.user_id = resolve_user_id(request.user_id, signed_user_id)

    product_record = db.query(Product).filter(Product.id == request.product_id, Product.is_on_sale == 1).first()
    if not product_record:
        raise HTTPException(status_code=404, detail="商品不存在或已下架")

    existing = (
        db.query(CartItem)
        .filter(CartItem.user_id == request.user_id, CartItem.product_id == request.product_id)
        .first()
    )

    if existing:
        # 已在购物车：用 UPDATE ... WHERE quantity + n <= 99 做原子累加。
        # 直接读-改-写会在并发下丢失更新（两个请求读到同一个旧值），改用数据库端自增，
        # 受影响行数为 0 说明累加后会超 99，按业务限制拒绝。
        affected = db.execute(
            update(CartItem)
            .where(
                CartItem.user_id == request.user_id,
                CartItem.product_id == request.product_id,
                CartItem.quantity + request.quantity <= 99,
            )
            .values(quantity=CartItem.quantity + request.quantity)
        ).rowcount
        if affected == 0:
            db.rollback()
            raise HTTPException(status_code=400, detail="单件商品最多买 99 个")
        db.commit()
        return {"code": 0, "message": "已加入购物车", "data": {"product_id": request.product_id}}

    if request.quantity > product_record.stock:
        raise HTTPException(
            status_code=400, detail=f"库存不足，当前只剩 {product_record.stock} 件"
        )

    db.add(CartItem(user_id=request.user_id, product_id=request.product_id, quantity=request.quantity))
    try:
        db.commit()
    except IntegrityError:
        # 并发下同一 (user_id, product_id) 被别的请求抢先插入，主键冲突。
        # 这里退化为原子累加，行为等价于「后来的请求把数量加上去」，而不是给用户抛 500。
        # 这条分支平时不触发，一旦在日志里频繁出现，说明前端在并发连点，需要回头看。
        logger.warning("购物车插入冲突，退化为原子累加：user_id=%s product_id=%s quantity=%s",
                       request.user_id, request.product_id, request.quantity)
        db.rollback()
        affected = db.execute(
            update(CartItem)
            .where(
                CartItem.user_id == request.user_id,
                CartItem.product_id == request.product_id,
                CartItem.quantity + request.quantity <= 99,
            )
            .values(quantity=CartItem.quantity + request.quantity)
        ).rowcount
        if affected == 0:
            db.rollback()
            raise HTTPException(status_code=400, detail="单件商品最多买 99 个")
        db.commit()

    return {"code": 0, "message": "已加入购物车", "data": {"product_id": request.product_id}}


@router.get("", response_model=CartResponse, summary="view_cart")
def view_cart(
    user_id: int,
    db: Session = Depends(get_db),
    signed_user_id: Optional[int] = Depends(get_current_user_id),
):
    user_id = resolve_user_id(user_id, signed_user_id)

    row = (
        db.query(CartItem, Product)
        .join(Product, CartItem.product_id == Product.id)
        .filter(CartItem.user_id == user_id)
        .order_by(CartItem.added_at.desc())
        .all()
    )

    details = []
    total = Decimal("0.00")
    for cart_item, item in row:
        subtotal = Decimal(str(item.price)) * cart_item.quantity
        total += subtotal
        details.append(
            CartItemResponse(
                product_id=item.id,
                title=item.title,
                unit_price=item.price,
                quantity=cart_item.quantity,
                subtotal=subtotal,
            )
        )

    return CartResponse(user_id=user_id, total_amount=total, details=details)


@router.delete("/{product_id}", summary="remove_from_cart")
def remove_cart_item(
    product_id: int,
    user_id: int,
    db: Session = Depends(get_db),
    signed_user_id: Optional[int] = Depends(get_current_user_id),
):
    user_id = resolve_user_id(user_id, signed_user_id)

    existing = (
        db.query(CartItem)
        .filter(CartItem.user_id == user_id, CartItem.product_id == product_id)
        .first()
    )
    if not existing:
        raise HTTPException(status_code=404, detail="购物车里没有这个商品")

    db.delete(existing)
    db.commit()
    return {"code": 0, "message": "已移除", "data": {}}
