# -*- coding: utf-8 -*-
"""
数据表定义
-----------
7 张表：用户 / 商品 / 购物车 / 订单 / 订单明细 / 幂等键 / 库存流水

命名规则：类名、属性名、表名、列名、索引名一律英文（换库、迁移、接 BI 工具都不会踩坑）；
代码注释和 comment 用中文，方便阅读。
状态值和原因值不在表里写死字符串，统一从 constants 模块取。
"""

from datetime import datetime

from sqlalchemy import (
    BigInteger,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from db import Base
from constants import IdempotencyStatus, OrderStatus

# SQLite 只对 INTEGER PRIMARY KEY 做自增，直接写 BigInteger 自增会失败
# （报 NOT NULL constraint failed: xxx.id）。用 with_variant 在 SQLite 下退化成 INTEGER，
# MySQL 上仍然是 BIGINT，一套模型两边都能自动建表。
BigIntPK = BigInteger().with_variant(Integer, "sqlite")


# ==================== 用户 ====================
class User(Base):
    __tablename__ = "user"

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(String(50), unique=True, nullable=False, comment="登录名")
    nickname: Mapped[str] = mapped_column(String(50), default="", comment="显示名")
    phone: Mapped[str] = mapped_column(String(20), default="", comment="联系方式")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)


# ==================== 商品 ====================
class Product(Base):
    __tablename__ = "product"

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    product_code: Mapped[str] = mapped_column(String(50), unique=True, nullable=False)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    category: Mapped[str] = mapped_column(String(50), index=True, comment="如：耳机/手机/键盘")
    price: Mapped[float] = mapped_column(Numeric(10, 2), nullable=False, index=True)
    stock: Mapped[int] = mapped_column(Integer, default=0, nullable=False, comment="可售库存")
    selling_points: Mapped[str] = mapped_column(Text, default="", comment="用于 RAG 检索的文本")
    brand: Mapped[str] = mapped_column(String(50), default="", index=True)
    is_on_sale: Mapped[int] = mapped_column(Integer, default=1, comment="1 在售 0 下架")
    version: Mapped[int] = mapped_column(Integer, default=0, comment="乐观锁版本号")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)

    # 价格 + 类目的联合索引：RAG 做结构化过滤时会用到
    __table_args__ = (Index("idx_category_price", "category", "price"),)


# ==================== 购物车 ====================
class CartItem(Base):
    __tablename__ = "cart_item"

    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("user.id"), primary_key=True
    )
    product_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("product.id"), primary_key=True
    )
    quantity: Mapped[int] = mapped_column(Integer, default=1)
    added_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)

    # 同一个用户同一个商品只有一条记录（加购是累加数量，不是新增行）
    __table_args__ = (UniqueConstraint("user_id", "product_id", name="uk_cart_user_product"),)


# ==================== 订单 ====================
class Order(Base):
    __tablename__ = "order"
    __table_args__ = (
        Index("ix_order_status_expiry", "status", "expire_time", "id"),
        Index("ix_order_user_created", "user_id", "created_at", "id"),
    )

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    order_no: Mapped[str] = mapped_column(String(40), unique=True, nullable=False, index=True)
    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("user.id"), index=True)
    total_amount: Mapped[float] = mapped_column(Numeric(10, 2), nullable=False)
    status: Mapped[str] = mapped_column(
        String(20),
        default=OrderStatus.PENDING,
        index=True,
        comment="pending / paid / cancelled / completed，取值见 constants.OrderStatus",
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now, index=True)
    expire_time: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, comment="超过这个时间未支付，定时任务会取消它"
    )
    paid_at: Mapped[datetime] = mapped_column(DateTime, nullable=True)
    cancel_reason: Mapped[str] = mapped_column(String(100), default="")

    details: Mapped[list["OrderItem"]] = relationship(
        back_populates="order", cascade="all, delete-orphan", order_by="OrderItem.id"
    )


# ==================== 订单明细 ====================
class OrderItem(Base):
    __tablename__ = "order_item"

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    order_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("order.id"), index=True)
    product_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("product.id"))
    product_title: Mapped[str] = mapped_column(String(200), comment="下单时的快照，商品改名不影响历史订单")
    unit_price: Mapped[float] = mapped_column(Numeric(10, 2))
    quantity: Mapped[int] = mapped_column(Integer)

    order: Mapped["Order"] = relationship(back_populates="details")


# ==================== 幂等键 ====================
class IdempotencyKey(Base):
    """
    防重复下单的核心表。
    客户端每次下单带一个 request_id（前端生成 UUID）。
    同一个用户 + 同一个 request_id 在数据库里只能有一条，
    重复提交时唯一索引冲突，我们就返回第一次生成的订单。
    """

    __tablename__ = "idempotency_key"

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigInteger, index=True)
    request_id: Mapped[str] = mapped_column(String(64), nullable=False)
    order_no: Mapped[str] = mapped_column(String(40), default="")
    status: Mapped[str] = mapped_column(
        String(20), default=IdempotencyStatus.PROCESSING, comment="processing / done"
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)

    # ★ 关键：唯一索引，重复请求在数据库层面直接拦掉
    __table_args__ = (UniqueConstraint("user_id", "request_id", name="uk_idem_user_request"),)


# ==================== 库存流水 ====================
class StockLog(Base):
    """记录每一次库存变动，用于排查超卖问题和审计"""

    __tablename__ = "stock_log"

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    product_id: Mapped[int] = mapped_column(BigInteger, index=True)
    change_qty: Mapped[int] = mapped_column(Integer, comment="扣减为负，补货为正")
    stock_before: Mapped[int] = mapped_column(Integer)
    stock_after: Mapped[int] = mapped_column(Integer)
    reason: Mapped[str] = mapped_column(String(50), comment="order_deduct / user_cancel_refund / timeout_cancel_refund / manual_adjust")
    related_order_no: Mapped[str] = mapped_column(String(40), default="", index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)
