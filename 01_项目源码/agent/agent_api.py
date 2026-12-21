# -*- coding: utf-8 -*-
"""
导购 Agent 的接口
------------------
POST /api/agent/chat   和导购助手对话
GET  /api/agent/health 检查 Agent 状态
"""

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException

from auth import get_current_user_id, resolve_user_id
import logging
from config import AGENT_MAX_TOOL_CALLS, AGENT_MAX_STEPS, has_api_key
from schemas import ChatRequest, ChatResponse
from agent.workflow import run_chat

router = APIRouter(prefix="/api/agent", tags=["agent"])


@router.post("/chat", response_model=ChatResponse, summary="agent_chat")
def chat(
    request: ChatRequest,
    signed_user_id: Optional[int] = Depends(get_current_user_id),
):
    # 鉴权开启时以签名身份为准，避免 Agent 代人查别人的购物车与订单
    request.user_id = resolve_user_id(request.user_id, signed_user_id)

    if not request.message.strip():
        raise HTTPException(status_code=400, detail="消息不能为空")

    try:
        result = run_chat(request.user_id, request.message)
    except Exception as e:
        logging.getLogger(__name__).error("导购流程异常 error=%s", type(e).__name__)
        raise HTTPException(500, "导购助手暂不可用，请稍后再试") from None

    return ChatResponse(**result)


@router.get("/health", summary="agent_health")
def check_status():
    return {
        "code": 0,
        "message": "ok",
        "data": {
            "run_mode": "online" if has_api_key else "offline_demo",
            "max_reasoning_steps": AGENT_MAX_STEPS,
            "max_tool_calls": AGENT_MAX_TOOL_CALLS,
            "available_tools": ["搜索商品", "查商品详情", "查我的订单", "查购物车", "add_to_cart"],
        },
    }
