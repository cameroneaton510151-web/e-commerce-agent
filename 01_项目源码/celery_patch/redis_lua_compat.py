# -*- coding: utf-8 -*-
"""Redis 5.x 兼容层：Lua 语法 / 命令参数 / RESP 协议三处兼容。

本机 Redis 是 5.0.14.1，比生态里的主流依赖版本低，会踩到三类不兼容：

1. **Lua 脚本语法**：kombu 5.7 的绑定刷新脚本用了 ``ZADD ... GT``（6.2+），
   worker 启动即 ``ERR syntax error`` 退出 —— 见 ``COMPAT_REFRESH_BINDING``。
2. **命令参数**：kombu 5.7 的未确认消息恢复用了 ``ZRANGE ... BYSCORE REV``
   （6.2+），消息一超 ``visibility_timeout`` 就报错 —— 见
   ``_compat_restore_visible``。
3. **响应协议**：redis-py 8.x 的 ``protocol`` 默认是 ``None``，即「先试
   RESP3，服务端不认再回落 RESP2」。5.0 没有 ``HELLO`` 命令，于是每建一条
   连接就刷一条 WARNING（worker 一次启动能刷十几条），日志被噪声淹没。
   见 ``_patch_resp2_protocol``。

背景（第 1 类）
--------------
Celery 5.7 给 control / reply / event 队列引入了 ``x-expires``
（``control_queue_expires`` 默认 10.0 秒、``event_queue_expires`` 默认 60 秒），
worker 启动后会周期性调用 kombu 的 ``maybe_refresh_binding_expiry()``，
靠一段 Lua 脚本刷新「绑定表」的过期时间。

kombu 5.7.0 的 ``REFRESH_BINDING`` 脚本里用了::

    redis.call('ZADD', KEYS[2], 'GT', score, member)

``ZADD ... GT`` 是 Redis 6.2 才引入的选项。本机 Redis 为 5.0.14.1，执行该
脚本会直接抛::

    redis.ResponseError: Error running script ...
    @user_script:5: ERR syntax error

表现是 celery worker 启动阶段收到 pidbox 控制队列后立即退出。本模块把脚本
替换成 Redis 5.0 ~ 7.x 通用的等价实现，语义与 ``ZADD GT`` 完全一致——
只有当新的 deadline 比已有值更晚时才写入。

用法
----
在创建 Celery 应用之前导入本模块即可（``01_项目源码/tasks/celery_app.py``
顶部已加入 ``import celery.contrib.redis_lua_compat``）。

幂等性：重复导入无副作用；若将来 kombu 升级自行修复了该脚本，本模块检测
不到 ``'GT'`` 会直接跳过，不做改写。三类补丁各自带独立幂等标记，
``apply_patch()`` 返回 True 表示「本次调用发生了至少一处改写」。
"""
from __future__ import absolute_import, unicode_literals

__all__ = ('COMPAT_REFRESH_BINDING', 'apply_patch', 'PATCHED')

#: 与 kombu 5.7 原脚本语义等价的 Redis 5.0 兼容实现。
#: 原脚本只有一句 ZADD GT，这里改成「先读 ZSCORE，再条件 ZADD」。
COMPAT_REFRESH_BINDING = """
redis.call('SADD', KEYS[1], ARGV[1])
local now = redis.call('TIME')
local ms = tonumber(now[1]) * 1000 + math.floor(tonumber(now[2]) / 1000)
local deadline = ms + tonumber(ARGV[3])
local current = redis.call('ZSCORE', KEYS[2], ARGV[2])
if not current or tonumber(current) < deadline then
    redis.call('ZADD', KEYS[2], deadline, ARGV[2])
end
"""


def _compat_restore_visible(self, start=0, num=10, interval=10):
    """Redis 5.0 版未确认消息恢复。

    kombu 5.7 的原实现是::

        client.zrange(key, ceil, 0, desc=True, byscore=True,
                      offset=..., num=..., withscores=True)

    拼出来的是 ``ZRANGE key max min BYSCORE REV LIMIT ...``，``BYSCORE`` /
    ``REV`` 都是 Redis 6.2 的新参数，5.0 上直接报
    ``ResponseError: value is not an integer or out of range``。

    这里改回老命令 ``ZREVRANGEBYSCORE``（Redis 5.0 ~ 7.x 全部支持），
    返回顺序与条数保持不变。
    """
    from time import time

    from kombu.transport.redis import Mutex, MutexHeld

    self._vrestore_count += 1
    # ``interval or 1`` 避免节流参数被误配成 0 时除零。
    if (self._vrestore_count - 1) % (interval or 1):
        return
    with self.channel.conn_or_acquire() as client:
        ceil = time() - self.visibility_timeout
        try:
            with Mutex(client, self.unacked_mutex_key,
                       self.unacked_mutex_expire):
                # redis-py 要求 start / num 必须同时给出：num 为空表示「不限条数」，
                # 此时两个参数都不能传，否则报 DataError。
                page = {'start': start, 'num': num} if num else {}
                visible = client.zrevrangebyscore(
                    self.unacked_index_key, ceil, 0,
                    withscores=True, **page)
                for tag, score in visible or []:
                    self.restore_by_tag(tag, client)
        except MutexHeld:
            pass


