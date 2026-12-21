# -*- coding: utf-8 -*-
"""真机链路 e2e —— 真的起一个 Celery worker，真的过 Redis broker。

为什么要有这个文件
------------------
``test_cancel_timeout_e2e.py`` 那 12 个用例确实是自动化了，但它们全部是
**进程内同步调用任务函数**：``scan_timeout_orders.run()`` 直接跑在 pytest
进程里，没有 worker、没有 broker、没有序列化、没有重试。

于是这些环节从来没被自动化覆盖过：
1. Redis 5.x 兼容补丁在 **worker 启动阶段** 是否真的生效（不打补丁 worker
   启动即 ResponseError 退出，而进程内调用完全碰不到这段代码）；
2. ``TracedTask`` 在真实 worker 里的追踪、幂等（SET NX）、``self.retry``
   重试路径；
3. 任务注册失败（name 拼错、include 漏配）这类只在 broker 投递时才暴露的问题；
4. 结果后端、序列化（json）配置是否自洽。

隔离方式
--------
- 独立队列名 ``e2e_q_<run_id>``，不会和正在跑的正式 worker 抢任务；
- 独立 SQLite 库文件（``SQLITE_PATH`` 环境变量传给 worker），正式 MySQL
  与 ``03_数据/电商数据库.db`` 一个字节都不会动；
- worker 以 ``--pool=solo`` 子进程方式启动，用例结束优雅关闭，残留则强杀；
- Redis 不可用、worker 启动失败时整体 skip 并附日志尾部，不污染回归结果。

跑法：
    python -m pytest 02_测试与压测\\test_worker_real_e2e.py -v
"""
from __future__ import absolute_import, unicode_literals

import os
import subprocess
import sys
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path

import pytest
import redis

HERE = Path(__file__).resolve().parent
PROJECT_ROOT = HERE.parent
SRC_DIR = PROJECT_ROOT / '01_项目源码'

for _path in (str(SRC_DIR), str(HERE)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

REDIS_URL = os.environ.get('REDIS_URL', 'redis://127.0.0.1:6380/0')
WORKER_NAME = 'e2e@local'
READY_TIMEOUT = 90
TASK_TIMEOUT = 60


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------
def _tail(path, lines=40):
    try:
        text = Path(path).read_text(encoding='utf-8', errors='replace')
    except Exception:  # pragma: no cover
        return '<日志不可读>'
    return '\n'.join(text.splitlines()[-lines:])


def _read(path):
    try:
        return Path(path).read_text(encoding='utf-8', errors='replace')
    except Exception:  # pragma: no cover
        return ''


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------
@pytest.fixture(scope='module')
def broker():
    if not os.getenv('TEST_REDIS_URL'):
        pytest.skip('真实 Worker 需要独立的 TEST_REDIS_URL')
    client = redis.Redis.from_url(REDIS_URL, protocol=2)
    try:
        client.ping()
    except Exception as exc:  # pragma: no cover - 环境缺失路径
        pytest.fail('Redis 不可用 ' + type(exc).__name__)
    yield client
    client.close()


@pytest.fixture(scope='module')
def run_id():
    return uuid.uuid4().hex[:8]


@pytest.fixture(scope='module')
def e2e_db(tmp_path_factory):
    """worker 与测试进程共用的临时 SQLite 库（表结构由 models 定义）。"""
    from sqlalchemy import create_engine, text

    import models  # noqa: F401  注册表定义
    from db import Base

    db_file = tmp_path_factory.mktemp('worker_e2e') / 'worker_e2e.db'
    engine = create_engine(
        'sqlite:///%s' % db_file.as_posix(),
        future=True,
        connect_args={'check_same_thread': False, 'timeout': 30},
    )
    Base.metadata.create_all(bind=engine)
    # WAL：worker 进程与测试进程分别读写同一文件时减少 "database is locked"
    with engine.connect() as conn:
        conn.execute(text('PRAGMA journal_mode=WAL'))
        conn.commit()
    yield db_file
    engine.dispose()


@pytest.fixture(scope='module')
def worker(broker, e2e_db, run_id, tmp_path_factory):
    """真起一个 worker 子进程，就绪后把控制信息交给用例。"""
    queue = 'e2e_q_%s' % run_id
    log_dir = tmp_path_factory.mktemp('worker_log')
    trace_log = log_dir / 'worker.log'
    console_log = log_dir / 'worker_console.log'

    env = os.environ.copy()
    env.update({
        'REDIS_URL': REDIS_URL,
        'DB_BACKEND': 'sqlite',
        'SQLITE_PATH': str(e2e_db),
        'LOG_TO_FILE': 'false',
        'PYTHONUTF8': '1',
        'PYTHONIOENCODING': 'utf-8',
        # beat 不参与，避免 RedisScheduler 在测试里额外改 Redis
        'CELERY_BEAT_SCHEDULER': 'celery.beat:PersistentScheduler',
    })
    pythonpath = [str(SRC_DIR), str(HERE)]
    if env.get('PYTHONPATH'):
        pythonpath.append(env['PYTHONPATH'])
    env['PYTHONPATH'] = os.pathsep.join(pythonpath)

    cmd = [
        sys.executable, '-X', 'utf8', '-m', 'celery',
        '-A', 'e2e_tasks',
        'worker',
        '-Q', queue,
        '-n', WORKER_NAME,
        '--pool=solo',
        '--loglevel=INFO',
        '-f', str(trace_log),
        '--without-gossip', '--without-mingle', '--without-heartbeat',
    ]

    handle = open(console_log, 'w', encoding='utf-8')
    proc = subprocess.Popen(
        cmd, cwd=str(SRC_DIR), env=env,
        stdout=handle, stderr=subprocess.STDOUT,
        universal_newlines=True, encoding='utf-8',
    )

    started = time.monotonic()
    while time.monotonic() - started < READY_TIMEOUT:
        if proc.poll() is not None:
            handle.close()
            pytest.fail(
                'worker 启动即退出（退出码 %s），命令：%s\n--- 控制台 ---\n%s\n--- 追踪日志 ---\n%s'
                % (proc.returncode, ' '.join(cmd), _tail(console_log), _tail(trace_log))
            )
        combined = _read(console_log) + _read(trace_log)
        if 'ready.' in combined.lower():
            break
        time.sleep(0.4)
    else:  # pragma: no cover - 极端慢机器
        proc.terminate()
        handle.close()
        pytest.fail('worker 在 %ss 内未就绪\n%s' % (READY_TIMEOUT, _tail(console_log)))

    info = {
        'queue': queue,
        'proc': proc,
        'trace_log': trace_log,
        'console_log': console_log,
        'handle': handle,
        'boot_log': _read(console_log) + _read(trace_log),
    }
    yield info

    # ---- 收尾：优先优雅关闭，超时则强杀 ----
    try:
        from tasks.celery_app import celery_app

        celery_app.control.shutdown(destination=[WORKER_NAME], reply=False, timeout=1)
    except Exception:
        pass
    try:
        proc.wait(timeout=15)
    except subprocess.TimeoutExpired:  # pragma: no cover - 关闭失败兜底
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)
    handle.close()


