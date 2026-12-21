# -*- coding: utf-8 -*-
"""
超时取消扫描任务 —— 三个保护措施的验证用例
=============================================
背景：2026-12 排查这条链路时发现三处「文档写了、代码没做」的缺陷：

1. ``scan_timeout_orders`` 的注释和 docstring 都写着「用 FOR UPDATE 跳过已被
   其他进程处理的订单」，但全项目 grep ``for_update`` 只命中注释本身，代码没加
   任何锁——多 worker 部署时同一单会被两个进程各回补一次库存。
2. 部署用 ``--pool=solo``，而 ``solo.TaskPool`` 不实现硬超时中断
   （``apply_async`` 只是同步 ``on_apply``，池类上只有两个日志回调），
   所以 ``task_time_limit=60`` / ``soft_time_limit=50`` 在这套部署下不产生保护
   作用。任务卡住时既没人发现，也没有任何证据。
3. 没有锁等待上限（MySQL 默认 ``innodb_lock_wait_timeout=50``），beat 又是每分钟
   一投，一旦某行被长事务锁住，solo 单进程会串行阻塞、后续每分钟继续堆积，
   业务静默停摆。

本文件按「一项保护一组用例」组织，全部真跑（真数据库、真线程、真 Redis），
不 mock 业务逻辑：

- ``TestDuplicateProtection``   多 worker / 多进程不重复回补库存
- ``TestStallObservability``    卡死可被发现、留下证据、不静默堆积
- ``TestDbGuards``              数据库层锁等待与语句执行有明确上限
- ``TestQueueBackpressure``     过期任务不无限累积
- ``TestManualCancelConsistency`` 手动取消与扫描任务口径一致（补查出的第 4 个缺陷：
  手动取消只改状态不回补库存，且「先查后改」与扫描任务并发时不安全）
- ``TestUserCancelApiConsistency`` 用户 HTTP 取消接口同样「先查后改」（补查出的
  第 5 个缺陷：连点两次或与扫描任务撞单都会把库存回补两遍，现改为抢占后回补）

隔离方式与 ``test_cancel_timeout_e2e.py`` 一致：自建临时库、monkeypatch
``db.session_factory``；运行标记与证据文件由 ``scan_env`` 夹具指到临时目录，
不写项目 logs 目录。
"""

import json
import sqlite3
import threading
import time
import types
import uuid
from datetime import datetime, timedelta

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.dialects import mysql as mysql_dialect
from sqlalchemy.dialects import sqlite as sqlite_dialect
from sqlalchemy.orm import Session, sessionmaker

import config
from constants import CancelReason, OrderStatus, StockChangeReason
from db import Base

# ==================== 夹具 ====================


@pytest.fixture(scope="module")
def scan_engine(tmp_path_factory):
    """整份文件共用一个临时 SQLite 库，正式库一个字节都不动。"""
    db_file = tmp_path_factory.mktemp("pytest_scan_guard") / "scan_guard_test.db"
    engine = create_engine(
        "sqlite:///%s" % db_file.as_posix(),
        future=True,
        connect_args={"check_same_thread": False, "timeout": 10},
    )
    import models  # noqa: F401  必须导入才会注册表定义

    Base.metadata.create_all(bind=engine)
    yield engine
    engine.dispose()


@pytest.fixture
def scan_factory(scan_engine, monkeypatch):
    """把 db.session_factory 换成指向临时库的工厂（任务体里是运行期取值）。"""
    factory = sessionmaker(bind=scan_engine, autoflush=False, autocommit=False)
    import db as db_module

    monkeypatch.setattr(db_module, "session_factory", factory, raising=True)
    return factory


@pytest.fixture
def session(scan_factory):
    s = scan_factory()
    try:
        yield s
    finally:
        s.close()


@pytest.fixture
def scan_env(tmp_path, monkeypatch):
    """把扫描任务的运行标记 / 证据文件指到临时目录，用例之间互不干扰。"""
    import tasks.scan_guard as scan_guard

    state_dir = tmp_path / "scan_state"
    monkeypatch.setattr(scan_guard, "SCAN_STATE_DIR", str(state_dir), raising=True)
    return state_dir


@pytest.fixture(autouse=True)
def _clear_leftover_pending(scan_factory):
    """模块级临时库跨用例共享，每个用例开始前把上一轮遗留的待支付单清掉。

    不清的话，扫描任务会顺手把别的用例造的单一起处理，断言 processed_count
    就不再是「本用例这一单」，容易出现又慢又难查的偶发失败。
    """
    from models import Order

    conn = scan_factory()
    try:
        conn.query(Order).filter(Order.status == OrderStatus.PENDING).update(
            {Order.status: OrderStatus.PAID}, synchronize_session=False
        )
        conn.commit()
    finally:
        conn.close()
    yield


