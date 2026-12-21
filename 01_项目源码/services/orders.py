"""交易、导购和扫描任务共享规则，调用方管理事务。"""
from sqlalchemy import select, update
from sqlalchemy.orm import selectinload

import cache_utils
from constants import CancelReason, OrderStatus, StockChangeReason
from logging_setup import get_logger
from models import Order, Product, StockLog

logger = get_logger(__name__)


def recent_orders(db, user_id, limit, offset=0):
    return (
        db.query(Order)
        .options(selectinload(Order.details))
        .filter(Order.user_id == user_id)
        .order_by(Order.created_at.desc(), Order.id.desc())
        .offset(offset)
        .limit(limit)
        .all()
    )


def claim_order(session, order_id, cancel_reason=CancelReason.TIMEOUT):
    """把订单从「待支付」原子改成「已取消」，抢到返回 True。

    这一步是防重复回补库存的关键：条件里必须带 status=='pending'。
    - 进程 A 先执行 → rowcount=1，A 继续回补库存；
    - 进程 B 后执行 → WHERE 不匹配（status 已是 cancelled）→ rowcount=0，B 跳过。
    整段和回补库存在同一个事务里，commit 一起生效、rollback 一起撤销。

    ``cancel_reason`` 默认是超时未支付；后台人工取消走同一个函数，只换原因，
    这样「扫描任务」和「手动取消任务」抢同一单时也只有一个能把状态改掉。
    """

    result = session.execute(
        update(Order)
        .where(Order.id == order_id, Order.status == OrderStatus.PENDING)
        .values(status=OrderStatus.CANCELLED, cancel_reason=cancel_reason)
        .execution_options(synchronize_session=False)
    )
    return result.rowcount == 1


def refund_stock(session, order_no, detail_list, stock_reason=StockChangeReason.TIMEOUT_CANCEL_REFUND):
    """按订单明细回补库存并写库存流水，返回受影响的商品 id 列表。

    库存用 ``stock = stock + qty`` 的原位加法，不用「先查后写」，
    避免并发下的丢失更新（两个人同时读到 100，都写回 105）。

    ``stock_reason`` 决定库存流水的原因：超时取消记 timeout_cancel_refund，
    后台人工取消记 manual_adjust，方便对账时区分是谁把货还回来的。
    """
    if not detail_list:
        raise ValueError("订单缺少明细，无法回补")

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


def invalidate_product_cache(product_ids):
    """提交后执行，清理失败不改变已完成的交易结果。"""
    for product_id in set(product_ids):
        try:
            if not cache_utils.delete(cache_utils.product_key(product_id)):
                logger.warning("商品缓存失效未确认 product_id=%s", product_id)
        except Exception as exc:
            logger.warning("商品缓存失效失败 product_id=%s error=%s", product_id, type(exc).__name__)
