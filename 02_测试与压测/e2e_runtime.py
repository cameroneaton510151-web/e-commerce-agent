"""只启动本机 API 和随机测试数据库，忽略项目 .env。"""
import os
import secrets
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import ExitStack, contextmanager
from pathlib import Path

import httpx
from sqlalchemy import create_engine

from isolated_db import local_redis_url, temporary_mysql

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "01_项目源码"
BACKEND = os.getenv("TEST_BACKEND", "sqlite").strip().lower()
AUTH_ON = os.getenv("TEST_AUTH", "0").lower() in ("1", "true", "yes")
os.environ.update(SHOP_IGNORE_DOTENV="1", AUTH_SECRET="", LLM_API_KEY="", LANGCHAIN_TRACING_V2="false",
                  NO_PROXY="127.0.0.1,localhost")
sys.path[:0] = [str(SRC), str(SRC / "scripts")]
import sign_helper  # noqa: E402


def _stop(proc):
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


@contextmanager
def local_app(prepare_stock=False, with_scheduler=False):
    if BACKEND not in ("mysql", "sqlite"):
        raise ValueError("TEST_BACKEND 必须为 sqlite 或 mysql")
    with ExitStack() as stack:
        tmp = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="shop-e2e-")))
        path = tmp / "test.db"
        database = "sqlite:///" + path.as_posix()
        if BACKEND == "mysql":
            database = stack.enter_context(temporary_mysql(os.environ.get("TEST_MYSQL_URL")))
        uid = uuid.uuid4().hex
        secret = secrets.token_urlsafe(32)
        sign_helper.override_secret(secret)
        env = dict(os.environ)
        env.update(
            PYTHONIOENCODING="utf-8", DB_BACKEND=BACKEND, DB_URL=database, SQLITE_PATH=str(path),
            REDIS_URL=local_redis_url(os.getenv("TEST_REDIS_URL")),
            REDIS_REQUIRED="true" if os.getenv("TEST_REDIS_URL") else "false",
            PRODUCT_CACHE_PREFIX=f"test:{uid}:product:", RAG_INDEX_PATH=str(tmp / "index.json"),
            AUTH_ENABLED=str(AUTH_ON).lower(), AUTH_DEMO_LOGIN_ENABLED="false", AUTH_BFF_ENABLED="true",
            AUTH_SECRET=secret, AUTH_REPLAY_PROTECTION="true", AUTH_COOKIE_SECURE="false",
            SCAN_STATE_DIR=str(tmp), LOG_DIR=str(tmp), LOG_TO_FILE="false", SCAN_LOCK_NAME=f"test:{uid}:scan",
            APP_BUILD_ID=uid, BUILD_ID=uid, LLM_API_KEY="", LANGCHAIN_TRACING_V2="false",
        )
        seed = subprocess.run([sys.executable, str(ROOT / "03_数据" / "seed_products.py")],
                              cwd=SRC, env=env, capture_output=True, timeout=60)
        if seed.returncode:
            raise RuntimeError("临时测试库初始化失败，请检查依赖及测试库权限")
        engine = create_engine(database)
        stack.callback(engine.dispose)
        if prepare_stock:
            with engine.begin() as db:
                db.exec_driver_sql("UPDATE product SET stock = 50 WHERE id = 2")
                db.exec_driver_sql("UPDATE product SET stock = 500 WHERE id = 3")
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        base = f"http://127.0.0.1:{port}"
        proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "main:app", "--host", "127.0.0.1", "--port", str(port), "--no-access-log"],
            cwd=SRC, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        stack.callback(_stop, proc)
        with httpx.Client(base_url=base, timeout=2, trust_env=False) as client:
            for _ in range(150):
                if proc.poll() is not None:
                    raise RuntimeError("本机 API 进程提前退出")
                try:
                    if (client.get("/ready").is_success
                            and client.get("/health").json()["data"]["build_id"] == uid):
                        break
                except (httpx.HTTPError, ValueError, KeyError):
                    pass
                time.sleep(0.2)
            else:
                raise RuntimeError("未检测到本轮 API 就绪，请检查数据库和测试 Redis")
        if with_scheduler:
            env["CELERY_BEAT_NAMESPACE"] = "testbeat_" + uid
            for args in (["worker", "--pool=prefork", "--concurrency=2"], ["beat"]):
                proc = subprocess.Popen(
                    [sys.executable, "-m", "celery", "-A", "tasks.celery_app", *args, "--loglevel=INFO"],
                    cwd=SRC, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
                stack.callback(_stop, proc)
            yield base, engine, env
        else:
            yield base, engine
