"""本机演示入口。只使用合成种子、自己的 SQLite、进程内缓存及演示身份。"""
import argparse
import os
import secrets
import sys
import tempfile
import threading
import time
import webbrowser
from contextlib import ExitStack
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def _open_when_ready(port, build_id):
    import httpx
    base = f"http://127.0.0.1:{port}"
    with httpx.Client(base_url=base, timeout=1, trust_env=False) as client:
        for _ in range(80):
            try:
                if (client.get("/ready").is_success and
                        client.get("/health").json()["data"]["build_id"] == build_id):
                    webbrowser.open(base + "/ui/")
                    return
            except (httpx.HTTPError, ValueError, KeyError, TypeError):
                pass
            time.sleep(0.25)


def main():
    parser = argparse.ArgumentParser(description="本机离线演示")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--temporary", action="store_true", help="退出后清理演示数据")
    parser.add_argument("--open", action="store_true", help="就绪后自动打开浏览器")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("端口必须在 1 到 65535 之间")
    with ExitStack() as stack:
        data = ROOT / ".demo"
        if args.temporary:
            data = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="shop-demo-")))
        data.mkdir(parents=True, exist_ok=True)
        os.environ.update(
            SHOP_IGNORE_DOTENV="1", DB_BACKEND="sqlite", SQLITE_PATH=str(data / "demo.db"),
            REDIS_URL="", REDIS_REQUIRED="false", LOG_TO_FILE="false", LOG_DIR=str(data),
            SCAN_STATE_DIR=str(data), RAG_INDEX_PATH=str(data / "products.json"),
            AUTH_ENABLED="true", AUTH_BFF_ENABLED="true", AUTH_DEMO_LOGIN_ENABLED="true",
            AUTH_SECRET=secrets.token_urlsafe(32), AUTH_COOKIE_SECURE="false",
            AUTH_COOKIE_NAME=f"shop_demo_{args.port}", AUTH_REPLAY_PROTECTION="true",
            BUILD_ID="demo-" + secrets.token_hex(8), LLM_API_KEY="", LANGCHAIN_TRACING_V2="false",
        )
        sys.path[:0] = [str(ROOT / "01_项目源码"), str(ROOT / "03_数据")]
        try:
            import uvicorn
            import config
            from db import create_tables, engine
            from seed_products import seed_products, seed_users
        except ModuleNotFoundError:
            raise SystemExit("请先执行 python -m pip install -r 01_项目源码/requirements.txt") from None

        stack.callback(engine.dispose)
        create_tables()
        seed_users()
        seed_products()
        print(f"本机演示地址 http://127.0.0.1:{args.port}/ui/", flush=True)
        print("使用合成商品和模拟支付。此入口不启动定时任务，可手动取消订单。", flush=True)
        if args.open:
            threading.Thread(target=_open_when_ready, args=(args.port, config.BUILD_ID), daemon=True).start()
        uvicorn.run("main:app", host="127.0.0.1", port=args.port, access_log=False)


if __name__ == "__main__":
    main()
