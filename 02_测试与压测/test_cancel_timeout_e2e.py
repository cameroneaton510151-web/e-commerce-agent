# -*- coding: utf-8 -*-
"""
超时取消订单链路 —— 可重复执行的 pytest 用例
=============================================
背景：这条链路此前只在 worker + beat 真跑时人工验证过一次
（订单 TIMEOUTTEST1210015935，看到日志 + 手工查表），机器重启就没了。
本文件把它固化成自动化案例，任何人 clone 下来一条命令就能验。

隔离方式（为什么不会碰正式库）：
- 不读 config 里的 MySQL，测试自己建一个临时 SQLite 库文件；
- 通过 monkeypatch 把 db.session_factory 换成指向临时库的会话工厂，
  任务代码里的 `from db import session_factory` 是运行期取值，因此
  被测任务确实写的是临时库；
- 每个用例都自建商品和订单，不依赖任何预置数据。

跑法：
    python -m pytest 02_测试与压测\\test_cancel_timeout_e2e.py -v

覆盖的场景：
1. 已超时未支付订单 → 取消 + 库存回补 + 流水落库 + 缓存失效
2. 已支付订单即使过期也不能被取消
3. 未过期订单不能被取消
4. 同一条链路重复执行 → 幂等，不重复回补库存
5. 多单同批处理 → 全部处理成功
6. 单条订单处理出错 → 不影响整批其余订单
7. 无超时订单 → 返回 no_timeout_order
8. 手动取消任务 cancel_single_order 的三个分支
9. 任务被 TracedTask 包裹后输出 success 结构化追踪
"""

import uuid
from datetime import datetime, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from constants import CancelReason, OrderStatus, StockChangeReason
from db import Base


# ==================== 夹具 ====================
@pytest.fixture(scope="module")
def test_engine(tmp_path_factory):
    """整份文件共用一个临时 SQLite 库，不触达 config 里的 MySQL。"""
    db_file = tmp_path_factory.mktemp("pytest_timeout") / "timeout_test.db"
    engine = create_engine(
        f"sqlite:///{db_file.as_posix()}",
        future=True,
        connect_args={"check_same_thread": False},
    )
    # 必须显式导入 models，否则 Base.metadata 里没有表定义
    import models  # noqa: F401

    Base.metadata.create_all(bind=engine)
    yield engine
    engine.dispose()


@pytest.fixture
def session_factory(test_engine, monkeypatch):
    """
    把 db.session_factory 指向临时库。
    被测任务函数体里是 `from db import session_factory`，属于运行期取值，
    所以这里换掉之后任务写的就是临时库，正式库一个字节都不会动。
    """
    factory = sessionmaker(bind=test_engine, autoflush=False, autocommit=False)
    import db as db_module

    monkeypatch.setattr(db_module, "session_factory", factory, raising=True)
    return factory


@pytest.fixture
def session(session_factory):
    s = session_factory()
    try:
        yield s
    finally:
        s.close()


# ==================== 造数据工具 ====================
def _unique(prefix=""):
    return prefix + uuid.uuid4().hex[:10].upper()


def _seed_user(session):
    from models import User

    user = User(username="pytest_" + _unique(), nickname="pytest", phone="")
    session.add(user)
    session.commit()
    return user


def _seed_product(session, stock=119):
    """建一个测试商品，默认库存 119（与人工验收时的初始库存一致，便于对照）。"""
    from models import Product

    product = Product(
        product_code="PYTEST-" + _unique(),
        title="pytest 临时商品",
        category="测试",
        price=9.9,
        stock=stock,
        selling_points="pytest only",
        brand="PYTEST",
        is_on_sale=1,
        version=0,
    )
    session.add(product)
    session.commit()
    return product


