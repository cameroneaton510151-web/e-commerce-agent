"""可选 Linux 集成检查。需要空的本机专用 Redis 实例和临时 MySQL 建库权限。"""
import os
import socket
import subprocess
import sys
import time
import uuid
from datetime import datetime, timedelta

import httpx
from redis import Redis
from sqlalchemy import text

from e2e_runtime import AUTH_ON, BACKEND, SRC, local_app, local_redis_url, sign_helper


def main():
    if (os.getenv("RUN_ASYNC_SMOKE") != "1" or BACKEND != "mysql" or not AUTH_ON
            or not os.getenv("TEST_REDIS_URL") or not sys.platform.startswith("linux")):
        raise SystemExit("请按审查报告准备独立测试实例并显式开启异步回归")
    url = local_redis_url(os.environ["TEST_REDIS_URL"])
    with Redis.from_url(url, protocol=2, socket_timeout=3, socket_connect_timeout=3) as client:
        if client.dbsize():
            raise SystemExit("异步回归需要空的独立 Redis 库")
    with local_app(with_scheduler=True) as (base, engine, env):
        def probe(*args):
            return subprocess.run([sys.executable, "-m", *args], env=env, cwd=SRC,
                                  capture_output=True, timeout=16)

        for _ in range(8):
            ready = probe("tasks.beat_health")
            ping = probe("celery", "-A", "tasks.celery_app", "inspect", "ping", "-d",
                         "celery@" + socket.gethostname(), "--timeout", "3")
            if not ready.returncode and not ping.returncode and b"pong" in ping.stdout:
                break
            time.sleep(1)
        else:
            raise RuntimeError("未能确认 Worker 和 Beat 就绪")
        print("PASS worker ping + beat heartbeat", flush=True)
        with httpx.Client(base_url=base, trust_env=False, timeout=10) as http:
            sign_helper.install_declared_identity(http)
            stock = http.get("/api/products/1").raise_for_status().json()["stock"]
            created = http.post("/api/orders", json={"product_id": 1, "user_id": 1, "quantity": 2,
                                                      "request_id": uuid.uuid4().hex})
            number = created.raise_for_status().json()["order_no"]
            assert http.get("/api/products/1").json()["stock"] == stock - 2
            with engine.begin() as conn:
                result = conn.execute(text("UPDATE `order` SET expire_time=:expiry WHERE order_no=:number"),
                                      {"expiry": datetime.now() - timedelta(minutes=1), "number": number})
                assert result.rowcount == 1
            deadline = time.monotonic() + 85
            while time.monotonic() < deadline:
                order = http.get("/api/orders/" + number).raise_for_status().json()
                if order["status"] == "cancelled":
                    assert order["cancel_reason"] == "timeout_unpaid"
                    break
                time.sleep(1)
            else:
                raise AssertionError("未能在一个调度周期加缓冲内完成取消")
            assert http.get("/api/products/1").json()["stock"] == stock
            with engine.connect() as conn:
                changes = conn.execute(text("SELECT change_qty FROM stock_log "
                                            "WHERE related_order_no=:number ORDER BY id"),
                                       {"number": number}).scalars().all()
            assert changes == [-2, 2]
            print("PASS timeout_unpaid + stock restored + ledger [-2, 2]")


if __name__ == "__main__":
    main()
