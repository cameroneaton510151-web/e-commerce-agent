# -*- coding: utf-8 -*-
"""
主程序 —— FastAPI 应用入口
============================
启动命令（在项目文件夹里，先激活虚拟环境）：
    uvicorn main:app --host 127.0.0.1 --port 8000 --reload

启动后打开浏览器访问 http://127.0.0.1:8000/docs 就能看到自动生成的接口文档（Swagger）

注册的模块：
- 商品接口   /api/products
- 购物车接口 /api/cart
- 订单接口   /api/orders
- 导购接口   /api/agent
- 扫描任务状态 /api/scan/status
- 健康检查   /health
"""

import time
import traceback
from datetime import datetime
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

import cache_utils
import config
import startup_checks
from constants import ComponentStatus
from db import create_tables
from logging_setup import get_logger, setup_logging

# 日志必须在应用创建之前初始化：之后所有模块 get_logger() 拿到的都是配好的同一套 handler
setup_logging()
logger = get_logger(__name__)

# 超过这个毫秒数就按「慢请求」记 WARNING，方便事后定位性能拐点
SLOW_REQUEST_MS = 1000


@asynccontextmanager
async def app_lifespan(app: FastAPI):
    """启动时做的事：建表（开发阶段自动建，生产应该用迁移工具）"""
    db_desc = config.DB_BACKEND
    logger.info("=" * 60)
    logger.info("电商项目启动中...")
    logger.info("数据库：%s", db_desc)
    logger.info("缓存模式：%s", cache_utils.current_cache_mode())
    logger.info("大模型：%s",
                "已配置 " + config.LLM_MODEL_NAME if config.has_api_key
                else "未填写 API Key（Agent 将进入离线演示模式）")
    logger.info("本地配置：.env %s", "已加载" if config.DOTENV_LOADED else "未找到，使用默认值")
    logger.info("鉴权：%s", "已开启（需签名头）" if config.AUTH_ENABLED else "已关闭（本地演示模式）")
    logger.info("日志：%s", f"文件 + 控制台 -> {config.LOG_DIR}" if config.LOG_TO_FILE else "仅控制台")
    logger.info("版本：%s %s（构建 %s）", config.APP_NAME, config.APP_VERSION, config.BUILD_ID)
    logger.info("=" * 60)

    # ---- 启动自检 ----
    # 致命配置错误（例如开了鉴权却没配密钥）在启动时直接抛出去，让服务起不来：
    # 带着「假安全」跑起来比起不来更糟——接口会 500，但没人知道是配置少了一样。
    try:
        warnings = startup_checks.run_startup_checks()
    except startup_checks.StartupError as e:
        logger.error("[自检] 启动中止：%s", e)
        raise
    for w in warnings:
        logger.warning("[自检] %s", w)

    try:
        create_tables()
        logger.info("[启动] 数据表检查/创建完成")
    except Exception as e:
        # 数据库没起来也要让接口服务先活着，方便用 /health 看具体哪里不通
        logger.error("[启动] 建表失败（数据库可能未启动）：%s", e, exc_info=True)
        logger.warning("[启动] 接口服务仍会启动，但涉及数据库的接口会报错")

    yield
    logger.info("[关闭] 服务已停止")


app = FastAPI(
    title="AI 电商平台",
    description="交易 + 智能导购 Agent + 异步任务",
    version=config.APP_VERSION,      # 单一来源：config.APP_VERSION（可用环境变量覆盖）
    lifespan=app_lifespan,
)

# 允许跨域，方便前端联调
#
# 注意 allow_credentials 必须是 False：浏览器规范里「Origin: *」与「允许携带凭证」
# 不能同时成立，Starlette 会照旧回 ACAO: *，浏览器则直接丢弃响应——表现为
# 「跨域请求莫名失败」，排查方向还容易跑偏到 Cookie 上。
# 本项目的凭据（鉴权 Cookie）只用于**同源**的 /ui 页面，跨域客户端请自带签名头，
# 所以这里明确关掉跨域带凭证，语义上更准确。
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

# 浏览器鉴权适配（BFF-lite）：用 HttpOnly Cookie 里的身份给请求补签名头。
# 必须在这里（路由注册之前）挂上，否则首屏请求会在中间件就绪前先被路由解析。
# 鉴权关闭时该中间件整体短路，不产生任何额外开销。
from auth_bff import AuthBffMiddleware  # noqa: E402

app.add_middleware(AuthBffMiddleware)


# ---------- 请求耗时中间件 ----------
@app.middleware("http")
async def record_elapsed(request: Request, call_next):
    start = time.time()
    try:
        response = await call_next(request)
    except Exception as exc:
        response = await global_exception(request, exc)
    elapsed_ms = int((time.time() - start) * 1000)
    response.headers["X-Elapsed-Ms"] = str(elapsed_ms)
    # 每个响应都带上版本：出问题时随便抓一个请求就能知道对端跑的是哪一版，
    # 不用登机器翻目录（多实例/多环境时这一点尤其省事）
    response.headers["X-App-Version"] = config.APP_VERSION
    response.headers["X-Server-Utc-Offset"] = datetime.now().astimezone().strftime("%z")

    # 静态资源不记，否则前端每刷一次就是几十条噪音
    path = getattr(request.scope.get("route"), "path", "/未匹配")
    if not path.startswith("/ui"):
        if elapsed_ms >= SLOW_REQUEST_MS:
            logger.warning("慢请求 %s %s -> %s 耗时 %dms",
                           request.method, path, response.status_code, elapsed_ms)
        else:
            logger.info("%s %s -> %s %dms", request.method, path, response.status_code, elapsed_ms)
    return response