def _make_order(
    session,
    product,
    quantity=2,
    expire_in_seconds=-60,
    status=OrderStatus.PENDING,
    user_id=None,
):
    """
    复刻「用户下单」的副作用：扣库存 + 写 order_deduct 流水 + 建订单和明细。
    expire_in_seconds 为负表示已经过期（默认 -60 秒）。
    """
    from models import Order, OrderItem, StockLog

    order_no = "TIMEOUTTEST" + datetime.now().strftime("%Y%m%d%H%M%S") + _unique()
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
        user_id=user_id or 1,
        total_amount=float(product.price) * quantity,
        status=status,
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
    """同步执行扫描任务，等价于 beat 触发后的任务体执行。"""
    from tasks.cancel_timeout_orders import scan_timeout_orders

    eager = scan_timeout_orders.apply()
    assert eager.successful(), f"scan_timeout_orders 执行失败：{eager.traceback}"
    return eager.result


def _count_refund_logs(session, order_no):
    from models import StockLog

    return (
        session.query(StockLog)
        .filter(StockLog.related_order_no == order_no)
        .filter(StockLog.reason == StockChangeReason.TIMEOUT_CANCEL_REFUND)
        .count()
    )


# ==================== 1. 主链路 ====================
class TestTimeoutCancelHappyPath:
    """人工验收过的这条链路，固化成三条断言：订单状态、库存、流水"""

    def test_timeout_order_cancelled(self, session):
        user = _seed_user(session)
        product = _seed_product(session, stock=119)
        order = _make_order(session, product, quantity=2, expire_in_seconds=-60, user_id=user.id)
        order_no = order.order_no

        result = _run_scan()

        assert result["processed_count"] == 1, f"应处理 1 单，实际 {result}"
        assert result.get("error_count", 0) == 0

        session.rollback()  # 结束读事务，确保下面读到的是任务提交后的最新数据
        from models import Order

        fresh = session.query(Order).filter(Order.order_no == order_no).first()
        assert fresh.status == OrderStatus.CANCELLED, f"订单状态应为 cancelled，实际 {fresh.status}"
        assert fresh.cancel_reason == CancelReason.TIMEOUT, \
            f"取消原因应为 {CancelReason.TIMEOUT}，实际 {fresh.cancel_reason}"

        # 117 → 119
        from models import Product

        fresh_product = session.query(Product).filter(Product.id == product.id).first()
        assert fresh_product.stock == 119, f"库存应回补到 119，实际 {fresh_product.stock}"

        # 回补流水必须落库一条，且 before/after 正确
        from models import StockLog

        logs = (
            session.query(StockLog)
            .filter(StockLog.related_order_no == order_no)
            .filter(StockLog.reason == StockChangeReason.TIMEOUT_CANCEL_REFUND)
            .all()
        )
        assert len(logs) == 1, f"超时回补流水应有 1 条，实际 {len(logs)}"
        assert logs[0].change_qty == 2
        assert logs[0].stock_before == 117
        assert logs[0].stock_after == 119

    def test_traced_success_event(self, session, trace_events):
        """链路执行后必须留下一行结构化追踪，否则线上没法定位"""
        user = _seed_user(session)
        product = _seed_product(session)
        _make_order(session, product, quantity=1, user_id=user.id)

        _run_scan()

        statuses = [event.get("status") for event in trace_events]
        assert "success" in statuses, f"没有 success 追踪事件，实际 {statuses}"
        success = [e for e in trace_events if e.get("status") == "success"][0]
        assert success["task"] == "tasks.scan_timeout_orders"
        assert success["duration_ms"] is not None and success["duration_ms"] >= 0
        assert success["_level"] == "INFO"


