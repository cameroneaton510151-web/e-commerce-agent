# -*- coding: utf-8 -*-
"""
业务枚举常量
-------------
所有落库的状态值、原因值统一在这里定义，全部用英文小写。

为什么单独抽一层：
1. 状态值散落在接口、定时任务、统计里，写字符串容易一处改一处漏
   （之前就出现过「待支付」和 paid 混用，导致取消接口判断不进去）
2. 数据库里的值必须是稳定标识，不能随手改；用常量约束命名
3. 前端/报表要做聚合时，英文值不用处理编码差异
"""


class OrderStatus:
    """订单状态"""

    PENDING = "pending"      # 待支付
    PAID = "paid"            # 已支付
    CANCELLED = "cancelled"  # 已取消
    COMPLETED = "completed"  # 已完成（确认收货后）


class IdempotencyStatus:
    """幂等键处理状态"""

    PROCESSING = "processing"  # 已抢占，业务未走完
    DONE = "done"              # 业务已完成，可直接返回历史订单


class StockChangeReason:
    """库存流水变动原因"""

    ORDER_DEDUCT = "order_deduct"                  # 下单扣减
    USER_CANCEL_REFUND = "user_cancel_refund"      # 用户取消回补
    TIMEOUT_CANCEL_REFUND = "timeout_cancel_refund"  # 超时取消回补
    MANUAL_ADJUST = "manual_adjust"                # 手工调整


class CancelReason:
    """订单取消原因"""

    USER = "user_cancelled"      # 用户主动取消
    TIMEOUT = "timeout_unpaid"   # 超时未支付
    ADMIN = "manual_by_admin"    # 后台人工取消


# 健康检查里各组件状态，供前端/监控程序做机器判断
class ComponentStatus:
    OK = "ok"
    ERROR = "error"
    DEGRADED = "degraded"
    UNKNOWN = "unknown"
