# -*- coding: utf-8 -*-
"""
Agent 工作流（LangGraph 状态机）
=================================
这是整个智能导购的核心。整个对话被拆成 4 个节点，用图串起来：

    理解意图 → 规划决策 ─┬─ 需要工具 → 执行工具 ─┐
                         │                       │
                         └─ 不需要   → 生成回复 ←┘
                                          ↓
                                        结束

为什么要画成图而不是写一个 while 循环：
1. 每一步的输入输出都写在 State 里，出问题能直接定位到是哪个节点错了
2. 循环靠"执行工具 → 规划决策"这条回边实现，步数上限写在条件判断里，天然防死循环
3. 想加新能力（比如退款、比价），只要加一个节点和一条边，不用改老代码

三道保险（防失控）：
- 步数上限 Agent最大步数 = 12，走完强制出结果
- 工具调用上限 Agent工具调用上限 = 8，超了也不许再调
- 每个节点都有 try/except，出错写进 State 的 错误信息 字段，不让异常穿透导致整轮对话崩掉
"""

import json
from typing import Any, Dict

from langgraph.graph import END, StateGraph

from config import AGENT_MAX_TOOL_CALLS, AGENT_MAX_STEPS, has_api_key
from db import session_factory
from agent.tools import execute_tool
from agent.llm_client import (
    call_llm,
    SYSTEM_PROMPT,
    offline_reply,
    offline_understand_intent,
)
from agent.state import ChatState, new_state


# ==================== 节点 1：理解意图 ====================
def node_understand_intent(status: ChatState) -> Dict[str, Any]:
    """
    判断用户这句话想干什么。
    有 Key 时让大模型判断；没 Key 时用关键词规则。
    """
    try:
        if has_api_key:
            prompt = [
                {"role": "system", "content": "判断用户意图，只能从这几个里选一个回答：搜索商品、查订单、查购物车、加购物车、闲聊。只回答词，不要解释。"},
                {"role": "user", "content": status["user_message"]},
            ]
            text, _ = call_llm(prompt, allowed_tools=False)
            intent = (text or "").strip()
            # 模型可能话多，做一次归一化
            for candidates in ["搜索商品", "查订单", "查购物车", "加购物车", "闲聊"]:
                if candidates in intent:
                    intent = candidates
                    break
            else:
                intent = "搜索商品"
        else:
            intent = offline_understand_intent(status["user_message"])

        return {"intent": intent, "intent_confidence": 0.85, "step_count": status["step_count"] + 1}
    except Exception as e:
        # 理解失败不致命，兜底当成搜索商品
        return {
            "intent": "搜索商品",
            "intent_confidence": 0.3,
            "step_count": status["step_count"] + 1,
            "error_message": status["error_message"] + f"意图识别异常 {type(e).__name__} ",
        }


# ==================== 节点 2：规划决策 ====================
# ==================== 意图 → 工具名映射 ====================
# ★ 离线模式原先直接把 intent 当工具名传给 execute_tool，
#   但真实工具名是「查我的订单」「add_to_cart」，对不上就报「未知工具」，
#   等于离线演示模式下查订单和加购物车两条链路一直是坏的。
INTENT_TO_TOOL = {
    "搜索商品": "搜索商品",
    "查订单": "查我的订单",
    "查购物车": "查购物车",
    "加购物车": "add_to_cart",
}


