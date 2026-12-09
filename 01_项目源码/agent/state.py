# -*- coding: utf-8 -*-
"""
Agent 状态定义
---------------
LangGraph 的核心概念：整个对话过程是一个"状态机"，共享一个 State 字典。
每个节点读写这个 State，节点之间靠 State 传递数据。

为什么这样设计（面试可能问）：
- 传统做法是用 while 循环 + 一堆 if 判断，越写越乱，出问题难定位
- 用 LangGraph 后，流转路径固定成图，每一步做了什么、走了哪个分支，都能画出来
- State 里有明确字段（步数、工具调用次数），天然就能做上限控制，不会死循环

★ 关键：State 里的字段全部显式声明，不做"万能字典"。
  这样每一步流转变成了什么、丢了什么，一眼可见。
"""

from typing import Annotated, Any, Dict, List, TypedDict


def _append(left: List, right: List) -> List:
    """用于让工具调用历史能"累加"而不是"覆盖"（LangGraph 的 reducer 机制）"""
    return (left or []) + (right or [])


class ChatState(TypedDict):
    """Agent 在每一步之间传递的完整状态"""

    # ---------- 输入 ----------
    user_id: int                      # 谁在说话，查购物车订单要用
    user_message: str                    # 用户这句话

    # ---------- 理解结果 ----------
    intent: str                        # 咨询 / 推荐 / 查订单 / 下单 / 闲聊
    intent_confidence: float                # 0~1，低于阈值走兜底话术

    # ---------- 检索 / 工具 ----------
    candidate_products: List[Dict[str, Any]]   # 检索出来的商品列表
    tool_call_records: Annotated[List[Dict[str, Any]], _append]  # 累加，记录调了哪些工具、参数、结果
    tool_call_count: int                # 累计次数，超过上限强制收尾

    # ---------- 控制 ----------
    # 规划节点算出来「这一步该调哪个工具」，执行节点消费掉。
    # ★ 必须在这里显式声明：LangGraph 只会为 State 里声明过的字段建通道，
    #   没声明的键写进去会被直接丢掉，规划出来的调用永远不会被执行。
    _pending_tools: List[Dict[str, Any]]
    step_count: int                        # 当前第几步，超过 Agent最大步数 强制结束
    is_finished: bool                   # 是否已经可以给最终回复

    # ---------- 输出 ----------
    intermediate_observations: str                    # 工具返回的原始结果，喂给大模型做下一步判断
    final_reply: str                    # 返回给用户的话
    error_message: str                    # 出错时记录，不抛异常打断，而是让 Agent 自愈


def new_state(user_id: int, user_message: str) -> ChatState:
    """初始化一份空白状态，每次对话开始都从这里出发"""
    return ChatState(
        user_id=user_id,
        user_message=user_message,
        intent="",
        intent_confidence=0.0,
        candidate_products=[],
        tool_call_records=[],
        tool_call_count=0,
        step_count=0,
        _pending_tools=[],
        is_finished=False,
        intermediate_observations="",
        final_reply="",
        error_message="",
    )
