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
from services.cart import CartError, add_item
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
    try:
        add_item(db, request.user_id, request.product_id, request.quantity)
    except CartError as exc:
        raise HTTPException(exc.status_code, str(exc)) from None
    except Exception as exc:
        logger.error("加购失败 error=%s", type(exc).__name__)
        raise HTTPException(500, "加购失败，请查看购物车后再试") from None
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
