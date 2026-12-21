# -*- coding: utf-8 -*-
"""扫描任务的运行守卫：单实例互斥、卡死检测、时间预算、证据留存。

为什么需要这一层
----------------
beat 每分钟投递一次 ``tasks.scan_timeout_orders``，而 Windows 只能用
``--pool=solo`` 单进程池。solo 池不实现硬超时中断（``celery/concurrency/solo.py``
的 ``apply_async`` 只是同步调用 ``on_apply``，池类上只有 ``on_hard_timeout`` /
``on_soft_timeout`` 两个日志回调），所以 ``task_time_limit`` / ``soft_time_limit``
对「这轮扫描已经卡住」这件事完全没有约束力：worker 卡在一条 SQL 上，
beat 照旧每分钟投一单，队列越堆越长，既没人发现也没有告警。

本模块给出三层保护，全部可在单元测试里直接验证：

0. **互斥（唯一权威）：Redis 分布式锁** ``SET NX EX``（``cache_utils.try_lock_owned``）
   - 为什么必须有这一层：早期实现只用下面那个运行标记文件做互斥，流程是
     「读标记 → 判断心跳新鲜度 → 写标记」三步。这三步**不是原子的**：
     两个 worker 同时进入 ``start()`` 时会双双读到「无标记 / 上一轮已收工」，
     双双通过判断、双双写标记，然后同时开跑 —— 互斥形同虚设。
     单 worker 部署看不出问题，一旦横向扩 worker 或换 prefork 池就立刻暴露。
   - 锁带持有者 token：释放 / 续期都用 Lua 比较 token 再操作，避免「锁过期后
     误删别人的锁」这种更难查的失效。看门狗在持有期内续期，续期失败说明锁已被
     别人拿走，本轮立即中止（``abort_reason=lock_lost``）并留证据。
   - Redis 不可用时 ``cache_utils`` 降级为进程内字典：此时互斥只在单进程内成立，
     跨进程退化为「条件 UPDATE 抢占」兜底（不会重复回补库存，但可能两个 worker
     各扫一遍）。这是降级，不是等价替代，状态接口会把这一点如实暴露出来。
1. **运行标记文件**（pid / 主机 / 心跳时间 / 当前订单号 / 计数）——**仅作可观测信息**，
   不再承担互斥判据：
   - 抢到锁、但标记显示「上一轮心跳还很新鲜」→ 说明有执行体（可能是旧版本进程、
     或标记先于锁写入的历史现场）正在跑，本轮**保守跳过**并释放锁，同时留一条
     ``scan.marker_vs_lock_inconsistent`` 证据，方便事后查清为什么锁是空闲的；
   - 上一轮心跳停了很久 → 判定卡死，把旧标记整段留成证据，然后接管。
2. **看门狗线程 + 时间预算**：超预算就把本轮标记为中止，主循环每处理一单检查一次，
   尽快收工，绝不跨 beat 周期继续跑。
3. **证据落盘**：卡死 / 超预算 / 丢锁 / 单笔失败都往 ``<state_dir>/scan_timeout_orders.stalled.jsonl``
   追加一行结构化记录，同时打一条 ``event=...`` 的 ERROR 日志，方便日志采集直接告警。
   ``scan_status.py`` 的 HTTP 接口读的就是这些文件，异步链路不再是黑盒。


能力边界（不要过度承诺）
------------------------
Python 无法强杀一个卡在 C 层（数据库驱动）里的线程，所以这里的「中止」是
**不再开始新的订单**，不是「立刻掐断当前这条 SQL」。当前这条 SQL 的时长由数据库
连接层的 ``innodb_lock_wait_timeout`` / ``max_execution_time`` / ``busy_timeout``
兜住（见 ``db.py`` 的 ``apply_connection_guards``）。
"""

import json
import logging
import os
import socket
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path

import cache_utils
from config import (
    SCAN_BUDGET_SECONDS,
    SCAN_LOCK_NAME,
    SCAN_LOCK_TTL_SECONDS,
    SCAN_STALE_SECONDS,
    SCAN_STATE_DIR,
)

