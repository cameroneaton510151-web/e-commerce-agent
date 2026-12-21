# -*- coding: utf-8 -*-
"""扫描任务互斥（Redis SET NX EX）与 HTTP 状态接口的回归测试。

两件事必须被真实验证，不能用 mock 糊过去：

1. **互斥**：``cache_utils`` 在 Redis 不可用时会退回进程内字典锁，
   同一进程里开线程去抢，抢到的永远是同一个字典，测出来的「互斥」是假的。
   所以这里的并发用例一律用 ``subprocess`` 起多个真实 Python 解释器，
   对齐同一个 ``--start-at`` 时刻同时发起，看看到底有几个真的开跑。
   同时还复刻了改造前的「读标记 → 判断心跳 → 写标记」三步流程（legacy 模式），
   用来证明旧实现确实会让两个进程同时认为自己可以跑（不留这个证据，
   以后有人「顺手简化回去」时没有东西拦得住）。
2. **状态接口**：四种情形都要覆盖——正常运行中、无历史状态、状态文件损坏、
   Redis 降级；并且要求「读不到就说不知道」，绝不吞异常返回假健康。
"""

import json
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest

import cache_utils
from tasks.scan_guard import (
    EVIDENCE_FILE_NAME,
    SKIP_REASON_LOCK_HELD,
    SKIP_REASON_MARKER_FRESH,
    STATE_FILE_NAME,
    ScanRunGuard,
)
from tasks.scan_status import collect_scan_status

TESTS_DIR = Path(__file__).resolve().parent
SRC_DIR = TESTS_DIR.parent / "01_项目源码"
PROBE = TESTS_DIR / "scan_mutex_probe.py"

#: 多进程用例的等待上限（Windows 上冷启动解释器 + 加载 sqlalchemy 约 1~2 秒）
PROCESS_TIMEOUT = 90


def _new_lock_name():
    """每个用例用独立锁名，避免相互干扰，也别踩到生产锁。"""
    return "lock:test:scan:%s" % (uuid.uuid4().hex[:10],)


@pytest.fixture
def state_dir(tmp_path):
    """每个用例一个空状态目录，绝不碰项目 logs 下的真实标记。"""
    path = tmp_path / "scan_state"
    path.mkdir()
    return path


@pytest.fixture
def lock_name():
    name = _new_lock_name()
    try:
        yield name
    finally:
        # 用例失败时也得把锁清掉，否则下个用例会莫名其妙看到「锁被占」
        try:
            cache_utils.delete(name)
        except Exception:
            pass


def _run_probe(mode, state_dir, lock_name, start_at, hold, extra_args=()):
    """以独立解释器进程启动探针，返回它打印的 RESULT 字典。"""
    cmd = [
        sys.executable,
        str(PROBE),
        "--src", str(SRC_DIR),
        "--state-dir", str(state_dir),
        "--lock-name", lock_name,
        "--start-at", "%.6f" % (start_at,),
        "--hold", "%.3f" % (hold,),
        "--mode", mode,
    ]
    cmd.extend(extra_args)
    proc = subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=PROCESS_TIMEOUT,
    )
    text = proc.stdout.decode("utf-8", "replace")
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("RESULT "):
            return json.loads(line[len("RESULT "):])
    raise AssertionError(
        "探针没有输出 RESULT（mode=%s, returncode=%s）\nSTDOUT:\n%s\nSTDERR:\n%s"
        % (mode, proc.returncode, text[-2000:],
           proc.stderr.decode("utf-8", "replace")[-2000:])
    )


def _launch_probes(mode, count, state_dir, lock_name, hold):
    """同时起 count 个进程，全部对齐同一个绝对时刻再动手。"""
    start_at = time.time() + 3.0  # 留足解释器冷启动时间，保证是「同时」发起
    procs = []
    for _ in range(count):
        cmd = [
            sys.executable,
            str(PROBE),
            "--src", str(SRC_DIR),
            "--state-dir", str(state_dir),
            "--lock-name", lock_name,
            "--start-at", "%.6f" % (start_at,),
            "--hold", "%.3f" % (hold,),
            "--mode", mode,
        ]
        procs.append(subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        ))

    results = []
    for proc in procs:
        out, err = proc.communicate(timeout=PROCESS_TIMEOUT)
        text = out.decode("utf-8", "replace")
        parsed = None
        for line in text.splitlines():
            line = line.strip()
            if line.startswith("RESULT "):
                parsed = json.loads(line[len("RESULT "):])
                break
        if parsed is None:
            raise AssertionError(
                "探针没有输出 RESULT（mode=%s, rc=%s）\nSTDOUT:\n%s\nSTDERR:\n%s"
                % (mode, proc.returncode, text[-2000:],
                   err.decode("utf-8", "replace")[-2000:])
            )
        results.append(parsed)
    return results