# ==================== 造数据工具 ====================


def _unique(prefix=""):
    return prefix + uuid.uuid4().hex[:10].upper()


def _mysql_probe_engine():
    import os
    import db
    from isolated_db import local_mysql_url

    if not os.getenv("TEST_MYSQL_URL"):
        pytest.skip("MySQL 语法校验需要独立的 TEST_MYSQL_URL")
    url = local_mysql_url(os.environ["TEST_MYSQL_URL"])
    engine = create_engine(url, pool_pre_ping=True, pool_size=1, max_overflow=2)
    event.listen(engine, "connect", db._on_connect)
    return engine


def _seed_product(session, stock=100):
    from models import Product

    product = Product(
        product_code="SCANGUARD-" + _unique(),
        title="扫描守卫测试商品",
        category="测试",
        price=12.5,
        stock=stock,
        selling_points="pytest only",
        brand="PYTEST",
        is_on_sale=1,
        version=0,
    )
    session.add(product)
    session.commit()
    return product


def _make_order(session, product, quantity=3, expire_in_seconds=-60):
    """复刻下单副作用：扣库存 + 写扣减流水 + 建订单与明细。"""
    from models import Order, OrderItem, StockLog

    order_no = "SCANGUARD" + datetime.now().strftime("%Y%m%d%H%M%S") + _unique()
    stock_before = product.stock

    product.stock = stock_before - quantity
    product.version = product.version + 1
    session.add(
        StockLog(
            product_id=product.id,
            change_qty=-quantity,
            stock_before=stock_before,
            stock_after=stock_before - quantity,
            reason=StockChangeReason.ORDER_DEDUCT,
            related_order_no=order_no,
        )
    )
    order = Order(
        order_no=order_no,
        user_id=1,
        total_amount=float(product.price) * quantity,
        status=OrderStatus.PENDING,
        created_at=datetime.now() - timedelta(minutes=45),
        expire_time=datetime.now() + timedelta(seconds=expire_in_seconds),
        cancel_reason="",
    )
    session.add(order)
    session.flush()
    session.add(
        OrderItem(
            order_id=order.id,
            product_id=product.id,
            product_title=product.title,
            unit_price=float(product.price),
            quantity=quantity,
        )
    )
    session.commit()
    return order


def _run_scan():
    """同步执行扫描任务（等价于 beat 触发后的任务体）。"""
    from tasks.cancel_timeout_orders import scan_timeout_orders

    eager = scan_timeout_orders.apply()
    assert eager.successful(), "scan_timeout_orders 执行失败：%s" % (eager.traceback,)
    return eager.result


def _refund_logs(session, order_no):
    from models import StockLog

    session.rollback()
    return (
        session.query(StockLog)
        .filter(StockLog.related_order_no == order_no)
        .filter(StockLog.reason == StockChangeReason.TIMEOUT_CANCEL_REFUND)
        .all()
    )


def _stock_of(session, product_id):
    from models import Product

    session.rollback()
    return session.query(Product).filter(Product.id == product_id).first().stock


def _order_status(session, order_no):
    from models import Order

    session.rollback()
    return session.query(Order).filter(Order.order_no == order_no).first().status


def _write_marker(state_dir, state="running", heartbeat_age_seconds=0.0, run_id="prevrun00001"):
    """手工写一个运行标记，模拟「上一轮 worker 留下的现场」。"""
    state_dir.mkdir(parents=True, exist_ok=True)
    now = time.time()
    marker = {
        "task": "tasks.scan_timeout_orders",
        "state": state,
        "run_id": run_id,
        "pid": 424242,
        "hostname": "prev-worker",
        "task_id": "prev-task-id",
        "started_at": now - heartbeat_age_seconds,
        "heartbeat_at": now - heartbeat_age_seconds,
        "stage": "processing",
        "current_order_no": "PREVORDER001",
        "processed": 7,
        "error_count": 1,
        "budget_seconds": 45.0,
        "stale_after_seconds": 120.0,
    }
    path = state_dir / "scan_timeout_orders.state.json"
    path.write_text(json.dumps(marker, ensure_ascii=False), encoding="utf-8")
    return path


