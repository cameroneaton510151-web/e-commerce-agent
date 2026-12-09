# -*- coding: utf-8 -*-
"""
日志初始化
===========
改造前的问题：全项目没有一个 ``logging`` 调用，出错只有 ``print`` 打到控制台，
一旦关掉窗口，现场就没了；线上排障只能靠复现，不能靠日志回溯。

这里做最小但够用的一套：

- **控制台 + 文件双输出**：控制台保留，文件按大小滚动（10MB × 5 份），
  默认落在 ``项目根/logs/app.log``；
- **UTF-8 编码**：Windows 上默认 GBK，中文日志会乱码，这里显式指定；
- **幂等**：重复调用只生效一次，不会重复挂 handler、不会重复写行；
- **uvicorn 访问日志一并落盘**：否则「接口被谁调过」这条线还是断的；
- **失败不致命**：日志目录建不出来时退回控制台，绝不因为日志把服务搞挂。

用法：
    from logging_setup import get_logger
    logger = get_logger(__name__)
    logger.info("下单成功 order_no=%s", order_no)
"""

import logging
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

import config

_LOG_FORMAT = "%(asctime)s | %(levelname)-7s | %(name)-24s | %(message)s"
_DATE_FORMAT = "%Y-%m-%d %H:%M:%S"

#: 记录「已初始化」，防止热重载 / 测试反复 import 时重复挂 handler
_configured = False

#: 需要额外接管文件输出的第三方 logger（uvicorn 自己配了 handler 且 propagate=False）
_UVICORN_LOGGERS = ("uvicorn", "uvicorn.error", "uvicorn.access")


def _build_file_handler() -> logging.Handler:
    """滚动文件 handler；目录建不出来时返回 None（调用方负责兜底）。"""
    log_dir = Path(config.LOG_DIR)
    log_dir.mkdir(parents=True, exist_ok=True)

    handler = RotatingFileHandler(
        filename=str(log_dir / "app.log"),
        maxBytes=config.LOG_MAX_BYTES,
        backupCount=config.LOG_BACKUP_COUNT,
        encoding="utf-8",  # Windows 默认 GBK，中文会乱码
        delay=True,       # 第一次真正写日志时才建文件，避免空跑也生成空文件
    )
    handler.setFormatter(logging.Formatter(_LOG_FORMAT, _DATE_FORMAT))
    return handler


def setup_logging(force: bool = False) -> logging.Logger:
    """初始化根日志。重复调用无副作用，返回项目主 logger。"""
    global _configured
    logger = logging.getLogger("ecommerce")
    if _configured and not force:
        return logger

    level_name = str(config.LOG_LEVEL or "INFO").upper()
    level = getattr(logging, level_name, logging.INFO)
    formatter = logging.Formatter(_LOG_FORMAT, _DATE_FORMAT)

    root = logging.getLogger()
    root.setLevel(level)

    # 控制台输出：只在没有同类 handler 时添加，避免测试/热重载重复输出
    has_console = any(
        isinstance(h, logging.StreamHandler) and not isinstance(h, RotatingFileHandler)
        for h in root.handlers
    )
    if not has_console:
        console = logging.StreamHandler(stream=sys.stdout)
        console.setFormatter(formatter)
        root.addHandler(console)

    file_handler = None
    if config.LOG_TO_FILE:
        try:
            file_handler = _build_file_handler()
            root.addHandler(file_handler)
        except Exception as exc:  # 磁盘只读、权限不足等：降级为只打控制台
            root.warning("日志文件初始化失败，已降级为仅控制台输出：%s", exc)

    # uvicorn 的三个 logger 默认 propagate=False 且自带 handler，
    # 不单独挂一份的话，访问日志永远不会进 app.log。
    for name in _UVICORN_LOGGERS:
        if file_handler is None:
            break
        uv_logger = logging.getLogger(name)
        uv_logger.setLevel(level)
        if not any(isinstance(h, RotatingFileHandler) for h in uv_logger.handlers):
            uv_logger.addHandler(file_handler)

    _configured = True
    logger.debug("日志初始化完成：level=%s file=%s dir=%s",
                 level_name, config.LOG_TO_FILE, config.LOG_DIR)
    return logger


def get_logger(name: str = "ecommerce") -> logging.Logger:
    """取 logger；顺带保证日志系统已初始化（模块被单独引用时也不会漏配）。"""
    if not _configured:
        setup_logging()
    return logging.getLogger(name)