@pytest.fixture(scope="module", autouse=True)
def _require_redis():
    import os
    if not os.getenv("TEST_REDIS_URL"):
        pytest.skip("多进程互斥需要独占的本机 Redis")
    """跨进程互斥只在 Redis 后端成立：降级模式下这些用例没有意义，直接报错说清楚。"""
    mode = cache_utils.current_cache_mode()
    if mode != "Redis":
        pytest.fail(
            "当前缓存后端是 %r，不是 Redis：跨进程互斥用例必须在 Redis 可用时运行"
            "（降级成进程内锁时，多进程各自持锁，测不出任何互斥语义）" % (mode,)
        )


class TestCrossProcessMutex:
    """改造后的实现：多个真实进程同时 start()，只有一个能开跑。"""

    def test_only_one_process_starts_and_others_report_lock_held(
        self, state_dir, lock_name,
    ):
        results = _launch_probes(
            "guard", 4, state_dir, lock_name, hold=0.6,
        )

        started = [r for r in results if r["started"]]
        skipped = [r for r in results if not r["started"]]

        assert len(started) == 1, (
            "必须只有一个进程真正开跑，实际 %d 个：%s" % (len(started), results)
        )
        leader = started[0]
        assert leader["lock_acquired"] is True
        assert leader["lock_backend"] == "Redis"

        for item in skipped:
            # 抢不到锁的进程必须是「明确因为锁被占」，而不是因为读标记撞运气
            assert item["overlap"] is True
            assert item["lock_acquired"] is False
            assert item["skip_reason"] == SKIP_REASON_LOCK_HELD

        # 跳过者一律不许写标记：写了标记就等于对外声称「我在跑」
        marker_path = state_dir / STATE_FILE_NAME
        assert marker_path.is_file()
        marker = json.loads(marker_path.read_text(encoding="utf-8"))
        assert marker["pid"] == leader["pid"]
        assert marker["state"] == "finished"

    def test_lock_is_released_after_round_so_next_beat_can_start(
        self, state_dir, lock_name,
    ):
        first = _run_probe("guard", state_dir, lock_name, time.time(), 0.0)
        assert first["started"] is True

        # 上一轮 stop() 后锁必须立刻还回去，否则下一分钟的 beat 会空转一整轮
        assert cache_utils.lock_state(lock_name)["held"] is False
        second = _run_probe("guard", state_dir, lock_name, time.time(), 0.0)
        assert second["started"] is True
        assert second["pid"] != first["pid"]


class TestLegacyRaceIsReal:
    """对照实验：改造前的三步流程在真并发下确实会双双开跑。

    这个用例是「缺口一」存在的证据。如果哪天有人把实现改回读标记判断，
    这里会立刻变绿变红地提醒他：你测的不是互斥。
    """

    def test_legacy_flow_lets_multiple_processes_run_together(
        self, state_dir, lock_name,
    ):
        results = _launch_probes("legacy", 3, state_dir, lock_name, hold=0.5)

        started = [r for r in results if r["started"]]
        assert len(started) >= 2, (
            "旧流程应当暴露竞态（≥2 个进程同时开跑），实际只有 %d 个：%s"
            % (len(started), results)
        )
        # 旧流程根本不碰锁，所以锁名在整个过程里不该被动过
        assert cache_utils.lock_state(lock_name)["held"] is False


