# -*- coding: utf-8 -*-
"""
测试公共配置
=============
只做两件事，不放业务逻辑：

1. 把 01_项目源码 加进 sys.path，让各测试文件可以直接 import 项目模块；
2. 提供 trace_events 夹具：抓取 TracedTask 输出的结构化 JSON 日志行。

为什么用「抓日志」而不是「读返回值」：
TracedTask 的追踪能力对外表现就是一行 JSON 日志，业务侧靠它做日志采集。
测试必须验证**真正落到日志里的内容**，而不是内部方法返回的字典，
否则改了 logger 调用方式（同级别不同 logger）测试也不会失败。
"""

import json
import logging
import os
import sys
import tempfile
from pathlib import Path

import pytest

# ---------------- 路径注入 ----------------
CURRENT_DIR = Path(__file__).resolve().parent
SRC_DIR = CURRENT_DIR.parent / "01_项目源码"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

# ---------------- 单元测试的数据库后钉死 ----------------
# 必须在这里钉，而不是在各测试文件自己的顶部：pytest 是「先导入全部测试模块，
# 再逐个执行」，所以只要有一个模块（比如 import main 的那种）先跑起来，
# config 就已经按默认值读完环境变量、db.engine 也建好了，后导入的文件再
# setdefault 完全无效——现象就是「单独跑 test_auth_bff 全过，整包跑却报
# sqlalchemy Can't connect to MySQL」。conftest 是最早被导入的文件，
# 在这里设环境变量才能保证一致性。
from isolated_db import local_redis_url

_TEST_ROOT = tempfile.TemporaryDirectory(prefix="shop-pytest-")
_tmp = Path(_TEST_ROOT.name)
os.environ.update(
    SHOP_IGNORE_DOTENV="1", DB_BACKEND="sqlite", SQLITE_PATH=str(_tmp / "db.sqlite"),
    DB_URL="", REDIS_URL=local_redis_url(os.getenv("TEST_REDIS_URL")), REDIS_REQUIRED="false",
    AUTH_ENABLED="false", AUTH_DEMO_LOGIN_ENABLED="false", AUTH_SECRET="",
    LLM_API_KEY="", LANGCHAIN_TRACING_V2="false", LOG_TO_FILE="false", LOG_DIR=str(_tmp),
    SCAN_STATE_DIR=str(_tmp), PRODUCT_CACHE_PREFIX=f"test:{_tmp.name}:product:",
    RAG_INDEX_PATH=str(_tmp / "products.json"), SCAN_LOCK_NAME=f"test:{_tmp.name}:scan",
    CELERY_BEAT_NAMESPACE=f"test:{_tmp.name}:beat",
)

TRACE_LOGGER_NAME = "celery.trace"


# ---------------- Windows 下的 pytest 临时目录 ----------------
# pytest 会给「当前」临时目录建一个 <名字>current 的符号链接，方便人肉找最新的
# 一次运行产物。Windows 普通进程没有创建/删除符号链接的权限，于是：
#   1) 创建链接时被静默忽略（pytest 自己 try/except 了，看不出问题）；
#   2) 但一旦链接真的存在（第一次以管理员权限跑过，或历史遗留），后面每次
#      清理都会抛 PermissionError: [WinError 5]，直接表现为用例 setup ERROR
#      ——看起来像测试挂了，实际是被临时目录绊住。
# 处理办法：把建链接的函数换成空实现（只影响「最新一次运行」这个便利功能，
# 不影响任何用例语义）；同时 pytest.ini 用 --basetemp 固定临时目录，
# 避免落到 %TEMP%\pytest-of-<用户>\ 那种带全局清理的 numbered 目录里。
try:  # pragma: no cover - 纯环境适配
    import _pytest.pathlib as _pytest_pathlib

    def _noop_force_symlink(*args, **kwargs):
        return None

    _pytest_pathlib._force_symlink = _noop_force_symlink
except Exception:  # pytest 内部结构变化时不影响测试本身
    pass


class _TraceLogCollector(logging.Handler):
    """把 celery.trace 的 JSON 日志行收集成字典列表。"""

    def __init__(self):
        super().__init__()
        self.events = []

    def emit(self, record):
        try:
            payload = json.loads(record.getMessage())
        except Exception:
            payload = {"_unparsable": record.getMessage()}
        payload["_level"] = record.levelname
        self.events.append(payload)


@pytest.fixture
def trace_events():
    """
    用法：
        def test_xxx(trace_events):
            ... 触发任务 ...
            assert trace_events[0]["status"] == "success"

    夹具退出时自动摘掉 handler，不会影响后续用例。
    """
    logger = logging.getLogger(TRACE_LOGGER_NAME)
    collector = _TraceLogCollector()
    old_level = logger.level
    old_propagate = logger.propagate
    # Celery 默认把该 logger 的有效级别继承成 INFO，这里放开到 DEBUG
    # 保证 start / success 这类 info 级事件一定能被收集到。
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    logger.addHandler(collector)
    try:
        yield collector.events
    finally:
        logger.removeHandler(collector)
        logger.setLevel(old_level)
        logger.propagate = old_propagate
