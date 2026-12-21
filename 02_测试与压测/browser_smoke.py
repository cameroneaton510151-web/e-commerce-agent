"""可选的真实浏览器回归。只允许页面访问本次 run_demo.py 的本机地址。"""
import os
import re
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]


def check(base):
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("CHROMIUM_PATH") or None, headless=True)
        page = browser.new_page(viewport={"width": 1366, "height": 900},
                                timezone_id=os.getenv("BROWSER_TZ", "Asia/Shanghai"))
        page.set_default_timeout(9000)
        errors = []
        page.on("pageerror", lambda exc: errors.append(type(exc).__name__))
        page.route("**/*", lambda r: r.continue_() if r.request.url.startswith(base + "/") else r.abort())
        request_ids = []

        def order_route(route):
            if route.request.method != "POST":
                return route.continue_()
            request_ids.append(route.request.post_data_json["request_id"])
            if len(request_ids) == 1:
                response = route.fetch()
                assert response.status == 200
                return route.abort("failed")  # 模拟创建成功后网络未送达回执
            return route.continue_()

        page.route(base + "/api/orders", order_route)
        page.goto(base + "/ui/")
        locate = page.locator
        buy = locate('[data-act="order"][data-id="1"]')
        expect(buy).to_be_enabled()
        locate('[data-act="cart"][data-id="1"]').click()
        expect(locate("#cartList .cartrow")).to_have_count(1)
        locate("#cartList .del").click()
        expect(locate("#cartList")).to_contain_text("购物车是空的")
        buy.evaluate("button => {button.click(); button.click()}")
        expect(buy).to_have_text("重试确认")
        assert len(request_ids) == 1
        page.reload()
        expect(buy).to_have_text("重试确认")
        buy.click()
        expect(locate("#modalTitle")).to_contain_text("返回历史订单")
        assert len(request_ids) == 2 and request_ids[0] == request_ids[1]
        expect(locate("#modalCd")).to_have_text(re.compile(r"剩余 \d+:\d{2}"))
        minutes, seconds = map(int, locate("#modalCd").inner_text().split()[-1].split(":"))
        assert 28 * 60 < minutes * 60 + seconds <= 30 * 60 + 2
        locate("#modalPay").click()
        expect(locate("#modal")).not_to_be_visible()
        locate('[data-tab="orders"]').click()
        expect(locate("#orderList .st.PAID")).to_have_count(1)
        buy.click()
        expect(locate("#modalTitle")).to_have_text("下单成功")
        assert len(request_ids) == 3 and request_ids[-1] != request_ids[0]
        locate("#modalClose").click()
        locate("#orderList [data-cancel]").click()
        expect(locate("#orderList .st.CANCELLED")).to_contain_text("本人")
        locate('[data-tab="agent"]').click()
        locate("#chatInput").fill("把商品 1 加入购物车")
        locate("#btnSend").click()
        expect(locate("#chatLog")).to_contain_text("已把")
        user = locate("#userSelect")
        user.select_option("2")
        expect(user).to_be_enabled()
        locate('[data-tab="cart"]').click()
        expect(locate("#cartList")).to_contain_text("购物车是空的")
        locate('[data-tab="orders"]').click()
        expect(locate("#orderList")).to_contain_text("还没有订单")
        page.reload()
        expect(user).to_have_value("2")
        expect(user).to_be_enabled()
        user.select_option("1")
        expect(user).to_be_enabled()
        locate('[data-tab="orders"]').click()
        expect(locate("#orderList .st.CANCELLED")).to_contain_text("本人")
        page.set_viewport_size({"width": 390, "height": 844})
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        assert not errors
        print("PASS", browser.version, os.getenv("BROWSER_TZ", "Asia/Shanghai"),
              "cart, retry, pay, cancel, chat, identity, viewport")
        browser.close()


def main():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    base = f"http://127.0.0.1:{port}"
    proc = subprocess.Popen([sys.executable, "run_demo.py", "--temporary", "--port", str(port)],
                            cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        with httpx.Client(base_url=base, timeout=2, trust_env=False) as client:
            for _ in range(150):
                if proc.poll() is not None:
                    raise RuntimeError("本机演示进程提前结束")
                try:
                    if client.get("/ready").is_success and client.get("/api/auth/session").json()["data"]["demo_login_enabled"]:
                        break
                except httpx.HTTPError:
                    pass
                time.sleep(0.2)
            else:
                raise RuntimeError("演示服务未就绪")
        check(base)
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=12)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)


if __name__ == "__main__":
    main()