class TestGuardLockSemantics:
    """单进程内能直接观察到的锁语义（真 Redis，不用 mock）。"""

    def test_start_creates_marker_and_holds_shared_lock(self, state_dir, lock_name):
        guard = ScanRunGuard(state_dir=state_dir, lock_name=lock_name, lock_ttl=30)
        result = guard.start()
        try:
            assert result.overlap is False
            assert result.lock_acquired is True
            assert result.lock_backend == "Redis"
            assert result.skip_reason is None

            lock = cache_utils.lock_state(lock_name)
            assert lock["held"] is True
            assert lock["scope"] == "shared"

            marker = json.loads((state_dir / STATE_FILE_NAME).read_text(encoding="utf-8"))
            assert marker["state"] == "running"
            assert marker["lock_name"] == lock_name
            assert marker["lock_backend"] == "Redis"
        finally:
            guard.stop(processed=0, completed=True)

    def test_lock_taken_by_someone_else_blocks_start_without_writing_marker(
        self, state_dir, lock_name,
    ):
        token = cache_utils.try_lock_owned(lock_name, ttl_seconds=30)
        assert token, "预备条件：本用例需要先占住锁"
        guard = ScanRunGuard(state_dir=state_dir, lock_name=lock_name, lock_ttl=30)
        try:
            result = guard.start()
            assert result.overlap is True
            assert result.skip_reason == SKIP_REASON_LOCK_HELD
            assert result.lock_acquired is False
            # 跳过者不写标记：一旦写了，状态接口就会把别人的那一轮读成自己的
            assert not (state_dir / STATE_FILE_NAME).exists()
            assert guard.snapshot()["lock_held"] is False
        finally:
            cache_utils.release_lock_owned(lock_name, token)

    def test_same_guard_started_twice_refuses_second_time(self, state_dir, lock_name):
        guard = ScanRunGuard(state_dir=state_dir, lock_name=lock_name, lock_ttl=30)
        assert guard.start().overlap is False
        try:
            second = guard.start()
            assert second.overlap is True
            assert second.skip_reason == SKIP_REASON_LOCK_HELD
            # 同一对象的重复 start 必须被自己拦住，否则「互斥」只对别人生效
            assert guard.snapshot()["skipped_duplicates"] == 1
        finally:
            guard.stop(processed=0, completed=True)

    def test_stop_releases_lock_before_leaving_marker_finished(
        self, state_dir, lock_name,
    ):
        guard = ScanRunGuard(state_dir=state_dir, lock_name=lock_name, lock_ttl=30)
        assert guard.start().overlap is False
        guard.stop(processed=2, error_count=1, skipped=3, completed=True)

        assert cache_utils.lock_state(lock_name)["held"] is False
        marker = json.loads((state_dir / STATE_FILE_NAME).read_text(encoding="utf-8"))
        assert marker["state"] == "finished"
        assert marker["completed"] is True
        assert marker["processed"] == 2
        assert marker["error_count"] == 1
        assert marker["skipped"] == 3
        # 标记文件本身保留（复盘证据），锁必须还回去
        assert (state_dir / STATE_FILE_NAME).is_file()

    def test_fresh_marker_without_lock_yields_and_leaves_inconsistency_evidence(
        self, state_dir, lock_name,
    ):
        # 构造「锁空闲、但标记说上一轮心跳还新鲜」：可能是旧版本进程在跑
        now = time.time()
        (state_dir / STATE_FILE_NAME).write_text(json.dumps({
            "task": "tasks.scan_timeout_orders",
            "state": "running",
            "run_id": "legacy-running",
            "pid": 424242,
            "heartbeat_at": now - 1,
            "started_at": now - 30,
            "stage": "processing",
            "current_order_no": "NO202601010001",
        }, ensure_ascii=False), encoding="utf-8")

        guard = ScanRunGuard(state_dir=state_dir, lock_name=lock_name, lock_ttl=30)
        result = guard.start()

        assert result.overlap is True
        assert result.skip_reason == SKIP_REASON_MARKER_FRESH
        assert result.previous["run_id"] == "legacy-running"
        # 宁可少跑一轮，也不能两个执行体同时回补库存
        assert cache_utils.lock_state(lock_name)["held"] is False

        evidence = (state_dir / EVIDENCE_FILE_NAME).read_text(encoding="utf-8")
        assert "scan.marker_vs_lock_inconsistent" in evidence
        # 原标记不许被覆盖成新一轮
        marker = json.loads((state_dir / STATE_FILE_NAME).read_text(encoding="utf-8"))
        assert marker["run_id"] == "legacy-running"

    def test_stale_marker_is_taken_over_with_evidence(self, state_dir, lock_name):
        old = time.time() - 9999
        (state_dir / STATE_FILE_NAME).write_text(json.dumps({
            "task": "tasks.scan_timeout_orders",
            "state": "running",
            "run_id": "dead-run",
            "pid": 111,
            "heartbeat_at": old,
            "started_at": old - 5,
            "stage": "processing",
            "current_order_no": "NO202601010002",
            "processed": 7,
        }, ensure_ascii=False), encoding="utf-8")

        guard = ScanRunGuard(
            state_dir=state_dir, lock_name=lock_name, lock_ttl=30, stale_after=60,
        )
        try:
            result = guard.start()
            assert result.overlap is False
            assert result.stalled is True
            assert result.previous["run_id"] == "dead-run"
            assert result.age_seconds > 60

            evidence = (state_dir / EVIDENCE_FILE_NAME).read_text(encoding="utf-8")
            assert "scan.previous_run_stalled" in evidence
            # 卡死证据里要能查到「卡在哪一单」，否则排障等于从零开始
            assert "NO202601010002" in evidence

            marker = json.loads((state_dir / STATE_FILE_NAME).read_text(encoding="utf-8"))
            assert marker["run_id"] != "dead-run"
            assert marker["state"] == "running"
        finally:
            guard.stop(processed=0, completed=True)

    def test_budget_exceeded_sets_abort_reason_and_evidence(self, state_dir, lock_name):
        guard = ScanRunGuard(
            state_dir=state_dir, lock_name=lock_name, lock_ttl=30, budget=0.05,
        )
        try:
            assert guard.start().overlap is False
            deadline = time.time() + 5
            while time.time() < deadline and guard.abort_reason is None:
                time.sleep(0.02)
            assert guard.abort_reason == "budget_exceeded"
            assert guard.should_abort() is True
            marker = guard.marker
            assert marker["abort_reason"] == "budget_exceeded"
        finally:
            guard.stop(processed=0, completed=False)

        evidence = (state_dir / EVIDENCE_FILE_NAME).read_text(encoding="utf-8")
        assert "scan.budget_exceeded" in evidence
        marker = json.loads((state_dir / STATE_FILE_NAME).read_text(encoding="utf-8"))
        assert marker["completed"] is False


