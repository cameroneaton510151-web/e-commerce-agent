# -*- coding: utf-8 -*-
"""Redis 5.x 兼容补丁的并发压测与边界覆盖（此前只有单线程单元测试）。

被测模块：``01_项目源码/celery_patch/redis_lua_compat.py``
补齐的是两处此前完全没有并发覆盖的补丁：

1. ``COMPAT_REFRESH_BINDING``：把 ``ZADD ... GT``（Redis 6.2+）换成
   「ZSCORE 读取 + 条件 ZADD」。多 worker 同时刷新同一条绑定的 deadline 时，
   只要脚本内的读-判-写不是原子的，晚到的旧值就会把新 deadline 压回去
   （绑定表提前被 sweep，控制队列消失）。本文件用多线程同时打同一个
   成员，验证 deadline 单调不减。
2. ``_compat_restore_visible``：把 ``ZRANGE ... BYSCORE REV``（Redis 6.2+）
   换回 ``ZREVRANGEBYSCORE``。多 worker 同时回收同一条消息的
   visibility timeout 时，必须做到「不重复入队、不丢消息」，本文件用
   多连接并发扫描验证。

真实 Redis 用例需显式配置 RUN_REDIS_COMPAT=1 及 COMPAT_TEST_REDIS_URL，
仅允许专用本机实例的空 15 号库。
"""
from __future__ import absolute_import, unicode_literals

import base64
import logging
import os
import threading
import time
import uuid
import warnings

import pytest
import redis
from kombu import Connection, Exchange, Queue
from kombu.transport import redis as kombu_redis
from kombu.utils.json import dumps

# 补丁必须在 kombu transport 首次使用之前导入（与 tasks/celery_app.py 保持一致）
import celery_patch.redis_lua_compat as compat

# redis-py >= 5 在连到 Redis 5.x 时会尝试 RESP3 并回落到 RESP2，逐连接告警；
# 这里只关心补丁行为，屏蔽该噪声。
warnings.filterwarnings('ignore', message='.*does not support HELLO.*')

from isolated_db import local_redis_url
from urllib.parse import urlsplit


def _compat_url():
    if os.getenv("RUN_REDIS_COMPAT") != "1" or not os.getenv("COMPAT_TEST_REDIS_URL"):
        pytest.skip("Redis 兼容用例需要独占的 15 号空库")
    url = local_redis_url(os.environ["COMPAT_TEST_REDIS_URL"])
    if urlsplit(url).path != "/15":
        pytest.fail("仅允许隔离测试 Redis 的 15 号空库")
    return url


#: 队列 visibility timeout（秒）。压测注入的消息 age 远大于它，保证「已超时」。
VISIBILITY_TIMEOUT = 1
#: 注入消息的年龄（秒），确保一定早于 ceil = now - visibility_timeout。
MESSAGE_AGE = 7200

#: deadline 由 Redis 服务端 TIME 计算，与本机时钟存在毫秒级抖动（实测可差 1~几十 ms），
#: 因此凡是「服务端 deadline vs 本机 started/finished」的边界比较都留这个容差，
#: 否则会在慢机器或 NTP 调时后随机失败。
CLOCK_TOLERANCE_MS = 300

BINDING_SET_KEY = 'compat:binding_set'
BINDING_DEADLINES_KEY = 'compat:binding_deadlines'
QUEUE = 'compat_q'
EXCHANGE = 'compat_ex'
ROUTING_KEY = 'compat_rk'


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------
@pytest.fixture(scope='module')
def redis_url():
    url = _compat_url()
    with redis.Redis.from_url(url, protocol=2) as probe:
        if probe.dbsize():
            pytest.fail("测试需要独立的空库")
        if not probe.info().get("redis_version", "").startswith("5."):
            pytest.skip("兼容性回归使用 Redis 5")
    return url


