# -*- coding: utf-8 -*-
"""Redis-backed Beat 调度器（本项目对 Celery 的定制扩展）。

官方 ``PersistentScheduler`` 把调度表写到本地 shelve 文件，进程外无法
修改：想改一条 cron 表达式、临时停掉一个周期任务，只能改代码再重启
beat。本模块针对这个痛点做源码级定制：

1. 调度表持久化到 Redis（hash），多进程 / 多机可共享同一份定义；
2. 引入 ``version`` 单调计数，beat 每次 ``tick()`` 前比对版本号，
   外部（HTTP 接口、运维脚本、另一个进程）增删改任务后，**下一个
   tick 内即生效，无需重启 beat**；
3. 「任务定义」与「运行时状态」分离存储：``last_run_at`` /
   ``total_run_count`` 写在独立的 state hash，状态刷新不会抬高
   ``version``，避免自触发式的无意义重载。

启用方式::

    app.conf.beat_scheduler = 'celery_patch.redis_beat:RedisScheduler'

Redis key 约定（``<ns>`` 由 ``REDIS_BEAT_NAMESPACE`` 配置，默认 ``celerybeat``）::

    <ns>:entries    hash  任务名 -> 定义 JSON
    <ns>:state      hash  任务名 -> 运行时状态 JSON
    <ns>:version    str   定义版本号，仅定义变更时自增
"""
from __future__ import absolute_import, unicode_literals

import json
import time
from tasks.beat_health import heartbeat_key
from datetime import datetime, timedelta

from celery.beat import ScheduleEntry, Scheduler
from celery.schedules import crontab
from celery.schedules import schedule as interval_schedule
from celery.utils.log import get_logger
from celery.utils.time import maybe_make_aware

__all__ = ('RedisScheduler', 'encode_schedule', 'decode_schedule')

logger = get_logger(__name__)

DEFAULT_NAMESPACE = 'celerybeat'

#: 调度对象 <-> JSON 的编解码只支持 Celery 内置的三种周期性描述。
#: 注意：Celery 5.4 的 crontab 只暴露 5 个位置字段（无 day_of_year），
#: 其余参数走 ``_orig_kwargs``。
_CRONTAB_FIELDS = (
    'minute', 'hour', 'day_of_week', 'day_of_month', 'month_of_year',
)

#: ScheduleEntry 中属于「定义」的字段，参与持久化与比较。
#: 注意：``relative`` 不是 ScheduleEntry 的属性，它被烘焙进 schedule 对象
#: （``maybe_schedule(schedule, relative)``），因此随 schedule 一起序列化。
_DEFINITION_FIELDS = ('task', 'args', 'kwargs', 'options', 'schedule')


def encode_schedule(sched):
    """把 Celery 周期对象编码成可 JSON 化的 dict。

    支持 ``crontab`` / ``schedule``（interval）/ ``timedelta`` / 纯数字秒。
    其余类型直接抛 ``TypeError``，避免静默降级成错误调度。
    """
    if isinstance(sched, crontab):
        payload = {'_type': 'crontab'}
        for field in _CRONTAB_FIELDS:
            payload['orig_' + field] = getattr(sched, '_orig_' + field)
        extra = getattr(sched, '_orig_kwargs', None) or {}
        if extra:
            # 保留 nowfun / app 之外的自定义参数，无法 JSON 化的降级为字符串
            payload['orig_kwargs'] = json.loads(json.dumps(extra, default=str))
        return payload
    if isinstance(sched, interval_schedule):
        return {
            '_type': 'interval',
            'run_every': sched.run_every.total_seconds(),
            'relative': bool(getattr(sched, 'relative', True)),
        }
    if isinstance(sched, timedelta):
        return {'_type': 'timedelta', 'seconds': sched.total_seconds()}
    if isinstance(sched, (int, float)) and not isinstance(sched, bool):
        return {'_type': 'number', 'seconds': float(sched)}
    raise TypeError(
        'RedisScheduler 无法序列化调度类型 %r，'
        '请使用 crontab / schedule / timedelta / 数字秒' % (type(sched),)
    )


