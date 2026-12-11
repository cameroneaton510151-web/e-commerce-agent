# -*- coding: utf-8 -*-
"""
超时取消订单 —— Celery 任务
============================
业务场景：用户下单后 30 分钟内不付款，订单要自动取消、库存要退回去。
不然商品被"锁定"在未支付订单里，别人买不到，等于虚假占用。

两种实现方式，为什么选扫描而不是延迟任务：
- 方案A（延迟任务）：下单时发一个 countdown=1800 的任务，30 分钟后执行。
  问题：Redis 里堆几千个延迟任务，服务重启就丢了，订单永远不取消。
- 方案B（定时扫描）★本项目采用：每分钟扫一次"状态=待支付 且 过期时间<现在"的订单。
  好处：服务重启不影响，漏掉的下一分钟会补上，逻辑更健壮。

扫描任务的保护措施（2026-12 补齐，逐条都有测试兜底）
--------------------------------------------------
1. **订单级原子抢占**（_claim_order）：取消动作本身就是一条带条件的 UPDATE
   ``WHERE id=? AND status='pending'``，谁把 rowcount 改成 1 谁才去回补库存。
   多个 worker / 多个进程同时扫到同一单时，只有一个能抢到，库存不会被回补两遍。
   MySQL 下查询还会带 ``FOR UPDATE SKIP LOCKED``，被别的 worker 锁住的行直接跳过，
   不会互相等待。
2. **连接级等待上限**（db.apply_connection_guards）：innodb_lock_wait_timeout=5s、
   max_execution_time=15s、SQLite busy_timeout=5s。等不到锁就尽快报错，
   不让 solo 单进程干等 MySQL 默认的 50 秒。
3. **跨进程互斥：Redis 分布式锁**（cache_utils.try_lock_owned，SET NX EX + token 校验）：
   抢不到锁 → 本轮直接跳过，返回 note=lock_held，beat 每分钟投递也不会在队列里堆积。
   早期只有「运行标记文件」判互斥，而「读标记 → 判心跳 → 写标记」三步不原子，
   两个 worker 同时进来会双双开跑，互斥是假的；现在互斥只认这把锁。
4. **单轮预算 + 运行标记 + 卡死证据**（tasks.scan_guard），标记仅作可观测信息：
   - 抢到锁但上一轮心跳仍新鲜 → 保守让路（note=marker_fresh）并留证据；
   - 上一轮心跳停了很久 → 判定卡死，把旧标记整段写成证据再接管；
   - 本轮超过 45 秒预算 → 不再开始新的订单，落一条 event=scan.budget_exceeded；
   - 锁被续期失败 / 被别人取走 → 立即中止，落一条 event=scan.lock_lost。
5. 一批最多 100 单，避免一次拉太多内存爆掉；单个订单出错不影响整批。
6. **手动取消与扫描任务同口径**（cancel_single_order 复用 _claim_order + _refund_stock）：
   运营手动取消也必须回补库存，且并发下只回补一次。旧实现只改状态不回补库存，
   而扫描任务只捞 pending 单，那单的库存就永久丢了。

注意：Windows 上 Celery 只能用 --pool=solo，solo 池不实现硬超时中断，
所以不要把 task_time_limit / soft_time_limit 当成兜底手段，理由见
04_文档\\Celery二开说明.md「定时扫描链路的并发与超时保护」。
"""

from datetime import datetime

from celery.contrib.traced_task import TracedTask
from sqlalchemy import select, update

from constants import CancelReason, OrderStatus, StockChangeReason
from tasks.celery_app import celery_app

#: 一轮最多处理多少单
SCAN_BATCH_SIZE = 100


def _supports_skip_locked(session):
    """当前数据库是否支持 FOR UPDATE SKIP LOCKED（只有 MySQL / MariaDB 支持）。

    SQLite 没有行锁，传 with_for_update 也只会被方言忽略，这里显式判断，
    避免在 SQLite 上生成无意义的 SQL 让测试读起来困惑。
    """
    try:
        bind = session.get_bind()
    except Exception:  # pragma: no cover - 拿不到绑定就当不支持
        return False
    return getattr(bind.dialect, "name", "") in ("mysql", "mariadb")