def _patch_resp2_protocol():
    """让 kombu / celery 建 Redis 连接时显式走 RESP2，消掉 HELLO 回落 WARNING。

    为什么必须从连接参数补，不能只改 URL
    ------------------------------------
    redis-py 8.x 的 ``protocol`` 默认是 ``None``，语义是「先发 ``HELLO 3``，
    服务端不支持再回落 RESP2 并打一条 WARNING」。而 kombu 的
    ``Channel._connparams()`` 与 celery 的 ``RedisBackend.connparams`` 都是
    **硬编码字段表**：既不认识 ``protocol``，也不会把 ``transport_options``
    里的同名项透传下去（kombu 的白名单 ``from_transport_options`` 里没有
    ``protocol``）。也就是说 ``transport_options={'protocol': 2}`` 是
    **写了也不生效**的写法，只能在两处参数生成之后补进去。

    覆盖面
    ------
    * A. ``Channel._connparams``：broker 侧（收发消息、pidbox、pubsub 全覆盖）
    * B. ``RedisBackend.__init__``：结果后端（``AsyncResult.get`` 那条路）

    项目里 ``cache_utils.py`` 与 ``celery/contrib/redis_beat.py`` 是直接
    ``Redis.from_url(..., protocol=2)``，不经这两条路，无需再处理。

    幂等：两处都打标记，重复调用直接跳过（模块在 worker / beat / web 进程里
    会被各自 import 一次）。
    """
    import functools

    patched = False

    # ---- A. kombu broker 连接 ----
    from kombu.transport import redis as kombu_redis

    channel_cls = kombu_redis.Channel
    if not getattr(channel_cls, '_redis5_compat_protocol', False):
        original_connparams = channel_cls._connparams

        @functools.wraps(original_connparams)
        def _connparams_resp2(self, *args, **kwargs):
            params = original_connparams(self, *args, **kwargs)
            # setdefault 而非直接赋值：万一将来 kombu 自己支持了 protocol，
            # 用户显式配置的选择不会被这里悄悄覆盖掉。
            if isinstance(params, dict):
                params.setdefault('protocol', 2)
            return params

        channel_cls._connparams = _connparams_resp2
        channel_cls._redis5_compat_protocol = True
        patched = True

    # ---- B. celery 结果后端连接 ----
    try:
        from celery.backends import redis as celery_redis_backend
    except Exception:  # pragma: no cover - redis 后端缺失时静默跳过
        celery_redis_backend = None

    if celery_redis_backend is not None:
        backend_cls = celery_redis_backend.RedisBackend
        if not getattr(backend_cls, '_redis5_compat_protocol', False):
            original_init = backend_cls.__init__

            @functools.wraps(original_init)
            def __init__(self, *args, **kwargs):
                original_init(self, *args, **kwargs)
                # connparams 可能是 _params_from_url 重写后的新 dict，
                # 所以必须等 __init__ 跑完再补。
                connparams = getattr(self, 'connparams', None)
                if isinstance(connparams, dict):
                    connparams.setdefault('protocol', 2)

            backend_cls.__init__ = __init__
            backend_cls._redis5_compat_protocol = True
            patched = True

    return patched


def apply_patch():
    """打上全部 Redis 5.x 兼容补丁，返回是否发生了改写。"""
    try:
        from kombu.transport import redis as kombu_redis
    except Exception:  # pragma: no cover - kombu 缺失时静默跳过
        return False

    patched = False

    # 补丁 1：绑定刷新 Lua 脚本里的 ZADD GT
    current = getattr(kombu_redis, 'REFRESH_BINDING', None)
    if isinstance(current, str) and "'GT'" in current:
        kombu_redis.REFRESH_BINDING = COMPAT_REFRESH_BINDING
        patched = True

    # 补丁 2：未确认消息恢复里的 ZRANGE ... BYSCORE REV
    qos_cls = getattr(kombu_redis, 'QoS', None)
    if qos_cls is not None and not getattr(qos_cls, '_redis5_compat', False):
        qos_cls.restore_visible = _compat_restore_visible
        qos_cls._redis5_compat = True
        patched = True

    # 补丁 3：连接参数显式声明 RESP2（消掉 redis-py 8.x 的 HELLO 回落 WARNING）
    if _patch_resp2_protocol():
        patched = True

    return patched


PATCHED = apply_patch()
