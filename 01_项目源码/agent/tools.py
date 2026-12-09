# -*- coding: utf-8 -*-
"""
Agent 工具集
-------------
给大模型用的 4 个工具。大模型不能直接碰数据库，它只能"说要调哪个工具、传什么参数"，
真正执行由这里的函数完成。

这是 Agent 架构里最重要的安全边界：
    大模型只做决策 → 代码做执行 → 结果再回给大模型

4 个工具：
1. 搜索商品      按类目/价格/关键词检索商品
2. 查商品详情    拿到某个商品的完整信息
3. 查我的订单    看用户最近的订单状态
4. 加入购物车    帮用户把商品加进购物车

★ 每个工具都有参数校验和异常捕获，工具报错不会让整个对话崩掉，
  而是把错误信息作为"观察结果"回给大模型，让它自己决定下一步（这就是自愈）。
"""

import json
from typing import Any, Dict, List

from sqlalchemy.orm import Session

from config import TOOL_RESULT_MAX_LEN
from models import Product, CartItem, Order, OrderItem


# ==================== 工具清单（告诉大模型有哪些工具可用） ====================
# 格式遵循 OpenAI function calling 规范，DeepSeek / 通义 / 智谱都兼容这套
tool_specs = [
    {
        "type": "function",
        "function": {
            "name": "搜索商品",
            "description": "按关键词、类目、价格区间搜索在售商品。用户想找东西、问有什么推荐时用这个",
            "parameters": {
                "type": "object",
                "properties": {
                    "keyword": {
                        "type": "string",
                        "description": "商品标题或卖点里的关键词，如'降噪'、'蓝牙'。没有就留空",
                    },
                    "category": {
                        "type": "string",
                        "description": "商品类目，如：耳机、手机、键盘、显示器",
                    },
                    "min_price": {"type": "number", "description": "价格下限，单位元"},
                    "max_price": {"type": "number", "description": "价格上限，单位元"},
                    "count": {
                        "type": "integer",
                        "description": "最多返回几条，默认 5，最大 10",
                    },
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "查商品详情",
            "description": "查某个商品的详细信息（库存、价格、卖点）。需要确认库存或详细参数时用",
            "parameters": {
                "type": "object",
                "properties": {
                    "product_id": {"type": "integer", "description": "商品 ID"},
                },
                "required": ["product_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "查我的订单",
            "description": "查当前用户最近的订单列表和状态。用户问'我的订单'、'快递到哪了'时用",
            "parameters": {
                "type": "object",
                "properties": {
                    "count": {"type": "integer", "description": "返回几条，默认 5"},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "add_to_cart",
            "description": "把指定商品加入购物车。用户明确说'帮我加购物车'时才用",
            "parameters": {
                "type": "object",
                "properties": {
                    "product_id": {"type": "integer", "description": "商品 ID"},
                    "quantity": {"type": "integer", "description": "数量，默认 1"},
                },
                "required": ["product_id"],
            },
        },
    },
]


# ==================== 工具实现 ====================
def tool_search_products(db: Session, params: Dict[str, Any]) -> Dict[str, Any]:
    query = db.query(Product).filter(Product.is_on_sale == 1)

    keyword = (params.get("keyword") or "").strip()
    category = (params.get("category") or "").strip()
    min_price = params.get("min_price")
    max_price = params.get("max_price")
    count = min(int(params.get("count") or 5), 10)

    if keyword:
        fuzzy = f"%{keyword}%"
        query = query.filter(Product.title.like(fuzzy) | Product.selling_points.like(fuzzy))
    if category:
        query = query.filter(Product.category == category)
    if min_price is not None:
        query = query.filter(Product.price >= min_price)
    if max_price is not None:
        query = query.filter(Product.price <= max_price)

    result = query.order_by(Product.price.asc()).limit(count).all()

    return {
        "found_count": len(result),
        "products": [
            {
                "product_id": x.id,
                "title": x.title,
                "category": x.category,
                "price": float(x.price),
                "stock": x.stock,
                "brand": x.brand,
                "selling_points": (x.selling_points or "")[:80],
            }
            for x in result
        ],
    }


def tool_get_product_detail(db: Session, params: Dict[str, Any]) -> Dict[str, Any]:
    product_id = int(params.get("product_id") or 0)
    if not product_id:
        return {"error": "缺少商品id参数"}

    item = db.query(Product).filter(Product.id == product_id).first()
    if not item:
        return {"error": f"商品 {product_id} 不存在"}

    return {
        "product_id": item.id,
        "title": item.title,
        "category": item.category,
        "price": float(item.price),
        "stock": item.stock,
        "brand": item.brand,
        "selling_points": item.selling_points,
        "is_on_sale": bool(item.is_on_sale),
    }


def tool_get_my_orders(db: Session, params: Dict[str, Any], user_id: int) -> Dict[str, Any]:
    if not user_id:
        return {"error": "未识别到用户身份"}

    count = min(int(params.get("count") or 5), 10)
    orders = (
        db.query(Order)
        .filter(Order.user_id == user_id)
        .order_by(Order.created_at.desc())
        .limit(count)
        .all()
    )

    if not orders:
        return {"order_count": 0, "orders": [], "prompt": "该用户还没有订单"}

    rows = []
    for order in orders:
        detail_item = db.query(OrderItem).filter(OrderItem.order_id == order.id).first()
        rows.append(
            {
                "order_no": order.order_no,
                "status": order.status,
                "total_amount": float(order.total_amount),
                "Product": detail_item.product_title if detail_item else "",
                "quantity": detail_item.quantity if detail_item else 0,
                "created_at": order.created_at.strftime("%Y-%m-%d %H:%M"),
            }
        )

    return {"order_count": len(rows), "orders": rows}


def tool_add_to_cart(db: Session, params: Dict[str, Any], user_id: int) -> Dict[str, Any]:
    if not user_id:
        return {"error": "未识别到用户身份，无法加购物车"}

    product_id = int(params.get("product_id") or 0)
    quantity = max(1, min(int(params.get("quantity") or 1), 99))

    item = db.query(Product).filter(Product.id == product_id, Product.is_on_sale == 1).first()
    if not item:
        return {"error": f"商品 {product_id} 不存在或已下架"}
    if item.stock < quantity:
        return {"error": f"库存不足，{item.title} 只剩 {item.stock} 件"}

    existing = (
        db.query(CartItem)
        .filter(CartItem.user_id == user_id, CartItem.product_id == product_id)
        .first()
    )
    if existing:
        existing.quantity = min(existing.quantity + quantity, 99)
    else:
        db.add(CartItem(user_id=user_id, product_id=product_id, quantity=quantity))
    db.commit()

    return {"success": True, "prompt": f"已把「{item.title}」加入购物车，数量 {quantity}"}


# ==================== 统一调度器 ====================
def execute_tool(
    db: Session, tool_name: str, params: Dict[str, Any], user_id: int
) -> Dict[str, Any]:
    """
    根据大模型给出的工具名和参数，路由到对应函数执行。
    任何异常都被捕获成 {"错误": ...} 返回，不向上抛——让 Agent 能自己处理。
    """
    try:
        if tool_name == "搜索商品":
            result = tool_search_products(db, params)
        elif tool_name == "查商品详情":
            result = tool_get_product_detail(db, params)
        elif tool_name == "查我的订单":
            result = tool_get_my_orders(db, params, user_id)
        elif tool_name == "add_to_cart":
            result = tool_add_to_cart(db, params, user_id)
        else:
            return {"error": f"未知工具：{tool_name}，可用工具为：搜索商品 / 查商品详情 / 查我的订单 / 加入购物车"}
    except Exception as e:
        return {"error": f"工具执行异常：{type(e).__name__}: {str(e)[:200]}"}

    # 控制返回长度，防止塞爆上下文
    text = json.dumps(result, ensure_ascii=False)
    if len(text) > TOOL_RESULT_MAX_LEN:
        result = {"prompt": "结果过长已截断", "prefix": text[:TOOL_RESULT_MAX_LEN]}
    return result