class TestTaskSkipsWhenLocked:
    """任务层：锁被占时不能碰数据库，返回值要让调用方一眼看出是让路。"""

    @pytest.fixture
    def guard_factory(self, state_dir, lock_name, monkeypatch):
        """把任务内部延迟 import 的 ScanRunGuard 换成绑定了临时目录/锁名的版本。"""
        import functools

        import tasks.scan_guard as scan_guard_module

        def factory(*args, **kwargs):
            kwargs.setdefault("state_dir", state_dir)
            kwargs.setdefault("lock_name", lock_name)
            kwargs.setdefault("lock_ttl", 30)
            return ScanRunGuard(*args, **kwargs)

        monkeypatch.setattr(
            scan_guard_module, "ScanRunGuard", functools.partial(factory),
            raising=True,
        )
        return factory

    def test_task_returns_lock_held_and_never_touches_db(self, guard_factory, lock_name):
        from tasks.cancel_timeout_orders import scan_timeout_orders

        token = cache_utils.try_lock_owned(lock_name, ttl_seconds=30)
        assert token
        try:
            result = scan_timeout_orders.apply().get()
        finally:
            cache_utils.release_lock_owned(lock_name, token)

        assert result["overlap"] is True
        assert result["note"] == "lock_held"
        assert result["skip_reason"] == "lock_held"
        assert result["lock_backend"] == "Redis"
        assert result["processed_count"] == 0

    def test_task_runs_when_lock_is_free_and_keeps_return_contract(
        self, guard_factory, state_dir, lock_name,
    ):
        """锁空闲时任务能正常进入（无超时单就直接返回），并把锁还回去。"""
        import db as db_module

        class _EmptyQuery(object):
            def all(self):
                return []

        class _FakeSession(object):
            def query(self, *a, **k):
                return self

            def filter(self, *a, **k):
                return self

            def order_by(self, *a, **k):
                return self

            def limit(self, *a, **k):
                return self

            def with_for_update(self, *a, **k):
                return self

            def all(self):
                return []

            def close(self):
                pass

        from tasks import cancel_timeout_orders as task_module

        original = getattr(task_module, "_pending_query", None)
        task_module._pending_query = lambda session, now: _EmptyQuery()
        original_factory = db_module.session_factory
        db_module.session_factory = lambda: _FakeSession()
        try:
            from tasks.cancel_timeout_orders import scan_timeout_orders

            result = scan_timeout_orders.apply().get()
        finally:
            db_module.session_factory = original_factory
            if original is not None:
                task_module._pending_query = original

        assert result["processed_count"] == 0
        assert result["note"] == "no_timeout_order"
        # 空跑分支的返回值是与既有调用方约定好的契约：不多不少就这两个键
        assert result == {"processed_count": 0, "note": "no_timeout_order"}
        assert cache_utils.lock_state(lock_name)["held"] is False
        marker = json.loads((state_dir / STATE_FILE_NAME).read_text(encoding="utf-8"))
        assert marker["state"] == "finished"
        assert marker["completed"] is True
        assert marker["lock_backend"] == "Redis"


