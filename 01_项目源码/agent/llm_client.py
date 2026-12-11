# -*- coding: utf-8 -*-
"""
大模型对接
-----------
统一封装对云端大模型的调用。支持任何 OpenAI 兼容接口。

★ 设计要点：Key 没填时不能报错崩溃，而是进入「离线演示模式」，
  用规则式逻辑给出回复。这样项目在没配 Key 的状态下依然能演示和自测。

为什么不用本地模型（面试可以讲）：
- 这台机器只有 8GB 内存，本地跑 7B 量化模型要占 5GB 左右，
  加上 MySQL + Redis + Python 进程，必然爆内存
- 7B 模型的原生 Function Calling 很不稳定，会出现工具选错、参数瞎填、偶尔不输出 JSON
- 实测本地 qwen2.5:7b 生成速度约 0.55 token/s，Agent 链路 5 步推理要十几分钟，
  而项目客户端超时只有 30~60s，直接 APITimeoutError
- 所以走云端 API，同时用「结构化 JSON + 校验 + 重试」保证稳定性
- 当前默认接入智谱 GLM-5.3-Flash：免费档、支持 Function Calling、OpenAI 兼容
"""

import json
from typing import Any, Dict, List, Optional, Tuple

from config import has_api_key, LLM_API_KEY, LLM_BASE_URL, LLM_MODEL_NAME


_client = None


def _get_client():
    """懒加载 OpenAI 客户端，避免没装包时导入就报错"""
    global _client
    if _client is None:
        from openai import OpenAI

        _client = OpenAI(api_key=LLM_API_KEY, base_url=LLM_BASE_URL, timeout=60)
    return _client


SYSTEM_PROMPT = """你是一个电商平台的智能导购助手。你的职责是帮用户找商品、回答商品问题、查订单。

规则：
1. 用户要找东西时，调用「搜索商品」工具，不要凭记忆编造商品
2. 用户问某个商品细节（库存、参数）时，调用「查商品详情」
3. 用户问订单、快递、付款状态时，调用「查我的订单」
4. 用户明确说"帮我加购物车"时，才调用「加入购物车」，不要自作主张
5. 工具返回空结果时，如实告诉用户没找到，并给一个替代建议
6. 回答要简短口语化，不超过 100 字，不要罗列一堆参数
7. 绝不编造不存在的商品、价格、库存数字
8. 一轮回答最多调用 1 次工具。拿到工具结果后直接用已有信息作答，不要为了补全细节再调第二次工具；缺的信息用一句话带过（例如"库存要进商品页看"），不要展开解释

当前用户ID：{user_id}
"""


def call_llm(
    messages: List[Dict[str, Any]], allowed_tools: bool = True
) -> Tuple[str, Optional[List[Dict[str, Any]]]]:
    """
    调一次大模型。
    返回：(文本回复, 工具调用列表)
    工具调用列表为 None 表示模型这次没要调工具，直接给了文字回复
    """
    if not has_api_key:
        return "", None  # 由上层走离线逻辑

    client = _get_client()
    params = {
        "model": LLM_MODEL_NAME,
        "messages": messages,
        "temperature": 0.3,  # 导购场景要稳定，不要发散
    }
    if allowed_tools:
        from agent.tools import tool_specs

        params["tools"] = tool_specs
        params["tool_choice"] = "auto"

    response = client.chat.completions.create(**params)
    message = response.choices[0].message

    text = message.content or ""
    tool_call = None
    if getattr(message, "tool_calls", None):
        tool_call = []
        for call in message.tool_calls:
            try:
                args_obj = json.loads(call.function.arguments or "{}")
            except json.JSONDecodeError:
                args_obj = {}  # 模型给了非法 JSON，降级成空参数，让工具自己报错
            tool_call.append(
                {
                    "id": call.id,
                    "tool_name": call.function.name,
                    "params": args_obj,
                }
            )

    return text, tool_call


# ==================== 离线演示模式 ====================
def offline_understand_intent(user_message: str) -> str:
    """没有 API Key 时，用关键词规则粗略判断意图"""
    text = user_message.strip()

    order_keywords = ["订单", "快递", "物流", "发货", "付款", "支付", "买了"]
    cart_keywords = ["加购物车", "加入购物车", "加入车", "加到购物车", "加商品", "买这个", "要这个"]
    cart_query_keywords = ["购物车有什么", "购物车里", "购物车有", "看看购物车", "查购物车", "购物车"]
    recommend_keywords = ["推荐", "有什么", "哪个好", "想要", "找", "买", "多少钱", "有没有"]

    # ★ 购物车查询要排在「推荐」之前判断：否则「我的购物车里有什么」会被
    #   recommend_keywords 里的「有什么」抢走，误判成搜索商品
    if any(word in text for word in cart_query_keywords) and not any(
        word in text for word in cart_keywords
    ):
        return "查购物车"
    if any(word in text for word in order_keywords):
        return "查订单"
    if any(word in text for word in cart_keywords):
        return "加购物车"
    if any(word in text for word in recommend_keywords):
        return "搜索商品"
    return "闲聊"


def offline_reply(intent: str, tool_result: Dict[str, Any]) -> str:
    """没有 API Key 时，用模板把工具结果拼成一句话"""
    # ★ 判断用英文 error、取值却写中文 '错误'，一旦工具报错就 KeyError 把整个流程炸掉。
    #   这里两边都兼容，取到哪个用哪个。
    if "error" in tool_result or "错误" in tool_result:
        reason = tool_result.get("error") or tool_result.get("错误") or "未知原因"
        return f"抱歉，处理时出了点问题：{reason}"

    if intent == "搜索商品":
        rows = tool_result.get("products", [])
        if not rows:
            return "抱歉，没找到符合条件的商品。你可以换个关键词，或者放宽一下价格范围试试。"
        first_three = rows[:3]
        description = "；".join(
            f"{x['title']}（{x['price']}元，剩{x['stock']}件）" for x in first_three
        )
        remaining = len(rows) - len(first_three)
        tail = f"，还有 {remaining} 个其他选择" if remaining > 0 else ""
        return f"给你找到这些：{description}{tail}。需要我详细介绍哪一个吗？"

    if intent == "查订单":
        if tool_result.get("order_count", 0) == 0:
            return "你还没有订单哦，可以先看看有什么想买的。"
        recent = tool_result["orders"][0]
        return f"你最近一单是「{recent['Product']}」，订单号 {recent['order_no']}，当前状态：{recent['status']}，金额 {recent['total_amount']} 元。"

    if intent == "查购物车":
        if tool_result.get("item_count", 0) == 0:
            return "你的购物车还是空的，可以先看看有什么想买的。"
        items = tool_result.get("items", [])
        description = "；".join(
            f"{x['title']}（{x['price']}元 × {x['quantity']}）" for x in items[:3]
        )
        remaining = len(items) - 3
        tail = f"，还有 {remaining} 件其他商品" if remaining > 0 else ""
        return f"你购物车里有：{description}{tail}，合计 {tool_result.get('total_amount')} 元。"

    if intent == "加购物车":
        return tool_result.get("prompt", "已加入购物车")

    return "我可以帮你找商品、查价格库存、看订单。你想找点什么？"
