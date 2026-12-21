"""核对页面资源和后端请求，真实页面操作另见 browser_smoke.py。"""
import sys
import json
import os
import uuid
import httpx
from e2e_runtime import local_app, sign_helper, BACKEND

PASS, FAIL = 0, 0
DETAILS = []


def check(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [PASS] {name}")
    else:
        FAIL += 1
        print(f"  [FAIL] {name}  {extra}")
    DETAILS.append({"item": name, "ok": bool(cond), "extra": str(extra)})


with local_app() as (BASE, engine):
    c = httpx.Client(base_url=BASE, timeout=30, trust_env=False)
    check("服务就绪", c.get("/ready").status_code == 200)
    # 请求时按它声明的 user_id 现签三头（服务端开了防重放，一个签名只能用一次）
    sign_helper.install_declared_identity(c)

    print("[0] 鉴权链路自检")
    auth_state = sign_helper.server_auth_state(c)
    if auth_state:
        bare_status = sign_helper.probe_auth(c)
        check("鉴权开启时裸请求被拦截", bare_status in (401, 403), f"裸请求状态码={bare_status}")
    elif auth_state is None:
        print("  [SKIP] 服务端无 /api/auth/session，跳过鉴权自检")
    else:
        print("  [SKIP] 鉴权未开启；设 TEST_AUTH=1 可在开启鉴权的前提下复跑")

    print("[1] 静态资源可达性")
    home = c.get("/")
    check("GET /  返回 200", home.status_code == 200, home.status_code)
    check("GET /  返回 data.ui=/ui/", "/ui/" in home.text)

    ui = c.get("/ui/")
    check("GET /ui/ 返回 200", ui.status_code == 200, ui.status_code)
    check("GET /ui/ 是 HTML 页面", "<title>AI 电商平台 · 前端演示</title>" in ui.text)
    check("首页含商品网格容器", 'id="goodsGrid"' in ui.text)
    check("首页含三个侧栏 tab", all(k in ui.text for k in ["购物车", "我的订单", "智能导购"]))

    css = c.get("/ui/style.css")
    check("GET /ui/style.css 返回 200", css.status_code == 200, css.status_code)
    check("CSS 非空且含 :root 变量", css.status_code == 200 and ":root" in css.text)

    js = c.get("/ui/app.js")
    check("GET /ui/app.js 返回 200", js.status_code == 200, js.status_code)
    check("JS 内含接口调用 /api/orders", "/api/orders" in js.text)

    print("\n[2] 页面所调用接口的链路（加购 → 下单 → 支付 → 订单 → Agent）")
    p = c.get("/api/products", params={"page": 1, "page_size": 24})
    check("商品列表 200 且有数据", p.status_code == 200 and p.json()["total"] > 0)
    pid = p.json()["items"][0]["id"]

    a = c.post("/api/cart/add", json={"user_id": 1, "product_id": pid, "quantity": 1})
    check("加购物车 200", a.status_code == 200, a.text[:120])

    cart = c.get("/api/cart", params={"user_id": 1})
    check("查购物车 200 且 1 条", cart.status_code == 200 and len(cart.json()["details"]) == 1)
    check("购物车金额字段可读", "total_amount" in cart.json())

    rm = c.delete(f"/api/cart/{pid}", params={"user_id": 1})
    check("移除购物车商品 200", rm.status_code == 200, rm.text[:120])

    req = str(uuid.uuid4())
    o = c.post("/api/orders", json={"user_id": 1, "product_id": pid, "quantity": 2, "request_id": req})
    check("下单 200", o.status_code == 200, o.text[:160])
    order = o.json() if o.status_code == 200 else {}
    order_no = order.get("order_no")
    check("下单返回 order_no", bool(order_no))
    check("下单返回状态 PENDING", str(order.get("status")).upper() == "PENDING", order.get("status"))

    dup = c.post("/api/orders", json={"user_id": 1, "product_id": pid, "quantity": 2, "request_id": req})
    check("相同 request_id 重复提交命中幂等", dup.status_code == 200 and dup.json().get("is_duplicate_request") is True)
    check("幂等返回同一订单号", dup.json().get("order_no") == order_no)

    lst = c.get("/api/orders", params={"user_id": 1, "page": 1, "page_size": 20})
    check("订单列表 200 且含新订单", lst.status_code == 200 and any(x["order_no"] == order_no for x in lst.json()))
    check("订单列表含 product_title/quantity", lst.status_code == 200 and lst.json()[0]["product_title"] != "")

    pay = c.post(f"/api/orders/{order_no}/pay")
    check("支付 200", pay.status_code == 200, pay.text[:120])
    detail = c.get(f"/api/orders/{order_no}")
    check("支付后状态为 PAID", str(detail.json().get("status")).upper() == "PAID", detail.json().get("status"))

    # 取消退款链路：另下一单再取消
    req2 = str(uuid.uuid4())
    o2 = c.post("/api/orders", json={"user_id": 2, "product_id": pid, "quantity": 1, "request_id": req2})
    no2 = o2.json().get("order_no") if o2.status_code == 200 else None
    check("第二单创建成功", bool(no2), o2.text[:120])
    if no2:
        # 这单属于 2 号用户：取消/查询都必须声明 user_id=2。
        # 请求钩子是按「请求自己声明的身份」现签的，不声明就会被签成 1 号身份，
        # 开启鉴权后会被服务端按越权拦下来（这是脚本的锅，不是接口的锅）。
        cxl = c.post(f"/api/orders/{no2}/cancel", params={"user_id": 2})
        check("取消 200", cxl.status_code == 200, cxl.text[:120])
        d2 = c.get(f"/api/orders/{no2}", params={"user_id": 2})
        check("取消后状态为 CANCELLED", str(d2.json().get("status")).upper() == "CANCELLED", d2.json().get("status"))

    ag = c.post("/api/agent/chat", json={"user_id": 1, "message": "推荐一款降噪耳机"})
    check("Agent 对话 200", ag.status_code == 200, ag.text[:160])
    if ag.status_code == 200:
        body = ag.json()
        check("Agent 返回 reply 非空", bool(body.get("reply")))
        check("Agent 返回 intent", "intent" in body)
        check("Agent 返回 call_tool 字段", "call_tool" in body)
        print(f"       Agent 回复：{body.get('reply')[:60]}...")

    h = c.get("/health")
    check("/health 200 且 database=ok", h.status_code == 200 and h.json()["data"]["database"] == "ok")

    print("\n[3] 运行模式（降级 / 生产）")
    health = h.json()["data"]
    print(f"    database={health.get('database')} cache_mode={health.get('cache_mode')} "
          f"llm_key_configured={health.get('llm_key_configured')}")
    if BACKEND == "mysql" and os.getenv("TEST_REDIS_URL"):
        check("缓存走 Redis（生产模式）", health.get("cache_mode") == "Redis", health.get("cache_mode"))
    else:
        print("    [SKIP] 未同时指定 MySQL 和 Redis")
    cs = health.get("cache_stats") or {}
    print(f"    cache_stats: reads={cs.get('reads')} hits={cs.get('hits')} "
          f"hit_rate={cs.get('hit_rate_pct')}% backend={cs.get('backend')} "
          f"lock_acquired={cs.get('lock_acquired')}")
    check("健康检查含缓存统计", "cache_stats" in health)

    c.close()

print("\n" + "=" * 50)
print(f"结果：PASS={PASS}  FAIL={FAIL}")
print("=" * 50)
print(json.dumps({"pass": PASS, "fail": FAIL, "details": DETAILS}, ensure_ascii=False, indent=2))
sys.exit(0 if FAIL == 0 else 1)