@pytest.fixture()
def raw(redis_url):
    with redis.Redis.from_url(redis_url, protocol=2) as client:
        if client.dbsize():
            pytest.fail("需要空的独立 Redis 库")
        try:
            yield client
        finally:
            # 仅清理本套测试使用的固定队列、绑定和消息键。
            keys = [BINDING_SET_KEY, BINDING_DEADLINES_KEY, QUEUE, "probe_q",
                    "_kombu.binding.probe_ex", "_kombu.binding.compat_ex",
                    "_kombu.binding_permanent.probe_ex", "_kombu.binding_permanent.compat_ex",
                    "_kombu.binding_deadlines", "unacked", "unacked_index", "unacked_mutex"]
            if keys:
                client.delete(*keys)


@pytest.fixture()
def channel(redis_url, raw):
    conn = Connection(
        redis_url,
        transport_options={'visibility_timeout': VISIBILITY_TIMEOUT},
    )
    try:
        yield conn.default_channel
    finally:
        conn.release()


# ---------------------------------------------------------------------------
# 工具函数
# ---------------------------------------------------------------------------
def _new_connection(url):
    return Connection(
        url,
        transport_options={'visibility_timeout': VISIBILITY_TIMEOUT},
    )


def _declare(channel, queue=QUEUE, exchange=EXCHANGE, routing_key=ROUTING_KEY):
    ex = Exchange(exchange, type='direct', durable=False)
    Queue(queue, exchange=ex, routing_key=routing_key)(channel).declare()


def _queue_key(channel, queue=QUEUE):
    return channel._q_for_pri(queue, 0)


def _inject_unacked(raw, channel, count, age=MESSAGE_AGE):
    """往 unacked 表里塞 count 条「已超 visibility timeout」的消息。"""
    tags = []
    for _ in range(count):
        tag = uuid.uuid4().hex
        payload = {
            'body': base64.b64encode(b'{"ok": true}').decode(),
            'headers': {},
            'properties': {'delivery_info': {}},
        }
        raw.hset(channel.qos.unacked_key, tag,
                 dumps([payload, EXCHANGE, ROUTING_KEY]))
        raw.zadd(channel.qos.unacked_index_key, {tag: time.time() - age})
        tags.append(tag)
    return tags


def _native_restore_visible(qos, start=0, num=10, interval=10):
    """kombu 5.7.0 未打补丁时的 restore_visible 原样实现（Redis 5.x 上必失败）。"""
    from time import time

    from kombu.transport.redis import Mutex, MutexHeld

    qos._vrestore_count += 1
    if (qos._vrestore_count - 1) % (interval or 1):
        return
    with qos.channel.conn_or_acquire() as client:
        ceil = time() - qos.visibility_timeout
        try:
            with Mutex(client, qos.unacked_mutex_key,
                       qos.unacked_mutex_expire):
                visible = client.zrange(
                    qos.unacked_index_key, ceil, 0,
                    desc=True, byscore=True,
                    offset=num and start, num=num, withscores=True)
                for tag, score in visible or []:
                    qos.restore_by_tag(tag, client)
        except MutexHeld:
            pass


def _run_threads(target, count):
    """启动 count 个线程跑同一 target(i)，收集异常与耗时。"""
    errors = []
    durations = []
    lock = threading.Lock()

    def wrap(index):
        started = time.monotonic()
        try:
            target(index)
        except Exception as exc:  # pragma: no cover - 失败时给出明确信息
            with lock:
                errors.append(exc)
        finally:
            with lock:
                durations.append(time.monotonic() - started)

    threads = [threading.Thread(target=wrap, args=(i,)) for i in range(count)]
    began = time.monotonic()
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(120)
    return {
        'errors': errors,
        'durations': durations,
        'wall': time.monotonic() - began,
        'alive': [t for t in threads if t.is_alive()],
    }


