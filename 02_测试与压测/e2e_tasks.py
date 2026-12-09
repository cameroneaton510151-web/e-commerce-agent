# -*- coding: utf-8 -*-
"""真机链路用例专用的 Celery 任务定义（由 worker 子进程注册）。

与 ``test_cancel_timeout_e2e.py`` 的差别：那份用例是**进程内**直接调用任务
函数，从未走过 ``Celery worker → Redis broker → 重试`` 的真实路径。本模块
提供几个只为真机链路设计的小任务，全部继承 ``TracedTask``，以便同时验证
二开基类在真实 worker 进程里的行为：

- ``e2e.ping``            进程隔离的证据（返回执行它的 pid）
- ``e2e.flaky``           前两次失败、第三次成功，走完 ``self.retry`` 全流程
- ``e2e.always_fail``     ``max_retries`` 耗尽的终态
- ``e2e.idempotent``      同一 task_id 重复投递只执行一次（SET NX 去重）
- ``e2e.slow``            用于测试超时 / 并发积压
"""
from __future__ import absolute_import, unicode_literals

import os
import time

import redis

from celery.contrib.traced_task import TracedTask
from tasks.celery_app import celery_app

__all__ = ('ping', 'flaky', 'always_fail', 'idempotent_only', 'slow')

#: ``celery -A e2e_tasks`` 靠 ``find_app`` 在模块里找名为 ``app``/``celery`` 的属性，
#: 这里显式起个别名，避免启动命令写成 ``-A e2e_tasks:celery_app`` 那么啰嗦。
app = celery_app


def _redis():
    """复用 broker 地址，按 Redis 5.x 的 RESP2 连接（与生产代码一致）。"""
    url = os.environ.get('REDIS_URL', 'redis://127.0.0.1:6380/0')
    return redis.Redis.from_url(url, protocol=2)


@celery_app.task(base=TracedTask, name='e2e.ping', bind=True)
def ping(self, token='pong'):
    """回显 + 报告执行进程，用来证明任务真的换了进程跑。"""
    return {
        'token': token,
        'pid': os.getpid(),
        'task_id': self.request.id,
        'hostname': self.request.hostname,
        'retries': self.request.retries,
    }


@celery_app.task(base=TracedTask, name='e2e.flaky', bind=True, max_retries=2)
def flaky(self, run_id):
    """前两次抛错并 self.retry，第三次成功；执行次数写 Redis 供测试断言。"""
    attempt = _redis().incr('e2e:flaky:%s' % run_id)
    _redis().expire('e2e:flaky:%s' % run_id, 300)
    if attempt <= 2:
        raise self.retry(exc=RuntimeError('boom#%s' % attempt), countdown=0.2)
    return {'run_id': run_id, 'attempts': attempt, 'pid': os.getpid()}


@celery_app.task(base=TracedTask, name='e2e.always_fail', bind=True, max_retries=1)
def always_fail(self, run_id):
    """每次都失败，最终抛 MaxRetriesExceededError / 原异常，任务状态 FAILURE。"""
    _redis().incr('e2e:fail:%s' % run_id)
    _redis().expire('e2e:fail:%s' % run_id, 300)
    raise self.retry(exc=ValueError('always-boom'), countdown=0.2)


@celery_app.task(base=TracedTask, name='e2e.idempotent',
                 idempotent=True, idempotency_ttl=120)
def idempotent_only(run_id):
    """幂等任务：同 key 的第二次执行应被判为 duplicate 直接丢弃。

    ``idempotency_key`` 只关心 ``run_id``，同时也在验证
    ``_resolve_idempotency_key`` 的参数裁剪逻辑。
    """
    _redis().incr('e2e:idem:%s' % run_id)
    _redis().expire('e2e:idem:%s' % run_id, 300)
    time.sleep(0.3)
    return {'run_id': run_id, 'pid': os.getpid()}


@celery_app.task(base=TracedTask, name='e2e.slow')
def slow(seconds=1.0):
    time.sleep(seconds)
    return {'slept': seconds}


class IdempotentScopedTask(TracedTask):
    """类式任务：按 run_id 去重，用于验证类属性配置在真实 worker 里生效。"""

    name = 'e2e.idempotent_scoped'
    idempotent = True
    idempotency_ttl = 120

    def idempotency_key(self, run_id):
        return 'e2e:scoped:%s' % run_id

    def run(self, run_id):
        _redis().incr('e2e:scoped_exec:%s' % run_id)
        _redis().expire('e2e:scoped_exec:%s' % run_id, 300)
        time.sleep(0.3)
        return {'run_id': run_id, 'pid': os.getpid()}


celery_app.register_task(IdempotentScopedTask())
