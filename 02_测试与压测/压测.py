"""本机六个合成场景，退出码包含库存与交易一致性检查。"""
import json
import threading
import time
import uuid
import httpx
from e2e_runtime import BACKEND, AUTH_ON, local_app, sign_helper

RESULTS = {}


def db_query(sql):
    with engine.connect() as conn:
        return conn.exec_driver_sql(sql).first()


def cache_stats() -> dict:
    """读一次缓存统计（拿 hits/misses/lock 计数）"""
    try:
        r = httpx.get(BASE + "/api/cache/stats", timeout=10, trust_env=False)
        return r.json().get("data", {})
    except Exception:
        return {}


def pct(lats, p):
    if not lats:
        return 0
    s = sorted(lats)
    k = min(len(s) - 1, int(round((p / 100.0) * (len(s) - 1))))
    return round(s[k] * 1000, 1)   # 毫秒


def summarize(name, lats, errs, wall):
    n = len(lats)
    return {
        "scenario": name,
        "requests": n,
        "errors": errs,
        "error_rate_pct": round(errs * 100.0 / n, 2) if n else 0,
        "wall_s": round(wall, 2),
        "qps": round(n / wall, 1) if wall > 0 else 0,
        "avg_ms": round(sum(lats) / n * 1000, 1) if n else 0,
        "p50_ms": pct(lats, 50),
        "p95_ms": pct(lats, 95),
        "p99_ms": pct(lats, 99),
        "max_ms": round(max(lats) * 1000, 1) if lats else 0,
    }


def new_recorder():
    """每次请求单独记录延迟与成功状态"""
    lats, errs, lock = [], [0], threading.Lock()

    def rec(dt, ok):
        with lock:
            lats.append(dt)
            if not ok:
                errs[0] += 1

    return lats, errs, rec


def run_threads(fn, count):
    """起 count 个线程跑 fn(idx)，收集延迟与错误"""
    lats, errs = [], [0]
    lock = threading.Lock()

    def wrap(i):
        t0 = time.perf_counter()
        ok = False
        try:
            ok = fn(i)
        except Exception:
            ok = False
        dt = time.perf_counter() - t0
        with lock:
            lats.append(dt)
            if not ok:
                errs[0] += 1

    ths = [threading.Thread(target=wrap, args=(i,)) for i in range(count)]
    t0 = time.perf_counter()
    for t in ths:
        t.start()
    for t in ths:
        t.join()
    return lats, errs[0], time.perf_counter() - t0


def http_client(timeout=30):
    """建一个 client；只有在 TEST_AUTH=1 的鉴权模式下才挂签名 hook。

    每个线程自己建 client（连接池不跨线程共享），所以工厂函数比全局 client 更合适；
    签名用 hook 现签，不能一次性写进 headers——服务端防重放，一个签名只认一次。

    为什么 hook 要跟着 TEST_AUTH 走：hook 每发一个请求都要解析 params、算 HMAC，
    鉴权关闭时挂上去纯属白烧 CPU，会把这个「无鉴权基线」压测得偏低、与历史数据不可比。
    """
    c = httpx.Client(base_url=BASE, timeout=timeout, trust_env=False)
    if AUTH_ON:
        sign_helper.install_declared_identity(c)
    return c