# ==================== 2/3. 不该被取消的订单 ====================
class TestOrderNotToBeCancelled:

    def test_expired_but_paid_order_kept(self, session):
        """已付款的订单即使 expire_time 已过也不能被取消，否则被取消的是用户的货"""
        user = _seed_user(session)
        product = _seed_product(session, stock=20)
        initial_stock = 20
        order = _make_order(
            session, product, quantity=1, expire_in_seconds=-600,
            status=OrderStatus.PAID, user_id=user.id,
        )
        order_no = order.order_no
        product_id = product.id

        _run_scan()

        session.rollback()
        from models import Order, Product

        fresh = session.query(Order).filter(Order.order_no == order_no).first()
        assert fresh.status == OrderStatus.PAID
        assert _count_refund_logs(session, order_no) == 0, "已支付订单不该产生回补流水"
        # 库存在下单时已扣 1，这里不能被退回来
        assert session.query(Product).filter(Product.id == product_id).first().stock \
            == initial_stock - 1

    def test_not_expired_pending_order_kept(self, session):
        """还在支付倒计时里的订单不能提前取消"""
        user = _seed_user(session)
        product = _seed_product(session)
        order = _make_order(
            session, product, quantity=1, expire_in_seconds=1800, user_id=user.id,
        )
        order_no = order.order_no

        result = _run_scan()

        session.rollback()  # 结束读事务，确保下面读到的是任务提交后的最新数据
        from models import Order

        fresh = session.query(Order).filter(Order.order_no == order_no).first()
        assert fresh.status == OrderStatus.PENDING, "未超时订单被误取消"
        assert _count_refund_logs(session, order_no) == 0
        assert result["processed_count"] == 0


# ==================== 4. 重复执行幂等 ====================
class TestRepeatRunIdempotent:

    def test_second_run_changes_nothing(self, session):
        """
        beat 每分钟触发一次，任务本身必须幂等：
        第二次跑不能把库存再退一遍，也不能再写一条回补流水。
        """
        user = _seed_user(session)
        product = _seed_product(session, stock=119)
        order = _make_order(session, product, quantity=2, user_id=user.id)
        order_no = order.order_no

        first = _run_scan()
        second = _run_scan()

        assert first["processed_count"] == 1
        assert second["processed_count"] == 0, "第二次执行不该再处理同一单"

        session.rollback()  # 结束读事务，确保下面读到的是任务提交后的最新数据
        from models import Product

        stock = session.query(Product).filter(Product.id == product.id).first().stock
        assert stock == 119, f"库存被重复回补，实际 {stock}"
        assert _count_refund_logs(session, order_no) == 1, "回补流水被重复写入"


# ==================== 5/6. 批量处理与错误隔离 ====================
class TestBatchBehavior:

    def test_multiple_orders_in_one_batch(self, session):
        user = _seed_user(session)
        product = _seed_product(session, stock=100)
        order_nos = [
            _make_order(session, product, quantity=1, user_id=user.id).order_no
            for _ in range(3)
        ]

        result = _run_scan()

        assert result["processed_count"] == 3, f"应处理 3 单，实际 {result}"
        assert result.get("error_count", 0) == 0

        session.rollback()  # 结束读事务，确保下面读到的是任务提交后的最新数据
        from models import Order, Product

        statuses = [
            session.query(Order).filter(Order.order_no == no).first().status
            for no in order_nos
        ]
        assert all(s == OrderStatus.CANCELLED for s in statuses), f"有订单未取消：{statuses}"
        assert session.query(Product).filter(Product.id == product.id).first().stock == 100

    def test_bad_order_does_not_break_batch(self, session):
        """
        一条订单的明细指向不存在的商品会让该单处理失败，
        但任务的设计要求是「记录错误、继续下一单」，其余订单必须照常取消。
        """
        from models import Order, OrderItem

        user = _seed_user(session)
        product = _seed_product(session, stock=50)
        good_order_nos = [
            _make_order(session, product, quantity=1, user_id=user.id).order_no
            for _ in range(2)
        ]
        bad_order = _make_order(session, product, quantity=1, user_id=user.id)
        # 把明细的 product_id 改成不存在的值，制造「商品已消失」的脏数据
        detail = session.query(OrderItem).filter(OrderItem.order_id == bad_order.id).first()
        detail.product_id = 999999999
        session.commit()

        result = _run_scan()

        assert result.get("error_count", 0) >= 1, f"脏数据订单应被记为错误，实际 {result}"
        assert result["processed_count"] == 2, f"好订单应全部处理，实际 {result}"

        session.rollback()  # 结束读事务，确保下面读到的是任务提交后的最新数据
        for no in good_order_nos:
            assert session.query(Order).filter(Order.order_no == no).first().status == OrderStatus.CANCELLED
        # 脏数据订单保持待支付（rollback 后不改状态），等修数据后下一轮再处理
        assert session.query(Order).filter(Order.order_no == bad_order.order_no).first().status \
            == OrderStatus.PENDING

    def test_no_timeout_order_returns_note(self, session):
        """
        本文件共用一个临时库，前面用例可能留下待支付单。
        这里先把所有待支付单的过期时间推到未来，构造「确实没有超时单」的现场。
        """
        from models import Order

        session.query(Order).filter(Order.status == OrderStatus.PENDING).update(
            {Order.expire_time: datetime.now() + timedelta(hours=1)},
            synchronize_session=False,
        )
        session.commit()

        result = _run_scan()
        assert result == {"processed_count": 0, "note": "no_timeout_order"}, f"实际返回 {result}"