def node_plan_decision(status: ChatState) -> Dict[str, Any]:
    """
    决定下一步：调工具，还是直接回答。
    """
    new_step_count = status["step_count"] + 1

    # 安全检查：步数或工具次数超限，直接收尾
    if new_step_count + 2 > AGENT_MAX_STEPS or status["tool_call_count"] >= AGENT_MAX_TOOL_CALLS:
        return {"is_finished": True, "step_count": new_step_count}

    if not has_api_key:
        # 离线模式：按意图直接映射到工具
        intent = status["intent"]
        # 已经调过工具、拿到结果了，这一轮直接收尾。
        # 不判断的话会「规划 → 执行 → 又规划 → 又执行」，同一个工具被白白重跑，直到撞步数上限。
        if status["tool_call_count"] > 0:
            return {"is_finished": True, "step_count": new_step_count, "_pending_tools": []}
        if intent in INTENT_TO_TOOL:
            offline_params = _offline_build_params(status)
            # ★ 加购物车必须有商品 ID。规则模式没有上下文记忆，用户只说「第一个」
            #   又没先搜过商品时拿不到 ID，硬调工具只会得到「商品 0 不存在」这种烂回复，
            #   不如直接反问一句。
            if intent == "加购物车" and not offline_params.get("product_id"):
                return {
                    "is_finished": True,
                    "step_count": new_step_count,
                    "final_reply": "你想把哪个商品加入购物车？告诉我商品编号就行，比如「加商品 3」。",
                }
            return {
                "is_finished": False,
                "step_count": new_step_count,
                "_pending_tools": [
                    {"tool_name": INTENT_TO_TOOL[intent], "params": offline_params}
                ],
            }
        return {"is_finished": True, "step_count": new_step_count, "_pending_tools": []}

    # 在线模式：把历史消息 + 观察结果喂给大模型，让它决定
    messages = [{"role": "system", "content": SYSTEM_PROMPT.format(user_id=status["user_id"])}]

    # ★ 时序必须和真实对话一致：先用户提问，再 assistant 发起工具调用，最后工具返回。
    #   把用户消息放到所有工具消息之后，等于「先看结果再提问」，模型会误解上下文。
    messages.append({"role": "user", "content": status["user_message"]})

    # 把之前的工具调用和结果拼成对话历史
    # ★ 必须是 OpenAI 标准格式：assistant.tool_calls + role=tool。
    #   早前用「我说我调用了工具X / 你说工具返回了Y」这种伪自然语言拼，
    #   模型看不到结构化的调用痕迹，会误判成「还没调过」，同一个工具反复调：
    #   实测一个三意图问句连搜了 5 次键盘，耗时 20 秒还答不全。
    for record in status["tool_call_records"]:
        call_id = record.get("call_id") or f"call_{record['tool_name']}"
        messages.append(
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": call_id,
                        "type": "function",
                        "function": {
                            "name": record["tool_name"],
                            "arguments": json.dumps(
                                record.get("params") or {}, ensure_ascii=False
                            ),
                        },
                    }
                ],
            }
        )
        messages.append(
            {
                "role": "tool",
                "tool_call_id": call_id,
                "content": record["result"],
            }
        )

    try:
        text, tool_call = call_llm(messages, allowed_tools=True)
    except Exception as e:
        if status["tool_call_records"]:
            return {"is_finished": True, "step_count": new_step_count, "_pending_tools": [],
                    "final_reply": _observed_reply(status) + " 在线规划暂不可用。"}
        intent = status["intent"]
        return {"is_finished": False, "step_count": new_step_count,
                "error_message": f"规划暂不可用 {type(e).__name__}",
                "_pending_tools": [{"tool_name": INTENT_TO_TOOL.get(intent, "搜索商品"),
                                    "params": _offline_build_params(status)}]}

    if tool_call:
        return {"is_finished": False, "step_count": new_step_count, "_pending_tools": tool_call}

    # 模型没要调工具，直接给了文字，那就结束
    return {"is_finished": True, "step_count": new_step_count, "final_reply": text}