def _pending_query(session, now, limit=SCAN_BATCH_SIZE):
    """查本轮要处理的超时订单。

    MySQL 下带 FOR UPDATE SKIP LOCKED：
    - FOR UPDATE：把选中的行锁住，别的事务改不动，也不会有别人插进来；
    - SKIP LOCKED：别的 worker 已经锁住的行直接跳过，本轮不处理，
      避免两个进程互相等锁（这才是注释里一直声称、但以前根本没实现的那一步）。
    被跳过的那几单下一分钟还会被扫到（要么已被别人取消、要么继续等下一轮）。
    """
    from models import Order

    query = (
        session.query(Order)
        .filter(Order.status == OrderStatus.PENDING)
        .filter(Order.expire_time < now)
        .order_by(Order.expire_time)
        .limit(limit)
    )
    if _supports_skip_locked(session):
        query = query.with_for_update(skip_locked=True)
    return query


def _claim_order(session, order_id, cancel_reason=CancelReason.TIMEOUT):
    """把订单从「待支付」原子改成「已取消」，抢到返回 True。

    这一步是防重复回补库存的关键：条件里必须带 status=='pending'。
    - 进程 A 先执行 → rowcount=1，A 继续回补库存；
    - 进程 B 后执行 → WHERE 不匹配（status 已是 cancelled）→ rowcount=0，B 跳过。
    整段和回补库存在同一个事务里，commit 一起生效、rollback 一起撤销。

    ``cancel_reason`` 默认是超时未支付；后台人工取消走同一个函数，只换原因，
    这样「扫描任务」和「手动取消任务」抢同一单时也只有一个能把状态改掉。
    """
    from models import Order

    result = session.execute(
        update(Order)
        .where(Order.id == order_id, Order.status == OrderStatus.PENDING)
        .values(status=OrderStatus.CANCELLED, cancel_reason=cancel_reason)
        .execution_options(synchronize_session=False)
    )
    return result.rowcount == 1


def _refund_stock(session, order_no, detail_list, stock_reason=StockChangeReason.TIMEOUT_CANCEL_REFUND):
    """按订单明细回补库存并写库存流水，返回受影响的商品 id 列表。

    库存用 ``stock = stock + qty`` 的原位加法，不用「先查后写」，
    避免并发下的丢失更新（两个人同时读到 100，都写回 105）。

    ``stock_reason`` 决定库存流水的原因：超时取消记 timeout_cancel_refund，
    后台人工取消记 manual_adjust，方便对账时区分是谁把货还回来的。
    """
    from models import Product, StockLog

    product_ids = []
    for detail_item in detail_list:
        product_id = detail_item.product_id
        quantity = detail_item.quantity
        session.execute(
            update(Product)
            .where(Product.id == product_id)
            .values(stock=Product.stock + quantity, version=Product.version + 1)
            .execution_options(synchronize_session=False)
        )
        # 只查列不查对象：session 里可能缓着旧对象，查列拿到的一定是加完后的值
        row = session.execute(
            select(Product.stock).where(Product.id == product_id)
        ).first()
        if row is None:
            # 商品被删了：抛出异常让整单回滚，别留下「订单已取消、库存没回补」的烂账
            raise ValueError("商品 %s 已不存在，订单 %s 无法回补库存" % (product_id, order_no))
        stock_after = int(row[0])
        session.add(
            StockLog(
                product_id=product_id,
                change_qty=quantity,
                stock_before=stock_after - quantity,
                stock_after=stock_after,
                reason=stock_reason,
                related_order_no=order_no,
            )
        )
        product_ids.append(product_id)
    return product_ids


def _invalidate_product_cache(product_ids):
    """商品缓存失效，不然前端还显示旧库存。缓存不可用时不能影响业务。"""
    try:
        import cache_utils

        for product_id in product_ids:
            cache_utils.delete("product:%s" % (product_id,))
    except Exception:  # pragma: no cover - 缓存是加速项，挂了也要能取消订单
        pass


