"""只对本地隔离环境、模型替身和正常身份边界进行回归。"""
import json
import runpy
import secrets
from contextlib import nullcontext

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import auth
import cache_utils
import config
import db
import main
from agent import agent_api, tools, workflow
from api import scan_api
from isolated_db import local_mysql_url, local_redis_url


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(config, "AUTH_ENABLED", False)
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    monkeypatch.setattr(db, "engine", engine)
    sessions = sessionmaker(bind=engine)
    def session():
        with sessions() as s:
            yield s
    monkeypatch.setitem(main.app.dependency_overrides, db.get_db, session)
    test_client = TestClient(main.app, raise_server_exceptions=False)
    try:
        yield test_client
    finally:
        test_client.close()
        engine.dispose()


@pytest.mark.parametrize("bff,option,expected", [
    ("true", None, False), ("true", "false", False),
    ("false", "true", False), ("true", "true", True),
])
def test_demo_opt_in(monkeypatch, bff, option, expected):
    monkeypatch.setenv("AUTH_BFF_ENABLED", bff)
    monkeypatch.delenv("AUTH_DEMO_LOGIN_ENABLED", raising=False)
    if option is not None:
        monkeypatch.setenv("AUTH_DEMO_LOGIN_ENABLED", option)
    assert runpy.run_path(config.__file__)["AUTH_DEMO_LOGIN_ENABLED"] is expected


def test_empty_schema(client):
    assert client.get("/health").status_code == 200
    assert client.get("/ready").status_code == 503


def test_shared_replay_required(client, monkeypatch):
    db.Base.metadata.create_all(db.engine)
    monkeypatch.setattr(config, "REDIS_REQUIRED", True)
    monkeypatch.setattr(config, "AUTH_REPLAY_PROTECTION", True)
    monkeypatch.setattr(cache_utils, "_get_redis", lambda: None)
    assert client.get("/ready").status_code == 503
    with pytest.raises(HTTPException) as error:
        auth._check_replay(1, "0", "local-placeholder")
    assert error.value.status_code == 503


def interrupted(*args, **kwargs):
    raise RuntimeError("fixture-internal-text")


def test_agent_errors(client, monkeypatch):
    monkeypatch.setattr(agent_api, "run_chat", interrupted)
    result = client.post("/api/agent/chat", json={"user_id": 1, "message": "看看购物车"})
    assert result.status_code == 500 and "fixture-internal-text" not in result.text


def test_scan_summary(client, monkeypatch):
    marker = "fixture-internal-text"
    info = dict(hostname=marker, current_order_no=marker, last_error=marker,
                evidence=dict(last_event=marker, last_line=marker), lock=dict(owner=marker, token=marker),
                state_file=dict(path=marker), degraded=True, degraded_reasons=["state:" + marker])
    monkeypatch.setattr(scan_api, "collect_scan_status", lambda: info)
    result = client.get("/api/scan/status")
    assert result.status_code == 200 and marker not in result.text
    assert result.json()["data"]["degraded"] is True


def test_unhandled_error(client, monkeypatch):
    monkeypatch.setattr(cache_utils, "get_cache_stats", interrupted)
    result = client.get("/api/cache/stats")
    assert result.status_code == 500 and "fixture-internal-text" not in result.text


def test_cache_json(monkeypatch):
    class Cache:
        def setex(self, key, ttl, value):
            self.value = value

        def get(self, key):
            return self.value

    fake = Cache()
    monkeypatch.setattr(cache_utils, "_get_redis", lambda: fake)
    item = {"title": "测试商品", "stock": 5}
    assert cache_utils.write_value("item", item)
    assert json.loads(fake.value) == item == cache_utils.read_value("item")
    fake.value = b"{"
    assert cache_utils.read_value("item") is None


