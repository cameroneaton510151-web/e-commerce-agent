# -*- coding: utf-8 -*-
"""
数据库连接
-----------
负责建立数据库连接、提供会话对象。

设计要点（面试可能会问）：
- 用 SQLAlchemy 的 ORM 层，换数据库只改配置里的连接串，业务代码不动
- pool_pre_ping=True：每次取连接前先 ping 一下，避免 MySQL 8 小时空闲断开后报 "MySQL server has gone away"
- 会话用生成器 + finally 保证必定关闭，不泄漏连接
"""

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker, declarative_base

from config import current_db_url

# 数据库地址如果是 SQLite，需要额外参数
conn_params = {"future": True, "echo": False}

if current_db_url.startswith("sqlite"):
    conn_params["connect_args"] = {"check_same_thread": False}
else:
    # MySQL 连接池配置
    conn_params.update(
        {
            "pool_pre_ping": True,   # 取连接前先探活
            "pool_size": 5,          # 常驻连接数（8G 内存不要开大）
            "max_overflow": 10,      # 高峰期最多再临时借 10 个
            "pool_recycle": 3600,    # 1 小时回收一次，避免被 MySQL 主动断开
        }
    )

engine = create_engine(current_db_url, **conn_params)

# 会话工厂：autocommit=False 表示手动控制提交，这样才能用事务保证库存扣减的原子性
session_factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)

# 所有数据表模型的基类
Base = declarative_base()


def get_db():
    """
    FastAPI 依赖注入用的会话生成器。
    用法：在接口函数参数里写 db = Depends(获取数据库会话)
    """
    session = session_factory()
    try:
        yield session
    finally:
        session.close()


def create_tables():
    """根据模型定义自动建表（开发阶段用，生产应该用 Alembic 迁移）"""
    import models  # noqa: F401  必须导入才会注册到基类

    Base.metadata.create_all(bind=engine)
