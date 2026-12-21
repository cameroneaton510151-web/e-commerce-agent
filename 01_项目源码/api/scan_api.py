# -*- coding: utf-8 -*-
"""扫描任务状态接口。

异步链路一直是黑盒：``tasks.scan_timeout_orders`` 每分钟跑一次，跑没跑、
跑到哪一步、上一轮什么时候结束、这一轮取消了几单、跳过几单、失败几单、
有没有被判卡死或超预算，以前只能翻日志。

这里把 ``tasks/scan_status.py`` 读出来的东西原样暴露出去，接口本身不做任何
判断，也不修改任何文件，所以它既不会影响正在跑的那一轮，也不会在 Redis / 磁盘
异常时把 500 甩给前端。

约定：
- 一切正常时 ``message="ok"``；
- 存在降级（状态文件缺失/损坏、锁退化为进程内、Redis 报错）时仍是 HTTP 200，
  但 ``message="degraded"`` 且 ``data.degraded_reasons`` 逐条写明原因。
  **不吞异常，也不谎报**：宁可说「我不知道」，不说「一切正常」。
"""

from typing import Optional

from fastapi import APIRouter, Depends

import auth
from logging_setup import get_logger
from tasks.scan_status import TASK_NAME, collect_scan_status

router = APIRouter(prefix="/api/scan", tags=["scan"])
logger = get_logger(__name__)


def _fallback_status(error_text):
    """状态读取本身崩了时的兜底：如实说明读不到，而不是假装健康。

    字段与 ``collect_scan_status`` 保持同一套（全部置为「未知」而不是省略），
    否则前端要为「降级」再写一套解析分支，而那条分支平时永远跑不到。
    """
    unavailable = {"status": "unknown", "error": error_text}
    return {
        "task": TASK_NAME,
        "state": "unknown",
        "running": None,
        "stalled": False,
        "inconsistent": False,
        "stale_after_seconds": None,
        "heartbeat_age_seconds": None,
        "run_id": None,
        "pid": None,
        "hostname": None,
        "task_id": None,
        "stage": None,
        "current_order_no": None,
        "started_at": None,
        "started_at_iso": None,
        "heartbeat_at": None,
        "heartbeat_at_iso": None,
        "finished_at": None,
        "finished_at_iso": None,
        "duration_seconds": None,
        "completed": None,
        "processed": 0,
        "skipped": 0,
        "error_count": 0,
        "abort_reason": None,
        "budget_exceeded": False,
        "lock_lost": False,
        "last_error": None,
        "last_budget_exceeded_at": None,
        "last_lock_lost_at": None,
        "last_stalled_at": None,
        "lock": {
            "backend": None,
            "scope": "unknown",
            "held": None,
            "ttl_seconds": None,
            "degraded": True,
            "error": error_text,
        },
        "lock_degraded": True,
        "lock_backend": None,
        "lock_name": None,
        "budget_seconds": None,
        "state_file": dict(unavailable),
        "evidence": dict(unavailable),
        "generated_at": None,
        "generated_at_iso": None,
        "degraded": True,
        "degraded_reasons": ["status_collection_failed:%s" % (error_text,)],
        "error": error_text,
    }


@router.get("/status", summary="scan_task_status")
def scan_task_status(signed_identity: Optional[int] = Depends(auth.get_current_user_id)):
    """扫描任务运行状态：本轮是否在跑、上一轮何时结束、处理/跳过/失败计数、卡死与异常。

    仅返回进度与降级摘要，隐藏机器、路径和订单信息。
    """
    try:
        status = collect_scan_status()
    except Exception as e:
        logger.error("扫描状态读取失败 error=%s", type(e).__name__)
        return {"code": 0, "message": "degraded", "data": _fallback_status(type(e).__name__)}

    status = dict(status)
    for key in ("run_id", "task_id", "current_order_no", "pid", "hostname", "lock_name"):
        status[key] = None
    if status.get("last_error"):
        status["last_error"] = "扫描异常，请查看服务端记录"
    for section in ("lock", "state_file", "evidence"):
        values = dict(status.get(section) or {})
        for key in ("path", "name", "last_event", "token", "owner", "last_line"):
            if key in values:
                values[key] = None
        if values.get("error"):
            values["error"] = "状态读取异常"
        status[section] = values
    status["degraded_reasons"] = [str(r).split(":", 1)[0] for r in status.get("degraded_reasons") or []]
    return {"code": 0, "message": "degraded" if status.get("degraded") else "ok", "data": status}
