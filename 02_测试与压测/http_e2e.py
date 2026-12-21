"""从隔离测试库启动真实 Uvicorn，验证交易和导购接口。"""
import sys
import uuid
import httpx
from e2e_runtime import local_app, sign_helper

ok = 0
fail = 0


def payload_of(resp):
    """统一取业务数据：有的接口包 data，有的直接平铺"""
    j = resp.json()
    return j.get("data", j) if isinstance(j, dict) else j


def check(name, cond, detail=""):
    global ok, fail
    if cond:
        ok += 1
        print(f"  [PASS] {name} {detail}")
    else:
        fail += 1
        print(f"  [FAIL] {name} {detail}")


with local_app() as (BASE, engine):
    with httpx.Client(base_url=BASE, timeout=20, trust_env=False) as c:
        check("服务就绪", c.get("/ready").status_code == 200)
        # 每个请求按它声明（query / body 里的 user_id）的身份现签三头。
        # 现签是必须的：服务端开了防重放，一个签名只能用一次，缓存复用第二个请求就 401。
        sign_helper.install_declared_identity(c)

        print("\n[0] 鉴权链路自检")
        auth_state = sign_helper.server_auth_state(c)
        if auth_state:
            bare_status = sign_helper.probe_auth(c)
            check("鉴权开启时裸请求被拦截", bare_status in (401, 403), f"裸请求状态码={bare_status}")
        elif auth_state is None:
            print("  [SKIP] 服务端没有 /api/auth/session（老版本），跳过鉴权自检")
        else:
            print("  [SKIP] 鉴权未开启；设 TEST_AUTH=1 可在开启鉴权的前提下复跑本脚本")

        print("\n[1] 健康检查")
        r = c.get("/health")
        d = payload_of(r)
        check("/health 200", r.status_code == 200)
        check("数据库状态 ok", d["database"] == "ok", f"database={d['database']}")

        print("\n[2] 商品列表 / 搜索")
        r = c.get("/api/products", params={"page": 1, "page_size": 5})
        total = r.json()["total"]
        check("商品总数", total > 0, f"total={total}")
        r = c.get("/api/products", params={"keyword": "降噪"})
        hits = r.json()["total"]
        check("关键词搜索命中", hits > 0, f"keyword=降噪 total={hits}")

        print("\n[3] 加入购物车")
        r = c.post("/api/cart/add", json={"user_id": 1, "product_id": 1, "quantity": 2})
        print("    加购返回:", r.text[:120])
        check("加购 200", r.status_code == 200, r.text[:80])
        r = c.get("/api/cart", params={"user_id": 1})
        cart = payload_of(r)
        amount = cart.get("total_amount", cart.get("total_price", 0))
        items = cart.get("details", [])
        check("购物车金额", float(amount) > 0, f"amount={amount} items={len(items)}")

        print("\n[4] 下单（真实库存扣减）")
        stock_before = payload_of(c.get("/api/products/1"))["stock"]
        req_id = "http-e2e-" + uuid.uuid4().hex[:12]
        payload = {"user_id": 1, "product_id": 1, "quantity": 2, "request_id": req_id}
        print("    下单前库存:", stock_before, "| request_id:", req_id)
        r = c.post("/api/orders", json=payload)
        body = payload_of(r)
        order_no = body.get("order_no") or body.get("data", {}).get("order_no")
        print("    下单返回:", r.text[:220])
        check("下单 200", r.status_code == 200, f"order_no={order_no}")
        stock_after = payload_of(c.get("/api/products/1"))["stock"]
        check("库存已扣减", stock_after == stock_before - 2, f"{stock_before} -> {stock_after}")

        print("\n[5] 幂等重复提交")
        r = c.post("/api/orders", json=payload)
        b2 = payload_of(r)
        b2_no = b2.get("order_no")
        print("    重复提交返回:", r.text[:200])
        check("同一 request_id 返回同一订单", b2_no == order_no, f"order_no={b2_no}")
        check("库存未二次扣减", payload_of(c.get("/api/products/1"))["stock"] == stock_after)

        print("\n[6] 支付")
        r = c.post(f"/api/orders/{order_no}/pay")
        check("支付 200", r.status_code == 200, r.text[:80])
        od = payload_of(c.get(f"/api/orders/{order_no}"))
        print("    订单详情:", str(od)[:240])
        check("订单已支付", od["status"] == "paid", f"status={od['status']}")

        print("\n[7] 我的订单")
        r = c.get("/api/orders", params={"user_id": 1})
        lst = r.json()
        if isinstance(lst, list):
            lst_total = len(lst)
        else:
            lst_total = lst.get("total", len(lst.get("items", [])))
        check("订单列表", lst_total >= 1, f"count={lst_total}")

        print("\n[8] 智能导购 Agent")
        r = c.post("/api/agent/chat", json={"user_id": 1, "message": "有没有降噪耳机推荐"})
        ad = payload_of(r)
        check("chat 200", r.status_code == 200,
              f"intent={ad['intent']} tools={ad['call_tool']} steps={ad['step_count']}")
        check("回复非空", bool(ad["reply"].strip()), ad["reply"][:60])
        r = c.get("/api/agent/health")
        ah = payload_of(r)
        check("agent 健康", r.status_code == 200, f"run_mode={ah['run_mode']}")

        print("\n[9] 缓存命中率（商品详情缓存，TTL 300s）")
        base = payload_of(c.get("/api/cache/stats"))    # 取基线，按增量算，避开前面步骤的穿透干扰
        c.get("/api/products/5")                        # 第 1 次必然穿透，把商品 5 灌进缓存
        for _ in range(9):                              # 再读 9 次，理论全命中
            c.get("/api/products/5")
        st = payload_of(c.get("/api/cache/stats"))
        d_reads = st["reads"] - base["reads"]
        d_hits = st["hits"] - base["hits"]
        d_miss = st["misses"] - base["misses"]
        rate = round(d_hits * 100.0 / d_reads, 2) if d_reads else None
        mode = payload_of(c.get("/health"))["cache_mode"]
        print(f"    本轮 10 次读：命中 {d_hits} / 穿透 {d_miss} / 命中率 {rate}% | 后端={st['backend']} cache_mode={mode}")
        print(f"    进程累计：读 {st['reads']} 次 / 命中 {st['hits']} / 穿透 {st['misses']} / 命中率 {st['hit_rate_pct']}%")
        check("首次穿透后重复读全部命中", d_hits == 9 and d_miss == 1, f"hits={d_hits} misses={d_miss}")
        check("本轮缓存命中率 90%", (rate or 0) >= 90, f"hit_rate={rate}%")
        if st["backend"] == "Redis":
            check("缓存后端为 Redis（生产模式）", mode == "Redis", f"cache_mode={mode}")
        else:
            print(f"    [SKIP] 缓存后端为「{st['backend']}」，Redis 未启用，不做生产模式断言")
print(f"\n结果: PASS={ok} FAIL={fail}")
sys.exit(0 if fail == 0 else 1)