# ==================== 7. 手动取消任务 ====================
class TestCancelSingleOrderTask:
    """运营后台手动取消，三个分支都要能走通"""

    def _call(self, order_no, reason=CancelReason.ADMIN):
        from tasks.cancel_timeout_orders import cancel_single_order

        eager = cancel_single_order.apply(args=(order_no, reason))
        assert eager.successful(), f"cancel_single_order 执行失败：{eager.traceback}"
        return eager.result

    def test_cancel_pending_order(self, session):
        user = _seed_user(session)
        product = _seed_product(session)
        order = _make_order(session, product, quantity=1, expire_in_seconds=1800, user_id=user.id)

        result = self._call(order.order_no)

        assert result["success"] is True
        session.rollback()  # 结束读事务，确保下面读到的是任务提交后的最新数据
        from models import Order

        fresh = session.query(Order).filter(Order.order_no == order.order_no).first()
        assert fresh.status == OrderStatus.CANCELLED
        assert fresh.cancel_reason == CancelReason.ADMIN

    def test_refund_failure_rolls_back_without_returning_diagnostics(self, session, monkeypatch, capsys):
        from models import Order
        from tasks import cancel_timeout_orders
        user = _seed_user(session)
        product = _seed_product(session)
        number = _make_order(session, product, quantity=1, expire_in_seconds=1800, user_id=user.id).order_no

        def unavailable(*args, **kwargs):
            raise RuntimeError("synthetic-refund-detail")

        monkeypatch.setattr(cancel_timeout_orders, "_refund_stock", unavailable)
        result = self._call(number)
        assert result["success"] is False
        captured = capsys.readouterr()
        assert "synthetic-refund-detail" not in str(result) + captured.out + captured.err
        session.rollback()
        assert session.query(Order).filter_by(order_no=number).one().status == OrderStatus.PENDING
        assert _count_refund_logs(session, number) == 0

    def test_reject_already_paid_order(self, session):
        user = _seed_user(session)
        product = _seed_product(session)
        order = _make_order(
            session, product, quantity=1, expire_in_seconds=1800,
            status=OrderStatus.PAID, user_id=user.id,
        )

        result = self._call(order.order_no)

        assert result["success"] is False
        assert "不能取消" in result["reason"]

    def test_order_not_found(self, session):
        result = self._call("TIMEOUTTEST_NOT_EXIST_0001")
        assert result["success"] is False
        assert result["reason"] == "订单不存在"


if __name__ == "__main__":
    import sys

    sys.exit(pytest.main([__file__, "-v", "--tb=short"]))
