# -*- coding: utf-8 -*-
"""
Agent 工具集
-------------
给大模型用的 5 个工具。大模型不能直接碰数据库，它只能"说要调哪个工具、传什么参数"，
真正执行由这里的函数完成。

这是 Agent 架构里最重要的安全边界：
    大模型只做决策 → 代码做执行 → 结果再回给大模型

5 个工具：
1. 搜索商品      按类目/价格/关键词检索商品
2. 查商品详情    拿到某个商品的完整信息
3. 查我的订单    看用户最近的订单状态
4. 查购物车      读取本人的购物车
5. 加入购物车    帮用户把商品加进购物车

★ 每个工具都有参数校验和异常捕获，工具报错不会让整个对话崩掉，
  而是把错误信息作为"观察结果"回给大模型，让它自己决定下一步（这就是自愈）。
"""

import json
import logging
from typing import Any, Dict, List

from sqlalchemy.orm import Session

from config import TOOL_RESULT_MAX_LEN
from models import Product, CartItem
from services.cart import add_item, CartError
from services.orders import recent_orders

logger = logging.getLogger(__name__)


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
            "name": "查购物车",
            "description": "查当前用户购物车里已有的商品。用户问'我的购物车有什么'、'购物车里东西'、'我加了哪些'时用。注意：这是查询，不是加购",
            "parameters": {
                "type": "object",
                "properties": {},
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
# ★ RAG 检索接入参数
# 召回放大倍数：语义检索的候选还要回数据库校验（可能已下架、价格已变），
# 校验会掉一部分，所以先按 count 的若干倍召回，校验通过后再截断到 count
RAG_RECALL_FACTOR = 3
RAG_RECALL_MAX = 50


def _to_product_dict(row, relevance=None) -> Dict[str, Any]:
    """数据库行 → 工具返回的商品字典。字段与大模型看到的 schema 严格一致"""
    item = {
        "product_id": row.id,
        "title": row.title,
        "category": row.category,
        "price": float(row.price),
        "stock": row.stock,
        "brand": row.brand,
        "selling_points": (row.selling_points or "")[:80],
    }
    if relevance is not None:
        # 新增字段：语义检索相关度，原有调用方不读它也不受影响
        item["relevance"] = relevance
    return item


def _rag_search_candidates(
    db: Session,
    keyword: str,
    category: str,
    min_price,
    max_price,
    count: int,
):
    """
    优先路线：走 RAG 混合检索（结构化过滤 + TF-IDF 向量召回 + 融合排序），
    召回结果再回数据库校验在售状态和最新价格库存。

    返回 (products, mode)。索引缺失 / 检索异常 / 校验后为空 → 返回 (None, "keyword")，
    由调用方降级到原有的 SQL 模糊匹配。
    """
    try:
        from rag.retriever import search_products as rag_search
    except Exception as e:  # sklearn 等依赖缺失时不能让搜索工具直接崩
        logger.warning("检索模块不可用 error=%s", type(e).__name__)
        return None, "keyword"

    recall = min(max(count * RAG_RECALL_FACTOR, count), RAG_RECALL_MAX)
    hits = rag_search(
        keyword,
        category=category or None,
        min_price=min_price,
        max_price=max_price,
        count=recall,
    )
    if not hits:
        # 索引文件不存在，或检索没有任何候选
        return None, "keyword"

    # 融合分里含库存热度分，文本相似度为 0 的候选纯属噪声（和查询毫无重叠），先剔掉
    hits = [h for h in hits if (h.get("relevance") or 0) > 0]
    if not hits:
        return None, "keyword"

    id_list = [h["product_id"] for h in hits if h.get("product_id")]
    if not id_list:
        return None, "keyword"

    # ★ 索引是离线快照，价格/库存/在售状态都可能过期，
    #   所以这些一律以数据库为准，索引只用来决定"谁更相关"和排序
    rows = (
        db.query(Product)
        .filter(Product.id.in_(id_list), Product.is_on_sale == 1)
        .all()
    )
    alive = {row.id: row for row in rows}

    products: List[Dict[str, Any]] = []
    for hit in hits:
        row = alive.get(hit.get("product_id"))
        if row is None or (category and row.category != category):
            continue  # 索引里有、数据库里已下架或已删除
        if min_price is not None and float(row.price) < float(min_price):
            continue
        if max_price is not None and float(row.price) > float(max_price):
            continue
        products.append(_to_product_dict(row, relevance=hit.get("relevance")))
        if len(products) >= count:
            break

    if not products:
        return None, "keyword"
    return products, "rag"


def tool_search_products(db: Session, params: Dict[str, Any]) -> Dict[str, Any]:
    keyword = (params.get("keyword") or "").strip()
    category = (params.get("category") or "").strip()
    min_price = params.get("min_price")
    max_price = params.get("max_price")
    count = min(int(params.get("count") or 5), 10)

    products = None
    search_mode = "keyword"

    # 第一步：有关键词就先走 RAG 混合检索（语义召回，能命中"低延迟""人体工学"这类描述）
    if keyword:
        products, search_mode = _rag_search_candidates(
            db, keyword, category, min_price, max_price, count
        )

    # 第二步：没关键词 / 索引缺失 / 语义检索无命中 → 降级原有 SQL 模糊匹配
    if products is None:
        search_mode = "keyword"
        query = db.query(Product).filter(Product.is_on_sale == 1)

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
        products = [_to_product_dict(x) for x in result]

    return {
        "found_count": len(products),
        # 新增字段：告诉调用方这次结果来自语义检索还是关键词模糊匹配（便于排查与观测）
        "search_mode": search_mode,
        "products": products,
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
    orders = recent_orders(db, user_id, max(1, count))

    if not orders:
        return {"order_count": 0, "orders": [], "prompt": "该用户还没有订单"}

    rows = []
    for order in orders:
        detail_item = order.details[0] if order.details else None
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


def tool_get_my_cart(db: Session, params: Dict[str, Any], user_id: int) -> Dict[str, Any]:
    """
    查当前用户购物车里已有的商品。
    ★ 补这个工具的原因：之前只有 add_to_cart（加入购物车），没有查询能力，
      用户问「我的购物车有什么」时模型只能硬挑一个最像的工具，结果调成了加购，
      还能凭空回答「购物车为空」——实际库里是有商品的。
    """
    if not user_id:
        return {"error": "未识别到用户身份"}

    rows = (
        db.query(CartItem, Product)
        .join(Product, CartItem.product_id == Product.id)
        .filter(CartItem.user_id == user_id)
        .order_by(CartItem.added_at.desc())
        .all()
    )

    if not rows:
        return {"item_count": 0, "items": [], "prompt": "购物车是空的"}

    items = []
    total_amount = 0.0
    total_quantity = 0
    for cart_item, product in rows:
        subtotal = round(float(product.price) * cart_item.quantity, 2)
        total_amount += subtotal
        total_quantity += cart_item.quantity
        items.append(
            {
                "product_id": product.id,
                "title": product.title,
                "price": float(product.price),
                "quantity": cart_item.quantity,
                "subtotal": subtotal,
                "added_at": cart_item.added_at.strftime("%Y-%m-%d %H:%M")
                if cart_item.added_at
                else "",
            }
        )

    return {
        "item_count": len(items),
        "total_quantity": total_quantity,
        "total_amount": round(total_amount, 2),
        "items": items,
    }


def tool_add_to_cart(db: Session, params: Dict[str, Any], user_id: int) -> Dict[str, Any]:
    if not user_id:
        return {"error": "未识别到用户身份，无法加购物车"}
    try:
        product_id = int(params.get("product_id") or 0)
        quantity = int(params.get("quantity", 1))
        title = add_item(db, user_id, product_id, quantity)
    except CartError as exc:
        return {"error": str(exc)}
    except (TypeError, ValueError):
        return {"error": "商品编号或数量不正确"}
    return {"success": True, "prompt": f"已把「{title}」加入购物车，数量 {quantity}"}


def execute_tool(
    db: Session, tool_name: str, params: Dict[str, Any], user_id: int
) -> Dict[str, Any]:
    """
    根据大模型给出的工具名和参数，路由到对应函数执行。
    任何异常都被捕获成 {"错误": ...} 返回，不向上抛——让 Agent 能自己处理。
    """
    if not isinstance(params, dict):
        return {"error": "工具参数格式错误"}
    try:
        if tool_name == "搜索商品":
            result = tool_search_products(db, params)
        elif tool_name == "查商品详情":
            result = tool_get_product_detail(db, params)
        elif tool_name == "查我的订单":
            result = tool_get_my_orders(db, params, user_id)
        elif tool_name == "查购物车":
            result = tool_get_my_cart(db, params, user_id)
        elif tool_name == "add_to_cart":
            result = tool_add_to_cart(db, params, user_id)
        else:
            return {"error": f"未知工具：{tool_name}，可用工具为：搜索商品 / 查商品详情 / 查我的订单 / 查购物车 / 加入购物车"}
    except Exception as e:
        logger.warning("工具执行异常 error=%s", type(e).__name__)
        return {"error": "工具暂不可用，请稍后重试"}

    if len(json.dumps(result, ensure_ascii=False)) > TOOL_RESULT_MAX_LEN:
        result = dict(result, truncated=True)
        for field in ("products", "orders", "items"):
            if isinstance(result.get(field), list):
                while result[field] and len(json.dumps(result, ensure_ascii=False)) > TOOL_RESULT_MAX_LEN:
                    result[field].pop()
        if len(json.dumps(result, ensure_ascii=False)) > TOOL_RESULT_MAX_LEN:
            result = {"prompt": "结果过长，请缩小查询范围", "truncated": True}
    return result
