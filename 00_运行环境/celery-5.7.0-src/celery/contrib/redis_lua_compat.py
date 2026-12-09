# -*- coding: utf-8 -*-
"""Redis 5.x 兼容层：修正 kombu 5.7 绑定刷新脚本的 Lua 语法。

背景
----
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
不到 ``'GT'`` 会直接跳过，不做改写。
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


def apply_patch():
    """打上两处 Redis 5.x 兼容补丁，返回是否发生了改写。"""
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

    return patched


PATCHED = apply_patch()