@celery_app.task(base=TracedTask, name="tasks.scan_timeout_orders", bind=True, max_retries=2)
def scan_timeout_orders(self):
    """
    扫描所有超时未支付订单并取消。
    返回 {processed_count, error_count, skipped_count, duration_ms}。

    返回值的约定（改了会影响调用方与测试，别随意动）：
    - 本轮没有超时订单：{"processed_count": 0, "note": "no_timeout_order"}
    - 拿不到锁 / 标记显示上一轮还在跑：
      {"processed_count": 0, "note": "lock_held"|"marker_fresh", "overlap": True, ...}
    - 本轮超预算 / 丢锁中止：额外带 "aborted": True, "note": "budget_exceeded"|"lock_lost"
    """
    # 延迟导入，避免 Celery 启动时就加载整个数据库模块
    from db import session_factory
    from models import OrderItem
    from tasks.scan_guard import ScanRunGuard

    guard = ScanRunGuard(task_id=getattr(getattr(self, "request", None), "id", None))
    gate = guard.start()
    if gate.overlap:
        # 拿不到锁（或标记显示上一轮还在跑），本轮直接让路：
        # 既不抢它的订单，也不往队列里再压一层
        return {
            "processed_count": 0,
            "note": gate.skip_reason or "previous_scan_running",
            "overlap": True,
            "skip_reason": gate.skip_reason,
            "lock_backend": gate.lock_backend,
            "previous_run_id": (gate.previous or {}).get("run_id"),
        }

    session = None
    processed_count = 0
    error_count = 0
    skipped_count = 0
    completed = False

    try:
        # 取连接放在 try 内：session_factory() 自己也可能抛（连接池耗尽等），
        # 放在 try 外面会让 finally 里的 guard.stop() 不执行，锁要白挂到 TTL 到期。
        session = session_factory()
        now = datetime.now()

        # ---------- 查出本轮要处理的超时订单（MySQL：FOR UPDATE SKIP LOCKED）----------
        pending = _pending_query(session, now).all()

        if not pending:
            completed = True
            # 注意：这一支的返回值是与既有调用方约定好的契约，不要顺手加字段
            # （test_cancel_timeout_e2e / test_scan_timeout_protection 都在钉它）
            return {"processed_count": 0, "note": "no_timeout_order"}

        guard.heartbeat(stage="scanning", processed=0, error_count=0, skipped=0)

        for order in pending:
            # 每单开始前检查预算：超时就不再往队列外多占时间，绝不跨 beat 周期
            if guard.should_abort():
                break

            order_id = order.id
            order_no = order.order_no
            guard.heartbeat(stage="processing", order_no=order_no)

            try:
                # ---------- 先原子抢占，抢不到说明别人处理过了 ----------
                if not _claim_order(session, order_id):
                    session.rollback()
                    skipped_count += 1
                    print(f"[超时取消] 订单 {order_no} 已被其他进程处理，跳过")
                    guard.heartbeat(
                        stage="skipped", order_no=order_no,
                        processed=processed_count, error_count=error_count,
                        skipped=skipped_count,
                    )
                    continue

                # ---------- 回补库存 + 写流水 ----------
                detail_list = (
                    session.query(OrderItem)
                    .filter(OrderItem.order_id == order_id)
                    .all()
                )
                product_ids = _refund_stock(session, order_no, detail_list)

                # ---------- 订单状态改动与库存回补一起提交 ----------
                session.commit()

                _invalidate_product_cache(product_ids)

                processed_count += 1
                print(f"[超时取消] 订单 {order_no} 已取消，库存已回补")
                guard.heartbeat(
                    stage="committed", order_no=order_no,
                    processed=processed_count, error_count=error_count,
                    skipped=skipped_count,
                )

            except Exception as e:
                session.rollback()
                error_count += 1
                print(f"[超时取消] 订单 {order_no} 处理失败：{e}")
                # 记进运行标记，「最近一次异常」才能被 HTTP 接口读到
                guard.record_error(e, order_no=order_no)
                guard.heartbeat(
                    stage="failed", order_no=order_no,
                    processed=processed_count, error_count=error_count,
                    skipped=skipped_count,
                )
                continue

        result = {
            "processed_count": processed_count,
            "error_count": error_count,
            "skipped_count": skipped_count,
            "duration_ms": int(round(guard.elapsed_seconds * 1000)),
            "lock_backend": gate.lock_backend,
        }
        if guard.abort_reason:
            result["aborted"] = True
            result["note"] = guard.abort_reason
        completed = True
        return result

    finally:
        if session is not None:
            session.close()
        # completed=False 表示这轮是异常退出的：标记里要能区分「跑完了」和「崩了」，
        # 否则状态接口会把一次异常退出误读成「上一轮正常结束」。
        guard.stop(
            processed=processed_count, error_count=error_count,
            skipped=skipped_count, completed=completed,
        )