# ---------------------------------------------------------------------------
# A. 补丁是否真的生效
# ---------------------------------------------------------------------------
class TestPatchApplied:

    def test_refresh_binding_replaced(self):
        assert compat.PATCHED is True
        assert kombu_redis.REFRESH_BINDING is compat.COMPAT_REFRESH_BINDING
        # Redis 5.x 不认的 GT 选项必须已经不存在
        assert "'GT'" not in kombu_redis.REFRESH_BINDING
        assert 'ZSCORE' in kombu_redis.REFRESH_BINDING

    def test_restore_visible_replaced(self):
        assert kombu_redis.QoS.restore_visible is compat._compat_restore_visible
        assert getattr(kombu_redis.QoS, '_redis5_compat', False) is True

    def test_apply_patch_is_idempotent(self):
        """重复调用不应再次改写，也不应抛错（模块被多次 import 的场景）。"""
        assert compat.apply_patch() is False
        assert kombu_redis.REFRESH_BINDING is compat.COMPAT_REFRESH_BINDING
        assert kombu_redis.QoS.restore_visible is compat._compat_restore_visible


# ---------------------------------------------------------------------------
# B. 绑定刷新脚本：语义 + 真实调用链
# ---------------------------------------------------------------------------
class TestRefreshBindingScript:

    def test_script_writes_member_and_deadline(self, raw):
        before = int(time.time() * 1000)
        raw.eval(compat.COMPAT_REFRESH_BINDING, 2,
                 BINDING_SET_KEY, BINDING_DEADLINES_KEY,
                 'rk\x06\x16\x06\x16queue_a', 'ex_a', 60000)
        after = int(time.time() * 1000)

        assert raw.smembers(BINDING_SET_KEY) == {b'rk\x06\x16\x06\x16queue_a'}
        score = raw.zscore(BINDING_DEADLINES_KEY, 'ex_a')
        # deadline 由服务端 TIME 计算，与本机时钟有毫秒级抖动，用统一容差吸收
        assert before + 60000 - CLOCK_TOLERANCE_MS <= score <= after + 60000 + CLOCK_TOLERANCE_MS

    def test_script_never_shrinks_deadline(self, raw):
        """等价于 ZADD GT：更大的 deadline 不被更小的压回去。"""
        future = int(time.time() * 1000) + 10_000_000
        raw.zadd(BINDING_DEADLINES_KEY, {'ex_a': future})

        raw.eval(compat.COMPAT_REFRESH_BINDING, 2,
                 BINDING_SET_KEY, BINDING_DEADLINES_KEY,
                 'member', 'ex_a', 1000)
        assert raw.zscore(BINDING_DEADLINES_KEY, 'ex_a') == future

        # 更晚的 deadline 仍能推进
        raw.eval(compat.COMPAT_REFRESH_BINDING, 2,
                 BINDING_SET_KEY, BINDING_DEADLINES_KEY,
                 'member', 'ex_a', 20_000_000)
        assert raw.zscore(BINDING_DEADLINES_KEY, 'ex_a') > future

    def test_native_script_rejected_on_redis5(self, raw):
        """反证：kombu 原始脚本在这台 Redis 上必报语法错误。"""
        native = """
redis.call('SADD', KEYS[1], ARGV[1])
local now = redis.call('TIME')
local ms = tonumber(now[1]) * 1000 + math.floor(tonumber(now[2]) / 1000)
redis.call('ZADD', KEYS[2], 'GT', ms + tonumber(ARGV[3]), ARGV[2])
"""
        with pytest.raises(redis.ResponseError) as exc:
            raw.eval(native, 2, BINDING_SET_KEY, BINDING_DEADLINES_KEY,
                     'member', 'ex_a', 60000)
        assert 'syntax error' in str(exc.value).lower()

    def test_maybe_refresh_binding_expiry_end_to_end(self, raw, redis_url):
        """走 kombu 真实链路：带 x-expires 的队列 → 绑定刷新脚本。"""
        conn = _new_connection(redis_url)
        try:
            channel = conn.default_channel
            ex = Exchange('probe_ex', type='direct', durable=False)
            Queue('probe_q', exchange=ex, routing_key='probe_rk',
                  queue_arguments={'x-expires': 10000})(channel).declare()
            # 真实 worker 在 basic_consume 时填充 _active_queues
            channel._active_queues.append('probe_q')

            channel.maybe_refresh_binding_expiry()

            ttl_ms = channel._binding_ttl('probe_q')
            deadline = raw.zscore(channel._script_binding_deadlines, 'probe_ex')
            now_ms = int(time.time() * 1000)
            assert deadline is not None
            assert now_ms + ttl_ms - 5000 <= deadline <= now_ms + ttl_ms + 5000

            members = raw.smembers(channel.keyprefix_queue % ('probe_ex',))
            assert members == {b'probe_rk\x06\x16\x06\x16probe_q'}
        finally:
            conn.release()


