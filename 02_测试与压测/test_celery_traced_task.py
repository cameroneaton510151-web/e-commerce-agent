# -*- coding: utf-8 -*-
"""
TracedTask 分支专项测试
========================
背景：TracedTask 覆写了 Task.__call__，在里面按异常类型分流：
    Retry   → 记 retry 日志后原样上抛（交给 Celery 重试机制）
    Ignore  → 记 ignored 日志后原样上抛（交给 Celery 丢弃结果）
    其他    → 释放幂等键 + 记 failure 日志 + 触发 on_trace_failure + 上抛
这三条分支此前只在正常成功路径上被间接跑过，异常分流实际是空白区，
所以单独补一份专项测试。

零外部依赖：幂等分支用内存版假 Redis，不需要真的起 Redis 也能跑。
如需验证真实 Redis 的 SET NX EX，本文件末尾那条用例在有 Redis 时会自动执行。

跑法：
    python -m pytest 02_测试与压测\\test_celery_traced_task.py -v
"""

import socket
import uuid

import pytest
from celery import Celery
from celery.contrib.traced_task import TracedTask
from celery.exceptions import Ignore, Retry


# ==================== 被测任务定义 ====================
# broker 用内存地址，避免测试期间去连真实 Redis
_test_app = Celery("pytest_traced", broker="memory://", backend="cache+memory://")


class _OkTask(TracedTask):
    name = "pytest_traced.ok"

    def run(self, value=1):
        return value * 2


class _RetryTask(TracedTask):
    name = "pytest_traced.retry"

    def run(self):
        # 真实场景里是 self.retry(...)，但其内部抛的就是 Retry
        raise Retry("mock retry")


class _IgnoreTask(TracedTask):
    name = "pytest_traced.ignore"

    def run(self):
        raise Ignore()


class _FailTask(TracedTask):
    name = "pytest_traced.fail"
    hook_calls = []

    def run(self):
        raise ValueError("boom " + "x" * 800)

    def on_trace_failure(self, payload, exc, args, kwargs):
        self.__class__.hook_calls.append(payload)


class _IdemTask(TracedTask):
    name = "pytest_traced.idem"
    idempotent = True
    run_calls = 0

    # 签名只需声明真正参与去重的参数：__call__ 会按方法签名适配签名，
    # 多余的关键字参数不会被硬塞进来（见 test_idempotency_key_signature_tolerates_kwargs）。
    def idempotency_key(self, order_id, raise_error=False):
        return "pytest:idem:%s" % (order_id,)

    def run(self, order_id, raise_error=False):
        self.__class__.run_calls += 1
        if raise_error:
            raise RuntimeError("idempotent boom")
        return "done-%s" % (order_id,)


def _make(task_cls):
    """
    实例化并绑到一个 Celery app 上（幂等分支要靠 app.conf 取 broker 配置）。
    任务名加随机后缀：同一批用例会被多次实例化，重名注册会被 Celery 告警。
    """
    task = task_cls()
    task.name = "%s.%s" % (task_cls.name, uuid.uuid4().hex[:6])
    _test_app.register_task(task)
    return task


@pytest.fixture
def ok_task():
    return _make(_OkTask)


@pytest.fixture
def idem_task():
    return _make(_IdemTask)


# ==================== 假 Redis ====================
class _FakeRedis:
    """只实现 TracedTask 用到的 SET NX EX / DELETE。"""

    def __init__(self):
        self.store = {}
        self.ttl_seen = []

    def set(self, key, value, nx=False, ex=None):
        self.ttl_seen.append(ex)
        if nx and key in self.store:
            return None
        self.store[key] = value
        return True

    def delete(self, key):
        return 1 if self.store.pop(key, None) is not None else 0


class _BrokenRedis:
    """模拟 Redis 不可用：所有操作都抛异常。"""

    def set(self, *args, **kwargs):
        raise ConnectionError("redis is down")

    def delete(self, *args, **kwargs):
        raise ConnectionError("redis is down")


