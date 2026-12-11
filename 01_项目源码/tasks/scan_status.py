# -*- coding: utf-8 -*-
"""扫描任务的运行状态读取器。

为什么单独一个模块
------------------
``scan_guard`` 负责**写**（互斥、心跳、预算、证据），这个模块只负责**读**，
并且严格只读：不改状态文件、不加锁、不触发任何任务。这样 HTTP 侧查询状态
永远不会反过来影响正在跑的那一轮。

三条不妥协的规矩
----------------
1. **如实**：状态文件不存在就说「不知道」（``state=unknown``），不伪造成
   「没在跑」；文件损坏就把 ``state_file.status=corrupted`` 和解析错误一起报出来。
   把「读不到」说成「一切正常」，是排障时最贵的一种谎报。
2. **不抛异常**：磁盘只读、权限不足、Redis 连接断了，都收敛成
   ``degraded=True`` + ``degraded_reasons``，让接口返回 200 但内容如实，
   而不是把 500 甩给前端。
3. **交叉校验**：分布式锁是「有没有执行体在跑」的权威判据，运行标记是
   「跑到哪一步」的详情来源。两者不一致时把事实都摆出来（``inconsistent``），
   不擅自挑一个当真。
"""

import json
import time
from datetime import datetime
from pathlib import Path

import cache_utils
from config import SCAN_LOCK_NAME, SCAN_STALE_SECONDS, SCAN_STATE_DIR
from tasks.scan_guard import (
    EVIDENCE_FILE_NAME,
    LOCK_NAME,
    STATE_FILE_NAME,
)

#: 状态：读不到任何信息（首次部署 / 从未跑过 / 文件损坏）
STATE_UNKNOWN = "unknown"
#: 状态：正在跑（心跳新鲜）
STATE_RUNNING = "running"
#: 状态：上一轮还留下 running 标记，但心跳已经超时——判定卡死
STATE_STALLED = "stalled"
#: 状态：上一轮已收工
STATE_FINISHED = "finished"

#: 任务名（与 celery 注册名一致）
TASK_NAME = "tasks.scan_timeout_orders"

#: 证据文件只读尾部这么多字节：它是 append-only 的，判断「最近发生了什么」看尾部足够
EVIDENCE_TAIL_BYTES = 256 * 1024
#: 证据文件最多统计多少条事件（防止文件跑一年后接口越来越慢）
EVIDENCE_MAX_EVENTS = 200

#: 这些事件代表「这一轮没跑好」，单独拎出来做时间线
STALL_EVENTS = (
    "scan.previous_run_stalled",
    "scan.marker_vs_lock_inconsistent",
    "scan.budget_exceeded",
    "scan.lock_lost",
)


def _iso(timestamp):
    """epoch 秒 → 本地时间字符串；异常输入返回 None（不要用空串冒充时间）。"""
    try:
        return datetime.fromtimestamp(float(timestamp)).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return None