def decode_schedule(payload):
    """把 :func:`encode_schedule` 产出的 dict 还原成 Celery 周期对象。"""
    kind = payload.get('_type')
    if kind == 'crontab':
        kwargs = {f: payload['orig_' + f] for f in _CRONTAB_FIELDS}
        kwargs.update(payload.get('orig_kwargs') or {})
        return crontab(**kwargs)
    if kind == 'interval':
        return interval_schedule(
            timedelta(seconds=payload['run_every']),
            relative=payload.get('relative', True),
        )
    if kind == 'timedelta':
        return timedelta(seconds=payload['seconds'])
    if kind == 'number':
        return payload['seconds']
    raise ValueError('未知的调度类型: %r' % (kind,))


def _dump_dt(value):
    """datetime -> ISO 字符串（None 透传）。"""
    if value is None:
        return None
    return value.isoformat()


def _load_dt(value):
    """ISO 字符串 -> datetime，按 Celery 规则补齐时区（None 透传）。"""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    parsed = datetime.fromisoformat(value)
    return maybe_make_aware(parsed)


class RedisScheduler(Scheduler):
    """把调度表放进 Redis、并支持运行时热更新的 Beat 调度器。"""

    #: 运行时状态不参与「定义变更」判定。
    _STATE_FIELDS = ('last_run_at', 'total_run_count')

    def __init__(self, *args, **kwargs):
        self._redis_client = None
        #: 上一次从 Redis 加载到的定义版本号，None 表示尚未加载过。
        self._loaded_version = None
        #: 最近一次重载时间，用于兜底轮询（防止 version 键被误删后失联）。
        self._last_reload = 0.0
        super().__init__(*args, **kwargs)
        # 代码里的 beat_schedule 是权威定义，Redis 只是它的持久化副本。
        # setup_schedule 在 Redis 非空时完全信任 Redis，于是「代码里改了任务定义
        # （比如给扫描任务补上 options.expires）线上却一直跑旧定义」，
        # 除非人工删 key 或重启后手工热更新。这里启动时按名覆盖一次定义字段，
        # 保留 last_run_at / total_run_count；Redis 里独有的条目（运行时热更新
        # 加上去的临时任务）不动。
        self._apply_definition_overrides()

    def _apply_definition_overrides(self):
        """把代码 beat_schedule 里与 Redis 不一致的定义同步过去，返回改动条数。"""
        definitions = self.app.conf.beat_schedule or {}
        changed = 0
        for name, definition in definitions.items():
            candidate = self._maybe_entry(name, definition)
            current = (self.schedule or {}).get(name)
            if current is not None and self._definition_equal(
                    self._entry_to_payload(current),
                    self._entry_to_payload(candidate)):
                continue
            if current is None:
                self.data[name] = candidate
            else:
                # update() 只覆盖 task/schedule/args/kwargs/options
                current.update(candidate)
            changed += 1
        if changed:
            self.sync()
            self._bump_version()
            logger.info(
                'RedisScheduler: 已按代码 beat_schedule 覆盖 %d 个任务定义', changed,
            )
        return changed

    # ------------------------------------------------------------------
    # Redis 连接与 key
    # ------------------------------------------------------------------
    @property
    def redis(self):
        """惰性建立 Redis 连接，复用 broker 地址。"""
        if self._redis_client is None:
            from redis import Redis

            url = (self.app.conf.get('redis_beat_url')
                   or self.app.conf.broker_url)
            self._redis_client = Redis.from_url(url, protocol=2)
        return self._redis_client

    @property
    def namespace(self):
        return self.app.conf.get('redis_beat_namespace') or DEFAULT_NAMESPACE

    @property
    def entries_key(self):
        return '%s:entries' % (self.namespace,)

    @property
    def state_key(self):
        return '%s:state' % (self.namespace,)

    @property
    def version_key(self):
        return '%s:version' % (self.namespace,)

    # ------------------------------------------------------------------
    # 定义序列化
    # ------------------------------------------------------------------
    def _entry_to_payload(self, entry):
        """只导出「定义」字段，运行时状态另存。"""
        return {
            'task': entry.task,
            'schedule': encode_schedule(entry.schedule),
            'args': json.loads(json.dumps(entry.args, default=_json_default)),
            'kwargs': json.loads(json.dumps(entry.kwargs, default=_json_default)),
            'options': json.loads(json.dumps(entry.options, default=_json_default)),
        }

    def _payload_to_entry(self, name, payload, state=None):
        state = state or {}
        return self.Entry(
            name=name,
            task=payload['task'],
            schedule=decode_schedule(payload['schedule']),
            args=tuple(payload.get('args') or ()),
            kwargs=payload.get('kwargs') or {},
            options=payload.get('options') or {},
            last_run_at=_load_dt(state.get('last_run_at')),
            total_run_count=state.get('total_run_count') or 0,
            app=self.app,
        )

    # ------------------------------------------------------------------
    # Scheduler 钩子
    # ------------------------------------------------------------------
    def setup_schedule(self):
        """首次启动：优先读 Redis；Redis 为空则用 beat_schedule 播种。"""
        entries = self._read_entries()
        if not entries:
            logger.info(
                'RedisScheduler: %s 为空，使用 beat_schedule 播种',
                self.entries_key,
            )
            self.data = {}
            self.update_from_dict(self.app.conf.beat_schedule or {})
            self.install_default_entries(self.data)
            self.sync()
            self._bump_version()
        else:
            states = self._read_states()
            self.data = {
                name: self._payload_to_entry(name, payload, states.get(name))
                for name, payload in entries.items()
            }
        self._loaded_version = self._read_version()
        self._last_reload = time.monotonic()
        logger.info(
            'RedisScheduler: 已加载 %d 个任务，version=%s',
            len(self.data), self._loaded_version,
        )

    def sync(self):
        """把内存中的调度表写回 Redis。定义走 entries，状态走 state。"""
        if not self.schedule:
            return
        pipe = self.redis.pipeline()
        for name, entry in self.schedule.items():
            pipe.hset(self.entries_key, name, json.dumps(
                self._entry_to_payload(entry), ensure_ascii=False))
            pipe.hset(self.state_key, name, json.dumps({
                'last_run_at': _dump_dt(entry.last_run_at),
                'total_run_count': entry.total_run_count,
            }, ensure_ascii=False))
        pipe.execute()

    @property
    def info(self):
        return 'RedisScheduler(redis=%s, entries=%d, version=%s)' % (
            self.redis.connection_pool.connection_kwargs.get('host'),
            len(self.schedule or {}),
            self._loaded_version,
        )

    # ------------------------------------------------------------------
    # 版本号 / 热更新
    # ------------------------------------------------------------------
    def _read_version(self):
        raw = self.redis.get(self.version_key)
        return int(raw) if raw else 0

    def _bump_version(self):
        """定义变更时自增版本号，唤醒所有 beat 进程重载。"""
        return self.redis.incr(self.version_key)

    def _read_entries(self):
        raw = self.redis.hgetall(self.entries_key)
        return {
            (k.decode() if isinstance(k, bytes) else k):
            json.loads(v.decode() if isinstance(v, bytes) else v)
            for k, v in raw.items()
        }

    def _read_states(self):
        raw = self.redis.hgetall(self.state_key)
        return {
            (k.decode() if isinstance(k, bytes) else k):
            json.loads(v.decode() if isinstance(v, bytes) else v)
            for k, v in raw.items()
        }

    def reload(self):
        """从 Redis 重新加载定义，保留内存中的运行时状态。"""
        entries = self._read_entries()
        states = self._read_states()
        if not entries:
            return 0
        rebuilt = {}
        for name, payload in entries.items():
            existing = (self.schedule or {}).get(name)
            # 名称仍在：沿用内存里的 last_run_at / total_run_count，
            # 避免刚跑过的任务因重载被重复触发。
            state = states.get(name) or {}
            if existing is not None and self._definition_equal(
                    self._entry_to_payload(existing), payload):
                rebuilt[name] = existing
                continue
            rebuilt[name] = self._payload_to_entry(name, payload, state)
        changed = (set(rebuilt) ^ set(self.schedule or {})) or any(
            self.schedule.get(n) is not e for n, e in rebuilt.items()
        )
        self.data = rebuilt
        self._loaded_version = self._read_version()
        self._last_reload = time.monotonic()
        if changed:
            logger.info(
                'RedisScheduler: 检测到调度表变更，已热重载 %d 个任务',
                len(rebuilt),
            )
        return len(rebuilt)

    @staticmethod
    def _definition_equal(a, b):
        """只比较定义字段，忽略运行时状态。"""
        return all(a.get(k) == b.get(k) for k in _DEFINITION_FIELDS)

    def maybe_reload(self):
        """版本号变化 -> 重载。tick 每轮调用一次。"""
        try:
            current = self._read_version()
        except Exception as exc:  # pragma: no cover - Redis 抖动时不拖垮 beat
            logger.warning('RedisScheduler: 读取版本号失败: %s', exc)
            return False
        if current != self._loaded_version:
            self.reload()
            return True
        return False

    def tick(self, *args, **kwargs):
        """覆写 tick：先热更新，再走官方调度逻辑。"""
        self.maybe_reload()
        interval = super().tick(*args, **kwargs)
        now = time.monotonic()
        if now >= getattr(self, "_next_heartbeat", 0):
            self._next_heartbeat = now + 5
            try:
                self.redis.set(heartbeat_key(self.namespace), "ok", ex=90)
            except Exception as exc:
                logger.warning("调度心跳写入失败 error=%s", type(exc).__name__)
        return interval

    # ------------------------------------------------------------------
    # 面向运维 / HTTP 接口的增删改
    # ------------------------------------------------------------------
    def add_entry(self, name, task, schedule, args=None, kwargs=None,
                  options=None, relative=False):
        """新增或覆盖一个周期任务（幂等：同名覆盖定义，保留运行状态）。"""
        from celery.schedules import maybe_schedule

        payload = {
            'task': task,
            'schedule': encode_schedule(
                maybe_schedule(schedule, relative, app=self.app)),
            'args': list(args or ()),
            'kwargs': dict(kwargs or {}),
            'options': dict(options or {}),
        }
        self.redis.hset(self.entries_key, name, json.dumps(
            payload, ensure_ascii=False))
        state = self._read_states().get(name) or {}
        entry = self._payload_to_entry(name, payload, state)
        self.data = dict(self.schedule or {})
        self.data[name] = entry
        self._bump_version()
        return entry

    def remove_entry(self, name):
        """删除一个周期任务，返回是否真的存在。"""
        existed = bool(self.redis.hdel(self.entries_key, name))
        self.redis.hdel(self.state_key, name)
        if self.schedule and name in self.schedule:
            self.data = {k: v for k, v in self.schedule.items() if k != name}
        if existed:
            self._bump_version()
        return existed

    def list_entries(self):
        """列出现有任务的「定义」，供接口 / 运维查看。"""
        return self._read_entries()


def _json_default(obj):
    """args/kwargs 里偶发的 datetime 等无法直接 JSON 时兜底。"""
    if isinstance(obj, datetime):
        return obj.isoformat()
    return str(obj)


#: 供 ``celery beat -S`` 直接使用（模块级别名，便于文档引用）。
RedbeatLikeScheduler = RedisScheduler
