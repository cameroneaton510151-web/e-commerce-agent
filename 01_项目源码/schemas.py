# -*- coding: utf-8 -*-
"""
请求响应格式（Pydantic 模型）
-----------------------------
作用：定义接口收什么、返回什么，FastAPI 会自动做校验并生成 Swagger 文档。

好处：参数不对会在入口处被拦下，不用在业务代码里到处写 if 判断。
"""

from datetime import datetime
from decimal import Decimal
from typing import List, Optional

from pydantic import BaseModel, ConfigDict, Field


# ==================== 通用 ====================
class ApiResponse(BaseModel):
    """所有接口的统一返回外壳"""

    code: int = Field(0, description="0 成功，非 0 为业务错误码")
    message: str = Field("success", description="提示信息")
    data: Optional[dict] = Field(None, description="业务数据")


# ==================== 商品 ====================
class ProductBrief(BaseModel):
    id: int
    title: str
    category: str
    price: Decimal
    stock: int
    brand: str = ""
    is_on_sale: int = 1

    model_config = ConfigDict(from_attributes=True)


class ProductListResponse(BaseModel):
    total: int
    items: List[ProductBrief]


# ==================== 购物车 ====================
class AddToCartRequest(BaseModel):
    user_id: int = Field(..., description="用户 ID")
    product_id: int = Field(..., description="商品 ID")
    quantity: int = Field(1, ge=1, le=99, description="数量，1~99")


class CartItemResponse(BaseModel):
    product_id: int
    title: str
    unit_price: Decimal
    quantity: int
    subtotal: Decimal


class CartResponse(BaseModel):
    user_id: int
    total_amount: Decimal
    details: List[CartItemResponse]


# ==================== 下单 ====================
class CreateOrderRequest(BaseModel):
    user_id: int = Field(..., description="用户 ID")
    product_id: int = Field(..., description="商品 ID")
    quantity: int = Field(1, ge=1, le=99, description="购买数量")
    request_id: str = Field(
        ...,
        min_length=8,
        max_length=64,
        description="幂等键，新订单生成一个 UUID，结果不确定时沿用原值。相同 request_id 重复提交只会创建一单",
    )


class CreateOrderResponse(BaseModel):
    order_no: str
    total_amount: Decimal
    status: str
    expire_time: Optional[datetime] = None
    is_duplicate_request: bool = Field(False, description="True 表示命中幂等，返回的是历史订单")


class OrderQueryResponse(BaseModel):
    order_no: str
    status: str
    total_amount: Decimal
    created_at: datetime
    expire_time: datetime
    cancel_reason: str = ""
    product_title: str = ""
    quantity: int = 0


# ==================== 智能导购 Agent ====================
class ChatRequest(BaseModel):
    user_id: int = Field(..., description="用户 ID，Agent 靠它查购物车和订单")
    message: str = Field(..., min_length=1, max_length=500, description="用户说的话")


class ChatResponse(BaseModel):
    reply: str = Field(..., description="Agent 给用户的自然语言回复")
    intent: str = Field("", description="识别出的意图：咨询 / 推荐 / 查订单 / 下单")
    call_tool: List[str] = Field(default_factory=list, description="本次调用了哪些工具，便于排查")
    step_count: int = Field(0, description="本次推理走了几步")
    elapsed_ms: int = Field(0)