# ---------------------------------------------------------------------------
# C. 绑定刷新并发压测（核心：多 worker 同时刷同一条绑定）
# ---------------------------------------------------------------------------
class TestRefreshBindingConcurrency:

    def test_concurrent_same_member_deadline_monotonic(self, redis_url, raw):
        """32 线程 × 40 次，全部打同一个成员、ttl 各不相同。

        脚本内若没有原子条件写，后到的短 ttl 会把长 ttl 的 deadline 覆盖掉；
        这里断言终值落在「最后一次最长 ttl」的合理区间内。
        """
        workers = 32
        rounds = 40
        ttl_values = [1000 * (i + 1) for i in range(workers)]
        max_ttl = max(ttl_values)

        def worker(index):
            client = redis.Redis.from_url(redis_url, protocol=2)
            try:
                for _ in range(rounds):
                    client.eval(compat.COMPAT_REFRESH_BINDING, 2,
                                BINDING_SET_KEY, BINDING_DEADLINES_KEY,
                                'shared-member', 'ex_shared', ttl_values[index])
            finally:
                client.close()

        started = int(time.time() * 1000)
        stats = _run_threads(worker, workers)
        finished = int(time.time() * 1000)

        assert stats['errors'] == []
        assert stats['alive'] == []
        score = raw.zscore(BINDING_DEADLINES_KEY, 'ex_shared')
        assert score is not None
        # 单调不减：终值不可能小于「开始时刻 + 最大 ttl」（服务端时钟抖动由容差吸收）
        assert score >= started + max_ttl - CLOCK_TOLERANCE_MS
        assert score <= finished + max_ttl + CLOCK_TOLERANCE_MS
        # 成员只应有一条
        assert raw.smembers(BINDING_SET_KEY) == {b'shared-member'}
        assert raw.zcard(BINDING_DEADLINES_KEY) == 1

    def test_concurrent_distinct_members_each_keeps_own_deadline(self, redis_url, raw):
        """32 个成员各自由独立线程刷，互不串味（每个成员 ttl 固定）。"""
        workers = 32
        rounds = 25
        ttls = {('ex_%02d' % i): 1000 * (i + 1) for i in range(workers)}

        def worker(index):
            exchange = 'ex_%02d' % index
            client = redis.Redis.from_url(redis_url, protocol=2)
            try:
                for _ in range(rounds):
                    client.eval(compat.COMPAT_REFRESH_BINDING, 2,
                                BINDING_SET_KEY, BINDING_DEADLINES_KEY,
                                'queue_%02d' % index, exchange, ttls[exchange])
            finally:
                client.close()

        started = int(time.time() * 1000)
        stats = _run_threads(worker, workers)
        finished = int(time.time() * 1000)

        assert stats['errors'] == []
        assert raw.zcard(BINDING_DEADLINES_KEY) == workers
        assert raw.scard(BINDING_SET_KEY) == workers
        for exchange, ttl in ttls.items():
            score = raw.zscore(BINDING_DEADLINES_KEY, exchange)
            assert score is not None, exchange
            assert started + ttl - CLOCK_TOLERANCE_MS <= score <= finished + ttl + CLOCK_TOLERANCE_MS, \
                '%s 的 deadline 越界：%s' % (exchange, score)

    def test_naive_read_then_write_loses_update(self, raw):
        """对照组：同样的读-判-写放到 Python 侧（非原子）必然丢更新。

        这条用例锁定「为什么必须用 Lua」：先读出旧值、再被别人写入更大的值、
        最后按旧值判断写回，结果把更大的 deadline 压回去了。
        """
        key = BINDING_DEADLINES_KEY
        raw.zadd(key, {'ex_race': 1_000_000})
        big, small = 9_000_000_000, 2_000_000

        read_done = threading.Event()
        write_done = threading.Event()

        def slow_reader():
            current = raw.zscore(key, 'ex_race')   # 读到 1_000_000
            read_done.set()
            write_done.wait(5)                      # 等对方写入大值
            if not current or float(current) < small:
                raw.zadd(key, {'ex_race': small})   # 按过期快照写回

        def fast_writer():
            read_done.wait(5)
            raw.zadd(key, {'ex_race': big})
            write_done.set()

        t1 = threading.Thread(target=slow_reader)
        t2 = threading.Thread(target=fast_writer)
        t1.start(); t2.start(); t1.join(10); t2.join(10)

        # 朴素实现丢了 big —— 这正是被打补丁的脚本要避免的
        assert raw.zscore(key, 'ex_race') == small

    def test_lua_script_keeps_larger_value_under_interleaving(self, raw):
        """同一交错顺序下，脚本版本不会丢更新。"""
        key = BINDING_DEADLINES_KEY
        big = int(time.time() * 1000) + 9_000_000
        raw.zadd(key, {'ex_race': big})

        for ttl in (1, 10, 100, 1000, 5):
            raw.eval(compat.COMPAT_REFRESH_BINDING, 2,
                     BINDING_SET_KEY, BINDING_DEADLINES_KEY,
                     'member', 'ex_race', ttl)
        assert raw.zscore(key, 'ex_race') == big