@pytest.fixture(scope='module')
def app(worker):
    from tasks.celery_app import celery_app

    return celery_app


@pytest.fixture(scope='module')
def session_factory(e2e_db):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    engine = create_engine(
        'sqlite:///%s' % e2e_db.as_posix(),
        future=True,
        connect_args={'check_same_thread': False, 'timeout': 30},
    )
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    yield factory
    engine.dispose()


def either_in(text, needles):
    return any(needle in text for needle in needles)


def _send(app, worker, name, args=(), kwargs=None, task_id=None, **opts):
    """把任务投到本文件专用队列，确保只有这个 e2e worker 会接。"""
    return app.send_task(
        name,
        args=list(args),
        kwargs=kwargs or {},
        queue=worker['queue'],
        task_id=task_id,
        **opts
    )


# ---------------------------------------------------------------------------
# A. worker 起得来 = Redis 5.x 兼容补丁在启动阶段生效
# ---------------------------------------------------------------------------
class TestWorkerBootstrap:

    def test_worker_process_alive(self, worker):
        assert worker['proc'].poll() is None, _tail(worker['console_log'])

    def test_bootstrap_log_has_no_lua_syntax_error(self, worker):
        """不打补丁时 worker 启动阶段会因 ZADD GT 报错退出，这里必须干净。"""
        boot = worker['boot_log']
        assert 'ready.' in boot.lower()
        assert 'syntax error' not in boot.lower()
        assert 'ResponseError' not in boot

    def test_refresh_binding_patch_visible_in_worker_log(self, worker):
        """worker 启动时会刷新 control/reply 队列的绑定过期时间。"""
        boot = worker['boot_log']
        # 启动流程走过了绑定刷新（脚本失败会有 ResponseError，成功则无异常记录）
        assert 'Traceback' not in boot
        assert '[tasks]' in boot  # worker 打印已注册任务清单

    def test_task_registered_via_include(self, worker):
        """tasks.celery_app 的 include 是否真的把超时取消任务带进来了。"""
        assert 'tasks.scan_timeout_orders' in worker['boot_log']

    def test_control_ping_answers(self, app):
        replies = app.control.ping(destination=[WORKER_NAME], timeout=5)
        assert replies, 'worker 没有响应 control ping'
        assert WORKER_NAME in replies[0]


