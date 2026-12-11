# -*- coding: utf-8 -*-
"""
前端页面联通自检（UI smoke）
=============================
做两件事：
  1. 静态资源可达性：/、/ui/、/ui/style.css、/ui/app.js 均返回 200 且内容正确
  2. 前端所调用的 9 个接口链路：加购 → 查购物车 → 下单 → 查订单 → 支付 → Agent 对话

和 http_e2e.py、压测.py 一样使用独立临时库（03_数据\\_ui_临时.db），跑完删除，
不碰正式库。

运行：
    00_运行环境\\python虚拟环境\\Scripts\\python.exe 02_测试与压测\\ui_smoke.py
"""

import json
import os
import socket
import subprocess
import sys
import time
import uuid

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

import httpx

THIS_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(THIS_DIR)
SRC = os.path.join(ROOT, "01_项目源码")
DATA_DIR = os.path.join(ROOT, "03_数据")
PY = os.path.join(ROOT, "00_运行环境", "python虚拟环境", "Scripts", "python.exe")
SEED = os.path.join(DATA_DIR, "seed_products.py")
TMP_DB = os.path.join(DATA_DIR, "_ui_临时.db")
LOG = os.path.join(THIS_DIR, "_ui_server.log")

# 鉴权签名辅助：与业务代码共用 auth.py 的同一份实现，避免算法漂移
sys.path.insert(0, SRC)
sys.path.insert(0, os.path.join(SRC, "scripts"))
import sign_helper  # noqa: E402  (路径设置后再导入)

# ---------- 后端选择（默认 sqlite；设 TEST_BACKEND=mysql 验证 MySQL + Redis 生产链路） ----------
BACKEND = os.getenv("TEST_BACKEND", "sqlite").strip().lower()
MYSQL_TEST_DB = os.getenv("TEST_MYSQL_DB", "dianshang_ui").strip()
MYSQL_BASE_URL = os.getenv("TEST_MYSQL_BASE", "mysql+pymysql://root:@127.0.0.1:3307")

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


def pick_port(start=8210, end=8299):
    for port in range(start, end + 1):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            if s.connect_ex(("127.0.0.1", port)) != 0:
                return port
    raise RuntimeError("无空闲端口")


def clean_tmp_db():
    for suffix in ("", "-wal", "-shm"):
        p = TMP_DB + suffix
        for _ in range(6):
            if not os.path.exists(p):
                break
            try:
                os.remove(p)
                break
            except Exception:
                time.sleep(0.5)


def _mysql_sql(statements):
    """在 MySQL 测试库上执行一批语句（只用 pymysql，不依赖本脚本外的环境）"""
    import pymysql

    c = pymysql.connect(host="127.0.0.1", port=3307, user="root", password="",
                        charset="utf8mb4", autocommit=True)
    try:
        cur = c.cursor()
        for st in statements:
            cur.execute(st)
    finally:
        c.close()


def prepare_mysql_db():
    _mysql_sql([
        f"CREATE DATABASE IF NOT EXISTS {MYSQL_TEST_DB} DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci",
    ])
    import pymysql

    c = pymysql.connect(host="127.0.0.1", port=3307, user="root", password="",
                        database=MYSQL_TEST_DB, charset="utf8mb4", autocommit=True)
    try:
        cur = c.cursor()
        cur.execute("SHOW TABLES")
        tables = [r[0] for r in cur.fetchall()]
        cur.execute("SET FOREIGN_KEY_CHECKS=0")
        for t in tables:
            cur.execute("DROP TABLE IF EXISTS `%s`" % t)
        cur.execute("SET FOREIGN_KEY_CHECKS=1")
    finally:
        c.close()
    print(f"  测试库 {MYSQL_TEST_DB} 已重置（原表 {len(tables)} 张）")


def drop_mysql_db():
    _mysql_sql([f"DROP DATABASE IF EXISTS {MYSQL_TEST_DB}"])
    print(f"  测试库 {MYSQL_TEST_DB} 已删除")


