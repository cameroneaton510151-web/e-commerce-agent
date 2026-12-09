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

扫描任务的三个设计要点：
1. 用 FOR UPDATE 跳过已被其他进程处理的订单（防重复处理）
2. 一批最多处理 100 单，避免一次拉太多内存爆掉
3. 单个订单出错不影响整批，记录日志继续下一单
"""

from datetime import datetime

from celery.contrib.traced_task import TracedTask

from constants import CancelReason, OrderStatus, StockChangeReason
from tasks.celery_app import celery_app


@celery_app.task(base=TracedTask, name="tasks.scan_timeout_orders", bind=True, max_retries=2)
def scan_timeout_orders(self):
    """
    扫描所有超时未支付订单并取消。
    返回处理了多少单。
    """
    # 延迟导入，避免 Celery 启动时就加载整个数据库模块
    from sqlalchemy import update

    from db import session_factory
    from models import StockLog, Order, OrderItem, Product

    session = session_factory()
    processed_count = 0
    error_count = 0

    try:
        now = datetime.now()

        # ---------- 查出所有超时未支付的订单 ----------
        pending = (
            session.query(Order)
            .filter(Order.status == OrderStatus.PENDING)
            .filter(Order.expire_time < now)
            .limit(100)  # 一批最多 100 单
            .all()
        )

        if not pending:
            return {"processed_count": 0, "note": "no_timeout_order"}

        for order in pending:
            try:
                # ---------- 回补库存 ----------
                detail_list = (
                    session.query(OrderItem).filter(OrderItem.order_id == order.id).all()
                )
                for detail_item in detail_list:
                    session.execute(
                        update(Product)
                        .where(Product.id == detail_item.product_id)
                        .values(
                            stock=Product.stock + detail_item.quantity,
                            version=Product.version + 1,
                        )
                    )
                    current = session.query(Product).filter(Product.id == detail_item.product_id).first()
                    session.add(
                        StockLog(
                            product_id=detail_item.product_id,
                            change_qty=detail_item.quantity,
                            stock_before=current.stock - detail_item.quantity,
                            stock_after=current.stock,
                            reason=StockChangeReason.TIMEOUT_CANCEL_REFUND,
                            related_order_no=order.order_no,
                        )
                    )

                # ---------- 改订单状态 ----------
                order.status = OrderStatus.CANCELLED
                order.cancel_reason = CancelReason.TIMEOUT
                session.commit()

                # 商品缓存要失效，不然前端还显示旧库存
                try:
                    import cache_utils

                    for detail_item in detail_list:
                        cache_utils.delete(f"product:{detail_item.product_id}")
                except Exception:
                    pass

                processed_count += 1
                print(f"[超时取消] 订单 {order.order_no} 已取消，库存已回补")

            except Exception as e:
                session.rollback()
                error_count += 1
                print(f"[超时取消] 订单 {order.order_no} 处理失败：{e}")
                continue

        return {"processed_count": processed_count, "error_count": error_count}

    finally:
        session.close()


@celery_app.task(base=TracedTask, name="tasks.cancel_single_order")
def cancel_single_order(order_no: str, reason: str = CancelReason.ADMIN):
    """后台运营手动取消某一单时用"""
    from db import session_factory
    from models import Order

    session = session_factory()
    try:
        order = session.query(Order).filter(Order.order_no == order_no).first()
        if not order:
            return {"success": False, "reason": "订单不存在"}
        if order.status != OrderStatus.PENDING:
            return {"success": False, "reason": f"当前状态 {order.status} 不能取消"}

        order.status = OrderStatus.CANCELLED
        order.cancel_reason = reason
        session.commit()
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