class TestScanStatusReader:
    """状态读取器的四类情形：正常运行中 / 无历史 / 文件损坏 / Redis 降级。"""

    def test_missing_state_file_reports_unknown_not_healthy(self, state_dir, lock_name):
        status = collect_scan_status(state_dir=state_dir, lock_name=lock_name)

        # 「读不到」不等于「没在跑」：state=unknown + running=None 才是如实
        assert status["state"] == "unknown"
        assert status["running"] is None
        assert status["degraded"] is True
        assert "state_file_missing" in status["degraded_reasons"]
        assert status["state_file"]["status"] == "missing"
        assert status["state_file"]["exists"] is False
        assert status["lock"]["held"] is False
        assert status["lock"]["scope"] == "shared"

    def test_running_marker_with_held_lock_is_reported_running(
        self, state_dir, lock_name,
    ):
        guard = ScanRunGuard(state_dir=state_dir, lock_name=lock_name, lock_ttl=30)
        guard.start()
        try:
            guard.heartbeat(stage="processing", order_no="NO202612100001", processed=2)
            status = collect_scan_status(state_dir=state_dir, lock_name=lock_name)
        finally:
            guard.stop(processed=2, completed=True)

        assert status["state"] == "running"
        assert status["running"] is True
        assert status["stalled"] is False
        assert status["inconsistent"] is False
        assert status["run_id"]
        assert status["current_order_no"] == "NO202612100001"
        assert status["processed"] == 2
        assert status["stage"] == "processing"
        assert status["degraded"] is False, status["degraded_reasons"]

    def test_corrupted_state_file_is_reported_corrupted(self, state_dir, lock_name):
        (state_dir / STATE_FILE_NAME).write_text("{ 这不是 JSON", encoding="utf-8")

        status = collect_scan_status(state_dir=state_dir, lock_name=lock_name)

        # 关键：绝不能像 scan_guard 内部那样悄悄当「无标记」处理
        assert status["state_file"]["exists"] is True
        assert status["state_file"]["status"] == "corrupted"
        assert "JSONDecodeError" in status["state_file"]["error"]
        assert status["state"] == "unknown"
        assert status["degraded"] is True
        assert "state_file_corrupted" in status["degraded_reasons"]

    def test_finished_marker_exposes_counts_and_timeline(self, state_dir, lock_name):
        guard = ScanRunGuard(state_dir=state_dir, lock_name=lock_name, lock_ttl=30)
        assert guard.start().overlap is False
        guard.record_error("死锁重试超限", order_no="NO202612100009")
        guard.stop(processed=5, error_count=1, skipped=2, completed=True)

        status = collect_scan_status(state_dir=state_dir, lock_name=lock_name)

        assert status["state"] == "finished"
        assert status["running"] is False
        assert status["completed"] is True
        assert status["processed"] == 5
        assert status["skipped"] == 2
        assert status["error_count"] == 1
        assert status["last_error"]["order_no"] == "NO202612100009"
        assert status["duration_seconds"] is not None
        assert status["finished_at_iso"]

    def test_stale_heartbeat_is_reported_stalled(self, state_dir, lock_name):
        old = time.time() - 9999
        (state_dir / STATE_FILE_NAME).write_text(json.dumps({
            "state": "running",
            "run_id": "dead",
            "pid": 4321,
            "heartbeat_at": old,
            "started_at": old - 10,
            "stage": "processing",
            "current_order_no": "NO202612100010",
        }, ensure_ascii=False), encoding="utf-8")
        (state_dir / EVIDENCE_FILE_NAME).write_text(
            json.dumps({
                "event": "scan.previous_run_stalled",
                "detected_at": "2026-12-10 01:02:03",
            }, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )

        status = collect_scan_status(state_dir=state_dir, lock_name=lock_name)

        assert status["state"] == "stalled"
        assert status["running"] is False
        assert status["stalled"] is True
        assert status["heartbeat_age_seconds"] > 60
        assert status["last_stalled_at"] == "2026-12-10 01:02:03"

    def test_inconsistent_marker_and_lock_is_flagged(self, state_dir, lock_name):
        # 锁空闲，标记却说在跑且心跳新鲜：两边必有一方过时，必须如实标出来
        (state_dir / STATE_FILE_NAME).write_text(json.dumps({
            "state": "running",
            "run_id": "ghost",
            "heartbeat_at": time.time(),
            "started_at": time.time() - 5,
        }, ensure_ascii=False), encoding="utf-8")

        status = collect_scan_status(state_dir=state_dir, lock_name=lock_name)

        assert status["inconsistent"] is True
        assert "marker_lock_inconsistent" in status["degraded_reasons"]

    def test_process_local_lock_scope_is_reported_as_degraded(
        self, state_dir, lock_name, monkeypatch,
    ):
        """Redis 不可用 → 锁退化成进程内锁，跨进程互斥此刻不成立，必须说出来。"""
        monkeypatch.setattr(cache_utils, "_get_redis", lambda: None, raising=True)

        status = collect_scan_status(state_dir=state_dir, lock_name=lock_name)

        assert status["lock"]["scope"] == "process"
        assert status["lock"]["degraded"] is True
        assert any(
            reason.startswith("lock_not_shared") for reason in status["degraded_reasons"]
        ), status["degraded_reasons"]
        assert status["degraded"] is True
        # 依旧不抛异常，且把「为什么降级」写在 reasons 里
        assert status["state"] == "unknown"

    def test_redis_command_error_yields_held_none_not_false(
        self, state_dir, lock_name, monkeypatch,
    ):
        class _BrokenClient(object):
            def exists(self, *a, **k):
                raise RuntimeError("connection reset by peer")

        monkeypatch.setattr(
            cache_utils, "_get_redis", lambda: _BrokenClient(), raising=True,
        )

        status = collect_scan_status(state_dir=state_dir, lock_name=lock_name)

        # 「不知道谁持有」必须表达成 None，不能冒充 False（没人持有）
        assert status["lock"]["held"] is None
        assert status["lock"]["degraded"] is True
        assert status["lock"]["error"] == "RuntimeError"
        assert "connection reset" not in str(status)
        assert any(
            reason.startswith("lock_error:") for reason in status["degraded_reasons"]
        ), status["degraded_reasons"]


class TestScanStatusApi:
    """HTTP 层：四类情形都返回 200 + 如实内容，绝不吞异常返回假 ok。"""

    @pytest.fixture
    def client(self, state_dir, lock_name, monkeypatch):
        from fastapi.testclient import TestClient

        import config
        import main
        import tasks.scan_status as scan_status_module

        monkeypatch.setattr(config, "AUTH_ENABLED", False)
        monkeypatch.setattr(
            scan_status_module, "SCAN_STATE_DIR", str(state_dir), raising=True,
        )
        monkeypatch.setattr(scan_status_module, "LOCK_NAME", lock_name, raising=True)
        return TestClient(main.app)

    def test_api_reports_running_without_db_dependency(self, client, state_dir, lock_name):
        guard = ScanRunGuard(state_dir=state_dir, lock_name=lock_name, lock_ttl=30)
        result = guard.start()
        try:
            response = client.get("/api/scan/status")
        finally:
            guard.stop(processed=0, completed=True)

        assert response.status_code == 200
        body = response.json()
        assert body["code"] == 0
        assert body["message"] == "ok", body
        assert body["data"]["task"] == "tasks.scan_timeout_orders"
        assert body["data"]["state"] == "running"
        assert body["data"]["running"] is True
        assert body["data"]["lock"]["scope"] == "shared"
        # 接口只读：查完不能把标记改掉
        marker = json.loads((state_dir / STATE_FILE_NAME).read_text(encoding="utf-8"))
        assert marker.get("run_id") is not None
        assert result.lock_acquired is True

    def test_api_degrades_when_no_history(self, client):
        response = client.get("/api/scan/status")

        assert response.status_code == 200
        body = response.json()
        assert body["message"] == "degraded"
        assert body["data"]["state"] == "unknown"
        assert body["data"]["running"] is None
        assert "state_file_missing" in body["data"]["degraded_reasons"]

    def test_api_degrades_when_state_file_corrupted(self, client, state_dir):
        (state_dir / STATE_FILE_NAME).write_text("<<<not json>>>", encoding="utf-8")

        response = client.get("/api/scan/status")

        assert response.status_code == 200
        body = response.json()
        assert body["message"] == "degraded"
        assert body["data"]["state_file"]["status"] == "corrupted"
        assert "state_file_corrupted" in body["data"]["degraded_reasons"]
        # 不能因为文件坏了就说「没在跑」
        assert body["data"]["running"] is None

    def test_api_degrades_when_redis_unavailable(self, client, monkeypatch):
        monkeypatch.setattr(cache_utils, "_get_redis", lambda: None, raising=True)

        response = client.get("/api/scan/status")

        assert response.status_code == 200
        body = response.json()
        assert body["message"] == "degraded"
        assert body["data"]["lock"]["scope"] == "process"
        assert any(
            reason.startswith("lock_not_shared")
            for reason in body["data"]["degraded_reasons"]
        ), body["data"]["degraded_reasons"]

    def test_api_never_returns_500_and_says_why_when_reader_blows_up(
        self, client, monkeypatch,
    ):
        import api.scan_api as scan_api_module

        def _boom(*args, **kwargs):
            raise RuntimeError("磁盘只读")

        monkeypatch.setattr(scan_api_module, "collect_scan_status", _boom, raising=True)

        response = client.get("/api/scan/status")

        assert response.status_code == 200
        body = response.json()
        assert body["message"] == "degraded"
        assert body["data"]["state"] == "unknown"
        assert body["data"]["running"] is None
        reasons = body["data"]["degraded_reasons"]
        assert any(
            reason.startswith("status_collection_failed:") for reason in reasons
        ), reasons
        assert "磁盘只读" not in str(body)
        assert body["data"]["error"] in ("OSError", "RuntimeError", "PermissionError")

    def test_health_endpoint_carries_scan_summary(self, client):
        response = client.get("/health")

        assert response.status_code == 200
        data = response.json()["data"]
        assert "cache_mode" in data
        assert "scan_task" in data, data
        # 空 state_dir → 如实说 unknown 且标降级，不能顺手报「一切正常」
        assert data["scan_task"]["state"] == "unknown"
        assert data["scan_task"]["degraded"] is True
        assert "lock_backend" in data["scan_task"]
        assert "degraded_reasons" in data["scan_task"]


class _RecordingLogger(object):
    """替身 logger：只记录消息文本，不依赖项目 logging 配置是否 propagate。"""

    def __init__(self):
        self.messages = []

    def _record(self, msg, *args, **kwargs):
        self.messages.append(msg % args if args else msg)

    def debug(self, msg, *args, **kwargs):
        self._record(msg, *args, **kwargs)

    def info(self, msg, *args, **kwargs):
        self._record(msg, *args, **kwargs)

    def warning(self, msg, *args, **kwargs):
        self._record(msg, *args, **kwargs)

    def error(self, msg, *args, **kwargs):
        self._record(msg, *args, **kwargs)

    def exception(self, msg, *args, **kwargs):
        self._record(msg, *args, **kwargs)


class TestRealDefectsFoundInSelfReview:
    """自检时发现的真实缺陷，逐条留用例，防止以后被改回去。"""

    def test_trip_after_stop_does_not_rewrite_finished_marker(
        self, state_dir, lock_name,
    ):
        """缺陷一：晚到的中止信号会篡改已收工的结论。

        看门狗线程正在调 ``refresh_lock``，主循环此时 ``stop()`` 收工。续期返回
        失败（锁已被别人接走，或 Redis 抖了一下），看门狗就把
        ``abort_reason=lock_lost`` 写进刚落地一瞬的 finished 标记。结果是：一轮
        完整跑完、处理数齐全的记录，在状态接口和复盘里显示成「丢锁中止」。
        """
        guard = ScanRunGuard(state_dir=state_dir, lock_name=lock_name, lock_ttl=30)
        assert guard.start().overlap is False
        guard.stop(processed=1, completed=True)

        guard._trip("lock_lost")

        marker = json.loads((state_dir / STATE_FILE_NAME).read_text(encoding="utf-8"))
        assert marker["state"] == "finished"
        assert marker["completed"] is True
        assert marker["abort_reason"] is None
        assert guard.snapshot()["abort_reason"] is None

    def test_lock_held_with_stale_heartbeat_is_stalled_not_running(
        self, state_dir, lock_name,
    ):
        """缺陷二：卡死最典型的形态被误报成「运行正常」。

        主循环卡在数据库 C 层时，看门狗线程照常每 TTL/2 续一次锁，所以锁一直
        held、心跳却停了。只按「锁还在 → 有人在跑」判断，会把最该告警的状态
        显示成健康。心跳过期就必须压过锁的新鲜度。
        """
        old = time.time() - 9999
        (state_dir / STATE_FILE_NAME).write_text(json.dumps({
            "state": "running",
            "run_id": "zombie",
            "pid": 777001,
            "heartbeat_at": old,
            "started_at": old - 10,
            "stage": "processing",
            "current_order_no": "NO202612100011",
            "lock_backend": "Redis",
            "lock_degraded": False,
        }, ensure_ascii=False), encoding="utf-8")

        token = cache_utils.try_lock_owned(lock_name, ttl_seconds=60)
        assert token, "预备条件：需要一条真实被持有的锁"
        try:
            status = collect_scan_status(state_dir=state_dir, lock_name=lock_name)
        finally:
            cache_utils.release_lock_owned(lock_name, token)

        assert status["lock"]["held"] is True
        assert status["state"] == "stalled"
        assert status["running"] is False
        assert status["stalled"] is True
        assert status["inconsistent"] is True
        assert "heartbeat_stale_while_lock_held" in status["degraded_reasons"]

    def test_lock_free_marker_running_is_still_flagged_inconsistent(
        self, state_dir, lock_name,
    ):
        """反向不能过头：心跳新鲜 + 锁空闲，仍按「两边不一致」标记，不判卡死。"""
        (state_dir / STATE_FILE_NAME).write_text(json.dumps({
            "state": "running",
            "run_id": "ghost",
            "heartbeat_at": time.time(),
            "started_at": time.time() - 3,
        }, ensure_ascii=False), encoding="utf-8")

        status = collect_scan_status(state_dir=state_dir, lock_name=lock_name)

        assert status["stalled"] is False
        assert status["inconsistent"] is True
        assert "marker_lock_inconsistent" in status["degraded_reasons"]

    def test_degraded_lock_round_is_marked_and_logged(
        self, state_dir, lock_name, monkeypatch,
    ):
        """缺陷三：Redis 不可用时互斥骤降为进程内锁，却没有任何痕迹。

        这时横向多开 worker 就是真·双开回补库存，而状态接口、日志、标记里
        全看不出「本轮没有跨进程保护」。现在三处都要留痕。
        """
        import tasks.scan_guard as scan_guard_module

        recorder = _RecordingLogger()
        monkeypatch.setattr(
            scan_guard_module, "logger", recorder, raising=True,
        )
        monkeypatch.setattr(cache_utils, "_get_redis", lambda: None, raising=True)

        guard = ScanRunGuard(state_dir=state_dir, lock_name=lock_name, lock_ttl=30)
        try:
            result = guard.start()
            assert result.overlap is False
            assert result.lock_backend != "Redis", result.lock_backend
            marker = json.loads(
                (state_dir / STATE_FILE_NAME).read_text(encoding="utf-8")
            )
            assert marker["lock_degraded"] is True
        finally:
            guard.stop(processed=0, completed=True)

        assert any("scan.lock_degraded" in msg for msg in recorder.messages), \
            recorder.messages

        status = collect_scan_status(state_dir=state_dir, lock_name=lock_name)
        assert status["lock_degraded"] is True
        assert "marker_lock_degraded" in status["degraded_reasons"]
        assert status["degraded"] is True

    def test_fallback_status_keeps_same_keys_as_normal_status(
        self, state_dir, lock_name,
    ):
        """兜底结构必须与正常结构同字段，否则前端要为罕见分支写第二套解析。"""
        from api.scan_api import _fallback_status

        normal = collect_scan_status(state_dir=state_dir, lock_name=lock_name)
        fallback = _fallback_status("RuntimeError: 磁盘只读")

        missing = set(normal) - set(fallback)
        assert not missing, "降级兜底缺少字段：%s" % sorted(missing)
        assert fallback["degraded"] is True
        assert fallback["lock_degraded"] is True
        assert fallback["running"] is None