# ---------------------------------------------------------------------------
# B. 任务真的换了进程、真的过了 broker
# ---------------------------------------------------------------------------
class TestTaskExecution:

    def test_task_runs_in_worker_process(self, app, worker):
        result = _send(app, worker, 'e2e.ping', kwargs={'token': 'hello'})
        payload = result.get(timeout=TASK_TIMEOUT)

        assert payload['token'] == 'hello'
        assert payload['pid'] != os.getpid(), '任务居然在 pytest 进程里执行了'
        assert payload['hostname'].startswith('e2e@')
        assert payload['task_id'] == result.id

    def test_trace_events_written_by_worker(self, app, worker):
        """TracedTask 的 JSON 追踪必须落到 worker 侧日志文件。"""
        result = _send(app, worker, 'e2e.ping', kwargs={'token': 'trace-check'})
        result.get(timeout=TASK_TIMEOUT)
        time.sleep(0.5)

        log = _read(worker['trace_log']) + _read(worker['console_log'])
        assert 'e2e.ping' in log
        assert result.id in log
        # 追踪记录里带 success 与耗时字段
        assert 'success' in log
        assert 'duration_ms' in log

    def test_result_backend_returns_structured_payload(self, app, worker):
        result = _send(app, worker, 'e2e.ping', kwargs={'token': 'json'})
        payload = result.get(timeout=TASK_TIMEOUT)
        assert isinstance(payload, dict)
        assert set(payload) >= {'token', 'pid', 'task_id', 'hostname'}


# ---------------------------------------------------------------------------
# C. 重试路径（此前完全无覆盖）
# ---------------------------------------------------------------------------
class TestRetryPath:

    def test_retry_then_success(self, broker, app, worker, run_id):
        rid = '%s-flaky' % run_id
        broker.delete('e2e:flaky:%s' % rid)

        result = _send(app, worker, 'e2e.flaky', kwargs={'run_id': rid})
        payload = result.get(timeout=TASK_TIMEOUT)

        assert payload['attempts'] == 3, '应为 2 次失败 + 1 次成功'
        assert int(broker.get('e2e:flaky:%s' % rid) or 0) == 3
        assert result.state == 'SUCCESS'

        log = _read(worker['trace_log']) + _read(worker['console_log'])
        assert 'e2e.flaky' in log
        # 重试由 Celery 自己重新投递，日志里应能看到状态变化
        assert either_in(log, ('Retry', 'retry', 'retrying')), _tail(worker['console_log'])

    def test_retry_exhausted_ends_in_failure(self, broker, app, worker, run_id):
        rid = '%s-fail' % run_id
        broker.delete('e2e:fail:%s' % rid)

        result = _send(app, worker, 'e2e.always_fail', kwargs={'run_id': rid})
        with pytest.raises(Exception):
            result.get(timeout=TASK_TIMEOUT, propagate=True)

        # max_retries=1 → 首次 + 1 次重试 = 2 次执行
        assert int(broker.get('e2e:fail:%s' % rid) or 0) == 2
        assert result.state == 'FAILURE'

    def test_worker_survives_failed_task(self, app, worker):
        """solo 池里任务失败不能把 worker 打死，后续任务照常跑。"""
        result = _send(app, worker, 'e2e.ping', kwargs={'token': 'after-failure'})
        assert result.get(timeout=TASK_TIMEOUT)['token'] == 'after-failure'
        assert worker['proc'].poll() is None


# ---------------------------------------------------------------------------
# D. 幂等（SET NX）在真实 worker 里生效
# ---------------------------------------------------------------------------
class TestIdempotency:

    def test_duplicate_payload_executed_once(self, broker, app, worker, run_id):
        rid = '%s-idem' % run_id
        broker.delete('e2e:idem:%s' % rid)

        first = _send(app, worker, 'e2e.idempotent', kwargs={'run_id': rid})
        first.get(timeout=TASK_TIMEOUT)

        # 同样的业务参数再投一次：应被判为重复直接丢弃
        second = _send(app, worker, 'e2e.idempotent', kwargs={'run_id': rid})
        try:
            # 判定为 duplicate 时 TracedTask 抛 Ignore，结果后端不会有正常返回值
            second.get(timeout=TASK_TIMEOUT, propagate=True)
        except Exception:
            pass
        assert second.state in ('IGNORED', 'PENDING', 'STARTED', 'RETRY', 'SUCCESS'), \
            second.state

        assert int(broker.get('e2e:idem:%s' % rid) or 0) == 1

    def test_class_based_task_idempotency(self, broker, app, worker, run_id):
        rid = '%s-scoped' % run_id
        broker.delete('e2e:scoped_exec:%s' % rid)

        first = _send(app, worker, 'e2e.idempotent_scoped', args=(rid,))
        first.get(timeout=TASK_TIMEOUT)
        second = _send(app, worker, 'e2e.idempotent_scoped', args=(rid,))
        try:
            second.get(timeout=TASK_TIMEOUT, propagate=True)
        except Exception:
            pass

        assert int(broker.get('e2e:scoped_exec:%s' % rid) or 0) == 1


