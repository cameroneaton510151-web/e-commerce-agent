# -*- coding: utf-8 -*-
"""
数据库连接
-----------
负责建立数据库连接、提供会话对象。

设计要点（面试可能会问）：
- 用 SQLAlchemy 的 ORM 层，换数据库只改配置里的连接串，业务代码不动
- pool_pre_ping=True：每次取连接前先 ping 一下，避免 MySQL 8 小时空闲断开后报 "MySQL server has gone away"
- 会话用生成器 + finally 保证必定关闭，不泄漏连接
- 每条连接建好就设「锁等待 / 语句执行 / 忙等」上限（apply_connection_guards）

为什么要加连接级上限
--------------------
定时扫描任务会按行加排他锁（SELECT ... FOR UPDATE SKIP LOCKED）。
MySQL 默认 innodb_lock_wait_timeout 是 50 秒，SQLite 默认 5 秒左右，
而 Windows 部署只能用 --pool=solo 单进程池，一旦某行被长事务锁住，
worker 就会在一条 SQL 上干等几十秒；beat 每分钟还在投递新任务，
队列越堆越长，业务静默停摆且没有任何报错。所以把上限压到秒级，
让「等不到锁」尽快变成一个可观测的异常，而不是无声卡死。
具体取值见 config.py 里的 DB_* 配置。
"""

import logging

from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker, declarative_base

from config import (
    DB_BUSY_TIMEOUT_MS,
    DB_LOCK_WAIT_TIMEOUT,
    DB_STATEMENT_TIMEOUT_MS,
    current_db_url,
)

logger = logging.getLogger("db")

# MySQL 每条新连接都要设的会话级上限：变量名 -> 取值
_MYSQL_SESSION_GUARDS = (
    # 行锁等不到就报错，别让 solo 单进程干等（MySQL 默认 50 秒）
    ("innodb_lock_wait_timeout", DB_LOCK_WAIT_TIMEOUT),
    # 元数据锁（DDL 撞上长查询）同样要有上限
    ("lock_wait_timeout", DB_LOCK_WAIT_TIMEOUT),
    # 单条 SELECT 的执行上限，单位毫秒（MySQL 5.7.8+ 支持）
    ("max_execution_time", DB_STATEMENT_TIMEOUT_MS),
)


def _guess_dialect(dbapi_connection):
    """从 DBAPI 连接对象反推方言名，供直接调用 apply_connection_guards 时使用。"""
    module = (type(dbapi_connection).__module__ or "").split(".")[0].lower()
    if module in ("pymysql", "mysqldb", "mysql", "mysqlclient", "mariadb", "pymysqlreplication"):
        return "mysql"
    if "sqlite" in module:
        return "sqlite"
    return ""


def _apply_mysql_guards(dbapi_connection):
    """在会话级别设置 MySQL 的锁等待与语句执行上限，返回实际生效的取值。"""
    applied = {}
    cursor = dbapi_connection.cursor()
    try:
        for var, value in _MYSQL_SESSION_GUARDS:
            try:
                cursor.execute("SET SESSION %s = %d" % (var, int(value)))
                applied[var] = int(value)
            except Exception as exc:  # 老版本 MySQL 没有 max_execution_time
                logger.warning("数据库会话上限设置失败 %s=%s：%s", var, value, exc)
    finally:
        cursor.close()

    # SET SESSION 不是事务性语句，但 pymysql 会在连接上开启隐式事务；
    # 建连阶段没有任何业务写入，这里提交一次让连接回到干净状态。
    commit = getattr(dbapi_connection, "commit", None)
    if callable(commit) and not getattr(dbapi_connection, "autocommit", False):
        try:
            commit()
        except Exception:  # pragma: no cover - 提交失败说明连接已坏，交给上层重连
            logger.debug("数据库会话上限设置后提交失败", exc_info=True)
    return applied


def _apply_sqlite_guards(dbapi_connection):
    """SQLite 用 PRAGMA busy_timeout 设忙等上限，并读回核对。"""
    applied = {}
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("PRAGMA busy_timeout = %d" % int(DB_BUSY_TIMEOUT_MS))
    finally:
        cursor.close()

    # 读回来核对：设置没生效时要立刻暴露，不能等到线上卡住才发现
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("PRAGMA busy_timeout")
        row = cursor.fetchone()
        applied["busy_timeout"] = int(row[0]) if row else None
    finally:
        cursor.close()
    return applied


def apply_connection_guards(dbapi_connection, connection_record=None, dialect=None):
    """给一条新建的 DBAPI 连接设置上限，返回 {变量名: 实际取值}。

    - MySQL：innodb_lock_wait_timeout / lock_wait_timeout / max_execution_time
    - SQLite：busy_timeout（读回核对）

    dialect 不传时按连接对象的模块名推断，方便测试直接拿裸连接调用。
    """
    name = (dialect or _guess_dialect(dbapi_connection) or "").lower()
    if name.startswith(("mysql", "mariadb")):
        return _apply_mysql_guards(dbapi_connection)
    if name.startswith("sqlite"):
        return _apply_sqlite_guards(dbapi_connection)
    # 其他方言（PostgreSQL 等）不在此项目范围内，保持原样
    logger.debug("跳过连接上限设置，未知方言：%s", name or "<unknown>")
    return {}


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


def _on_connect(dbapi_connection, connection_record):
    """engine 的 connect 回调：每条新连接建好就设上限。

    单独抽成具名函数（而不是 lambda）是为了让测试能用
    ``sqlalchemy.event.contains(engine, "connect", db._on_connect)``
    断言「这个保护真的挂在 engine 上」，而不是只测了函数本身。
    """
    return apply_connection_guards(
        dbapi_connection,
        connection_record,
        # 先看连接对象本身（推断最准），推不出来才退回 engine 的方言，
        # 这样别的模块用同一回调给自建 engine 挂保护时也不会设错方言
        dialect=_guess_dialect(dbapi_connection) or engine.dialect.name,
    )


# 每条新连接建好就设上限。用 engine.dialect.name 显式传方言，
# 避免测试里换了库地址却按旧方言设置。
event.listen(engine, "connect", _on_connect)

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