# ==================== 1. 多 worker 不重复回补库存 ====================
class TestDuplicateProtection:
    """缺陷 1：注释声称 FOR UPDATE，代码没有锁 → 修复后必须证明「只回补一次」。"""

    def test_claim_order_succeeds_exactly_once(self, session):
        """抢占是带条件的 UPDATE：第一次 rowcount=1，第二次必须 0。"""
        from tasks.cancel_timeout_orders import _claim_order
        from models import Order

        product = _seed_product(session)
        order = _make_order(session, product)

        assert _claim_order(session, order.id) is True, "第一次抢占应当成功"
        session.commit()
        assert _claim_order(session, order.id) is False, "同一单第二次抢占必须失败"
        session.rollback()

        fresh = session.query(Order).filter(Order.id == order.id).first()
        assert fresh.status == OrderStatus.CANCELLED
        assert fresh.cancel_reason == CancelReason.TIMEOUT

    def test_second_worker_does_not_refund_again(self, scan_factory, session):
        """两个 worker 都扫到同一单（真实场景：同一分钟内两个进程同时扫）。

        worker1 抢到并回补库存；worker2 抢不到，必须直接跳过，不能再回补一遍。
        """
        from tasks.cancel_timeout_orders import _claim_order, _pending_query, _refund_stock
        from models import OrderItem

        product = _seed_product(session, stock=100)
        order = _make_order(session, product, quantity=3)
        assert _stock_of(session, product.id) == 97  # 下单扣掉 3

        now = datetime.now()
        # worker2 先「看到」这单（此时 worker1 还没提交），这正是旧实现重复回补的场景
        worker2 = scan_factory()
        try:
            seen_by_worker2 = _pending_query(worker2, now).all()
            assert [o.id for o in seen_by_worker2] == [order.id]
            stale_ids = [(o.id, o.order_no) for o in seen_by_worker2]

            # worker1 完整处理一单
            worker1 = scan_factory()
            try:
                assert _claim_order(worker1, order.id) is True
                details = worker1.query(OrderItem).filter(OrderItem.order_id == order.id).all()
                _refund_stock(worker1, order.order_no, details)
                worker1.commit()
            finally:
                worker1.close()

            # worker2 拿它先前看到的那单继续处理：必须抢不到
            claimed = False
            for stale_id, stale_no in stale_ids:
                if _claim_order(worker2, stale_id):
                    claimed = True
                    details = worker2.query(OrderItem).filter(
                        OrderItem.order_id == stale_id
                    ).all()
                    _refund_stock(worker2, stale_no, details)
                    worker2.commit()
                else:
                    worker2.rollback()
            assert claimed is False, "worker2 不应抢到已被 worker1 处理的订单"
        finally:
            worker2.close()

        assert _stock_of(session, product.id) == 100, "库存只应回补一次（97 → 100）"
        assert len(_refund_logs(session, order.order_no)) == 1, "回补流水只能有一条"

    def test_concurrent_claim_succeeds_only_once(self, scan_factory, session):
        """两个线程（两个独立连接）同时抢占同一单，成功次数必须恰好为 1。"""
        from tasks.cancel_timeout_orders import _claim_order

        product = _seed_product(session)
        order = _make_order(session, product, quantity=1)

        barrier = threading.Barrier(2, timeout=15)
        results = []
        errors = []
        lock = threading.Lock()

        def _worker():
            conn = scan_factory()
            try:
                barrier.wait()
                ok = _claim_order(conn, order.id)
                conn.commit()
                with lock:
                    results.append(ok)
            except Exception as exc:  # pragma: no cover - 出错要暴露，不能静默
                with lock:
                    errors.append(exc)
            finally:
                conn.close()

        threads = [threading.Thread(target=_worker, name="scan-claim-%d" % i) for i in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=20)
            assert not t.is_alive(), "抢占线程超时未结束"

        assert not errors, "并发抢占抛异常：%r" % (errors,)
        assert results.count(True) == 1, "必须恰好一个 worker 抢到，实际 %r" % (results,)

    def test_pending_query_uses_skip_locked_on_mysql(self, monkeypatch):
        """MySQL 下查询必须带 FOR UPDATE SKIP LOCKED（注释声称、此前完全没实现）。"""
        from tasks import cancel_timeout_orders as task_mod

        fake_bind = types.SimpleNamespace(dialect=mysql_dialect.dialect())
        monkeypatch.setattr(Session, "get_bind", lambda self, *a, **k: fake_bind)

        query = task_mod._pending_query(Session(), datetime.now())
        sql = str(query.statement.compile(dialect=mysql_dialect.dialect())).upper()
        assert "FOR UPDATE" in sql, "MySQL 下必须加行级排他锁：%s" % sql
        assert "SKIP LOCKED" in sql, "MySQL 下必须跳过已被他人锁定的行：%s" % sql

    def test_pending_query_has_no_lock_on_sqlite(self, monkeypatch):
        """SQLite 没有行锁，不能生成 FOR UPDATE（方言会忽略，但别写误导性 SQL）。"""
        from tasks import cancel_timeout_orders as task_mod

        fake_bind = types.SimpleNamespace(dialect=sqlite_dialect.dialect())
        monkeypatch.setattr(Session, "get_bind", lambda self, *a, **k: fake_bind)

        query = task_mod._pending_query(Session(), datetime.now())
        sql = str(query.statement.compile(dialect=sqlite_dialect.dialect())).upper()
        assert "FOR UPDATE" not in sql, "SQLite 下不应出现 FOR UPDATE：%s" % sql

    def test_refund_uses_in_place_increment(self, scan_factory, session):
        """库存回补必须是 stock=stock+qty 的原位加法，不是「先读后写」。"""
        from tasks.cancel_timeout_orders import _claim_order, _refund_stock
        from models import OrderItem, Product

        product = _seed_product(session, stock=50)
        order = _make_order(session, product, quantity=5)
        assert _stock_of(session, product.id) == 45

        worker = scan_factory()
        try:
            assert _claim_order(worker, order.id) is True
            details = worker.query(OrderItem).filter(OrderItem.order_id == order.id).all()
            # 模拟并发期间别人又卖了 2 件：原位加法不能把这次扣减冲掉
            worker.execute(
                text(
                    "UPDATE %s SET stock = stock - 2 WHERE id = :pid"
                    % Product.__tablename__
                ),
                {"pid": product.id},
            )
            _refund_stock(worker, order.order_no, details)
            worker.commit()
        finally:
            worker.close()

        assert _stock_of(session, product.id) == 48, "45 - 2 + 5 = 48，不能被覆盖成 50"


