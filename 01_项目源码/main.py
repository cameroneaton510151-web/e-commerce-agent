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
- 健康检查   /health
"""

import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

import cache_utils
import config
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
    db_desc = config.current_db_url.split("@")[-1] if "@" in config.current_db_url else config.current_db_url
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
    logger.info("=" * 60)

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
    version="1.0.0",
    lifespan=app_lifespan,
)

# 允许跨域，方便前端联调
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ---------- 请求耗时中间件 ----------
@app.middleware("http")
async def record_elapsed(request: Request, call_next):
    start = time.time()
    response = await call_next(request)
    elapsed_ms = int((time.time() - start) * 1000)
    response.headers["X-Elapsed-Ms"] = str(elapsed_ms)

    # 静态资源不记，否则前端每刷一次就是几十条噪音
    path = request.url.path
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
    # 兜底分支必须留完整堆栈，否则线上只剩一句「服务器内部错误」
    logger.exception("未捕获异常 %s %s：%s", request.method, request.url.path, exc)
    return JSONResponse(
        status_code=500,
        content={"code": 500, "message": f"服务器内部错误：{exc}", "data": None},
    )


# ---------- 注册路由 ----------
from api.product_api import router as product_router  # noqa: E402
from api.cart_api import router as cart_router  # noqa: E402
from api.order_api import router as order_router  # noqa: E402

app.include_router(product_router)
app.include_router(cart_router)
app.include_router(order_router)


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
    logger.warning("[启动] 智能导购 Agent 未挂载：%s", e)


# ---------- 健康检查 ----------
@app.get("/health", tags=["system"], summary="health_check")
def health_check():
    """返回各依赖组件的状态，用于排查问题"""
    status = {
        "service": ComponentStatus.OK,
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
        status["database"] = f"{ComponentStatus.ERROR}: {str(e)[:80]}"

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
