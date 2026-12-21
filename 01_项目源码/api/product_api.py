# -*- coding: utf-8 -*-
"""
商品接口
---------
GET /api/products            商品列表（支持类目、价格区间、关键词过滤，带分页）
GET /api/products/{id}       商品详情（走 Redis 缓存）
"""

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import ValidationError
from sqlalchemy import or_
from sqlalchemy.orm import Session

import cache_utils
from db import get_db
from models import Product
from schemas import ProductListResponse, ProductBrief

router = APIRouter(prefix="/api/products", tags=["product"])


@router.get("", response_model=ProductListResponse, summary="products")
def list_products(
    category: Optional[str] = Query(None, description="按类目过滤，如：耳机"),
    min_price: Optional[float] = Query(None, ge=0),
    max_price: Optional[float] = Query(None, ge=0),
    keyword: Optional[str] = Query(None, description="标题或卖点里包含的文字"),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    db: Session = Depends(get_db),
):
    query = db.query(Product).filter(Product.is_on_sale == 1)

    if category:
        query = query.filter(Product.category == category)
    if min_price is not None:
        query = query.filter(Product.price >= min_price)
    if max_price is not None:
        query = query.filter(Product.price <= max_price)
    if keyword:
        fuzzy = f"%{keyword}%"
        query = query.filter(or_(Product.title.like(fuzzy), Product.selling_points.like(fuzzy)))

    total_count = query.count()
    result = (
        query.order_by(Product.id.asc())
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )

    return ProductListResponse(total=total_count, items=[ProductBrief.model_validate(x) for x in result])


@router.get("/{product_id}", response_model=ProductBrief, summary="product_detail")
def get_product_detail(product_id: int, db: Session = Depends(get_db)):
    # 先查缓存
    cache_key = cache_utils.product_key(product_id)
    cache_value = cache_utils.read_value(cache_key)
    if cache_value is not None:
        try:
            cached = ProductBrief.model_validate(cache_value)
            if cached.id == product_id and cached.is_on_sale == 1 and cached.stock >= 0:
                return cached
        except ValidationError:
            pass
        cache_utils.delete(cache_key)

    record = db.query(Product).filter(Product.id == product_id, Product.is_on_sale == 1).first()
    if not record:
        raise HTTPException(status_code=404, detail="商品不存在或已下架")

    result = ProductBrief.model_validate(record)
    # 写缓存，5 分钟过期
    cache_utils.write_value(cache_key, result.model_dump(mode="json"), ttl_seconds=300)
    return result
