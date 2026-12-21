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

    from celery_patch.traced_task import TracedTask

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

import inspect
import json
import time
import traceback
from pathlib import Path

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

    def _resolve_idempotency_key(self, args, kwargs):
        """把 ``run()`` 的入参适配到业务自定义的 ``idempotency_key`` 签名上。

        ``__call__`` 手里是 ``run()`` 的完整入参，而业务侧的 ``idempotency_key``
        通常只声明自己关心的那几个参数（上面文档示例就是
        ``def idempotency_key(self, order_id)``）。若直接 ``*args, **kwargs``
        原样转发，任务只要带一个关键字参数就会在这里 TypeError，而且崩在打点
        之前，线上连一条 start 日志都不会留下。

        处理顺序：先按签名 bind，装得下就完整转发；装不下退化为只传位置参数；
        连签名都取不到时（内置对象、C 扩展）才原样转发。
        """
        func = self.idempotency_key
        try:
            signature = inspect.signature(func)
        except (TypeError, ValueError):  # pragma: no cover
            return func(*args, **kwargs)
        for try_args, try_kwargs in ((args, kwargs), (args, {})):
            try:
                signature.bind(*try_args, **try_kwargs)
            except TypeError:
                continue
            return func(*try_args, **try_kwargs)
        return func(*args, **kwargs)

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
                'idempotency check failed, downgrade to no-dedup: %s', type(exc).__name__)
            return True

    def _release_idempotency(self, key):
        """失败或重试时释放去重键，让后续执行（含 Celery 重排的重试）重新获得执行权。"""
        try:
            self._idem_redis.delete(key)
        except Exception:  # pragma: no cover
            pass

    # ------------------------------------------------------------------
    # 追踪
    # ------------------------------------------------------------------
    def _trace(self, status, started, exc=None, extra=None, args=None,
               kwargs=None):
        """输出一行结构化 JSON 日志。

        ``args`` / ``kwargs`` 由 ``__call__`` 显式传入：不能指望从
        ``self.request`` 里取——``start`` 事件打在 ``push_request`` 之前、
        ``success`` 事件打在 ``pop_request`` 之后，两处都拿不到本次入参。
        """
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
            if args is None and kwargs is None:
                # 兜底：调用方没显式给，退回 request（例如外部手动打点）
                args = getattr(request, 'args', None)
                kwargs = getattr(request, 'kwargs', None)
            payload['args_preview'] = self._preview(args, kwargs)
        if extra:
            payload.update(extra)
        if exc is not None:
            payload['exception'] = type(exc).__name__
            payload['exception_message'] = '任务执行失败'
            frames = traceback.extract_tb(exc.__traceback__)
            payload['traceback'] = ' > '.join(
                f"{Path(frame.filename).name}:{frame.lineno}:{frame.name}" for frame in frames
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
            self.name, payload.get('task_id'), type(exc).__name__,
        )

    # ------------------------------------------------------------------
    # 执行入口
    # ------------------------------------------------------------------
    def __call__(self, *args, **kwargs):
        idem_key = None
        idem_extra = None
        if self.idempotent:
            idem_key = self._resolve_idempotency_key(args, kwargs)
            if idem_key:
                idem_extra = {'idempotency_key': idem_key}
            if idem_key and not self._acquire_idempotency(idem_key):
                self._trace('duplicate', started=None, extra=idem_extra,
                            args=args, kwargs=kwargs)
                return None

        started = time.monotonic()
        # 以下所有打点都显式带上 args/kwargs：start 在 push_request 之前、
        # success 在 pop_request 之后，从 self.request 取不到本次入参。
        self._trace('start', started=None, extra=idem_extra,
                    args=args, kwargs=kwargs)
        try:
            result = super().__call__(*args, **kwargs)
        except Retry:
            # 重试前必须先把去重键还回去：否则 Celery 重排后的那次执行会被
            # 判成 duplicate 直接返回 None，重试变成空转，任务永远跑不成功。
            if idem_key:
                self._release_idempotency(idem_key)
            self._trace('retry', started=started, extra=idem_extra,
                        args=args, kwargs=kwargs)
            raise
        except Ignore:
            self._trace('ignored', started=started, extra=idem_extra,
                        args=args, kwargs=kwargs)
            raise
        except Exception as exc:
            if idem_key:
                self._release_idempotency(idem_key)
            payload = self._trace('failure', started=started, exc=exc,
                                  extra=idem_extra,
                                  args=args, kwargs=kwargs)
            try:
                self.on_trace_failure(payload, exc, args, kwargs)
            except Exception:  # pragma: no cover
                logger.exception('on_trace_failure hook raised')
            raise
        else:
            self._trace('success', started=started, extra=idem_extra,
                        args=args, kwargs=kwargs)
            return result