# ==================== 2. 卡死可观测性 ====================
class TestStallObservability:
    """缺陷 2：solo 池没有硬超时中断，卡住会静默堆积 → 必须有标记、证据与跳过。"""

    def test_previous_running_scan_is_skipped(self, session, scan_env):
        """上一轮心跳还新鲜（说明正卡着）：本轮必须让路，且不碰任何订单。"""
        product = _seed_product(session)
        order = _make_order(session, product, quantity=2)
        _write_marker(scan_env, state="running", heartbeat_age_seconds=0.0, run_id="aliverun001")

        result = _run_scan()

        # 上一轮心跳新鲜 → 本轮必须让路，业务结果与改造前一致（不碰任何订单）。
        # 只是 note 从笼统的 previous_scan_running 细化成精确原因：
        #   lock_held    锁被别人（上一轮）持有
        #   marker_fresh 锁抢到了，但标记心跳仍新鲜（说明写心跳的进程还活着）
        assert result.get("note") in ("lock_held", "marker_fresh", "previous_scan_running"), (
            "应判定上一轮仍在跑：%r" % (result,)
        )
        assert result.get("skip_reason") in ("lock_held", "marker_fresh"), result
        import os
        expected = "Redis" if os.getenv("TEST_REDIS_URL") else "进程内字典（降级）"
        assert result.get("lock_backend") == expected, result
        assert result["processed_count"] == 0
        assert result.get("overlap") is True
        assert result.get("previous_run_id") == "aliverun001"
        # 订单必须原封不动
        assert _order_status(session, order.order_no) == OrderStatus.PENDING
        assert _stock_of(session, product.id) == 98
        assert _refund_logs(session, order.order_no) == []

    def test_stalled_previous_run_is_recorded_then_taken_over(self, session, scan_env, monkeypatch):
        """上一轮心跳停了很久 → 判定卡死：先留证据，再由本轮接管。"""
        product = _seed_product(session)
        order = _make_order(session, product, quantity=2)
        _write_marker(scan_env, state="running", heartbeat_age_seconds=600, run_id="deadrun0001")
        from tasks import scan_guard
        messages = []
        monkeypatch.setattr(scan_guard.logger, "error", messages.append)

        result = _run_scan()

        assert result["processed_count"] == 1, "接管后应正常处理订单：%r" % (result,)
        assert _order_status(session, order.order_no) == OrderStatus.CANCELLED

        evidence_file = scan_env / "scan_timeout_orders.stalled.jsonl"
        assert evidence_file.exists(), "卡死必须留下证据文件"
        lines = [json.loads(line) for line in evidence_file.read_text(encoding="utf-8").splitlines() if line]
        events = [line["event"] for line in lines]
        assert "scan.previous_run_stalled" in events, "缺少卡死证据：%r" % (events,)
        stalled = [line for line in lines if line["event"] == "scan.previous_run_stalled"][0]
        assert stalled["previous"]["run_id"] == "deadrun0001"
        assert stalled["marker_age_seconds"] >= 590
        assert stalled["previous"]["current_order_no"] == "PREVORDER001"
        assert any("scan.previous_run_stalled" in msg for msg in messages)
        assert all("PREVORDER001" not in msg for msg in messages)

    def test_budget_exceeded_stops_scan_and_leaves_evidence(self, session, scan_env, monkeypatch):
        """单轮预算耗尽：不再开始新订单，返回 aborted 并落证据，绝不跨 beat 周期。"""
        import tasks.scan_guard as scan_guard

        monkeypatch.setattr(scan_guard, "SCAN_BUDGET_SECONDS", 0.0, raising=True)

        product = _seed_product(session)
        first = _make_order(session, product, quantity=2)
        second = _make_order(session, product, quantity=1)

        result = _run_scan()

        assert result.get("aborted") is True, "预算耗尽必须显式标记 aborted：%r" % (result,)
        assert result.get("note") == "budget_exceeded"
        # 预算检查发生在每单开始之前，所以最多只可能有一单已经开始
        assert result["processed_count"] <= 1, "超预算后不该继续处理订单：%r" % (result,)
        remaining = [
            order_no
            for order_no in (first.order_no, second.order_no)
            if _order_status(session, order_no) == OrderStatus.PENDING
        ]
        assert remaining, "超预算时必须留下未处理的订单（证明本轮提前收手）"

        evidence_file = scan_env / "scan_timeout_orders.stalled.jsonl"
        assert evidence_file.exists(), "超预算必须留下证据"
        events = [
            json.loads(line)["event"]
            for line in evidence_file.read_text(encoding="utf-8").splitlines()
            if line
        ]
        assert "scan.budget_exceeded" in events, "缺少超预算证据：%r" % (events,)

    def test_marker_records_progress_for_postmortem(self, session, scan_env):
        """正常跑完要把进度写进标记文件：卡住时才能看出卡在第几单。"""
        product = _seed_product(session)
        order = _make_order(session, product, quantity=1)

        result = _run_scan()
        assert result["processed_count"] == 1
        assert result["duration_ms"] >= 0
        assert result["skipped_count"] == 0
        assert result["error_count"] == 0

        marker = json.loads((scan_env / "scan_timeout_orders.state.json").read_text(encoding="utf-8"))
        assert marker["state"] == "finished"
        assert marker["stage"] == "finished"
        assert marker["processed"] == 1
        assert marker["budget_seconds"] > 0
        assert marker["stale_after_seconds"] > 0
        assert marker["duration_seconds"] >= 0
        assert marker["abort_reason"] is None
        assert marker["pid"] > 0

    def test_no_timeout_order_keeps_return_contract(self, session, scan_env):
        """没有超时订单时返回值不能变（既有调用方依赖 note=no_timeout_order）。"""
        from models import Order

        # 前序用例可能留下未处理的 pending 单，先清干净，构造「确实没有超时单」
        session.query(Order).filter(Order.status == OrderStatus.PENDING).update(
            {Order.status: OrderStatus.PAID}, synchronize_session=False
        )
        session.commit()

        result = _run_scan()
        assert result == {"processed_count": 0, "note": "no_timeout_order"}