logger = logging.getLogger("tasks.scan_guard")

#: 互斥锁名（由 Redis 承载，跨进程 / 跨机器有效）
LOCK_NAME = SCAN_LOCK_NAME
#: 锁 TTL（秒）。看门狗按 TTL/2 周期续期，所以它只需覆盖一次续期空档。
LOCK_TTL_SECONDS = SCAN_LOCK_TTL_SECONDS

#: 运行标记文件名（就放在 state_dir 根下，文件名带任务名，一眼能看出是谁的）
STATE_FILE_NAME = "scan_timeout_orders.state.json"
#: 卡死 / 超预算证据文件（JSON Lines，一行一个事件）
EVIDENCE_FILE_NAME = "scan_timeout_orders.stalled.jsonl"

#: 标记状态：正在跑
STATE_RUNNING = "running"
#: 标记状态：已收工（正常结束或中止）。留着不清，方便事后复盘。
STATE_FINISHED = "finished"

#: 跳过本轮的原因：拿不到锁（有别的执行体正在跑）
SKIP_REASON_LOCK_HELD = "lock_held"
#: 跳过本轮的原因：锁是空闲的，但标记显示上一轮心跳仍然新鲜（保守让路）
SKIP_REASON_MARKER_FRESH = "marker_fresh"


def _iso(timestamp):
    """把 epoch 秒转成本地时间字符串，日志里人看得懂。"""
    try:
        return datetime.fromtimestamp(timestamp).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:  # pragma: no cover - 时间戳异常不该影响主流程
        return ""


def _as_timestamp(value, default=0.0):
    """把标记里的时间字段安全转成 float。

    标记文件是「可被人工编辑 / 可被其他版本写入」的，字段类型不可信：
    一个字符串型的时间戳不该让 start() 直接抛 ValueError 把整轮扫描搞崩。
    """
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


class ScanStartResult(object):
    """``ScanRunGuard.start()`` 的返回值：本轮该不该跑、上一轮留下了什么。"""

    __slots__ = (
        "overlap", "previous", "age_seconds", "stalled",
        "lock_acquired", "skip_reason", "lock_backend",
    )

    def __init__(
        self,
        overlap=False,
        previous=None,
        age_seconds=None,
        stalled=False,
        lock_acquired=False,
        skip_reason=None,
        lock_backend=None,
    ):
        #: True 表示本轮应当直接跳过（拿不到锁，或标记显示上一轮还在跑）
        self.overlap = overlap
        #: 上一轮留下的标记内容（没有则为 None）
        self.previous = previous
        #: 上一轮标记距今多少秒
        self.age_seconds = age_seconds
        #: True 表示上一轮被判定为卡死（已留证据、本轮接管）
        self.stalled = stalled
        #: True 表示本轮真的拿到了互斥锁（跳过时必为 False）
        self.lock_acquired = lock_acquired
        #: 跳过原因：``lock_held`` / ``marker_fresh``；没跳过则为 None
        self.skip_reason = skip_reason
        #: 锁的后端：``Redis`` 表示跨进程有效，降级模式只在本进程内有效
        self.lock_backend = lock_backend

    def __repr__(self):  # pragma: no cover - 调试用
        return "ScanStartResult(overlap=%r, stalled=%r, age=%r, skip=%r)" % (
            self.overlap, self.stalled, self.age_seconds, self.skip_reason,
        )

    def as_dict(self):
        """给任务返回值 / HTTP 接口用的纯字典表示。"""
        return {
            "overlap": self.overlap,
            "stalled": self.stalled,
            "age_seconds": None if self.age_seconds is None else round(self.age_seconds, 3),
            "lock_acquired": self.lock_acquired,
            "skip_reason": self.skip_reason,
            "lock_backend": self.lock_backend,
            "previous_run_id": (self.previous or {}).get("run_id"),
            "previous_pid": (self.previous or {}).get("pid"),
            "previous_stage": (self.previous or {}).get("stage"),
            "previous_current_order_no": (self.previous or {}).get("current_order_no"),
        }


