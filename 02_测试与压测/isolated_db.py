"""测试只连接显式指定的本机服务，仅删除自己创建的随机数据库。"""
import uuid
from contextlib import contextmanager
from urllib.parse import urlsplit

from sqlalchemy import create_engine
from sqlalchemy.engine import make_url


def local_redis_url(value):
    if not value:
        return ""
    parsed = urlsplit(value)
    if parsed.scheme != "redis" or parsed.hostname not in ("localhost", "127.0.0.1", "::1"):
        raise ValueError("回归仅允许独立的本机 Redis")
    if (parsed.query or parsed.fragment or not parsed.port
            or not parsed.path.startswith("/") or not parsed.path[1:].isdecimal()):
        raise ValueError("请指定测试 Redis 的端口和数字库号，不支持额外连接参数")
    return value


def local_mysql_url(base):
    if not base:
        raise ValueError("MySQL 回归需要 TEST_MYSQL_URL 指向独立本机测试实例")
    url = make_url(base)
    if url.drivername != "mysql+pymysql" or url.host not in ("localhost", "127.0.0.1", "::1"):
        raise ValueError("回归只支持本机 mysql+pymysql 测试连接")
    if set(url.query) - {"charset"}:
        raise ValueError("测试连接只接受 charset 选项")
    return url


@contextmanager
def temporary_mysql(base):
    url = local_mysql_url(base)
    database = "shop_test_" + uuid.uuid4().hex
    engine = create_engine(url.set(database=""), isolation_level="AUTOCOMMIT")
    try:
        with engine.connect() as conn:
            conn.exec_driver_sql(f"CREATE DATABASE {database} CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci")
        try:
            yield url.set(database=database).render_as_string(hide_password=False)
        finally:
            with engine.connect() as conn:
                conn.exec_driver_sql(f"DROP DATABASE {database}")
    finally:
        engine.dispose()
