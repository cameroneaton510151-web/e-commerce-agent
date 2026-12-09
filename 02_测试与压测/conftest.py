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
import sys
from pathlib import Path

import pytest

# ---------------- 路径注入 ----------------
CURRENT_DIR = Path(__file__).resolve().parent
SRC_DIR = CURRENT_DIR.parent / "01_项目源码"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

#: TracedTask 使用的 logger 名（celery/utils/log.py 的 get_logger('celery.trace')）
TRACE_LOGGER_NAME = "celery.trace"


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