class ScanRunGuard(object):
    """一轮扫描的运行守卫。用完必须 ``stop()``，建议放在 finally 里。"""

    def __init__(
        self,
        task_name="tasks.scan_timeout_orders",
        state_dir=None,
        budget=None,
        stale_after=None,
        watchdog_interval=0.05,
        clock_wall=time.time,
        clock_monotonic=time.monotonic,
        task_id=None,
        hostname=None,
        pid=None,
        lock_name=None,
        lock_ttl=None,
    ):
        self.task_name = task_name
        self.state_dir = Path(state_dir or SCAN_STATE_DIR)
        self.state_path = self.state_dir / STATE_FILE_NAME
        self.evidence_path = self.state_dir / EVIDENCE_FILE_NAME
        self.budget = float(SCAN_BUDGET_SECONDS if budget is None else budget)
        self.stale_after = float(SCAN_STALE_SECONDS if stale_after is None else stale_after)
        self.watchdog_interval = max(float(watchdog_interval), 0.001)
        self.clock_wall = clock_wall
        self.clock_monotonic = clock_monotonic
        self.task_id = task_id
        self.hostname = hostname or socket.gethostname()
        self.pid = os.getpid() if pid is None else pid
        self.lock_name = lock_name or LOCK_NAME
        self.lock_ttl = int(LOCK_TTL_SECONDS if lock_ttl is None else lock_ttl)

        self._lock = threading.Lock()
        self._marker = None
        self._abort_reason = None
        self._started_wall = None
        self._started_mono = None
        self._stop_event = threading.Event()
        self._watchdog = None
        #: 本轮持有的锁 token（None 表示本轮没持锁）
        self._lock_token = None
        #: 锁后端（Redis / 降级模式），给状态接口如实展示
        self._lock_backend = None
        #: 锁的实际生效范围：``shared``（跨进程，Redis）或 ``process``（降级）
        self._lock_scope = None
        #: 探测锁时的错误摘要（降级才有值，给排障用）
        self._lock_error = None
        #: 最近一次异常摘要（给状态接口用）
        self._last_error = None
        #: 被锁挡下的重复启动次数（同一进程内重入时才会累加）
        self._skipped_duplicates = 0

    # ------------------------------------------------------------------
    # 只读属性
    # ------------------------------------------------------------------
    @property
    def abort_reason(self):
        """本轮被中止的原因（None 表示没中止）。"""
        return self._abort_reason

    @property
    def marker(self):
        """当前内存里的运行标记副本。"""
        with self._lock:
            return dict(self._marker or {})

    @property
    def elapsed_seconds(self):
        if self._started_mono is None:
            return 0.0
        return self.clock_monotonic() - self._started_mono

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    def start(self):
        """抢占本轮运行权，返回 :class:`ScanStartResult`。

        顺序是「**先抢锁、再看标记**」，不是相反：

        - 抢不到锁 → ``overlap=True, skip_reason=lock_held``，调用方必须直接返回。
          这是唯一真正的互斥判据，``SET NX EX`` 由 Redis 保证原子性；
        - 抢到锁但标记显示上一轮心跳新鲜 → 保守让路（``marker_fresh``），
          留一条 ``scan.marker_vs_lock_inconsistent`` 证据并释放锁；
        - 抢到锁、上一轮心跳过期 → 判定卡死，先落证据，再接管；
        - 抢到锁、没有标记 / 上一轮已收工 → 正常开始。
        """
        self._started_wall = self.clock_wall()
        self._started_mono = self.clock_monotonic()

        # ---------- ① 原子抢锁 ----------
        if self._lock_token is not None:
            # 同一个 guard 对象重复 start()：本来就没别的竞争者，这里必须自己拦住，
            # 否则「互斥」只对别人生效、对自己失效，等于没有。
            self._skipped_duplicates += 1
            logger.error(json.dumps({
                "event": "scan.start_reentrant_refused",
                "task": self.task_name,
                "detected_at": _iso(self._started_wall),
                "run_id": (self._marker or {}).get("run_id"),
                "pid": self.pid,
            }, ensure_ascii=False))
            return ScanStartResult(
                overlap=True, skip_reason=SKIP_REASON_LOCK_HELD,
                lock_backend=self._lock_backend,
            )

        token = cache_utils.try_lock_owned(self.lock_name, ttl_seconds=self.lock_ttl)
        # ★ 互斥范围以 lock_state 的**真实探测**为准，不用 current_cache_mode()：
        #   后者返回的是「进程启动后第一次连 Redis 的结果」，缓存住就不再变。
        #   Redis 中途挂掉时它照样说 "Redis"，于是降级的那一轮会被记成
        #   「有跨进程保护」，告警和复盘全都失真。lock_state 每次调用都真去
        #   探一次 Redis，拿到的 scope 才是此刻的事实。
        lock_info = cache_utils.lock_state(self.lock_name) or {}
        self._lock_scope = lock_info.get("scope") or "process"
        # 后端名只由 scope 派生：scope 说「只在进程内」，就不允许再显示 "Redis"。
        self._lock_backend = (
            "Redis" if self._lock_scope == "shared" else "进程内字典（降级）"
        )
        self._lock_error = lock_info.get("error")
        if not token:
            logger.error(json.dumps({
                "event": "scan.lock_busy_skipped",
                "task": self.task_name,
                "detected_at": _iso(self._started_wall),
                "lock_name": self.lock_name,
                "lock_backend": self._lock_backend,
                "lock_scope": lock_info.get("scope"),
                "lock_ttl_seconds": lock_info.get("ttl_seconds"),
                "lock_error": lock_info.get("error"),
                "pid": self.pid,
            }, ensure_ascii=False))
            return ScanStartResult(
                overlap=True, skip_reason=SKIP_REASON_LOCK_HELD,
                lock_backend=self._lock_backend,
            )
        self._lock_token = token

        if self._lock_backend != "Redis":
            # ★ 降级必须吵：Redis 不可用时 cache_utils 退回「进程内字典锁」，
            #   同一个进程里能互斥，多个 worker / prefork 子进程之间**互斥不成立**。
            #   文档对外承诺的是「不会重复堆积」，一旦降级这个承诺就只剩单进程版，
            #   所以这里留 ERROR 日志 + 标记字段，让日志告警和状态接口都看得见，
            #   而不是安静地把锁降级、让线上以为一切正常。
            logger.error(json.dumps({
                "event": "scan.lock_degraded",
                "task": self.task_name,
                "detected_at": _iso(self._started_wall),
                "lock_name": self.lock_name,
                "lock_backend": self._lock_backend,
                "impact": "跨进程互斥失效，仅本进程内有效",
                "pid": self.pid,
            }, ensure_ascii=False))

        # ---------- ② 看标记（纯观测，不参与互斥判定） ----------
        previous = self._read_marker()
        age = None
        stalled = False

        if previous and previous.get("state") == STATE_RUNNING:
            heartbeat_at = _as_timestamp(
                previous.get("heartbeat_at") or previous.get("started_at")
            )
            age = self._started_wall - heartbeat_at
            if age <= self.stale_after:
                # 锁是空闲的，标记却说「上一轮心跳还新鲜」：可能是旧版本进程在跑，
                # 也可能是锁曾经过期被别人抢走、标记没人收尾。宁可本轮不跑，
                # 也不冒两个执行体同时回补库存的风险，并把现场留成证据。
                payload = {
                    "event": "scan.overlap_skipped",
                    "task": self.task_name,
                    "detected_at": _iso(self._started_wall),
                    "skip_reason": SKIP_REASON_MARKER_FRESH,
                    "previous_marker_age_seconds": round(age, 3),
                    "previous_run_id": previous.get("run_id"),
                    "previous_pid": previous.get("pid"),
                    "previous_stage": previous.get("stage"),
                }
                logger.error(json.dumps(payload, ensure_ascii=False))
                self._record_evidence(
                    "scan.marker_vs_lock_inconsistent", previous, age,
                )
                self._release_lock()
                return ScanStartResult(
                    overlap=True, previous=previous, age_seconds=age,
                    skip_reason=SKIP_REASON_MARKER_FRESH,
                    lock_backend=self._lock_backend,
                )
            # 上一轮已经死了：留证据再接管，绝不静默覆盖
            stalled = True
            self._record_evidence("scan.previous_run_stalled", previous, age)

        self._abort_reason = None
        self._marker = {
            "task": self.task_name,
            "state": STATE_RUNNING,
            "run_id": uuid.uuid4().hex[:12],
            "pid": self.pid,
            "hostname": self.hostname,
            "task_id": self.task_id,
            "started_at": self._started_wall,
            "started_at_iso": _iso(self._started_wall),
            "heartbeat_at": self._started_wall,
            "heartbeat_iso": _iso(self._started_wall),
            "stage": "started",
            "current_order_no": "",
            "processed": 0,
            "skipped": 0,
            "error_count": 0,
            "abort_reason": None,
            "budget_seconds": self.budget,
            "stale_after_seconds": self.stale_after,
            "lock_name": self.lock_name,
            "lock_backend": self._lock_backend,
            #: 锁的实际生效范围（shared=跨进程；process=已降级）
            "lock_scope": self._lock_scope,
            #: True 表示互斥只在「本进程内」成立，跨进程已失效（Redis 不可用）
            "lock_degraded": self._lock_scope != "shared",
            "lock_error": self._lock_error,
            "completed": False,
            "last_error": None,
        }
        self._persist()

        self._stop_event.clear()
        self._watchdog = threading.Thread(
            target=self._watch,
            name="scan-guard-watchdog",
            daemon=True,
        )
        self._watchdog.start()
        return ScanStartResult(
            overlap=False, previous=previous, age_seconds=age, stalled=stalled,
            lock_acquired=True, lock_backend=self._lock_backend,
        )

    def heartbeat(self, stage=None, order_no=None, processed=None, error_count=None,
                  skipped=None):
        """更新心跳。每处理完一单就调一次，卡住时能看出卡在第几单。"""
        now = self.clock_wall()
        with self._lock:
            if not self._marker:
                return
            self._marker["heartbeat_at"] = now
            self._marker["heartbeat_iso"] = _iso(now)
            if stage is not None:
                self._marker["stage"] = stage
            if order_no is not None:
                self._marker["current_order_no"] = order_no
            if processed is not None:
                self._marker["processed"] = int(processed)
            if error_count is not None:
                self._marker["error_count"] = int(error_count)
            if skipped is not None:
                self._marker["skipped"] = int(skipped)
        self._persist()

    def record_error(self, message, order_no=None):
        """记一次单笔异常（不中止本轮，但要能被 HTTP 接口查到「最近一次异常是什么」）。"""
        now = self.clock_wall()
        summary = {
            "at": now,
            "at_iso": _iso(now),
            "order_no": order_no,
            "message": (str(message) or "")[:300],
        }
        with self._lock:
            self._last_error = summary
            if not self._marker:
                return
            self._marker["last_error"] = summary
        self._persist()

    def should_abort(self):
        """本轮是否该收工（超预算或被看门狗判定中止）。"""
        if self._abort_reason:
            return True
        if self._started_mono is None:
            return False
        if self.elapsed_seconds > self.budget:
            # 看门狗线程可能还没被调度到，这里再兜一次，双保险
            self._trip("budget_exceeded")
            return True
        return False

    def stop(self, processed=None, error_count=None, extra=None, skipped=None,
             completed=True):
        """收工：停看门狗、把标记改成 finished、**释放互斥锁**。

        标记文件不清（留作复盘证据），但锁必须立刻还回去，否则下一分钟的
        beat 触发会因为 ``lock_held`` 空转一整轮。
        """
        self._stop_event.set()
        watchdog = self._watchdog
        if watchdog is not None and watchdog.is_alive():
            # 别把自己 join 死：看门狗线程里不会调 stop()，这里加判断只是防御
            if threading.current_thread() is not watchdog:
                watchdog.join(timeout=1.0)
        self._watchdog = None

        elapsed = self.elapsed_seconds
        with self._lock:
            if not self._marker:
                self._release_lock()
                return elapsed
            self._marker["state"] = STATE_FINISHED
            self._marker["stage"] = "finished"
            self._marker["finished_at"] = self.clock_wall()
            self._marker["finished_at_iso"] = _iso(self.clock_wall())
            self._marker["duration_seconds"] = round(elapsed, 3)
            self._marker["abort_reason"] = self._abort_reason
            #: completed=True 表示这一轮是正常跑完的；False 表示中途异常退出
            #: （异常由调用方的 finally 兜住，标记要能区分这两种收工）
            self._marker["completed"] = bool(completed)
            if processed is not None:
                self._marker["processed"] = int(processed)
            if error_count is not None:
                self._marker["error_count"] = int(error_count)
            if skipped is not None:
                self._marker["skipped"] = int(skipped)
            if self._last_error is not None:
                self._marker["last_error"] = self._last_error
            if extra:
                self._marker["extra"] = extra
        self._persist()
        # ★ 顺序很关键：先落标记、再还锁。反过来的话会留下「锁已空、标记还挺新」的
        #   窗口期，下一个 worker 抢到锁后按 marker_fresh 保守让路，白丢一轮扫描。
        self._release_lock()
        return elapsed

    def snapshot(self):
        """本轮守卫的完整快照（内存标记 + 锁信息），给任务返回值 / 状态接口用。"""
        with self._lock:
            marker = dict(self._marker or {})
        return {
            "marker": marker or None,
            "abort_reason": self._abort_reason,
            "elapsed_seconds": round(self.elapsed_seconds, 3) if self._started_mono else None,
            "lock_name": self.lock_name,
            "lock_backend": self._lock_backend,
            "lock_scope": self._lock_scope,
            "lock_error": self._lock_error,
            "lock_held": self._lock_token is not None,
            "last_error": self._last_error,
            "skipped_duplicates": self._skipped_duplicates,
        }

    # ------------------------------------------------------------------
    # 内部
    # ------------------------------------------------------------------
    def _release_lock(self):
        """把锁还回去（只删自己的 token）。重复调用安全。"""
        token, self._lock_token = self._lock_token, None
        if token:
            cache_utils.release_lock_owned(self.lock_name, token)

    def _refresh_lock(self):
        """续期。返回 False 表示锁已经被别人拿走（本轮必须中止）。"""
        with self._lock:
            token = self._lock_token
        if not token:
            return False
        return cache_utils.refresh_lock(self.lock_name, token, self.lock_ttl)

    def _watch(self):
        """看门狗：① 定期给锁续期；② 超预算就把本轮标记为中止并留证据。

        续期周期取 ``TTL/2``：即使某次续期因线程调度延迟错过，下一次仍在 TTL
        到期前到达，锁不会在正常工作期间无故失效。
        这里用真实 ``time.monotonic()`` 而不是可注入的 ``clock_monotonic``，
        是为了让「续期节奏」不被测试里的假时钟影响（预算判定仍走注入时钟）。
        """
        refresh_every = max(self.lock_ttl / 2.0, 1.0)
        next_refresh = time.monotonic() + refresh_every
        while not self._stop_event.wait(self.watchdog_interval):
            if time.monotonic() >= next_refresh:
                next_refresh = time.monotonic() + refresh_every
                if not self._refresh_lock():
                    if self._stop_event.is_set():
                        # 正常收工路径：stop() 已经先把标记落盘、再把 token 还回去了，
                        # 看门狗这时续期必然失败。这是预期结果，不是「丢了锁」，
                        # 绝不能把它写成 lock_lost 覆盖掉刚写完的 finished 标记。
                        return
                    # 锁已经不归本轮所有：再跑下去就是两个 worker 同时回补库存，
                    # 立刻中止本轮并留证据（宁可少跑一轮，不能多发一次库存）。
                    self._trip("lock_lost")
                    return
            if self._started_mono is None:
                continue
            if self.clock_monotonic() - self._started_mono > self.budget:
                self._trip("budget_exceeded")
                return

    def _trip(self, reason):
        """幂等地把本轮标记为中止，并落一条证据 + 一条结构化 ERROR 日志。"""
        with self._lock:
            if self._abort_reason is not None:
                return
            if self._marker and self._marker.get("state") == STATE_FINISHED:
                # 已经收工。晚到的中止信号（典型是看门狗在 stop() 之后才从 Redis
                # 续期调用里返回）不该再改写上一轮的结论，否则状态接口会把一次
                # 正常结束读成 lock_lost / budget_exceeded。
                return
            self._abort_reason = reason
            if self._marker:
                # ★ 必须把中止原因写回**内存标记本体**：_persist() 落盘的是
                #   self._marker，只改下面那份副本会让「已经超预算 / 丢了锁」
                #   这件事停在进程内存里——状态接口在运行中读到的 abort_reason
                #   仍是 None，等于把最需要被看见的信号藏了起来。
                now = self.clock_wall()
                self._marker["abort_reason"] = reason
                self._marker["abort_reason_at"] = now
                self._marker["abort_reason_iso"] = _iso(now)
            marker = dict(self._marker or {})
        if not marker:
            return
        payload = {
            "event": "scan.%s" % (reason,),
            "task": self.task_name,
            "detected_at": _iso(self.clock_wall()),
            "run_id": marker.get("run_id"),
            "pid": marker.get("pid"),
            "stage": marker.get("stage"),
            "current_order_no": marker.get("current_order_no"),
            "processed": marker.get("processed"),
            "error_count": marker.get("error_count"),
            "elapsed_seconds": round(self.elapsed_seconds, 3),
            "budget_seconds": self.budget,
            "marker": marker,
        }
        summary = {k: payload[k] for k in ("event", "task", "detected_at", "processed",
                                          "error_count", "elapsed_seconds", "marker_age_seconds") if k in payload}
        logger.error(json.dumps(summary, ensure_ascii=False))
        self._append_evidence(payload)
        self._persist()

    def _record_evidence(self, event, previous, age):
        """上一轮卡死：把旧标记原样留档。"""
        payload = {
            "event": event,
            "task": self.task_name,
            "detected_at": _iso(self.clock_wall()),
            "hostname": self.hostname,
            "detector_pid": self.pid,
            "marker_age_seconds": round(age, 3),
            "stale_after_seconds": self.stale_after,
            "previous": previous,
        }
        summary = {k: payload[k] for k in ("event", "task", "detected_at", "processed",
                                          "error_count", "elapsed_seconds", "marker_age_seconds") if k in payload}
        logger.error(json.dumps(summary, ensure_ascii=False))
        self._append_evidence(payload)

    def _append_evidence(self, payload):
        try:
            self.state_dir.mkdir(parents=True, exist_ok=True)
            with open(self.evidence_path, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(payload, ensure_ascii=False) + "\n")
        except Exception:  # pragma: no cover - 证据写不进去也不能拖垮业务
            logger.warning("扫描状态目录不可用或内容损坏")

    def _read_marker(self):
        try:
            raw = self.state_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        except OSError:
            return None
        try:
            data = json.loads(raw)
        except ValueError:
            logger.warning("扫描状态目录不可用或内容损坏")
            return None
        return data if isinstance(data, dict) else None

    def _persist(self):
        """原子写标记：先写临时文件再 os.replace，避免读端看到半个 JSON。"""
        with self._lock:
            marker = dict(self._marker or {})
        if not marker:
            return
        try:
            self.state_dir.mkdir(parents=True, exist_ok=True)
            tmp_path = self.state_path.with_name(self.state_path.name + ".tmp")
            tmp_path.write_text(
                json.dumps(marker, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            os.replace(tmp_path, self.state_path)
        except Exception:  # pragma: no cover - 标记写不进去只降级，不中断扫描
            logger.warning("扫描状态目录不可用或内容损坏")