# ==================== 3. 数据库层上限 ====================
class _FakeCursor:
    def __init__(self, owner):
        self.owner = owner
        self.closed = False

    def execute(self, sql):
        self.owner.executed.append(sql)
        for var, exc in self.owner.fail_on.items():
            if var in sql:
                raise exc

    def fetchone(self):
        return self.owner.fetch_row

    def close(self):
        self.closed = True


class _FakeDbapiConnection:
    """只为验证「设了哪些会话变量」的假连接，不参与任何业务查询。"""

    def __init__(self, fail_on=None, autocommit=False):
        self.executed = []
        self.fail_on = fail_on or {}
        self.autocommit = autocommit
        self.committed = 0
        self.fetch_row = None

    def cursor(self):
        return _FakeCursor(self)

    def commit(self):
        self.committed += 1


class TestDbGuards:
    """缺陷 3：没有锁等待上限 → MySQL 默认 50 秒干等，必须压到秒级。"""

    def test_mysql_session_guards_applied(self):
        import db

        conn = _FakeDbapiConnection()
        applied = db.apply_connection_guards(conn, dialect="mysql")

        assert applied == {
            "innodb_lock_wait_timeout": db.DB_LOCK_WAIT_TIMEOUT,
            "lock_wait_timeout": db.DB_LOCK_WAIT_TIMEOUT,
            "max_execution_time": db.DB_STATEMENT_TIMEOUT_MS,
        }
        assert conn.executed == [
            "SET SESSION innodb_lock_wait_timeout = %d" % db.DB_LOCK_WAIT_TIMEOUT,
            "SET SESSION lock_wait_timeout = %d" % db.DB_LOCK_WAIT_TIMEOUT,
            "SET SESSION max_execution_time = %d" % db.DB_STATEMENT_TIMEOUT_MS,
        ]
        assert db.DB_LOCK_WAIT_TIMEOUT <= 10, "锁等待上限必须在秒级，不能沿用 MySQL 默认 50 秒"
        assert conn.committed == 1, "设完会话变量要提交，别把连接留在隐式事务里"

    def test_mysql_guard_tolerates_unsupported_variable(self):
        """老版本 MySQL 不认 max_execution_time：其余上限仍要生效，且不能抛异常。"""
        import db

        conn = _FakeDbapiConnection(fail_on={"max_execution_time": RuntimeError("Unknown system variable")})
        applied = db.apply_connection_guards(conn, dialect="mariadb")

        assert "innodb_lock_wait_timeout" in applied
        assert "lock_wait_timeout" in applied
        assert "max_execution_time" not in applied

    def test_sqlite_busy_timeout_applied(self):
        """SQLite 侧用 PRAGMA busy_timeout，并要读回核对（设置没生效必须暴露）。"""
        import db

        raw = sqlite3.connect(":memory:")
        try:
            applied = db.apply_connection_guards(raw)  # 不传 dialect，靠推断
            assert applied == {"busy_timeout": db.DB_BUSY_TIMEOUT_MS}
            assert raw.execute("PRAGMA busy_timeout").fetchone()[0] == db.DB_BUSY_TIMEOUT_MS
        finally:
            raw.close()

    def test_connect_listener_attached_to_engine(self):
        """保护必须真的挂在 engine 上（连一次库就该生效），而不是只定义了函数。"""
        import db

        assert event.contains(db.engine, "connect", db._on_connect), \
            "engine 的 connect 事件没有挂上 apply_connection_guards"

    def test_real_mysql_connection_reports_guards(self):
        """真连一次 MySQL，读回会话变量——这是「保护真的生效」的唯一证据。"""
        import db

        engine = _mysql_probe_engine()
        try:
            conn = engine.connect()
        except Exception as exc:  # pragma: no cover - 环境不可达时跳过
            pytest.skip("MySQL 不可达，跳过真机校验：%s" % exc)
        try:
            with conn.begin():
                lock_wait = conn.execute(text("SELECT @@SESSION.innodb_lock_wait_timeout")).scalar()
                meta_lock = conn.execute(text("SELECT @@SESSION.lock_wait_timeout")).scalar()
                max_exec = conn.execute(text("SELECT @@SESSION.max_execution_time")).scalar()
                version = conn.execute(text("SELECT VERSION()")).scalar()
            print("[MySQL %s] lock_wait=%s meta_lock=%s max_execution_time=%s"
                  % (version, lock_wait, meta_lock, max_exec))
            assert int(lock_wait) == db.DB_LOCK_WAIT_TIMEOUT
            assert int(meta_lock) == db.DB_LOCK_WAIT_TIMEOUT
            assert int(max_exec) == db.DB_STATEMENT_TIMEOUT_MS
        finally:
            conn.close()
            engine.dispose()

    def test_real_mysql_accepts_skip_locked(self):
        """真 MySQL 必须接受 FOR UPDATE SKIP LOCKED（MySQL 8 才有；语法不被支持就是硬伤）。"""
        import uuid

        engine = _mysql_probe_engine()
        try:
            conn = engine.connect()
        except Exception as exc:  # pragma: no cover
            pytest.skip("MySQL 不可达，跳过语法校验：%s" % exc)
        try:
            table = "probe_" + uuid.uuid4().hex
            with conn.begin():
                conn.execute(text("CREATE TEMPORARY TABLE %s (id BIGINT PRIMARY KEY)" % table))
                rows = conn.execute(
                    text("SELECT id FROM %s WHERE 1 = 0 FOR UPDATE SKIP LOCKED" % table)
                ).fetchall()
            assert rows == []
        finally:
            conn.close()
            engine.dispose()