@celery_app.task(base=TracedTask, name="tasks.cancel_single_order")
def cancel_single_order(order_no: str, reason: str = CancelReason.ADMIN):
    """后台运营手动取消某一单时用。

    这里必须和扫描任务共用同一套「抢占 + 回补库存」，不能只改状态：
    以前这段只把 status 改成 cancelled、不回补库存，而扫描任务只捞 pending 单，
    于是「运营先取消、扫描后扫到」时这单的库存**永远不会回补**——商品被永久占用，
    正是这条链路本来要解决的「虚假占用」。而且当时是「先查后改」，与扫描任务并发时
    双方都能通过状态校验，谁改成功不确定。

    现在：先条件抢占（谁把 pending 改成 cancelled 谁负责回补），再回补库存，
    状态与库存同一个事务提交；抢不到说明别人已经处理，直接返回失败、不做第二次回补。
    """
    from db import session_factory
    from models import Order, OrderItem

    session = session_factory()
    try:
        order = session.query(Order).filter(Order.order_no == order_no).first()
        if not order:
            return {"success": False, "reason": "订单不存在"}
        if order.status != OrderStatus.PENDING:
            return {"success": False, "reason": f"当前状态 {order.status} 不能取消"}

        order_id = order.id

        # ---------- 原子抢占：并发下手动取消与扫描任务只有一个能成 ----------
        if not _claim_order(session, order_id, cancel_reason=reason):
            session.rollback()
            return {"success": False, "reason": "订单已被其他进程处理"}

        # ---------- 回补库存并入账 ----------
        detail_list = session.query(OrderItem).filter(OrderItem.order_id == order_id).all()
        try:
            product_ids = _refund_stock(
                session,
                order_no,
                detail_list,
                stock_reason=StockChangeReason.MANUAL_ADJUST,
            )
        except Exception as e:
            session.rollback()
            return {"success": False, "reason": f"回补库存失败：{e}"}

        session.commit()
        _invalidate_product_cache(product_ids)
        return {"success": True, "order_no": order_no}
    finally:
        session.close()


@celery_app.task(base=TracedTask, name="tasks.stats_today")
def stats_today():
    """每天跑一次的统计任务，看看今天卖了多少"""
    from datetime import date, timedelta

    from sqlalchemy import func

    from db import session_factory
    from models import Order

    session = session_factory()
    try:
        today_midnight = datetime.combine(date.today(), datetime.min.time())

        today_order_count = (
            session.query(func.count(Order.id))
            .filter(Order.created_at >= today_midnight)
            .scalar()
        )
        today_paid = (
            session.query(func.count(Order.id))
            .filter(Order.created_at >= today_midnight, Order.status == OrderStatus.PAID)
            .scalar()
        )
        today_revenue = (
            session.query(func.coalesce(func.sum(Order.total_amount), 0))
            .filter(Order.created_at >= today_midnight, Order.status == OrderStatus.PAID)
            .scalar()
        )

        return {
            "date": str(date.today()),
            "order_count": today_order_count,
            "paid": today_paid,
            "revenue": float(today_revenue),
            "pay_conversion_rate": round(today_paid / today_order_count * 100, 1) if today_order_count else 0,
        }
    finally:
        session.close()
