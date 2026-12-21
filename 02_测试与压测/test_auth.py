# -*- coding: utf-8 -*-
"""
最简鉴权（auth.py）测试
========================
分两层验证：

1. **单元层**：签名算法、时间窗、密钥缺失、身份解析、订单归属，
   全是纯函数/依赖函数，不碰数据库；
2. **接口层**：真的把 ``AUTH_ENABLED`` 打开，用 TestClient 打请求，
   确认「没签名 401」「签名身份与请求 user_id 不一致 403」这两条越权防线
   在路由入口就生效——这是本轮改造的核心目的。

为什么要单独造 sqlite 临时库变量：
接口层只测 401 / 403（在依赖阶段就被拦下），理论上不会触达数据库；
但 ``get_db`` 依赖仍会被解析，这里把后端指向临时 sqlite，
避免任何意外路径真的连到 MySQL 正式库。
"""

import hmac
import hashlib
import os
import secrets
import random
import uuid
import sys
import tempfile
import time
from pathlib import Path

import pytest
from fastapi import HTTPException

# 先于任何项目模块导入，把数据库后端钉到临时 sqlite，防止误连正式库
os.environ.setdefault("DB_BACKEND", "sqlite")
os.environ.setdefault(
    "SQLITE_PATH", str(Path(tempfile.gettempdir()) / ("auth_test_%d.db" % os.getpid()))
)

import auth  # noqa: E402
import config  # noqa: E402


SECRET = secrets.token_hex(32)


@pytest.fixture
def auth_on(monkeypatch):
    """打开鉴权并给定密钥，用例结束自动还原。

    **明确关掉防重放**：签名只精确到秒，同一秒内对同一身份算出来的签名完全一样，
    开着防重放时「第二个用例复用上一秒的签名」会被判成重放而返回 401，
    那就不是本层要测的东西了。防重放本身单独由 ``TestReplayProtection`` 覆盖。
    """
    monkeypatch.setattr(config, "AUTH_ENABLED", True)
    monkeypatch.setattr(config, "AUTH_SECRET", SECRET)
    monkeypatch.setattr(config, "AUTH_SECRETS", [SECRET])
    monkeypatch.setattr(config, "AUTH_TIME_WINDOW", 300)
    monkeypatch.setattr(config, "AUTH_REPLAY_PROTECTION", False)
    return config


@pytest.fixture
def auth_on_replay(monkeypatch):
    """打开鉴权 + 打开防重放，只给防重放用例用。"""
    monkeypatch.setattr(config, "AUTH_ENABLED", True)
    monkeypatch.setattr(config, "AUTH_SECRET", SECRET)
    monkeypatch.setattr(config, "AUTH_SECRETS", [SECRET])
    monkeypatch.setattr(config, "AUTH_TIME_WINDOW", 300)
    monkeypatch.setattr(config, "AUTH_REPLAY_PROTECTION", True)
    return config


@pytest.fixture
def auth_off(monkeypatch):
    """关闭鉴权（无密钥），模拟改造前的默认状态。"""
    monkeypatch.setattr(config, "AUTH_ENABLED", False)
    monkeypatch.setattr(config, "AUTH_SECRET", "")
    return config


def _now_ts():
    return str(int(time.time()))


# ==================== 一、签名算法 ====================
class TestSignatureAlgorithm:
    def test_same_input_same_signature(self, auth_on):
        ts = _now_ts()
        assert auth.build_signature(1, ts) == auth.build_signature(1, ts)

    def test_matches_independent_implementation(self, auth_on):
        """和服务端之外独立算一遍，确认算法就是文档写的 HMAC-SHA256(secret, "uid:ts")。"""
        ts = _now_ts()
        expected = hmac.new(
            SECRET.encode("utf-8"), ("7:%s" % ts).encode("utf-8"), hashlib.sha256
        ).hexdigest()
        assert auth.build_signature(7, ts) == expected

    def test_different_user_different_signature(self, auth_on):
        ts = _now_ts()
        assert auth.build_signature(1, ts) != auth.build_signature(2, ts)

    def test_signature_is_lowercase_hex_of_64(self, auth_on):
        sig = auth.build_signature(1, _now_ts())
        assert len(sig) == 64
        assert sig == sig.lower()
        int(sig, 16)  # 非法十六进制会抛 ValueError