def test_release_owner(monkeypatch):
    monkeypatch.setattr(cache_utils, "_get_redis", lambda: None)
    name = "review-owner-" + secrets.token_hex(8)
    token = cache_utils.try_lock_owned(name)
    assert token and not cache_utils.release_lock_owned(name, "different")
    assert cache_utils.try_lock_owned(name) is None
    assert cache_utils.release_lock_owned(name, token)


def test_dedicated_test_urls():
    assert local_redis_url("redis://127.0.0.1:6389/15").endswith("/15")
    assert local_mysql_url("mysql+pymysql://localhost:3316/").host == "localhost"
    with pytest.raises(ValueError):
        local_redis_url("redis://example.invalid:6379/0")
    with pytest.raises(ValueError):
        local_mysql_url("mysql+pymysql://example.invalid:3306/")


READ = {"tool_name": "查购物车", "params": {}}


def planned(monkeypatch, batches):
    plans = iter(batches)
    calls = []

    def llm(messages, allowed_tools):
        if not allowed_tools:
            return "查购物车", []
        batch = next(plans, [])
        if batch is None:
            return interrupted()
        return "", batch

    def execute(session, name, args, user_id):
        calls.append(name)
        if name == "add_to_cart":
            return {"success": True, "prompt": "已加入购物车"}
        return {"item_count": 0, "items": []}

    monkeypatch.setattr(workflow, "has_api_key", True)
    monkeypatch.setattr(workflow, "call_llm", llm)
    monkeypatch.setattr(workflow, "execute_tool", execute)
    monkeypatch.setattr(workflow, "session_factory", nullcontext)
    result = workflow.run_chat(1, "看看购物车")
    assert result["call_tool"] == calls
    return result


@pytest.mark.parametrize("batches,count,steps", [
    ([[READ] * 13], 8, 4), ([[READ] * 6, [READ] * 5], 8, 6), ([[READ]] * 20, 5, 12),
])
def test_planning_limits(monkeypatch, batches, count, steps):
    result = planned(monkeypatch, batches)
    assert (len(result["call_tool"]), result["step_count"]) == (count, steps)


def test_one_cart_write(monkeypatch):
    batch = [{"tool_name": "add_to_cart", "params": {"product_id": code}} for code in [1, "01"]]
    result = planned(monkeypatch, [batch, batch])
    assert result["call_tool"] == ["add_to_cart"]


def test_interrupted_planning(monkeypatch):
    result = planned(monkeypatch, [[READ], None])
    assert result["call_tool"] == ["查购物车"]
    assert "空" in result["reply"] and "暂不可用" in result["reply"]


def test_invalid_arguments():
    for params in [[], {"product_id": 1, "quantity": 0}, {"product_id": 1, "quantity": 100}]:
        assert "error" in tools.execute_tool(None, "add_to_cart", params, 1)


def test_structured_limit(monkeypatch):
    monkeypatch.setattr(tools, "TOOL_RESULT_MAX_LEN", 200)
    monkeypatch.setattr(tools, "tool_search_products",
                        lambda *a: {"products": [{"title": "示例" * 50} for _ in range(6)]})
    result = tools.execute_tool(None, "搜索商品", {}, 1)
    assert result["truncated"] and len(json.dumps(result, ensure_ascii=False)) <= 200
    assert 0 < len(result["products"]) < 6


def test_browser_identity(client, monkeypatch):
    db.Base.metadata.create_all(db.engine)
    key = secrets.token_hex(32)
    for name, value in dict(AUTH_ENABLED=True, AUTH_SECRET=key, AUTH_SECRETS=[key],
                            AUTH_BFF_ENABLED=True, AUTH_COOKIE_SECURE=False,
                            AUTH_DEMO_LOGIN_ENABLED=True).items():
        monkeypatch.setattr(config, name, value)
    result = client.post("/api/auth/demo-login", json={"user_id": 2})
    assert result.status_code == 200
    assert client.get("/api/auth/session").json()["data"]["user_id"] == 2
    assert client.get("/api/cart?user_id=1").status_code == 403
    assert client.get("/api/cart?user_id=2").status_code == 200