def _as_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_float(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _read_marker_file(path):
    """读运行标记。返回 ``(marker, file_info)``，区分「不存在」和「损坏」。"""
    info = {
        "path": str(path),
        "exists": False,
        "status": "missing",
        "error": None,
        "size_bytes": 0,
    }
    try:
        if not path.is_file():
            return None, info
        info["exists"] = True
        info["size_bytes"] = path.stat().st_size
        raw = path.read_text(encoding="utf-8")
    except OSError as e:
        info["status"] = "unreadable"
        info["error"] = "%s: %s" % (type(e).__name__, str(e)[:160])
        return None, info
    except Exception as e:  # pragma: no cover - 编码异常等罕见情况
        info["status"] = "unreadable"
        info["error"] = "%s: %s" % (type(e).__name__, str(e)[:160])
        return None, info

    try:
        data = json.loads(raw)
    except ValueError as e:
        # ★ 这里**不能**像 scan_guard 那样悄悄当「无标记」处理：
        #   接口必须让调用方知道「文件在，但读不出内容」，否则一次磁盘损坏
        #   会被误判成「从来没有跑过任务」。
        info["status"] = "corrupted"
        info["error"] = "JSONDecodeError: %s" % (str(e)[:160],)
        return None, info

    if not isinstance(data, dict):
        info["status"] = "corrupted"
        info["error"] = "标记内容不是 JSON 对象：%s" % (type(data).__name__,)
        return None, info

    info["status"] = "ok"
    return data, info


def _read_evidence(path):
    """读证据文件尾部，统计事件类型并给出最近一条事件。"""
    info = {
        "path": str(path),
        "exists": False,
        "size_bytes": 0,
        "events_read": 0,
        "event_counts": {},
        "last_event": None,
        "last_event_at_iso": None,
        "stall_timeline": {},
        "bad_lines": 0,
        "truncated": False,
        "error": None,
    }
    try:
        if not path.is_file():
            return info
        info["exists"] = True
        size = path.stat().st_size
        info["size_bytes"] = size
        offset = max(size - EVIDENCE_TAIL_BYTES, 0)
        info["truncated"] = offset > 0
        with open(path, "rb") as handle:
            if offset:
                handle.seek(offset)
                handle.readline()  # 丢掉可能被截断的半行，避免误判为坏行
            raw = handle.read()
    except OSError as e:
        info["error"] = "%s: %s" % (type(e).__name__, str(e)[:160])
        return info

    events = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            payload = json.loads(line.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            info["bad_lines"] += 1
            continue
        if not isinstance(payload, dict):
            info["bad_lines"] += 1
            continue
        events.append(payload)

    if len(events) > EVIDENCE_MAX_EVENTS:
        events = events[-EVIDENCE_MAX_EVENTS:]

    counts = {}
    timeline = {}
    for event in events:
        name = str(event.get("event") or "unknown")
        counts[name] = counts.get(name, 0) + 1
        if name in STALL_EVENTS:
            # 同一事件多次发生时只留最后一次的时间点
            timeline[name] = event.get("detected_at")

    info["events_read"] = len(events)
    info["event_counts"] = counts
    info["stall_timeline"] = timeline
    if events:
        info["last_event"] = events[-1]
        # 证据里的 detected_at 本身就是 "YYYY-MM-DD HH:MM:SS" 字符串
        info["last_event_at_iso"] = events[-1].get("detected_at")
    return info


def _read_lock(lock_name):
    """读锁状态；任何异常都收敛成「未知」而不是往上抛。"""
    try:
        state = cache_utils.lock_state(lock_name) or {}
    except Exception as e:  # pragma: no cover - lock_state 自己已经兜了异常
        return {
            "backend": None,
            "scope": "unknown",
            "held": None,
            "ttl_seconds": None,
            "degraded": True,
            "error": "%s: %s" % (type(e).__name__, str(e)[:160]),
        }
    state.setdefault("held", None)
    return state


def collect_scan_status(state_dir=None, stale_after=None, now=None, lock_name=None):
    """汇总一次扫描链路的运行状态，返回可直接 JSON 序列化的 dict。

    参数全部可注入，方便测试构造「状态文件缺失 / 损坏 / Redis 降级」等情形。
    """
    now = time.time() if now is None else float(now)
    stale_after = float(SCAN_STALE_SECONDS if stale_after is None else stale_after)
    base = Path(state_dir or SCAN_STATE_DIR)
    lock_name = lock_name or LOCK_NAME

    marker_path = base / STATE_FILE_NAME
    evidence_path = base / EVIDENCE_FILE_NAME

    marker, state_file = _read_marker_file(marker_path)
    evidence = _read_evidence(evidence_path)
    lock = _read_lock(lock_name)

    reasons = []

    # ---------- 锁的可信度 ----------
    lock_held = lock.get("held")
    if lock.get("scope") != "shared":
        # 不是 Redis 后端 → 这把锁只看得到本进程，跨进程互斥此刻不成立
        reasons.append("lock_not_shared:%s" % (lock.get("backend") or "unknown"))
    if lock.get("error"):
        reasons.append("lock_error:%s" % (str(lock.get("error"))[:80],))

    # ---------- 标记的可信度 ----------
    if state_file["status"] == "missing":
        reasons.append("state_file_missing")
    elif state_file["status"] == "corrupted":
        reasons.append("state_file_corrupted")
    elif state_file["status"] == "unreadable":
        reasons.append("state_file_unreadable")

    if (marker or {}).get("lock_degraded"):
        # 上一轮是在 Redis 不可用时跑的：当时只有进程内锁，跨进程互斥不成立。
        # 这条信息必须留在状态里，否则事后复盘会误以为那一轮有互斥保护。
        reasons.append("marker_lock_degraded")

    heartbeat_at = _as_float((marker or {}).get("heartbeat_at")) or _as_float(
        (marker or {}).get("started_at")
    )
    age_seconds = round(now - heartbeat_at, 3) if heartbeat_at else None
    marker_state = (marker or {}).get("state")

    # ---------- 状态判定 ----------
    state = STATE_UNKNOWN
    running = None
    stalled = False
    inconsistent = False

    if marker_state == STATE_RUNNING:
        if age_seconds is not None and age_seconds > stale_after:
            # 标记说在跑，但心跳早就停了：进程已死或卡在 C 层里
            state = STATE_STALLED
            running = False
            stalled = True
        else:
            state = STATE_RUNNING
            running = True
    elif marker_state == "finished":
        state = STATE_FINISHED
        running = False
    elif marker:
        # 标记存在但 state 字段缺失/异常：不敢下结论
        state = STATE_UNKNOWN
        running = None
        reasons.append("state_file_without_state")
    else:
        state = STATE_UNKNOWN
        running = None

    # ---------- 锁与标记交叉校验 ----------
    if lock_held is True and running is not True:
        if marker_state == STATE_RUNNING:
            # 标记说在跑、心跳却早已过期（>stale_after），锁还被人续着。
            # 这正是「主循环卡在数据库 C 层里、看门狗线程照常续命」的形态：
            # 看门狗每 TTL/2 续一次，锁不会自己过期，所以「锁还在」不能证明
            # 「业务在跑」。必须如实报成卡死，否则最该告警的状态被掩盖成正常。
            state = STATE_STALLED
            running = False
            stalled = True
            inconsistent = True
            reasons.append("heartbeat_stale_while_lock_held")
        else:
            # 锁被人持着、标记不是 running（没写过标记，或停在更早的一次收工上）：
            # 说明确实有执行体在跑，可能刚抢到锁还没来得及写标记
            state = STATE_RUNNING
            running = True
            stalled = False
            inconsistent = True
    elif lock_held is False and marker_state == STATE_RUNNING and not stalled:
        # 锁空闲、标记却说在跑且心跳新鲜：两边必有一方过时，如实标出来
        inconsistent = True
        reasons.append("lock_free_but_marker_running")

    if inconsistent:
        reasons.append("marker_lock_inconsistent")

    abort_reason = (marker or {}).get("abort_reason")
    stall_timeline = evidence.get("stall_timeline") or {}

    status = {
        "task": TASK_NAME,
        "state": state,
        "running": running,
        "stalled": stalled,
        "inconsistent": inconsistent,
        "stale_after_seconds": stale_after,
        "heartbeat_age_seconds": age_seconds,
        # ---- 这一轮是谁在跑、跑到哪 ----
        "run_id": (marker or {}).get("run_id"),
        "pid": (marker or {}).get("pid"),
        "hostname": (marker or {}).get("hostname"),
        "task_id": (marker or {}).get("task_id"),
        "stage": (marker or {}).get("stage"),
        "current_order_no": (marker or {}).get("current_order_no"),
        # ---- 时间线 ----
        "started_at": (marker or {}).get("started_at"),
        "started_at_iso": (marker or {}).get("started_at_iso") or _iso((marker or {}).get("started_at")),
        "heartbeat_at": (marker or {}).get("heartbeat_at"),
        "heartbeat_at_iso": (marker or {}).get("heartbeat_iso") or _iso((marker or {}).get("heartbeat_at")),
        "finished_at": (marker or {}).get("finished_at"),
        "finished_at_iso": (marker or {}).get("finished_at_iso") or _iso((marker or {}).get("finished_at")),
        "duration_seconds": (marker or {}).get("duration_seconds"),
        "completed": (marker or {}).get("completed"),
        # ---- 计数 ----
        "processed": _as_int((marker or {}).get("processed"), 0),
        "skipped": _as_int((marker or {}).get("skipped"), 0),
        "error_count": _as_int((marker or {}).get("error_count"), 0),
        # ---- 异常与中止 ----
        "abort_reason": abort_reason,
        "budget_exceeded": abort_reason == "budget_exceeded",
        "lock_lost": abort_reason == "lock_lost",
        "last_error": (marker or {}).get("last_error"),
        "last_budget_exceeded_at": stall_timeline.get("scan.budget_exceeded"),
        "last_lock_lost_at": stall_timeline.get("scan.lock_lost"),
        "last_stalled_at": (
            stall_timeline.get("scan.previous_run_stalled")
            or stall_timeline.get("scan.marker_vs_lock_inconsistent")
        ),
        # ---- 数据来源（便于排障时直接对着文件查）----
        "lock": lock,
        "lock_name": lock_name,
        #: 互斥此刻是否只在单进程内有效（Redis 不可用 / 上一轮就是降级跑的）
        "lock_degraded": bool((marker or {}).get("lock_degraded"))
        or lock.get("scope") != "shared",
        "lock_backend": (marker or {}).get("lock_backend") or lock.get("backend"),
        "state_file": state_file,
        "evidence": evidence,
        "budget_seconds": (marker or {}).get("budget_seconds"),
        "generated_at": now,
        "generated_at_iso": _iso(now),
        "degraded": bool(reasons),
        "degraded_reasons": reasons,
    }
    return status