# ==================== 1. 成功路径 ====================
class TestSuccessPath:

    def test_start_and_success_events(self, ok_task, trace_events):
        result = ok_task(21)

        assert result == 42, "run 的返回值必须原样传递给调用方"
        statuses = [e.get("status") for e in trace_events]
        assert statuses == ["start", "success"], f"事件序列不对：{statuses}"
        assert trace_events[1]["task"].startswith("pytest_traced.ok")
        assert trace_events[1]["_level"] == "INFO"

    def test_duration_measured(self, ok_task, trace_events):
        ok_task(1)
        success = [e for e in trace_events if e.get("status") == "success"][0]
        assert success["duration_ms"] is not None
        assert success["duration_ms"] >= 0

    def test_args_preview_off_by_default(self, ok_task, trace_events):
        """trace_args 默认关闭，日志里不能出现入参，否则订单号、手机号可能落盘。"""
        ok_task(21)
        for event in trace_events:
            assert "args_preview" not in event, f"默认不该记录参数预览：{event}"

    def test_args_preview_filled_when_enabled(self, trace_events):
        """
        trace_args=True 时参数预览必须带上本次入参。

        历史缺陷（已修复）：_trace() 原先取 self.request.args / self.request.kwargs，
        而 start 事件打在 push_request 之前、success 事件打在 pop_request 之后，
        两处都拿不到本次调用参数，args_preview 恒为 "args=None kwargs=None"。
        修复后由 __call__ 显式把 args/kwargs 透传给 _trace。
        """
        class _ArgsTask(TracedTask):
            name = "pytest_traced.args"
            trace_args = True

            def run(self, order_no):
                return order_no

        task = _make(_ArgsTask)
        task("ORD20261210000000000001")

        success = [e for e in trace_events if e.get("status") == "success"][0]
        assert "args_preview" in success, "trace_args=True 时日志里应该有该字段"
        assert "ORD20261210000000000001" in success["args_preview"], \
            f"参数预览没拿到入参：{success['args_preview']}"

    def test_preview_truncated(self):
        """预览截断逻辑本身必须有效，长参数不能把单行日志撑到几十 KB"""
        long_args = ("x" * 500,)
        preview = TracedTask._preview(long_args, {"k": "y" * 500})
        assert len(preview) <= 200, f"预览未截断，长度 {len(preview)}"


# ==================== 2. Retry 分支 ====================
class TestRetryBranch:

    def test_retry_logged_and_reraised(self, trace_events):
        task = _make(_RetryTask)

        with pytest.raises(Retry):
            task()

        statuses = [e.get("status") for e in trace_events]
        assert statuses == ["start", "retry"], f"事件序列不对：{statuses}"
        assert trace_events[1]["_level"] == "WARNING", "retry 属于可恢复异常，记 WARNING"
        assert trace_events[1]["duration_ms"] is not None

    def test_retry_must_not_be_swallowed(self, trace_events):
        """
        关键约束：TracedTask 必须把 Retry 原样抛出去，
        一旦被 try/except 吞掉，Celery 的重试机制就彻底失效（任务不会重排，也不会记 failure）。
        """
        task = _make(_RetryTask)
        with pytest.raises(Retry) as exc_info:
            task()
        assert "mock retry" in str(exc_info.value)

    def test_retry_not_counted_as_failure(self, trace_events):
        """重试不应该触发失败告警钩子，否则每次重试都会误报"""
        _FailTask.hook_calls.clear()

        class _RetryWithHook(_RetryTask):
            name = "pytest_traced.retry_hook"

            def on_trace_failure(self, payload, exc, args, kwargs):
                _FailTask.hook_calls.append(payload)

        task = _make(_RetryWithHook)
        with pytest.raises(Retry):
            task()

        statuses = [e.get("status") for e in trace_events]
        assert "failure" not in statuses
        assert _FailTask.hook_calls == [], "重试不该触发失败告警"


# ==================== 3. Ignored 分支 ====================
class TestIgnoredBranch:

    def test_ignored_logged_and_reraised(self, trace_events):
        task = _make(_IgnoreTask)

        with pytest.raises(Ignore):
            task()

        statuses = [e.get("status") for e in trace_events]
        assert statuses == ["start", "ignored"], f"事件序列不对：{statuses}"
        assert trace_events[1]["duration_ms"] is not None

    def test_ignored_not_counted_as_failure(self, trace_events):
        _FailTask.hook_calls.clear()

        class _IgnoreWithHook(_IgnoreTask):
            name = "pytest_traced.ignore_hook"

            def on_trace_failure(self, payload, exc, args, kwargs):
                _FailTask.hook_calls.append(payload)

        task = _make(_IgnoreWithHook)
        with pytest.raises(Ignore):
            task()

        assert _FailTask.hook_calls == [], "主动忽略不该触发失败告警"
        assert "failure" not in [e.get("status") for e in trace_events]

    def test_ignored_level_is_info(self, trace_events):
        """
        观察项（非阻断）：ignored 目前走 INFO 级，和 failure 的 ERROR 不一致。
        若线上需要「任务被静默丢弃」可告警，这条要改成 WARNING。
        """
        task = _make(_IgnoreTask)
        with pytest.raises(Ignore):
            task()

        ignored = [e for e in trace_events if e.get("status") == "ignored"][0]
        assert ignored["_level"] == "INFO"


