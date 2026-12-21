"""通过应用路由和数据库账本验证修改。MySQL 只在显式提供本机测试连接时加入。"""
import os
import secrets
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from datetime import datetime, timedelta
from decimal import Decimal
from threading import Barrier

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

import auth
import cache_utils
import config
import db
import main
from agent import tools, workflow
from api import order_api
from isolated_db import temporary_mysql
from models import CartItem, IdempotencyKey, Order, OrderItem, Product, StockLog, User
from rag import index_builder, retriever


@pytest.fixture(params=["sqlite"] + (["mysql"] if os.getenv("TEST_MYSQL_URL") else []))
def factory(request, tmp_path, monkeypatch):
    with ExitStack() as stack:
        url = "sqlite:///" + (tmp_path / "orders.sqlite").as_posix()
        if request.param == "mysql":
            url = stack.enter_context(temporary_mysql(os.environ["TEST_MYSQL_URL"]))
        engine = create_engine(url)
        stack.callback(engine.dispose)
        event.listen(engine, "connect", db._on_connect)
        db.Base.metadata.create_all(engine)
        sessions = sessionmaker(bind=engine, autoflush=False)
        with sessions.begin() as session:
            session.add_all(User(id=i, username=f"fixture-{i}") for i in range(1, 11))
            session.add_all(Product(id=i, product_code=f"SYN-{i}", title=f"测试耳机{i}",
                                    category="耳机", stock=stock, price=Decimal("19.95"))
                            for i, stock in [(1, 8), (2, 120)])
        monkeypatch.setattr(config, "AUTH_ENABLED", False)
        monkeypatch.setattr(workflow, "has_api_key", False)
        monkeypatch.setattr(workflow, "session_factory", sessions)
        monkeypatch.setattr(cache_utils, "_local_store", {})
        if not os.getenv("TEST_REDIS_URL"):
            monkeypatch.setattr(cache_utils, "_get_redis", lambda: None)
        for i in [1, 2]:
            cache_utils.delete(cache_utils.product_key(i))
        yield sessions


@pytest.fixture
def client(factory, monkeypatch):
    def session():
        with factory() as connection:
            yield connection
    monkeypatch.setitem(main.app.dependency_overrides, db.get_db, session)
    test_client = TestClient(main.app, raise_server_exceptions=False)
    try:
        yield test_client
    finally:
        test_client.close()


def create(client, **kwargs):
    data = dict(user_id=1, product_id=1, quantity=2, request_id="review-once")
    return client.post("/api/orders", json={**data, **kwargs})


def ledger(factory):
    with factory() as s:
        return (s.get(Product, 1).stock, s.query(Order).count(), s.query(OrderItem).count(),
                s.query(IdempotencyKey).count(),
                [row.change_qty for row in s.query(StockLog).order_by(StockLog.id)])


def concurrent(n, action):
    together = Barrier(n, timeout=15)

    def invoke(i):
        together.wait()
        return action(i)

    with ThreadPoolExecutor(n) as group:
        return list(group.map(invoke, range(n)))


def test_failed_insert_retry(factory, client):
    def fail(*args):
        raise RuntimeError("synthetic-write-interrupted")

    event.listen(Order, "before_insert", fail)
    try:
        failed = create(client)
        assert failed.status_code == 500 and "synthetic-write" not in failed.text
        assert ledger(factory) == (8, 0, 0, 0, [])
    finally:
        event.remove(Order, "before_insert", fail)
    assert create(client).status_code == 200
    assert ledger(factory) == (6, 1, 1, 1, [-2])


def test_lock_busy_retry(factory, client, monkeypatch):
    with monkeypatch.context() as m:
        m.setattr(cache_utils, "try_lock_owned", lambda *a, **kw: None)
        assert create(client).status_code == 409
    assert ledger(factory) == (8, 0, 0, 0, [])
    assert create(client).status_code == 200
    assert ledger(factory) == (6, 1, 1, 1, [-2])


def test_repeat_receipt(factory, client):
    first, second = create(client).json(), create(client).json()
    assert first["order_no"] == second["order_no"]
    assert second["is_duplicate_request"] and not first["is_duplicate_request"]
    assert Decimal(str(second["total_amount"])) == Decimal("39.90")
    assert ledger(factory) == (6, 1, 1, 1, [-2])


