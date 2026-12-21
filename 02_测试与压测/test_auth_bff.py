# -*- coding: utf-8 -*-
"""
BFF 鉴权中间件（auth_bff.py）测试
==================================
``test_auth.py`` 验的是「签名算法对不对、越权能不能挡住」；
本文件验的是另一条链路：**浏览器只有 Cookie，没有密钥**，
它能不能拿到身份、身份会不会被冒充、以及关闭相关开关时会不会老老实实失效。

覆盖四组：
1. ``/api/auth/session`` 对自身状态的如实汇报；
2. ``/api/auth/demo-login`` 的开关、Cookie 属性（HttpOnly / SameSite / Path）；
3. 中间件补签：Cookie 到位就能进、没有 Cookie 就 401、改一个字符就失效、
   **同一秒内的连续请求不能被防重放误杀**（这是本文件最容易被忽略的一条）；
4. 边界：伪造 ``X-User-Id`` 不能借 Cookie 白嫖、关闭 BFF 后 Cookie 立即不被采信。
"""

import os
import secrets
import sys
import tempfile
from pathlib import Path

import pytest

# 先于任何项目模块导入，把数据库钉到临时 sqlite（避免误连正式库）
os.environ.setdefault("DB_BACKEND", "sqlite")
os.environ.setdefault(
    "SQLITE_PATH", str(Path(tempfile.gettempdir()) / ("auth_bff_test_%d.db" % os.getpid()))
)

import auth  # noqa: E402
import config  # noqa: E402


SECRET = secrets.token_hex(32)
COOKIE = None  # 运行期从 config 读，避免和 config 里的默认值写重


@pytest.fixture
def auth_on(monkeypatch):
    """鉴权全开：BFF 开、演示登录开、防重放开。"""
    monkeypatch.setattr(config, "AUTH_ENABLED", True)
    monkeypatch.setattr(config, "AUTH_SECRET", SECRET)
    monkeypatch.setattr(config, "AUTH_SECRETS", [SECRET])
    monkeypatch.setattr(config, "AUTH_TIME_WINDOW", 600)
    monkeypatch.setattr(config, "AUTH_REPLAY_PROTECTION", True)
    monkeypatch.setattr(config, "AUTH_BFF_ENABLED", True)
    monkeypatch.setattr(config, "AUTH_DEMO_LOGIN_ENABLED", True)
    return config


@pytest.fixture
def auth_off(monkeypatch):
    monkeypatch.setattr(config, "AUTH_ENABLED", False)
    monkeypatch.setattr(config, "AUTH_SECRET", "")
    monkeypatch.setattr(config, "AUTH_SECRETS", [])
    return config


@pytest.fixture
def client():
    from fastapi.testclient import TestClient

    from db import create_tables

    import main

    create_tables()
    # 不进 with：避免触发 lifespan 里的重复建表 / 后台任务
    return TestClient(main.app)


def _login(client, user_id=1):
    """演示登录，成功后 TestClient 会自动保存 Cookie。"""
    resp = client.post("/api/auth/demo-login", json={"user_id": user_id})
    assert resp.status_code == 200, resp.text
    return resp


# ==================== 一、会话状态 ====================
class TestSessionEndpoint:
    def test_auth_off_reports_disabled(self, client, auth_off):
        data = client.get("/api/auth/session").json()["data"]
        assert data["auth_enabled"] is False
        assert data["logged_in"] is False
        # 鉴权没开就不该提示「去登录」，否则前端会绕一圈无用功
        assert data["demo_login_enabled"] is False

    def test_auth_on_logged_out(self, client, auth_on):
        data = client.get("/api/auth/session").json()["data"]
        assert data["auth_enabled"] is True
        assert data["bff_enabled"] is True
        assert data["demo_login_enabled"] is True
        assert data["logged_in"] is False
        assert data["user_id"] is None

    def test_auth_on_logged_in(self, client, auth_on):
        _login(client, 5)
        data = client.get("/api/auth/session").json()["data"]
        assert data["logged_in"] is True
        assert data["user_id"] == 5