# ==================== 4. 失败分支 ====================
class TestFailureBranch:

    def test_failure_logged_and_reraised(self, trace_events):
        task = _make(_FailTask)

        with pytest.raises(ValueError):
            task()

        statuses = [e.get("status") for e in trace_events]
        assert statuses == ["start", "failure"], f"事件序列不对：{statuses}"
        failure = trace_events[1]
        assert failure["_level"] == "ERROR"
        assert failure["exception"] == "ValueError"

    def test_failure_hook_called(self, trace_events):
        _FailTask.hook_calls.clear()
        task = _make(_FailTask)

        with pytest.raises(ValueError):
            task()

        assert len(_FailTask.hook_calls) == 1, "失败钩子必须被调用一次"
        assert _FailTask.hook_calls[0]["status"] == "failure"

    def test_exception_message_truncated(self, trace_events):
        """异常信息必须截断到 500 字符，否则一条超长报文能把日志打爆"""
        task = _make(_FailTask)

        with pytest.raises(ValueError):
            task()

        failure = [e for e in trace_events if e.get("status") == "failure"][0]
        assert len(failure["exception_message"]) <= 500
        assert len(failure["traceback"]) <= 2000

    def test_hook_exception_does_not_mask_business_error(self, trace_events):
        """
        告警通道自己挂掉（比如 webhook 超时）不能盖掉业务异常，
        调用方看到的必须还是业务那个 ValueError。
        """
        class _HookBrokenTask(TracedTask):
            name = "pytest_traced.hook_broken"

            def run(self):
                raise ValueError("business error")

            def on_trace_failure(self, payload, exc, args, kwargs):
                raise RuntimeError("webhook down")

        task = _make(_HookBrokenTask)
        with pytest.raises(ValueError) as exc_info:
            task()
        assert "business error" in str(exc_info.value)