def _offline_build_params(status: ChatState) -> Dict[str, Any]:
    """离线模式下从用户消息里粗略抠出参数"""
    message = status["user_message"]
    params: Dict[str, Any] = {}

    # 抠价格：支持 "500以内" "300-800" "不超过1000"
    import re

    span = re.search(r"(\d+)\s*到\s*(\d+)", message) or re.search(r"(\d+)\s*-\s*(\d+)", message)
    if span:
        params["min_price"] = float(span.group(1))
        params["max_price"] = float(span.group(2))
    else:
        max_limit = re.search(r"(\d+)\s*(?:元)?\s*(?:以内|以下|之内|块以内)", message)
        if max_limit:
            params["max_price"] = float(max_limit.group(1))

    # 抠类目
    category_hit = None
    for cls in ["耳机", "手机", "键盘", "显示器", "鼠标", "音箱", "平板", "手表"]:
        if cls in message:
            category_hit = cls
            params["category"] = cls
            break

    # 抠商品ID（加购物车场景）
    id_match = re.search(r"(?:商品|id)\s*[:：]?\s*(\d+)", message, re.IGNORECASE)
    if id_match:
        params["product_id"] = int(id_match.group(1))
    elif re.search(r"第\s*[一1]\s*(?:个|款|件)", message) and status.get("candidate_products"):
        # 用户说「第一个/第一款」，就取本轮搜到的第一个商品
        params["product_id"] = status["candidate_products"][0].get("product_id")
        params["quantity"] = 1

    # 关键词：离线规则抠不出干净词时，如果把整句塞进 LIKE 一定搜不到东西
    # （标题里不会出现"有没有便宜的"这种话），所以改成先从卖点词表里挑，挑不到才退回整句。
    hint_hit = None
    for hint in (
        "降噪", "蓝牙", "无线", "机械", "静音", "热插拔", "三模", "RGB",
        "人体工学", "高清", "快充", "轻量", "游戏", "办公", "学生",
    ):
        if hint in message:
            hint_hit = hint
            break

    if hint_hit:
        params["keyword"] = hint_hit
    elif not category_hit and not id_match:
        # 只有完全没抓到任何有效线索时，才退化成整句模糊匹配
        params["keyword"] = message[:30]

    params["count"] = 5
    return params


# ==================== 节点 3：执行工具 ====================
def node_execute_tool(status: ChatState) -> Dict[str, Any]:
    """批次共享预算。一次对话内同一商品已成功加购时不再重复写。"""
    records = []
    executed = status["tool_call_count"]
    products = status.get("candidate_products") or []
    done = {int(r["params"]["product_id"]) for r in status["tool_call_records"]
            if r["tool_name"] == "add_to_cart" and json.loads(r["result"]).get("success")}
    with session_factory() as session:
        for call in status.get("_pending_tools") or []:
            if executed >= AGENT_MAX_TOOL_CALLS:
                break
            if not isinstance(call, dict):
                continue
            name = call.get("tool_name") or (call.get("function") or {}).get("name")
            params = call.get("params", {})
            if not name or not isinstance(params, dict):
                continue
            if name == "add_to_cart":
                try:
                    pid = int(params.get("product_id") or 0)
                except (TypeError, ValueError):
                    continue
                if pid in done:
                    continue
            result = execute_tool(session, name, params, status["user_id"])
            if name == "add_to_cart" and result.get("success"):
                done.add(pid)
            if name == "搜索商品":
                products = result.get("products", [])
            executed += 1
            records.append({"call_id": call.get("id") or f"call_{executed}",
                            "tool_name": name, "params": params,
                            "result": json.dumps(result, ensure_ascii=False, default=str)})
    return {"tool_call_records": records, "tool_call_count": executed,
            "step_count": status["step_count"] + 1, "_pending_tools": [],
            "candidate_products": products, "is_finished": not records}


def _stop_reason(status):
    if status["tool_call_count"] >= AGENT_MAX_TOOL_CALLS:
        return "工具调用上限"
    if status["step_count"] + 3 > AGENT_MAX_STEPS:
        return "步数上限"
    return ""


def _after_tool(status):
    if status.get("is_finished") or _stop_reason(status):
        return "generate_reply"
    return "规划决策"