# ==================== 4. 排队堆积防护 ====================
class TestQueueBackpressure:
    """缺陷 3 的另一半：beat 每分钟一投，卡住时不能让过期消息无限堆积。"""

    def test_beat_entry_carries_expires_in_options(self):
        from tasks.celery_app import SCAN_TASK_EXPIRES_SECONDS, celery_app

        entry = celery_app.conf.beat_schedule["scan-timeout-orders-every-minute"]
        assert entry["task"] == "tasks.scan_timeout_orders"
        assert "options" in entry, "expires 必须写在 options 里，写顶层键会直接 TypeError"
        assert entry["options"]["expires"] == SCAN_TASK_EXPIRES_SECONDS > 0

    def test_expires_shorter_than_trigger_interval(self):
        """过期时间必须短于 60 秒的触发间隔，否则堆积防护等于没做。"""
        from tasks.celery_app import SCAN_TASK_EXPIRES_SECONDS

        assert 0 < SCAN_TASK_EXPIRES_SECONDS < 60

    def test_schedule_entry_builds_with_expires(self):
        """用 Celery 真实的 ScheduleEntry 构造路径验证：expires 能落到 entry.options。"""
        from celery.beat import Scheduler

        from tasks.celery_app import SCAN_TASK_EXPIRES_SECONDS, celery_app

        scheduler = Scheduler(app=celery_app)
        entry_def = celery_app.conf.beat_schedule["scan-timeout-orders-every-minute"]
        entry = Scheduler._maybe_entry(scheduler, "scan-timeout-orders-every-minute", entry_def)

        assert entry.task == "tasks.scan_timeout_orders"
        assert entry.options.get("expires") == SCAN_TASK_EXPIRES_SECONDS

    def test_redis_scheduler_persists_expires(self, monkeypatch):
        """定制调度器（Redis）里的定义也必须带上 expires，否则真跑时堆积防护不存在。

        用独立 namespace 并在用例结束时清掉，不碰开发环境的 celerybeat 键。
        """
        try:
            import redis
        except Exception:  # pragma: no cover
            pytest.skip("未安装 redis 客户端")

        import os
        if not os.getenv("TEST_REDIS_URL"):
            pytest.skip("需要独立 Redis")
        from config import REDIS_URL
        from tasks.celery_app import SCAN_TASK_EXPIRES_SECONDS, celery_app

        try:
            client = redis.from_url(REDIS_URL, socket_connect_timeout=1.5)
            client.ping()
        except Exception as exc:  # pragma: no cover - 与 run_regression 一致：Redis 不可达就跳过
            pytest.skip("Redis 不可达，跳过定制调度器校验：%s" % exc)

        namespace = "pytest_celerybeat_" + uuid.uuid4().hex[:8]
        old_ns = celery_app.conf.redis_beat_namespace
        monkeypatch.setattr(celery_app.conf, "redis_beat_namespace", namespace, raising=False)
        try:
            from celery_patch.redis_beat import RedisScheduler

            scheduler = RedisScheduler(app=celery_app)
            remote = scheduler.list_entries()
            entry = remote["scan-timeout-orders-every-minute"]
            assert entry["task"] == "tasks.scan_timeout_orders"
            assert entry["options"]["expires"] == SCAN_TASK_EXPIRES_SECONDS
            # 定义一致时重复启动不应反复 bump 版本
            version_before = scheduler._read_version()
            RedisScheduler(app=celery_app)
            assert scheduler._read_version() == version_before, "定义未变却重复 bump 版本"
        finally:
            celery_app.conf.redis_beat_namespace = old_ns
            for key in client.keys(namespace + "*"):
                client.delete(key)
            client.close()