# ==================== 二、演示登录 ====================
class TestDemoLogin:
    def test_rejected_when_auth_off(self, client, auth_off):
        """鉴权没开时不需要登录，接口要明确拒绝，不能让前端误以为登录失败。"""
        resp = client.post("/api/auth/demo-login", json={"user_id": 1})
        assert resp.status_code == 409

    def test_rejected_when_switch_off(self, client, auth_on, monkeypatch):
        monkeypatch.setattr(config, "AUTH_DEMO_LOGIN_ENABLED", False)
        resp = client.post("/api/auth/demo-login", json={"user_id": 1})
        assert resp.status_code == 403

    def test_rejected_without_secret(self, client, auth_on, monkeypatch):
        monkeypatch.setattr(config, "AUTH_SECRET", "")
        monkeypatch.setattr(config, "AUTH_SECRETS", [])
        resp = client.post("/api/auth/demo-login", json={"user_id": 1})
        assert resp.status_code == 500

    def test_cookie_attributes(self, client, auth_on):
        """HttpOnly 是这条方案的地基：JS 读不到令牌，XSS 才偷不走登录态。"""
        resp = _login(client, 1)
        raw = resp.headers.get("set-cookie", "").lower()
        assert config.AUTH_COOKIE_NAME.lower() in raw
        assert "httponly" in raw
        assert "samesite=lax" in raw
        assert "path=/" in raw
        assert "max-age" in raw

    def test_rejects_non_positive_user_id(self, client, auth_on):
        resp = client.post("/api/auth/demo-login", json={"user_id": 0})
        assert resp.status_code == 422


# ==================== 三、中间件补签 ====================
class TestBffIdentity:
    def test_without_cookie_401(self, client, auth_on):
        assert client.get("/api/cart", params={"user_id": 1}).status_code == 401

    def test_with_cookie_allowed(self, client, auth_on):
        _login(client, 1)
        assert client.get("/api/cart", params={"user_id": 1}).status_code == 200

    def test_repeated_requests_in_same_second(self, client, auth_on):
        """同一秒内的连续请求不能被防重放误杀。

        服务端补的签名只精确到秒，同秒多个请求签名完全相同；
        若照抄脚本那套「一个签名只准用一次」，页面首屏的并发请求会互相把对方打成 401。
        """
        _login(client, 1)
        codes = [client.get("/api/cart", params={"user_id": 1}).status_code for _ in range(4)]
        assert codes == [200, 200, 200, 200], codes

    def test_tampered_cookie_401(self, client, auth_on):
        """把令牌里的 user_id 从 1 改成 2 —— 签名对不上，必须失效。"""
        token, _ = auth.make_session_token(1)
        version, _uid, expires_at, sign = token.split(".")
        client.cookies.set(config.AUTH_COOKIE_NAME, ".".join([version, "2", expires_at, sign]))
        assert client.get("/api/cart", params={"user_id": 2}).status_code == 401

    def test_expired_cookie_401(self, client, auth_on):
        token, _ = auth.make_session_token(1, ttl_seconds=-10)
        client.cookies.set(config.AUTH_COOKIE_NAME, token)
        assert client.get("/api/cart", params={"user_id": 1}).status_code == 401

    def test_declared_user_mismatch_403(self, client, auth_on):
        """Cookie 是 1，请求却声明查 2 的购物车 —— 越权，403 而不是 401。"""
        _login(client, 1)
        assert client.get("/api/cart", params={"user_id": 2}).status_code == 403

    def test_forged_header_cannot_ride_cookie(self, client, auth_on):
        """客户端自带的 X-User-Id 优先且不被补签：光有 Cookie 也伪造不了身份。"""
        _login(client, 1)
        resp = client.get(
            "/api/cart",
            params={"user_id": 2},
            headers={"X-User-Id": "2", "X-Timestamp": "1", "X-Sign": "deadbeef"},
        )
        assert resp.status_code == 401

    def test_logout_invalidates(self, client, auth_on):
        _login(client, 1)
        assert client.get("/api/cart", params={"user_id": 1}).status_code == 200
        client.post("/api/auth/logout")
        assert client.get("/api/cart", params={"user_id": 1}).status_code == 401

    def test_bff_disabled_cookie_ignored(self, client, auth_on, monkeypatch):
        """关掉 BFF 就等于关掉「Cookie 换身份」，此时浏览器必须回到 401。"""
        _login(client, 1)
        monkeypatch.setattr(config, "AUTH_BFF_ENABLED", False)
        assert client.get("/api/cart", params={"user_id": 1}).status_code == 401


# ==================== 四、扫描状态接口的暴露面 ====================
class TestScanStatusProtected:
    def test_anonymous_401(self, client, auth_on):
        assert client.get("/api/scan/status").status_code == 401

    def test_logged_in_ok(self, client, auth_on):
        _login(client, 1)
        resp = client.get("/api/scan/status")
        assert resp.status_code == 200, resp.text
        assert resp.json()["code"] == 0

    def test_auth_off_still_open(self, client, auth_off):
        """鉴权关闭时保持改造前行为，不能把本地演示路径也堵死。"""
        assert client.get("/api/scan/status").status_code == 200