def clear_redis_cache():
    try:
        import redis

        r = redis.Redis(host="127.0.0.1", port=6380, decode_responses=False)
        keys = list(r.scan_iter("product:*"))
        for k in keys:
            r.delete(k)
        print(f"  Redis 商品缓存已清理：{len(keys)} 个")
    except Exception as e:
        print(f"  Redis 缓存清理跳过（{e}）")


env = dict(os.environ)
env["PYTHONIOENCODING"] = "utf-8"
env["DB_BACKEND"] = BACKEND
if BACKEND == "mysql":
    prepare_mysql_db()
    clear_redis_cache()
    env["DB_URL"] = f"{MYSQL_BASE_URL}/{MYSQL_TEST_DB}?charset=utf8mb4"
    env.pop("SQLITE_PATH", None)
    print(f"准备数据：MySQL 测试库 {MYSQL_TEST_DB}...")
else:
    clean_tmp_db()
    env["SQLITE_PATH"] = TMP_DB
    print("准备临时库...")

# 可选：TEST_AUTH=1 时以「鉴权已开启」姿态跑，验证开启后页面链路的每个接口仍然通
if os.getenv("TEST_AUTH", "0").strip().lower() in ("1", "true", "yes"):
    auth_secret = os.getenv("TEST_AUTH_SECRET", "").strip() or ("ui-" + uuid.uuid4().hex)
    sign_helper.override_secret(auth_secret)
    env["AUTH_ENABLED"] = "true"
    env["AUTH_SECRET"] = auth_secret
    env["AUTH_TIME_WINDOW"] = env.get("AUTH_TIME_WINDOW", "600")
    print("鉴权模式：开启（TEST_AUTH=1）")
else:
    # 显式关闭：.env 默认 AUTH_ENABLED=true。不覆盖会导致页面链路全部 401。
    env["AUTH_ENABLED"] = "false"

r = subprocess.run([PY, SEED], cwd=SRC, env=env, capture_output=True, text=True,
                   encoding="utf-8", errors="replace")
if r.returncode != 0:
    print(r.stdout[-800:], r.stderr[-800:])
    raise SystemExit(3)

PORT = pick_port()
BASE = f"http://127.0.0.1:{PORT}"
log = open(LOG, "w", encoding="utf-8")
proc = subprocess.Popen(
    [PY, "-m", "uvicorn", "main:app", "--host", "127.0.0.1", "--port", str(PORT)],
    cwd=SRC, env=env, stdout=log, stderr=subprocess.STDOUT,
)

try:
    ok = False
    for _ in range(40):
        try:
            if httpx.get(BASE + "/health", timeout=2).status_code == 200:
                ok = True
                break
        except Exception:
            pass
        time.sleep(0.5)
    if not ok:
        print("服务未就绪")
        raise SystemExit(1)
    print(f"服务已启动：{BASE}\n")

    c = httpx.Client(base_url=BASE, timeout=30)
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
    if BACKEND == "mysql":
        check("缓存走 Redis（生产模式）", health.get("cache_mode") == "Redis", health.get("cache_mode"))
    else:
        print("    [SKIP] sqlite 模式不做 Redis 断言")
    cs = health.get("cache_stats") or {}
    print(f"    cache_stats: reads={cs.get('reads')} hits={cs.get('hits')} "
          f"hit_rate={cs.get('hit_rate_pct')}% backend={cs.get('backend')} "
          f"lock_acquired={cs.get('lock_acquired')}")
    check("健康检查含缓存统计", "cache_stats" in health)

    c.close()

finally:
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except Exception:
        proc.kill()
    log.close()
    time.sleep(1)
    if BACKEND == "mysql":
        drop_mysql_db()
    else:
        clean_tmp_db()

print("\n" + "=" * 50)
print(f"结果：PASS={PASS}  FAIL={FAIL}")
print("=" * 50)
print(json.dumps({"pass": PASS, "fail": FAIL, "details": DETAILS}, ensure_ascii=False, indent=2))
sys.exit(0 if FAIL == 0 else 1)