# ==================== 5. 手动取消与扫描任务的一致性 ====================
def _call_cancel_single(order_no, reason=CancelReason.ADMIN):
    """同步执行后台手动取消任务（等价于运营点了一次「取消订单」）。"""
    from tasks.cancel_timeout_orders import cancel_single_order

    eager = cancel_single_order.apply(args=(order_no, reason))
    assert eager.successful(), "cancel_single_order 执行失败：%s" % (eager.traceback,)
    return eager.result


def _logs_of(session, order_no, reason=None):
    from models import StockLog

    session.rollback()
    query = session.query(StockLog).filter(StockLog.related_order_no == order_no)
    if reason is not None:
        query = query.filter(StockLog.reason == reason)
    return query.all()


class TestManualCancelConsistency:
    """补查出的第 4 个缺陷：手动取消只改状态、不回补库存。

    旧实现 `cancel_single_order` 把 status 改成 cancelled 就返回，而扫描任务只捞
    pending 单，于是「运营先取消、扫描后扫到」的这单库存**永远不会回补**；
    而且旧实现是「先查后改」，和扫描任务并发时双方都能通过状态校验。
    这里用真实任务体与真实库证明修复后：库存一定回补、且只回补一次。

    注意 `_make_order` 自带下单扣减（-qty），所以「取消后」的期望库存就是初始 100。
    """

    def test_manual_cancel_refunds_stock(self, session, scan_env):
        product = _seed_product(session, stock=100)
        order = _make_order(session, product, quantity=3, expire_in_seconds=1800)
        assert _stock_of(session, product.id) == 97, "前置条件：下单已扣掉 3 件"

        result = _call_cancel_single(order.order_no)

        assert result["success"] is True
        assert _order_status(session, order.order_no) == OrderStatus.CANCELLED
        assert _stock_of(session, product.id) == 100, "手动取消必须把库存还回来"
        logs = _logs_of(session, order.order_no, StockChangeReason.MANUAL_ADJUST)
        assert len(logs) == 1, "后台人工取消应记一条 manual_adjust 流水，实际 %d 条" % len(logs)
        assert logs[0].change_qty == 3
        assert logs[0].stock_before == 97 and logs[0].stock_after == 100

    def test_manual_cancel_refunds_only_once(self, session, scan_env):
        """取消两次（第二次是被重复提交的运营请求）不能回补两遍。"""
        product = _seed_product(session, stock=100)
        order = _make_order(session, product, quantity=2, expire_in_seconds=1800)

        first = _call_cancel_single(order.order_no)
        second = _call_cancel_single(order.order_no)

        assert first["success"] is True
        assert second["success"] is False, "已取消的订单不能被再取消一次"
        assert _stock_of(session, product.id) == 100, "库存只能回补一次"
        assert len(_logs_of(session, order.order_no, StockChangeReason.MANUAL_ADJUST)) == 1

    def test_manual_cancel_blocks_later_scan(self, session, scan_env):
        """运营先取消、扫描任务随后扫到：不能重复回补，也不能漏回补。"""
        product = _seed_product(session, stock=100)
        order = _make_order(session, product, quantity=4, expire_in_seconds=-60)

        assert _call_cancel_single(order.order_no)["success"] is True
        scan_result = _run_scan()

        assert scan_result["processed_count"] == 0, "已被人工取消的单不该再被扫描任务处理"
        assert scan_result.get("skipped_count", 0) == 0
        assert _stock_of(session, product.id) == 100, "库存只能是「扣 4 再回补 4」的结果"