# ==================== 二、校验流程 ====================
class TestVerifySignature:
    def test_valid_passes(self, auth_on):
        ts = _now_ts()
        auth.verify_signature(1, ts, auth.build_signature(1, ts))

    def test_wrong_signature_401(self, auth_on):
        ts = _now_ts()
        with pytest.raises(HTTPException) as exc:
            auth.verify_signature(1, ts, auth.build_signature(2, ts))
        assert exc.value.status_code == 401

    def test_expired_timestamp_401(self, auth_on):
        ts = str(int(time.time()) - 301)
        with pytest.raises(HTTPException) as exc:
            auth.verify_signature(1, ts, auth.build_signature(1, ts))
        assert exc.value.status_code == 401
        assert "过期" in exc.value.detail

    def test_future_timestamp_401(self, auth_on):
        """时间窗是双向的，未来时间戳同样拒绝。"""
        ts = str(int(time.time()) + 301)
        with pytest.raises(HTTPException) as exc:
            auth.verify_signature(1, ts, auth.build_signature(1, ts))
        assert exc.value.status_code == 401

    def test_missing_timestamp_401(self, auth_on):
        with pytest.raises(HTTPException) as exc:
            auth.verify_signature(1, "", "x" * 64)
        assert exc.value.status_code == 401

    def test_non_numeric_timestamp_401(self, auth_on):
        with pytest.raises(HTTPException) as exc:
            auth.verify_signature(1, "not-a-number", "x" * 64)
        assert exc.value.status_code == 401

    def test_empty_signature_401(self, auth_on):
        with pytest.raises(HTTPException) as exc:
            auth.verify_signature(1, _now_ts(), "")
        assert exc.value.status_code == 401

    def test_missing_secret_refuses_instead_of_passing(self, auth_off, monkeypatch):
        """密钥没配就拒绝服务，绝不静默放行——这是「假安全」的常见来源。"""
        monkeypatch.setattr(config, "AUTH_ENABLED", True)
        # 显式清空密钥：.env 默认开鉴权且配了真密钥，只翻开关会直接走正常验签
        # 返回 401，测不到「开了鉴权但没密钥」这条分支
        monkeypatch.setattr(config, "AUTH_SECRETS", [])
        monkeypatch.setattr(config, "AUTH_SECRET", "")
        with pytest.raises(HTTPException) as exc:
            auth.verify_signature(1, _now_ts(), "x" * 64)
        assert exc.value.status_code == 500


# ==================== 三、身份依赖 ====================
class TestGetCurrentUserId:
    def test_disabled_returns_none(self, auth_off):
        assert auth.get_current_user_id() is None

    def test_enabled_missing_header_401(self, auth_on):
        with pytest.raises(HTTPException) as exc:
            auth.get_current_user_id()
        assert exc.value.status_code == 401

    def test_enabled_non_integer_user_id_401(self, auth_on):
        with pytest.raises(HTTPException) as exc:
            auth.get_current_user_id(x_user_id="abc", x_timestamp=_now_ts(), x_sign="x")
        assert exc.value.status_code == 401

    def test_enabled_valid_returns_user_id(self, auth_on):
        ts = _now_ts()
        got = auth.get_current_user_id(
            x_user_id="5", x_timestamp=ts, x_sign=auth.build_signature(5, ts)
        )
        assert got == 5


# ==================== 四、越权拦截核心 ====================
class TestResolveUserId:
    def test_disabled_passthrough(self, auth_off):
        assert auth.resolve_user_id(99, None) == 99

    def test_matched_passes(self, auth_on):
        assert auth.resolve_user_id(3, 3) == 3

    def test_mismatch_403(self, auth_on):
        """把 user_id 改成别人的，必须 403 —— 改造前这里是「谁的 id 谁说了算」。"""
        with pytest.raises(HTTPException) as exc:
            auth.resolve_user_id(2, 1)
        assert exc.value.status_code == 403


class TestEnsureOrderOwner:
    def test_disabled_skip(self, auth_off):
        auth.ensure_order_owner(order_user_id=1, signed_user_id=None)

    def test_owner_passes(self, auth_on):
        auth.ensure_order_owner(order_user_id=1, signed_user_id=1)

    def test_other_user_403(self, auth_on):
        """拿着别人的订单号支付/取消/查详情，必须 403。"""
        with pytest.raises(HTTPException) as exc:
            auth.ensure_order_owner(order_user_id=1, signed_user_id=2)
        assert exc.value.status_code == 403


# ==================== 五、接口层验证 ====================
@pytest.fixture
def client():
    from fastapi.testclient import TestClient

    from db import create_tables

    import main

    # 临时 sqlite 里先把表建好：放行类用例会真的读一次购物车，
    # 不建表会直接抛 no such table，干扰对状态码的判断。
    create_tables()

    # 不进 with，避免触发 lifespan 里重复建表
    return TestClient(main.app)