with local_app(prepare_stock=True) as (BASE, engine):
    THREADS = 8
    PER = 50

    # ================= S1 读接口并发 =================
    print(f"\n[S1] 读接口并发（{THREADS} 线程 × {PER} 请求 = {THREADS * PER} 请求）...")
    lats, errs, rec = new_recorder()

    def read_task(i):
        with http_client(30) as c:
            for _ in range(PER):
                t0 = time.perf_counter()
                try:
                    r = c.get("/api/products", params={"page": 1, "page_size": 20})
                    rec(time.perf_counter() - t0, r.status_code == 200)
                except Exception:
                    rec(time.perf_counter() - t0, False)
        return True

    _, _, wall = run_threads(read_task, THREADS)
    RESULTS["s1_read"] = summarize("读接口并发 /api/products", lats, errs[0], wall)
    RESULTS["s1_read"]["threads"] = THREADS
    RESULTS["s1_read"]["requests_per_thread"] = PER
    print("  ", RESULTS["s1_read"])

    # ================= S2 并发抢库存 =================
    print("\n[S2] 并发抢库存（商品2 库存 50，20 线程各抢 5 件 = 需求 100 件）...")
    order_nos, locks, status_cnt = [], threading.Lock(), {}
    def grab_task(i):
        payload = {"user_id": 2, "product_id": 2, "quantity": 5,
                   "request_id": "perf-grab-" + uuid.uuid4().hex[:12]}
        with http_client(30) as c:
            r = c.post("/api/orders", json=payload)
            with locks:
                status_cnt[r.status_code] = status_cnt.get(r.status_code, 0) + 1
            if r.status_code == 200:
                with locks:
                    order_nos.append(r.json().get("order_no"))
                return True
            return r.status_code == 400 and "库存不足" in r.json().get("detail", "")
    s2_before = cache_stats()
    lats, errs, wall = run_threads(grab_task, 20)
    s2_after = cache_stats()
    stock_left = int(db_query("SELECT stock FROM `product` WHERE id=2")[0] or 0)
    sold = float(db_query("SELECT COALESCE(SUM(quantity),0) FROM `order_item` WHERE product_id=2")[0] or 0)
    RESULTS["s2_stock"] = {
        "scenario": "并发抢库存防超卖",
        "demand_units": 100,
        "init_stock": 50,
        "success_orders": len(order_nos),
        "sold_units": sold,
        "stock_left": stock_left,
        "oversold": sold > 50,
        "http_status": {str(k): v for k, v in sorted(status_cnt.items())},
        "wall_s": round(wall, 2),
        "exception_errors": errs,
        # 锁的获取次数包括被拒绝的交易，实际成交量单独查库。
        "lock_acquired": s2_after.get("lock_acquired", 0) - s2_before.get("lock_acquired", 0),
        "lock_failed": s2_after.get("lock_failed", 0) - s2_before.get("lock_failed", 0),
    }
    print("  ", RESULTS["s2_stock"])

    # ================= S3 并发幂等 =================
    print("\n[S3] 同一 request_id 20 线程并发下单...")
    req_id = "perf-idem-" + uuid.uuid4().hex[:12]
    idem_nos, ilock, idem_fail = [], threading.Lock(), []
    def idem_task(i):
        payload = {"user_id": 1, "product_id": 3, "quantity": 1, "request_id": req_id}
        with http_client(30) as c:
            r = c.post("/api/orders", json=payload)
            if r.status_code == 200:
                with ilock:
                    idem_nos.append(r.json().get("order_no"))
                return True
            with ilock:
                idem_fail.append(r.status_code)
            return False
    s3_before = cache_stats()
    lats_i, errs_i, wall_i = run_threads(idem_task, 20)
    s3_after = cache_stats()
    _r = db_query("SELECT COUNT(*), COALESCE(SUM(quantity),0) FROM `order_item` WHERE product_id=3")
    rows = (int(_r[0] or 0), float(_r[1] or 0))
    stock_after = int(db_query("SELECT stock FROM product WHERE id=3")[0])
    events, delta = db_query("SELECT COUNT(*), SUM(change_qty) FROM stock_log WHERE product_id=3")
    RESULTS["s3_idem"] = {
        "scenario": "并发幂等下单",
        "concurrent_threads": 20,
        "http_200": len(idem_nos),
        "distinct_order_no": len(set(idem_nos)),
        "db_order_rows": rows[0],
        "db_stock_units": rows[1],
        "stock_left": stock_after,
        "ledger_entries": events,
        "idempotent_ok": (len(idem_nos) == 20 and len(set(idem_nos)) == 1
                          and bool(idem_nos[0]) and rows == (1, 1) and stock_after == 499
                          and events == 1 and delta == -1),
        "wall_s": round(wall_i, 2),
        "errors": errs_i,
        "fail_detail": idem_fail[:5],
        "lock_acquired": s3_after.get("lock_acquired", 0) - s3_before.get("lock_acquired", 0),
        "lock_failed": s3_after.get("lock_failed", 0) - s3_before.get("lock_failed", 0),
    }
    print("  ", RESULTS["s3_idem"])

    # ================= S4 Agent 并发 =================
    print("\n[S4] 智能导购 Agent 并发（10 线程 × 5 次）...")
    lats_a, errs_a, rec_a = new_recorder()

    def agent_task(i):
        with http_client(60) as c:
            for _ in range(5):
                t0 = time.perf_counter()
                try:
                    r = c.post("/api/agent/chat", json={"user_id": 1, "message": "推荐一款降噪耳机"})
                    rec_a(time.perf_counter() - t0, r.status_code == 200)
                except Exception:
                    rec_a(time.perf_counter() - t0, False)
        return True

    _, _, wall_a = run_threads(agent_task, 10)
    RESULTS["s4_agent"] = summarize("Agent 对话并发 /api/agent/chat", lats_a, errs_a[0], wall_a)
    RESULTS["s4_agent"]["threads"] = 10
    RESULTS["s4_agent"]["requests_per_thread"] = 5
    print("  ", RESULTS["s4_agent"])

    # ================= S5 混合负载 10 秒 =================
    print("\n[S5] 混合负载（读 7 : 写 3），持续 10 秒...")
    stop_at = time.monotonic() + 10
    ml_lats, ml_err, ml_cnt = [], [0], [0]
    ml_fail = []
    mlock = threading.Lock()
    def mixed_task(i):
        my_pid = 4 + (i % 8)          # 每个线程独占一个商品，避免多线程对同一 (user,product) 先加后删互相踩踏
        with http_client(30) as c:
            k = 0
            while time.monotonic() < stop_at:
                k += 1
                t0 = time.perf_counter()
                try:
                    if k % 10 < 7:
                        r = c.get("/api/products", params={"page": 1, "page_size": 10})
                    else:
                        # 写：加购 1 件后立即移除，避免购物车累积触发「单件商品最多买 99 个」业务限制
                        r = c.post("/api/cart/add", json={"user_id": 2, "product_id": my_pid, "quantity": 1})
                        if r.status_code == 200:
                            r = c.delete(f"/api/cart/{my_pid}", params={"user_id": 2})
                    failure = None if r.status_code == 200 else r.status_code
                except Exception as exc:
                    failure = type(exc).__name__
                dt = time.perf_counter() - t0
                with mlock:
                    ml_lats.append(dt)
                    ml_cnt[0] += 1
                    if failure is not None:
                        ml_err[0] += 1
                        if len(ml_fail) < 8:
                            ml_fail.append(failure)
        return True
    _, mixed_thread_errors, wall_mixed = run_threads(mixed_task, 8)
    RESULTS["s5_mixed"] = summarize("混合负载（读7:写3，8线程，10秒）",
                                    ml_lats, ml_err[0], wall_mixed)
    RESULTS["s5_mixed"]["thread_errors"] = mixed_thread_errors
    RESULTS["s5_mixed"]["unit"] = "logical_operations"
    RESULTS["s5_mixed"]["fail_detail"] = ml_fail
    print("  ", RESULTS["s5_mixed"])

    # ================= S6 缓存命中率 =================
    print("\n[S6] 商品详情缓存命中率（8 线程 × 25 次读同一批商品）...")
    s6_before = cache_stats()
    hot_ids = [6, 7, 8, 9, 10]          # 5 个商品，各读多次，只有首轮该商品会穿透
    lats_c, errs_c, rec_c = new_recorder()

    def cache_task(i):
        with http_client(30) as c:
            for k in range(25):
                pid = hot_ids[(i + k) % len(hot_ids)]
                t0 = time.perf_counter()
                try:
                    r = c.get(f"/api/products/{pid}")
                    rec_c(time.perf_counter() - t0, r.status_code == 200)
                except Exception:
                    rec_c(time.perf_counter() - t0, False)
        return True

    _, _, wall_c = run_threads(cache_task, 8)
    s6_after = cache_stats()
    d_reads = s6_after.get("reads", 0) - s6_before.get("reads", 0)
    d_hits = s6_after.get("hits", 0) - s6_before.get("hits", 0)
    d_miss = s6_after.get("misses", 0) - s6_before.get("misses", 0)
    RESULTS["s6_cache"] = summarize("商品详情缓存读 /api/products/{id}", lats_c, errs_c[0], wall_c)
    RESULTS["s6_cache"].update({
        "backend": s6_after.get("backend"),
        "cache_reads": d_reads,
        "cache_hits": d_hits,
        "cache_misses": d_miss,
        "hit_rate_pct": round(d_hits * 100.0 / d_reads, 2) if d_reads else None,
        "threads": 8,
        "requests_per_thread": 25,
    })
    print(f"   后端={RESULTS['s6_cache']['backend']} 读 {d_reads} 次 / 命中 {d_hits} / 穿透 {d_miss}"
          f" / 命中率 {RESULTS['s6_cache']['hit_rate_pct']}%（并发冷读可能多次未命中）")

    # ================= 数据库落库核对 =================
    tables = {}
    for t in ["product", "user", "order", "order_item", "stock_log", "idempotency_key", "cart_item"]:
        tables[t] = int(db_query("SELECT COUNT(*) FROM `%s`" % t)[0] or 0)
    RESULTS["db"] = tables
    RESULTS["db_backend"] = "mysql" if BACKEND == "mysql" else "sqlite"
    try:
        hd = httpx.get(BASE + "/health", timeout=10, trust_env=False).json().get("data", {})
        RESULTS["cache_mode"] = hd.get("cache_mode")
        RESULTS["db_health"] = hd.get("database")
    except Exception:
        RESULTS["cache_mode"] = s6_after.get("backend")


checks = {
    "s1_read": RESULTS["s1_read"]["requests"] == 400 and RESULTS["s1_read"]["errors"] == 0,
    "s2_stock": (status_cnt == {200: 10, 400: 10} and sold == 50 and stock_left == 0
                 and RESULTS["s2_stock"]["exception_errors"] == 0),
    "s3_idem": RESULTS["s3_idem"]["idempotent_ok"] and not errs_i,
    "s4_agent": len(lats_a) == 50 and not errs_a[0],
    "s5_mixed": bool(ml_lats) and not ml_err[0] and not mixed_thread_errors,
    "s6_cache": len(lats_c) == 200 and not errs_c[0] and d_reads == d_hits + d_miss == 200,
    "db": (tables["order"] == tables["order_item"] == tables["stock_log"]
           == tables["idempotency_key"] == 11 and tables["cart_item"] == 0),
}
RESULTS["failed_checks"] = [key for key, ok in checks.items() if not ok]
print("\n===== RESULT_JSON_BEGIN =====")
print(json.dumps(RESULTS, ensure_ascii=False, indent=2))
print("===== RESULT_JSON_END =====")

if RESULTS["failed_checks"]:
    raise SystemExit(1)