# ---------------------------------------------------------------------------
# D. 未确认消息恢复：正确性 + 边界
# ---------------------------------------------------------------------------
class TestRestoreVisible:

    def test_native_implementation_rejected_on_redis5(self, raw, redis_url):
        """反证：未打补丁的 kombu 实现在 5.x 上抛 ResponseError。"""
        conn = _new_connection(redis_url)
        try:
            channel = conn.default_channel
            _declare(channel)
            _inject_unacked(raw, channel, 3)
            with pytest.raises(redis.ResponseError):
                _native_restore_visible(channel.qos, num=10, interval=1)
        finally:
            conn.release()

    def test_expired_messages_returned_to_queue(self, raw, channel):
        _declare(channel)
        tags = _inject_unacked(raw, channel, 5)

        channel.qos.restore_visible(num=0, interval=1)

        assert raw.llen(_queue_key(channel)) == 5
        assert raw.hlen(channel.qos.unacked_key) == 0
        assert raw.zcard(channel.qos.unacked_index_key) == 0
        # 恢复出的消息必须带 redelivered 标记
        first = raw.lindex(_queue_key(channel), 0).decode()
        assert 'redelivered' in first
        assert tags  # 注入确实发生了

    def test_fresh_messages_not_restored(self, raw, channel):
        """未超 visibility timeout 的消息不能被抢回队列。"""
        _declare(channel)
        _inject_unacked(raw, channel, 4, age=0)

        channel.qos.restore_visible(num=0, interval=1)

        assert raw.llen(_queue_key(channel)) == 0
        assert raw.hlen(channel.qos.unacked_key) == 4
        assert raw.zcard(channel.qos.unacked_index_key) == 4

    def test_pagination_limits_restored_count(self, raw, channel):
        """start/num 分页语义：num=10 一次只捞 10 条。"""
        _declare(channel)
        _inject_unacked(raw, channel, 25)

        channel.qos.restore_visible(start=0, num=10, interval=1)

        assert raw.llen(_queue_key(channel)) == 10
        assert raw.zcard(channel.qos.unacked_index_key) == 15

    def test_interval_zero_does_not_divide_by_zero(self, raw, channel):
        """节流参数误配成 0 时，补丁用 ``interval or 1`` 兜底。"""
        _declare(channel)
        _inject_unacked(raw, channel, 3)

        channel.qos.restore_visible(num=0, interval=0)

        assert raw.llen(_queue_key(channel)) == 3

    def test_mutex_blocks_concurrent_scan(self, raw, channel):
        """互斥键被占时静默跳过，不抛 MutexHeld、不误删消息。"""
        _declare(channel)
        _inject_unacked(raw, channel, 3)
        raw.set(channel.qos.unacked_mutex_key, '1', ex=30)

        channel.qos.restore_visible(num=0, interval=1)

        assert raw.llen(_queue_key(channel)) == 0
        assert raw.hlen(channel.qos.unacked_key) == 3