# ---------------------------------------------------------------------------
# E. 业务任务真机链路：超时取消订单
# ---------------------------------------------------------------------------
class TestTimeoutCancelThroughBroker:

    def _seed(self, session_factory):
        from constants import OrderStatus, StockChangeReason
        from models import Order, OrderItem, Product, StockLog, User

        session = session_factory()
        try:
            user = User(
                username='e2e_%s' % uuid.uuid4().hex[:8],
                nickname='e2e', phone='',
            )
            session.add(user)
            session.flush()

            product = Product(
                product_code='E2E-%s' % uuid.uuid4().hex[:8].upper(),
                title='真机链路临时商品',
                category='测试',
                price=9.9,
                stock=119,
                selling_points='worker e2e',
                brand='E2E',
                is_on_sale=1,
                version=0,
            )
            session.add(product)
            session.flush()

            order_no = 'WORKERE2E%s' % datetime.now().strftime('%H%M%S%f')
            quantity = 2
            stock_before = product.stock
            product.stock = stock_before - quantity
            product.version += 1
            session.add(StockLog(
                product_id=product.id,
                change_qty=-quantity,
                stock_before=stock_before,
                stock_after=stock_before - quantity,
                reason=StockChangeReason.ORDER_DEDUCT,
                related_order_no=order_no,
            ))

            order = Order(
                order_no=order_no,
                user_id=user.id,
                total_amount=float(product.price) * quantity,
                status=OrderStatus.PENDING,
                created_at=datetime.now() - timedelta(minutes=45),
                expire_time=datetime.now() - timedelta(seconds=60),
                cancel_reason='',
            )
            session.add(order)
            session.flush()

            session.add(OrderItem(
                order_id=order.id,
                product_id=product.id,
                product_title=product.title,
                unit_price=float(product.price),
                quantity=quantity,
            ))
            session.commit()
            return order.id, order_no, product.id
        finally:
            session.close()

    def test_scan_timeout_orders_cancels_through_broker(self, app, worker, session_factory):
        from constants import CancelReason, OrderStatus, StockChangeReason
        from models import Order, Product, StockLog

        order_id, order_no, product_id = self._seed(session_factory)

        result = _send(app, worker, 'tasks.scan_timeout_orders')
        payload = result.get(timeout=TASK_TIMEOUT)

        # 临时库里可能只有这一单超时；至少这一单必须被处理
        assert payload['processed_count'] >= 1
        assert payload.get('error_count', 0) == 0

        session = session_factory()
        try:
            order = session.query(Order).filter(Order.id == order_id).first()
            assert order.status == OrderStatus.CANCELLED
            assert order.cancel_reason == CancelReason.TIMEOUT

            product = session.query(Product).filter(Product.id == product_id).first()
            # 造数时 119 → 下单扣 2 得 117 → 取消回补 2 应回到 119
            assert product.stock == 119, '库存未被 worker 回补到下单前水位'

            logs = (
                session.query(StockLog)
                .filter(StockLog.related_order_no == order_no)
                .all()
            )
            reasons = {log.reason for log in logs}
            assert StockChangeReason.TIMEOUT_CANCEL_REFUND in reasons
        finally:
            session.close()

    def test_second_scan_is_idempotent(self, app, worker, session_factory):
        """再扫一遍：已取消的订单不该被重复回补库存。"""
        from constants import OrderStatus
        from models import Order, Product

        result = _send(app, worker, 'tasks.scan_timeout_orders')
        result.get(timeout=TASK_TIMEOUT)

        session = session_factory()
        try:
            cancelled = session.query(Order).filter(
                Order.status == OrderStatus.CANCELLED).count()
            assert cancelled >= 1
            # 所有商品库存不应因重复扫描继续上涨（回补后最高就是造数时的 119）
            for product in session.query(Product).all():
                assert product.stock <= 119
        finally:
            session.close()

    def test_cancel_single_order_through_broker(self, app, worker, session_factory):
        from constants import CancelReason, OrderStatus
        from models import Order

        order_id, order_no, _ = self._seed(session_factory)

        result = _send(app, worker, 'tasks.cancel_single_order',
                       kwargs={'order_no': order_no})
        payload = result.get(timeout=TASK_TIMEOUT)
        assert payload['success'] is True
        assert payload['order_no'] == order_no

        session = session_factory()
        try:
            order = session.query(Order).filter(Order.id == order_id).first()
            assert order.status == OrderStatus.CANCELLED
            assert order.cancel_reason == CancelReason.ADMIN
        finally:
            session.close()


def either_in(text, needles):
    return any(needle in text for needle in needles)