class TestApiLevel:
    def test_auth_off_allows_request_without_headers(self, client, auth_off):
        """关闭鉴权时保持改造前行为：不带任何签名头也能进来（不返回 401/403）。"""
        resp = client.get("/api/cart", params={"user_id": 1})
        assert resp.status_code not in (401, 403)

    def test_auth_on_without_headers_401(self, client, auth_on):
        resp = client.get("/api/cart", params={"user_id": 1})
        assert resp.status_code == 401

    def test_auth_on_user_id_hijack_403(self, client, auth_on):
        """签名身份是 1，却声明查 user_id=2 的购物车 → 403。"""
        ts = _now_ts()
        headers = {
            "X-User-Id": "1",
            "X-Timestamp": ts,
            "X-Sign": auth.build_signature(1, ts),
        }
        resp = client.get("/api/cart", params={"user_id": 2}, headers=headers)
        assert resp.status_code == 403

    def test_auth_on_matched_user_id_not_blocked(self, client, auth_on):
        """签名身份与请求一致时必须放行（不出现 401/403）。"""
        ts = _now_ts()
        headers = {
            "X-User-Id": "1",
            "X-Timestamp": ts,
            "X-Sign": auth.build_signature(1, ts),
        }
        resp = client.get("/api/cart", params={"user_id": 1}, headers=headers)
        assert resp.status_code not in (401, 403)


class TestReplayProtection:
    """防重放：同一个签名只认一次。

    为什么值得单独测：时间窗内的签名本身是「可重复使用的凭证」，
    没有这一层，抓到一次请求就能在 5 分钟内无限重放（下单有 request_id 幂等兜底，
    购物车加减没有，重放就是刷库存）。
    """

    def _sign(self, user_id):
        ts = _now_ts()
        return {
            "X-User-Id": str(user_id),
            "X-Timestamp": ts,
            "X-Sign": auth.build_signature(user_id, ts),
        }

    def test_second_use_rejected(self, client, auth_on_replay):
        headers = self._sign(9)          # 用 9 号身份，避免与其他用例的 nonce 撞车
        first = client.get("/api/cart", params={"user_id": 9}, headers=headers)
        assert first.status_code not in (401, 403), first.text
        second = client.get("/api/cart", params={"user_id": 9}, headers=headers)
        assert second.status_code == 401
        assert "已被使用" in second.json()["detail"]

    def test_switch_off_allows_reuse(self, client, auth_on_replay, monkeypatch):
        monkeypatch.setattr(config, "AUTH_REPLAY_PROTECTION", False)
        headers = self._sign(8)
        codes = [
            client.get("/api/cart", params={"user_id": 8}, headers=headers).status_code
            for _ in range(3)
        ]
        assert codes == [200, 200, 200], codes

    # ---------- nonce：让防重放不误杀同秒并发 ----------

    def test_nonce_makes_same_second_requests_distinct(self, client, auth_on_replay):
        """同一秒里的多个请求各自带 nonce，必须全部放行。

        这是这套机制最容易踩的坑：签名只精确到秒，不带 nonce 时同一秒对同一身份
        算出来的签名一模一样，后端开的防重放会把第二个请求当成攻击者重放。
        """
        codes = []
        for _ in range(3):
            headers = auth.sign_headers(7)
            codes.append(
                client.get("/api/cart", params={"user_id": 7}, headers=headers).status_code
            )
        assert codes == [200, 200, 200], codes

    def test_same_nonce_replayed_rejected(self, client, auth_on_replay):
        """nonce 相同、其他头也相同 = 同一个签名重放，必须拒。

        nonce 必须每次运行都不同：判重键落在 Redis 上且 TTL 等于签名有效期，
        用写死的 nonce 时，第二次跑回归会因为上一次的键还没过期而必然失败
        ——那不是代码错了，是测试自己不可重复执行。
        """
        nonce = "nonce-" + uuid.uuid4().hex
        headers = auth.sign_headers(6, nonce=nonce)
        first = client.get("/api/cart", params={"user_id": 6}, headers=headers)
        assert first.status_code == 200, first.text
        second = client.get("/api/cart", params={"user_id": 6}, headers=headers)
        assert second.status_code == 401
        assert "已被使用" in second.json()["detail"]

    def test_unbound_nonce_cannot_bypass_replay(self, client, auth_on_replay):
        """nonce 没进签名时，改 nonce 不能绕过判重。

        否则任何人都可以拿一个旧签名、每次换一个 X-Nonce 无限重放，
        防护形同虚设——所以只有验签确认 nonce 参与了 HMAC，才允许用它做判重键。
        """
        ts = _now_ts()
        # 身份也随机：旧格式签名只到秒，同一秒内重复跑本用例会撞上上一次的判重键
        uid = random.randint(1000, 9999)
        base = {
            "X-User-Id": str(uid),
            "X-Timestamp": ts,
            "X-Sign": auth.build_signature(uid, ts),   # 旧格式：不含 nonce
        }
        first = client.get("/api/cart", params={"user_id": uid},
                           headers={**base, "X-Nonce": "n1"})
        assert first.status_code == 200, first.text
        second = client.get("/api/cart", params={"user_id": uid},
                            headers={**base, "X-Nonce": "n2"})
        assert second.status_code == 401
        assert "已被使用" in second.json()["detail"]