# ---------------------------------------------------------------------------
# E. 未确认消息恢复并发压测（核心：多 worker 同时回收同一条消息）
# ---------------------------------------------------------------------------
def _restore_worker(url, loops):
    conn = _new_connection(url)
    try:
        channel = conn.default_channel
        for _ in range(loops):
            channel.qos.restore_visible(num=0, interval=1)
    finally:
        conn.release()


class TestRestoreVisibleConcurrency:

    def test_concurrent_restore_exactly_once(self, redis_url, raw):
        """8 个独立连接同时回收 200 条超时消息：不重复、不丢。"""
        conn = _new_connection(redis_url)
        try:
            channel = conn.default_channel
            _declare(channel)
            _inject_unacked(raw, channel, 200)
            queue_key = _queue_key(channel)
            unacked_key = channel.qos.unacked_key
            index_key = channel.qos.unacked_index_key
            mutex_key = channel.qos.unacked_mutex_key
        finally:
            conn.release()

        stats = _run_threads(lambda i: _restore_worker(redis_url, 1), 8)

        assert stats['errors'] == []
        assert raw.llen(queue_key) == 200        # 恰好一次，没有重复入队
        assert raw.hlen(unacked_key) == 0
        assert raw.zcard(index_key) == 0
        assert raw.exists(mutex_key) == 0        # 互斥锁必须已释放

    def test_concurrent_restore_heavy_load(self, redis_url, raw):
        """16 连接 × 每连接 5 轮，共 500 条消息，验证饱和下仍不重复。"""
        conn = _new_connection(redis_url)
        try:
            channel = conn.default_channel
            _declare(channel)
            _inject_unacked(raw, channel, 500)
            queue_key = _queue_key(channel)
            unacked_key = channel.qos.unacked_key
            index_key = channel.qos.unacked_index_key
        finally:
            conn.release()

        stats = _run_threads(lambda i: _restore_worker(redis_url, 5), 16)

        assert stats['errors'] == []
        assert stats['alive'] == []
        assert raw.llen(queue_key) == 500
        assert raw.hlen(unacked_key) == 0
        assert raw.zcard(index_key) == 0

    def test_concurrent_restore_with_fresh_and_expired_mixed(self, redis_url, raw):
        """超时与未超时混在一起并发回收：只回收超时的那部分。"""
        conn = _new_connection(redis_url)
        try:
            channel = conn.default_channel
            _declare(channel)
            _inject_unacked(raw, channel, 60, age=MESSAGE_AGE)   # 超时
            _inject_unacked(raw, channel, 40, age=0)             # 未超时
            queue_key = _queue_key(channel)
            unacked_key = channel.qos.unacked_key
            index_key = channel.qos.unacked_index_key
        finally:
            conn.release()

        stats = _run_threads(lambda i: _restore_worker(redis_url, 3), 8)

        assert stats['errors'] == []
        assert raw.llen(queue_key) == 60
        assert raw.hlen(unacked_key) == 40
        assert raw.zcard(index_key) == 40