# ==================== 5. 幂等分支 ====================
class TestIdempotentBranch:

    def test_first_execute_then_duplicate(self, idem_task, trace_events):
        fake = _FakeRedis()
        idem_task._idem_redis_cache = fake
        _IdemTask.run_calls = 0

        first = idem_task("ORDER-A")
        second = idem_task("ORDER-A")

        assert first == "done-ORDER-A"
        assert second is None, "重复投递必须被丢弃并返回 None"
        assert _IdemTask.run_calls == 1, "业务体只应执行一次"
        assert [e.get("status") for e in trace_events] == [
            "start", "success", "duplicate",
        ]
        duplicate = trace_events[2]
        assert duplicate["_level"] == "WARNING"
        assert duplicate["idempotency_key"] == "pytest:idem:ORDER-A"

    def test_ttl_passed_to_redis(self, idem_task):
        fake = _FakeRedis()
        idem_task._idem_redis_cache = fake

        idem_task("ORDER-TTL")

        assert fake.ttl_seen and fake.ttl_seen[0] == 3600, "幂等键必须带过期时间，否则会永久占内存"

    def test_different_key_not_deduped(self, idem_task, trace_events):
        fake = _FakeRedis()
        idem_task._idem_redis_cache = fake

        assert idem_task("ORDER-X") == "done-ORDER-X"
        assert idem_task("ORDER-Y") == "done-ORDER-Y"

    def test_failure_releases_key(self, idem_task, trace_events):
        """执行失败必须释放幂等键，否则重试永远被判定为重复而丢弃"""
        fake = _FakeRedis()
        idem_task._idem_redis_cache = fake

        with pytest.raises(RuntimeError):
            idem_task("ORDER-FAIL", raise_error=True)

        assert "pytest:idem:ORDER-FAIL" not in fake.store, "失败后幂等键应被释放"

        # 释放后可以重新获得执行权
        assert idem_task("ORDER-FAIL") == "done-ORDER-FAIL"

    def test_retry_releases_key(self, idem_task):
        """
        Retry 分支必须释放幂等键。

        历史缺陷（已修复）：原先 Retry 分支不释放键，重试执行时被判成 duplicate
        直接返回 None，重试等于空转，任务永远不会真正重跑成功。
        """
        fake = _FakeRedis()
        idem_task._idem_redis_cache = fake

        class _IdemRetryTask(TracedTask):
            name = "pytest_traced.idem_retry"
            idempotent = True

            def idempotency_key(self, order_id):
                return "pytest:idem:%s" % (order_id,)

            def run(self, order_id):
                raise Retry("mock retry")

        task = _make(_IdemRetryTask)
        task._idem_redis_cache = fake

        with pytest.raises(Retry):
            task("ORDER-RETRY")

        assert "pytest:idem:ORDER-RETRY" not in fake.store, \
            "Retry 前必须释放幂等键，否则 Celery 重排的那次执行会被判 duplicate 空转"

        # 键已释放，重排后的执行必须能真正跑起来（再次 Retry 说明没被去重挡住）
        with pytest.raises(Retry):
            task("ORDER-RETRY")

    def test_retry_then_success_on_second_attempt(self, trace_events):
        """重排后的那次执行必须能真正跑成功，而不是被自己的幂等键判成 duplicate。"""
        fake = _FakeRedis()

        class _FlakyTask(TracedTask):
            name = "pytest_traced.idem_flaky"
            idempotent = True
            calls = 0

            def idempotency_key(self, order_id):
                return "pytest:idem:%s" % (order_id,)

            def run(self, order_id):
                self.__class__.calls += 1
                if self.__class__.calls == 1:
                    raise Retry("first attempt")
                return "done-%s" % (order_id,)

        task = _make(_FlakyTask)
        task._idem_redis_cache = fake

        with pytest.raises(Retry):
            task("ORDER-FLAKY")

        # 第二次（Celery 重排后的执行）：必须真正执行 run 并返回结果
        assert task("ORDER-FLAKY") == "done-ORDER-FLAKY", \
            "Retry 未释放幂等键时这里会是 None，重试等于空转"
        assert _FlakyTask.calls == 2

    def test_idempotency_key_signature_tolerates_kwargs(self, trace_events):
        """
        idempotency_key 只接收位置参数时，不能被 run() 的 kwargs 打崩。

        历史缺陷（已修复）：__call__ 原先直接 self.idempotency_key(*args, **kwargs)，
        而 traced_task.py 文档示例写的正是 def idempotency_key(self, order_id)；
        照抄示例的任务只要带一个关键字参数调用就 TypeError，且崩在打点之前，
        线上只看到裸异常、无追踪可查。修复后由 _resolve_idempotency_key 按签名适配。
        """
        class _StrictKeyTask(TracedTask):
            name = "pytest_traced.strict_key"
            idempotent = True

            def idempotency_key(self, order_id):
                return "pytest:idem:%s" % (order_id,)

            def run(self, order_id, force=False):
                return "ok"

        fake = _FakeRedis()
        task = _make(_StrictKeyTask)
        task._idem_redis_cache = fake

        assert task("ORDER-SIG", force=True) == "ok", \
            "按文档示例写的方法签名必须能带关键字参数调用"
        assert "pytest:idem:ORDER-SIG" in fake.store, "幂等键应基于位置参数生成"
        assert [e.get("status") for e in trace_events] == ["start", "success"], \
            "签名适配后应正常走完打点，不再在抢键前崩溃"

    def test_redis_down_downgrades_to_no_dedup(self, idem_task, trace_events):
        """Redis 挂了不能连带业务失败，只能降级为不去重"""
        idem_task._idem_redis_cache = _BrokenRedis()
        _IdemTask.run_calls = 0

        assert idem_task("ORDER-DOWN") == "done-ORDER-DOWN"
        assert idem_task("ORDER-DOWN") == "done-ORDER-DOWN"
        assert _IdemTask.run_calls == 2, "降级模式下不去重，业务应执行两次"
        assert "duplicate" not in [e.get("status") for e in trace_events]


# ==================== 6. 真实 Redis 连通性（可选） ====================
def _redis_available(host="127.0.0.1", port=6380, timeout=0.3):
    """绿色版 Redis 跑在 6380；连不上就跳过，不让测试依赖本机环境。"""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


@pytest.mark.skipif(not _redis_available(), reason="本机 6380 没有 Redis，跳过真实 SET NX 验证")
class TestRealRedis:

    def test_real_set_nx_ex(self, idem_task):
        from redis import Redis

        from config import REDIS_URL

        client = Redis.from_url(REDIS_URL, protocol=2)
        try:
            idem_task._idem_redis_cache = client
            key = "pytest:idem:REAL-REDIS-%s" % (__import__("uuid").uuid4().hex[:8],)
            client.delete(key)

            class _RealTask(_IdemTask):
                name = "pytest_traced.real_redis"

                def idempotency_key(self, order_id):
                    return order_id

            task = _make(_RealTask)
            task._idem_redis_cache = client

            assert task(key) == "done-%s" % key
            assert task(key) is None, "真实 Redis 上重复投递必须被拦住"
            assert client.ttl(key) > 0, "幂等键必须带 TTL"
            client.delete(key)
        finally:
            client.close()


if __name__ == "__main__":
    import sys

    sys.exit(pytest.main([__file__, "-v", "--tb=short"]))