@pytest.mark.parametrize("changed", [{"quantity": 3}, {"product_id": 2}])
def test_request_bound_to_payload(factory, client, changed):
    assert create(client).status_code == 200
    assert create(client, **changed).status_code == 409
    assert ledger(factory) == (6, 1, 1, 1, [-2])


def test_scoped_to_user(factory, client):
    assert create(client).json()["order_no"] != create(client, user_id=2).json()["order_no"]
    assert ledger(factory) == (4, 2, 2, 2, [-2, -2])


def test_replenish_and_retry(factory, client):
    assert create(client, quantity=9).status_code == 400
    assert ledger(factory) == (8, 0, 0, 0, [])
    with factory.begin() as s:
        s.get(Product, 1).stock = 10
    assert create(client, quantity=9).status_code == 200
    assert ledger(factory) == (1, 1, 1, 1, [-9])


def test_preserve_unreconciled_key(factory, client):
    with factory.begin() as s:
        s.add(IdempotencyKey(user_id=1, request_id="review-once", status="processing"))
    assert create(client).status_code == 409
    assert ledger(factory) == (8, 0, 0, 1, [])


def test_concurrent_retry(factory, client):
    results = concurrent(6, lambda _: create(client))
    assert [r.status_code for r in results] == [200] * 6
    assert len({r.json()["order_no"] for r in results}) == 1
    assert ledger(factory) == (6, 1, 1, 1, [-2])


def test_concurrent_buyers(factory, client):
    results = concurrent(8, lambda i: create(client, user_id=i + 1))
    assert sorted(r.status_code for r in results) == [200] * 4 + [400] * 4
    assert ledger(factory) == (0, 4, 4, 4, [-2] * 4)


def test_stale_payment(factory, client):
    number = create(client).json()["order_no"]
    assert ledger(factory) == (6, 1, 1, 1, [-2])
    with factory() as old:
        retained = old.query(Order).one()
        assert retained.status == "pending"
        assert client.post(f"/api/orders/{number}/cancel").status_code == 200
        with pytest.raises(HTTPException) as exc:
            order_api.pay_order(number, old, None)
        assert exc.value.status_code == 400
    assert ledger(factory) == (8, 1, 1, 1, [-2, 2])
    with factory() as s:
        assert s.query(Order).one().status == "cancelled"


def test_pay_cancel_race(factory, client):
    number = create(client).json()["order_no"]
    endpoints = ["pay", "cancel"]
    results = concurrent(2, lambda i: client.post(f"/api/orders/{number}/{endpoints[i]}"))
    assert sorted(r.status_code for r in results) == [200, 400]
    with factory() as s:
        status = s.query(Order).one().status
    if results[0].status_code == 200:
        assert status == "paid" and ledger(factory) == (6, 1, 1, 1, [-2])
    else:
        assert status == "cancelled" and ledger(factory) == (8, 1, 1, 1, [-2, 2])


def test_refund_once(factory, client):
    number = create(client).json()["order_no"]
    assert [client.post(f"/api/orders/{number}/cancel").status_code for _ in range(2)] == [200, 400]
    assert ledger(factory) == (8, 1, 1, 1, [-2, 2])
    assert client.get(f"/api/orders/{number}").json()["cancel_reason"] == "user_cancelled"


def test_payment_rules(factory, client):
    number = create(client).json()["order_no"]
    with factory.begin() as s:
        s.query(Order).one().expire_time = datetime.now() - timedelta(minutes=1)
    assert client.post(f"/api/orders/{number}/pay").status_code == 400
    fresh = create(client, request_id="review-new").json()["order_no"]
    assert [client.post(f"/api/orders/{fresh}/pay").status_code for _ in range(2)] == [200, 200]
    assert client.post(f"/api/orders/{fresh}/cancel").status_code == 400


def test_post_commit_cache_failure(factory, client, monkeypatch):
    def fail(key):
        raise RuntimeError("cache-offline")
    monkeypatch.setattr(cache_utils, "delete", fail)
    assert create(client).status_code == 200
    assert create(client).json()["is_duplicate_request"]
    assert ledger(factory) == (6, 1, 1, 1, [-2])


def test_product_cache(client):
    def stock():
        return client.get("/api/products/1").json()["stock"]
    assert stock() == 8
    number = create(client).json()["order_no"]
    assert stock() == 6
    assert client.post(f"/api/orders/{number}/cancel").status_code == 200
    assert stock() == 8