# ---------------------------------------------------------------------------
# F. RESP2 显式声明（补丁 3：消掉 redis-py 8.x 的 HELLO 回落 WARNING）
# ---------------------------------------------------------------------------
# 这一组**不要求** Redis 是 5.x：RESP2 显式声明在 6.x/7.x 上同样是对的写法，
# 所以用自己的可达性夹具，避免跟着 redis_url 一起被版本检查 skip 掉。
@pytest.fixture()
def any_redis_url():
    return _compat_url()


class TestResp2Protocol:

    def test_kombu_connparams_declare_resp2(self, any_redis_url):
        """broker 侧：kombu 的硬编码参数表必须被补上 protocol=2。

        注意 kombu 的 ``from_transport_options`` 白名单里没有 ``protocol``，
        所以 ``transport_options={'protocol': 2}`` 是无效写法 —— 这条用例
        守的就是「别退回到那个看起来对、实际不生效」的改法。
        """
        conn = _new_connection(any_redis_url)
        try:
            channel = conn.default_channel
            kwargs = channel.pool.connection_kwargs
            assert kwargs.get('protocol') == 2
            # 顺带确认 transport_options 确实透不进来（补丁存在的理由）
            assert 'protocol' not in kombu_redis.Channel.from_transport_options
        finally:
            conn.release()

    def test_celery_backend_connparams_declare_resp2(self, any_redis_url):
        """结果后端侧：RedisBackend 的 connparams 也必须被补上 protocol=2。"""
        from celery import Celery
        from celery.backends.redis import RedisBackend

        app = Celery('resp2-probe', broker=any_redis_url,
                     backend=any_redis_url)
        backend = RedisBackend(app=app, url=any_redis_url)
        assert backend.connparams.get('protocol') == 2
        assert isinstance(backend.connparams['protocol'], int)
        # 真的连一次，确认 pool 也拿到了这个参数
        backend.client.ping()
        assert backend.client.connection_pool.connection_kwargs.get('protocol') == 2

    def test_no_hello_warning_on_broker_and_backend(self, any_redis_url, caplog):
        """真连 broker + backend，redis.connection 不得再刷 HELLO 回落警告。

        redis-py 8.x 的 ``protocol=None`` 语义是「先试 RESP3，失败回落并
        WARNING」。Redis 5.0 没有 HELLO 命令，每条连接都会刷一条 —— 显式
        声明 RESP2 后应当彻底安静。
        """
        from celery import Celery
        from celery.backends.redis import RedisBackend

        caplog.set_level(logging.WARNING, logger='redis.connection')
        caplog.clear()

        conn = _new_connection(any_redis_url)
        try:
            conn.default_channel._create_client().ping()
        finally:
            conn.release()

        app = Celery('resp2-probe-log', broker=any_redis_url,
                     backend=any_redis_url)
        RedisBackend(app=app, url=any_redis_url).client.ping()

        hello_noise = [r.getMessage() for r in caplog.records
                       if 'HELLO' in r.getMessage()]
        assert hello_noise == []

    def test_protocol_patch_is_idempotent(self):
        """重复 import / 重复 apply 不应二次包装（否则 __init__ 会层层套娃）。"""
        assert compat._patch_resp2_protocol() is False
        assert kombu_redis.Channel._redis5_compat_protocol is True

    def test_resp2_param_is_accepted_by_redis5(self, any_redis_url):
        """反证：protocol=2 在这台 Redis 上能正常建连并读写（不是静默失败）。"""
        client = redis.Redis.from_url(any_redis_url, protocol=2)
        try:
            client.set('compat:resp2:probe', b'1')
            assert client.get('compat:resp2:probe') == b'1'
            client.delete('compat:resp2:probe')
        finally:
            client.close()