# ==================== 6. 用户主动取消接口（HTTP）的一致性 ====================
@pytest.fixture
def api_client(scan_factory, monkeypatch):
    """把真实 FastAPI 应用接到本文件的临时 SQLite 库上。

    只覆盖 ``get_db`` 依赖，不 with 进 lifespan（避免重复建表、更避免连到正式库）。
    鉴权显式关掉：本组用例验的是「取消接口的库存一致性」，不是签名。
    """
    from fastapi.testclient import TestClient

    import config
    import db as db_module
    import main

    monkeypatch.setattr(config, "AUTH_ENABLED", False)

    def _override():
        s = scan_factory()
        try:
            yield s
        finally:
            s.close()

    main.app.dependency_overrides[db_module.get_db] = _override
    try:
        yield TestClient(main.app)
    finally:
        main.app.dependency_overrides.pop(db_module.get_db, None)


class TestUserCancelApiConsistency:
    """补查出的第 5 个缺陷：``POST /api/orders/{order_no}/cancel`` 也是「先查后改」。

    旧实现在接口里先 ``if order.status != pending: raise``，再无条件
    ``UPDATE product SET stock = stock + qty`` 回补，最后才改订单状态。
    两个并发请求（用户连点、或前端重试）都能通过状态校验，于是库存被回补两遍；
    与定时扫描撞在同一单上也是同样结果。现在改成复用 ``_claim_order`` 抢占，
    谁把 pending 改成 cancelled 谁才回补，抢不到的直接 400。
    """

    def test_api_cancel_refunds_stock_once(self, session, api_client, scan_env):
        product = _seed_product(session, stock=100)
        order = _make_order(session, product, quantity=3, expire_in_seconds=1800)
        assert _stock_of(session, product.id) == 97, "前置条件：下单已扣掉 3 件"

        resp = api_client.post("/api/orders/%s/cancel" % (order.order_no,))

        assert resp.status_code == 200, resp.text
        assert _order_status(session, order.order_no) == OrderStatus.CANCELLED
        assert _stock_of(session, product.id) == 100, "用户取消必须把库存还回来"
        logs = _logs_of(session, order.order_no, StockChangeReason.USER_CANCEL_REFUND)
        assert len(logs) == 1
        assert logs[0].change_qty == 3

    def test_api_cancel_twice_refunds_only_once(self, session, api_client, scan_env):
        """同一个订单取消两次（用户连点 / 前端重试），库存只能回补一次。"""
        product = _seed_product(session, stock=100)
        order = _make_order(session, product, quantity=2, expire_in_seconds=1800)

        first = api_client.post("/api/orders/%s/cancel" % (order.order_no,))
        second = api_client.post("/api/orders/%s/cancel" % (order.order_no,))

        assert first.status_code == 200, first.text
        assert second.status_code == 400, "已取消的订单再取消必须被拒，实际 %s" % second.status_code
        assert _stock_of(session, product.id) == 100, "库存回补不能出现第二次"
        assert len(_logs_of(session, order.order_no, StockChangeReason.USER_CANCEL_REFUND)) == 1

    def test_api_cancel_then_scan_no_double_refund(self, session, api_client, scan_env):
        """用户先取消、扫描任务随后扫到这单（同一单两种取消方式）：不能重复回补。"""
        product = _seed_product(session, stock=100)
        order = _make_order(session, product, quantity=5, expire_in_seconds=-60)

        resp = api_client.post("/api/orders/%s/cancel" % (order.order_no,))
        assert resp.status_code == 200, resp.text

        scan_result = _run_scan()

        assert scan_result["processed_count"] == 0, "已被用户取消的单不该再被扫描任务处理"
        assert _stock_of(session, product.id) == 100, "库存只能是「扣 5 再回补 5」的结果"
        assert len(_logs_of(session, order.order_no, StockChangeReason.TIMEOUT_CANCEL_REFUND)) == 0
