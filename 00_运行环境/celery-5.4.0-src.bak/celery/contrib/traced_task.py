# -*- coding: utf-8 -*-
"""带结构化追踪与幂等去重的 Task 基类（本项目对 Celery 的定制扩展）。

项目原先的异步任务只有 ``print`` 级日志，出了问题无从定位；定时任务
重复投递时也没有通用的去重手段。本模块在 ``Task.__call__`` 这个唯一的
执行入口上做统一增强：

1. **结构化追踪**：每条任务都输出一行 JSON（``task`` / ``task_id`` /
   ``status`` / ``duration_ms`` / ``retries`` / ``exception``），可直接被
   日志采集侧解析，不需要在业务代码里到处埋点；
2. **统一耗时打点**：包裹 ``run()``，精确到执行期，不含排队等待；
3. **失败告警钩子**：``on_trace_failure`` 由业务侧覆写或挂 webhook，
   与 Celery 自带的 ``on_failure``（发后端结果）解耦；
4. **幂等去重**：类属性 ``idempotent = True`` 时，按业务自定义的
   ``idempotency_key()`` 在 Redis 上做 ``SET NX EX``，重复投递的任务
   直接丢弃并记一条 ``duplicate`` 日志，避免同一订单被并发处理两次。

用法::

    from celery.contrib.traced_task import TracedTask

    @app.task(base=TracedTask, bind=True)
    def scan_timeout_orders(self):
        ...

    class CancelSingleOrder(TracedTask):
        idempotent = True

        def idempotency_key(self, order_id):
            return 'order:%s' % (order_id,)

    app.register_task(CancelSingleOrder())
"""
from __future__ import absolute_import, unicode_literals

import json
import time
import traceback

from celery.app.task import Task
from celery.exceptions import Ignore, Retry
from celery.utils.log import get_logger

__all__ = ('TracedTask',)

logger = get_logger('celery.trace')

#: 单条日志中异常堆栈的最大长度，防止超长堆栈撑爆日志。
_MAX_TRACEBACK = 2000
#: 日志里参数预览的最大长度。
_MAX_ARGS_PREVIEW = 200


class TracedTask(Task):
    """在官方 ``Task`` 之上叠加追踪 / 打点 / 幂等能力的抽象基类。"""

    abstract = True

    #: 是否启用幂等去重，由业务子类按需打开。
    idempotent = False
    #: 去重键的存活时间（秒）。
    idempotency_ttl = 3600
    #: 去重键前缀，多项目共用同一 Redis 时用于隔离命名空间。
    idempotency_prefix = 'celery:idem'
    #: 是否在日志中记录 args/kwargs 预览。含敏感参数时请在子类关闭。
    trace_args = False

    # ------------------------------------------------------------------
    # 幂等钩子
    # ------------------------------------------------------------------
    def idempotency_key(self, *args, **kwargs):
        """返回本次执行的去重键；返回 ``None`` 表示本次不做去重。"""
        return '%s:%s:%s' % (self.name, args, sorted(kwargs.items()))

    @property
    def _idem_redis(self):
        """复用 broker 的 Redis 连接做去重，避免额外引入连接配置。"""
        cached = getattr(self, '_idem_redis_cache', None)
        if cached is not None:
            return cached
        from redis import Redis

        url = (self.app.conf.get('task_idempotency_url')
               or self.app.conf.broker_url)
        client = Redis.from_url(url, protocol=2)
        self._idem_redis_cache = client
        return client

    def _acquire_idempotency(self, key):
        """``SET NX EX`` 抢锁；返回 True 表示本次是首个执行者。"""
        try:
            return bool(self._idem_redis.set(
                key, self.request.id or '1', nx=True,
                ex=self.idempotency_ttl,
            ))
        except Exception as exc:  # pragma: no cover
            # Redis 不可用时不能阻断业务，降级为「不去重」并告警。
            logger.warning(
                'idempotency check failed, downgrade to no-dedup: %s', exc)
            return True

    def _release_idempotency(self, key):
        """执行失败时释放去重键，允许重试重新获得执行权。"""
        try:
            self._idem_redis.delete(key)
        except Exception:  # pragma: no cover
            pass

    # ------------------------------------------------------------------
    # 追踪
    # ------------------------------------------------------------------
    def _trace(self, status, started, exc=None, extra=None):
        """输出一行结构化 JSON 日志。"""
        request = self.request
        payload = {
            'event': 'task.' + status,
            'task': self.name,
            'task_id': getattr(request, 'id', None),
            'status': status,
            'attempt': getattr(request, 'retries', 0) or 0,
            'duration_ms': None if started is None else round(
                (time.monotonic() - started) * 1000, 2),
            'hostname': getattr(request, 'hostname', None),
        }
        if self.trace_args:
            payload['args_preview'] = self._preview(request.args, request.kwargs)
        if extra:
            payload.update(extra)
        if exc is not None:
            payload['exception'] = type(exc).__name__
            payload['exception_message'] = str(exc)[:500]
            payload['traceback'] = ''.join(
                traceback.format_exception_only(type(exc), exc)
            )[-_MAX_TRACEBACK:]
        line = json.dumps(payload, ensure_ascii=False, default=str)
        if status in ('failure',):
            logger.error(line)
        elif status in ('retry', 'duplicate'):
            logger.warning(line)
        else:
            logger.info(line)
        return payload

    @staticmethod
    def _preview(args, kwargs):
        text = 'args=%r kwargs=%r' % (args, kwargs)
        return text[:_MAX_ARGS_PREVIEW]

    def on_trace_failure(self, payload, exc, args, kwargs):
        """失败告警钩子：默认仅记录，业务侧可覆写接告警通道。"""
        logger.error(
            'task failed: %s(%s) exc=%s',
            self.name, payload.get('task_id'), exc,
        )

    # ------------------------------------------------------------------
    # 执行入口
    # ------------------------------------------------------------------
    def __call__(self, *args, **kwargs):
        idem_key = None
        if self.idempotent:
            idem_key = self.idempotency_key(*args, **kwargs)
            if idem_key and not self._acquire_idempotency(idem_key):
                self._trace('duplicate', started=None,
                            extra={'idempotency_key': idem_key})
                return None

        started = time.monotonic()
        self._trace('start', started=None,
                    extra={'idempotency_key': idem_key} if idem_key else None)
        try:
            result = super().__call__(*args, **kwargs)
        except Retry:
            self._trace('retry', started=started,
                        extra={'idempotency_key': idem_key} if idem_key else None)
            raise
        except Ignore:
            self._trace('ignored', started=started)
            raise
        except Exception as exc:
            if idem_key:
                self._release_idempotency(idem_key)
            payload = self._trace(
                'failure', started=started, exc=exc,
                extra={'idempotency_key': idem_key} if idem_key else None)
            try:
                self.on_trace_failure(payload, exc, args, kwargs)
            except Exception:  # pragma: no cover
                logger.exception('on_trace_failure hook raised')
            raise
        else:
            self._trace('success', started=started,
                        extra={'idempotency_key': idem_key} if idem_key else None)
            return result