def _observed_reply(status):
    records = status["tool_call_records"]
    if not records:
        return "暂时没有可用的查询结果。"
    last = records[-1]
    observation = json.loads(last["result"])
    intent = {v: k for k, v in INTENT_TO_TOOL.items()}.get(last["tool_name"], status["intent"])
    return observation.get("prompt") or offline_reply(intent, observation)


def node_generate_reply(status: ChatState) -> Dict[str, Any]:
    step = status["step_count"] + 1
    if status.get("final_reply"):
        return {"is_finished": True, "step_count": step}
    reason = _stop_reason(status)
    if reason or not has_api_key or status["is_finished"] or status.get("error_message"):
        answer = _observed_reply(status)
        if reason:
            answer += f" 已达到{reason}。"
        return {"final_reply": answer, "is_finished": True, "step_count": step}

    # 在线模式：让大模型把工具结果组织成自然语言
    messages = [{"role": "system", "content": SYSTEM_PROMPT.format(user_id=status["user_id"])}]
    messages.append({"role": "user", "content": status["user_message"]})

    observation_text = ""
    for record in status["tool_call_records"]:
        observation_text += f"\n工具「{record['tool_name']}」返回：{record['result']}"
    if observation_text:
        messages.append(
            {
                "role": "user",
                "content": (
                    f"以下是工具返回的真实数据，请据此回答用户：{observation_text}\n\n"
                    "要求：不超过 100 字，口语化，不要编造数据。\n"
                    "特别注意：如果用户问的事情里，有哪一件在上面的工具数据中找不到对应结果，"
                    "必须明确说「这个我这里没查到」，绝不能凭印象或猜测补一个答案。"
                ),
            }
        )

    try:
        text, _ = call_llm(messages, allowed_tools=False)
        return {"final_reply": text or "抱歉，我没太理解，你能再说一遍吗？", "is_finished": True, "step_count": step}
    except Exception as e:
        return {
            "final_reply": "抱歉，我这边暂时出了点问题，请稍后再试。",
            "is_finished": True,
            "step_count": step, "error_message": type(e).__name__,
        }


# ==================== 条件判断：走工具还是出结果 ====================
def decide_next_step(status: ChatState) -> str:
    """LangGraph 的条件边：返回字符串决定走哪条边"""
    if status.get("is_finished"):
        return "generate_reply"
    if status.get("_pending_tools"):  # type: ignore[typeddict-item]
        return "execute_tool"
    return "generate_reply"


# ==================== 组装图 ====================
def build_workflow():
    graph = StateGraph(ChatState)

    graph.add_node("理解意图", node_understand_intent)
    graph.add_node("规划决策", node_plan_decision)
    graph.add_node("execute_tool", node_execute_tool)
    graph.add_node("generate_reply", node_generate_reply)

    graph.set_entry_point("理解意图")
    graph.add_edge("理解意图", "规划决策")
    graph.add_conditional_edges(
        "规划决策",
        decide_next_step,
        {"execute_tool": "execute_tool", "generate_reply": "generate_reply"},
    )
    # ★ 这条回边就是 Agent 的"思考-行动"循环
    graph.add_conditional_edges("execute_tool", _after_tool, {"规划决策": "规划决策", "generate_reply": "generate_reply"})
    graph.add_edge("generate_reply", END)

    return graph.compile()


# 全局单例，避免每次请求都重新编译图
_workflow = None


def get_workflow():
    global _workflow
    if _workflow is None:
        _workflow = build_workflow()
    return _workflow


def run_chat(user_id: int, user_message: str) -> Dict[str, Any]:
    """对外暴露的唯一入口"""
    import time

    start = time.time()
    status = new_state(user_id, user_message)
    result = get_workflow().invoke(status)
    elapsed = int((time.time() - start) * 1000)

    return {
        "reply": result.get("final_reply") or "抱歉，我没能给出答复。",
        "intent": result.get("intent", ""),
        "call_tool": [x["tool_name"] for x in (result.get("tool_call_records") or [])],
        "step_count": result.get("step_count", 0),
        "elapsed_ms": elapsed,
    }