# ---------- 统一异常兜底 ----------
@app.exception_handler(Exception)
async def global_exception(request: Request, exc: Exception):
    frames = traceback.extract_tb(exc.__traceback__)
    location = f"{Path(frames[-1].filename).name}:{frames[-1].lineno}" if frames else "-"
    logger.error("未捕获异常 method=%s route=%s error=%s location=%s", request.method,
                 getattr(request.scope.get("route"), "path", "-"), type(exc).__name__, location)
    return JSONResponse(
        status_code=500,
        content={"code": 500, "message": "服务器内部错误，请稍后再试", "data": None},
    )


# ---------- 注册路由 ----------
from api.product_api import router as product_router  # noqa: E402
from api.cart_api import router as cart_router  # noqa: E402
from api.order_api import router as order_router  # noqa: E402
from api.scan_api import router as scan_router  # noqa: E402
from auth_bff import router as auth_bff_router  # noqa: E402

app.include_router(product_router)
app.include_router(cart_router)
app.include_router(order_router)
app.include_router(scan_router)
# 鉴权自身的入口（session / demo-login / logout）：不经过 BFF 补签
app.include_router(auth_bff_router)


# ---------- 前端页面（静态资源托管） ----------
# 页面文件在项目根目录的 05_前端页面，挂到 /ui 下：
#   启动服务后访问 http://127.0.0.1:8000/ui/ 即可打开
FRONTEND_DIR = Path(__file__).resolve().parent.parent / "05_前端页面"
if FRONTEND_DIR.is_dir():
    app.mount("/ui", StaticFiles(directory=str(FRONTEND_DIR), html=True), name="ui")
    logger.info("[启动] 前端页面已挂载：/ui  ->  %s", FRONTEND_DIR)
else:
    logger.warning("[启动] 未找到前端目录，跳过挂载：%s", FRONTEND_DIR)


# 导购 Agent 路由（如果 Agent 模块导入失败，不影响交易主链路）
try:
    from agent.agent_api import router as agent_router

    app.include_router(agent_router)
    logger.info("[启动] 智能导购 Agent 已挂载")
except Exception as e:
    logger.warning("[启动] 智能导购 Agent 未挂载：%s", type(e).__name__)


# ---------- 健康检查 ----------
@app.get("/ready", tags=["system"], summary="readiness")
def readiness():
    from sqlalchemy import select
    from db import engine, Base

    try:
        with engine.connect() as conn:
            for table in Base.metadata.sorted_tables:
                conn.execute(select(table).limit(0))
        if config.REDIS_REQUIRED:
            client = cache_utils._get_redis()
            if client is None or not client.ping():
                raise RuntimeError("required cache unavailable")
    except Exception as exc:
        logger.warning("服务未就绪 error=%s", type(exc).__name__)
        return JSONResponse(status_code=503, content={"code": 503, "message": "not ready"})
    return {"code": 0, "message": "ready"}


@app.get("/health", tags=["system"], summary="health_check")
def health_check():
    """返回各依赖组件的状态，用于排查问题"""
    status = {
        "service": ComponentStatus.OK,
        # 版本可追溯：查问题时先确认「跑的是哪一版/哪一次构建」
        "app_name": config.APP_NAME,
        "version": config.APP_VERSION,
        "build_id": config.BUILD_ID,
        "cache_mode": cache_utils.current_cache_mode(),
        "cache_stats": cache_utils.get_cache_stats(),
        "llm_key_configured": config.has_api_key,
        "database": ComponentStatus.UNKNOWN,
    }

    # 探一下数据库
    try:
        from sqlalchemy import text

        from db import engine

        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        status["database"] = ComponentStatus.OK
    except Exception as e:
        status["database"] = ComponentStatus.ERROR

    # 异步扫描链路摘要：只看关键几项，细节在 /api/scan/status
    try:
        from tasks.scan_status import collect_scan_status

        scan = collect_scan_status()
        status["scan_task"] = {
            "state": scan.get("state"),
            "running": scan.get("running"),
            "stalled": scan.get("stalled"),
            "lock_backend": (scan.get("lock") or {}).get("backend"),
            "lock_held": (scan.get("lock") or {}).get("held"),
            "degraded": scan.get("degraded"),
            "degraded_reasons": [str(r).split(":", 1)[0] for r in scan.get("degraded_reasons") or []],
        }
    except Exception as e:
        # 扫描状态读不出来不影响交易主链路，但必须在 /health 里说清楚
        status["scan_task"] = ComponentStatus.ERROR

    return {"code": 0, "message": "ok", "data": status}


@app.get("/api/cache/stats", tags=["system"], summary="cache_stats")
def cache_stats():
    """
    缓存运行统计（验收/压测取证用）
    命中率 = hits / (hits + misses)，可用来判断缓存是否真的在挡数据库压力。
    """
    return {"code": 0, "message": "ok", "data": cache_utils.get_cache_stats()}


@app.get("/", tags=["system"], summary="index_page")
def index_page():
    return {
        "code": 0,
        "message": "AI 电商平台运行中",
        "data": {
            "ui": "/ui/",
            "api_docs": "/docs",
            "health_check": "/health",
        },
    }