def five_orders(client):
    return [create(client, product_id=2, quantity=i, request_id=f"review-batch-{i}").json()["order_no"]
            for i in range(1, 6)]


@pytest.mark.parametrize("entry", ["api", "agent"])
def test_list_select_count(factory, client, entry):
    five_orders(client)
    statements = []

    def count(conn, cursor, statement, *args):
        if statement.lstrip().upper().startswith("SELECT"):
            statements.append(statement)

    engine = factory.kw["bind"]
    event.listen(engine, "before_cursor_execute", count)
    try:
        if entry == "api":
            rows = client.get("/api/orders?user_id=1").json()
        else:
            with factory() as s:
                rows = tools.tool_get_my_orders(s, {"count": 5}, 1)["orders"]
    finally:
        event.remove(engine, "before_cursor_execute", count)
    assert [r["quantity"] for r in rows] == [5, 4, 3, 2, 1]
    assert len(statements) == 2


def test_stable_page(factory, client):
    expected = five_orders(client)[::-1]
    with factory.begin() as s:
        s.query(Order).update({"created_at": datetime(2026, 1, 1)})
    rows = [row["order_no"] for page in [1, 2, 3] for row in
            client.get(f"/api/orders?user_id=1&page={page}&page_size=2").json()]
    assert rows == expected


def cart(client, quantity, product_id=1):
    return client.post("/api/cart/add", json=dict(user_id=1, product_id=product_id, quantity=quantity))


def test_shared_cart_limit(factory, client):
    assert cart(client, 7).status_code == 200
    assert cart(client, 2).status_code == 400
    with factory() as s:
        assert "error" in tools.tool_add_to_cart(s, dict(product_id=1, quantity=2), 1)
        assert s.query(CartItem).one().quantity == 7


def test_concurrent_add(factory, client):
    results = concurrent(3, lambda _: cart(client, 3))
    assert sorted(r.status_code for r in results) == [200, 200, 400]
    with factory() as s:
        assert s.query(CartItem).one().quantity == 6


def test_chat_cumulative_limit(factory, client):
    assert cart(client, 99, 2).status_code == 200
    result = client.post("/api/agent/chat", json=dict(user_id=1, message="把商品 2 加入购物车"))
    assert "99" in result.json()["reply"]
    with factory() as s:
        assert s.query(CartItem).one().quantity == 99


def test_chat_self(factory, client):
    result = client.post("/api/agent/chat", json=dict(user_id=1, message="把商品 1 加入购物车")).json()
    assert result["call_tool"] == ["add_to_cart"] and result["step_count"] == 5
    with factory() as s:
        item = s.query(CartItem).one()
        assert (item.user_id, item.product_id, item.quantity) == (1, 1, 1)


def test_order_owner(client, monkeypatch):
    number = create(client).json()["order_no"]
    key = secrets.token_hex(32)
    for name, value in dict(AUTH_ENABLED=True, AUTH_SECRET=key, AUTH_SECRETS=[key]).items():
        monkeypatch.setattr(config, name, value)
    url = f"/api/orders/{number}"
    assert client.get(url).status_code == 401
    assert client.get(url, headers=auth.sign_headers(1)).status_code == 200
    for action in ["", "/pay", "/cancel"]:
        method = client.post if action else client.get
        assert method(url + action, headers=auth.sign_headers(2)).status_code == 403


def test_json_search_fallback(factory, tmp_path, monkeypatch):
    path = tmp_path / "catalog.json"
    monkeypatch.setattr(index_builder, "index_file", path)
    monkeypatch.setattr(retriever, "index_file", path)
    monkeypatch.setattr(retriever, "_index_cache", None)
    monkeypatch.setattr(db, "session_factory", factory)
    assert index_builder.build_index(False)
    with factory.begin() as s:
        s.get(Product, 1).stock = 3
        s.get(Product, 1).price = Decimal("11.00")
        s.get(Product, 2).is_on_sale = 0
    with factory() as s:
        for damaged in [None, "partial", "{}"]:
            if damaged:
                path.write_text(damaged, encoding="utf-8")
                retriever.clear_index_cache()
            result = tools.tool_search_products(s, dict(keyword="测试耳机", category="耳机"))
            assert result["search_mode"] == ("keyword" if damaged else "rag")
            assert [(p["product_id"], p["stock"], p["price"]) for p in result["products"]] == [(1, 3, 11)]
