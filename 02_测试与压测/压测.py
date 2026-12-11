# -*- coding: utf-8 -*-
"""
压测脚本（真实起服务 + 并发请求）
=================================
5 个场景：
  S1 读接口并发     —— 商品列表，测 QPS / 延迟分位
  S2 并发抢库存     —— 20 线程抢 50 件，验证不超卖
  S3 并发幂等       —— 同一 request_id 20 线程并发，验证只生成 1 单
  S4 Agent 并发     —— 智能导购对话并发
  S5 混合负载       —— 读写 7:3，持续 10 秒

与 http_e2e.py 一样使用独立临时库（03_数据\\_perf_临时.db），跑完删除，
不污染正式库。结果以 JSON 打印，供 04_文档\\压测报告.md 引用。

运行：
    00_运行环境\\python虚拟环境\\Scripts\\python.exe 02_测试与压测\\压测.py
"""

import json
import os
import socket
import subprocess
import sys
import threading
import time
import uuid

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

try:
    import httpx
except ImportError:
    print("缺少 httpx，请用项目的虚拟环境运行本脚本")
    sys.exit(2)

THIS_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(THIS_DIR)
SRC = os.path.join(ROOT, "01_项目源码")

# 鉴权签名辅助：与业务代码共用 auth.py 的同一份实现，避免算法漂移。
# 压测请求全部经过真实签名链路——服务端每个请求都要算一次 HMAC，
# 所以这里量到的 TPS 已包含验签开销，与「关鉴权跑出来的数」不能直接横比。
sys.path.insert(0, SRC)
sys.path.insert(0, os.path.join(SRC, "scripts"))
import sign_helper  # noqa: E402  (路径设置后再导入)
DATA_DIR = os.path.join(ROOT, "03_数据")
PY = os.path.join(ROOT, "00_运行环境", "python虚拟环境", "Scripts", "python.exe")
SEED = os.path.join(DATA_DIR, "seed_products.py")
TMP_DB = os.path.join(DATA_DIR, "_perf_临时.db")
SERVER_LOG = os.path.join(THIS_DIR, "_perf_server.log")

RESULTS = {}

# ---------- 后端选择（默认 sqlite；设 TEST_BACKEND=mysql 跑真实 MySQL + Redis 生产链路） ----------
BACKEND = os.getenv("TEST_BACKEND", "sqlite").strip().lower()
MYSQL_TEST_DB = os.getenv("TEST_MYSQL_DB", "dianshang_perf").strip()
MYSQL_BASE_URL = os.getenv("TEST_MYSQL_BASE", "mysql+pymysql://root:@127.0.0.1:3307")


def mysql_dsn(db_name: str) -> str:
    return f"{MYSQL_BASE_URL}/{db_name}?charset=utf8mb4"


def prepare_mysql_db():
    """建干净的 MySQL 测试库（与正式库 dianshang 完全隔离）"""
    code = (
        "import pymysql;"
        "admin=pymysql.connect(host='127.0.0.1',port=3307,user='root',password='',charset='utf8mb4',autocommit=True);"
        "a=admin.cursor();"
        f"a.execute('CREATE DATABASE IF NOT EXISTS {MYSQL_TEST_DB} DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci');"
        f"admin.select_db('{MYSQL_TEST_DB}');"
        "a.execute('SHOW TABLES');ts=[r[0] for r in a.fetchall()];"
        "a.execute('SET FOREIGN_KEY_CHECKS=0');"
        "[a.execute('DROP TABLE IF EXISTS `%s`' % t) for t in ts];"
        "admin.close();print('RESET_DB',len(ts))"
    )
    r = subprocess.run([PY, "-c", code], capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=60)
    print(f"  MySQL 测试库 {MYSQL_TEST_DB} 重置：{(r.stdout or '').strip() or (r.stderr or '').strip()[-200:]}")


def drop_mysql_db():
    code = (
        "import pymysql;"
        "c=pymysql.connect(host='127.0.0.1',port=3307,user='root',password='',charset='utf8mb4',autocommit=True);"
        f"c.cursor().execute('DROP DATABASE IF EXISTS {MYSQL_TEST_DB}');c.close();print('DROPPED')"
    )
    r = subprocess.run([PY, "-c", code], capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=60)
    print(f"  测试库 {MYSQL_TEST_DB}：{(r.stdout or '').strip() or (r.stderr or '').strip()[-150:]}")


def clear_redis_cache():
    """清 product:* 缓存，避免上一轮残留值干扰库存断言（Redis 不可用时跳过）"""
    code = (
        "import redis;"
        "r=redis.Redis(host='127.0.0.1',port=6380,decode_responses=False);"
        "ks=list(r.scan_iter('product:*'));"
        "[r.delete(k) for k in ks];print('CLEARED_CACHE',len(ks))"
    )
    try:
        r = subprocess.run([PY, "-c", code], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=30)
        print(f"  Redis 商品缓存清理：{(r.stdout or '').strip() or (r.stderr or '').strip()[-120:]}")
    except Exception as e:
        print(f"  Redis 缓存清理跳过（{e}）")


def db_query(sql: str):
    """按当前后端查一行（表名统一用反引号，sqlite 和 mysql 都认）"""
    if BACKEND == "mysql":
        import pymysql

        c = pymysql.connect(host="127.0.0.1", port=3307, user="root", password="",
                            database=MYSQL_TEST_DB, charset="utf8mb4", autocommit=True)
        try:
            cur = c.cursor()
            cur.execute(sql)
            return cur.fetchone()
        finally:
            c.close()

    import sqlite3

    con = sqlite3.connect(TMP_DB)
    try:
        return con.execute(sql).fetchone()
    finally:
        con.close()


def db_exec(sql: str):
    """按当前后端写一行"""
    if BACKEND == "mysql":
        import pymysql

        c = pymysql.connect(host="127.0.0.1", port=3307, user="root", password="",
                            database=MYSQL_TEST_DB, charset="utf8mb4", autocommit=True)
        try:
            cur = c.cursor()
            cur.execute(sql)
        finally:
            c.close()
        return

    import sqlite3

    con = sqlite3.connect(TMP_DB)
    try:
        con.execute(sql)
        con.commit()
    finally:
        con.close()


def cache_stats() -> dict:
    """读一次缓存统计（拿 hits/misses/lock 计数）"""
    try:
        r = httpx.get(BASE + "/api/cache/stats", timeout=10)
        return r.json().get("data", {})
    except Exception:
        return {}


def pick_free_port(start=8110, end=8199):
    for port in range(start, end + 1):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            if s.connect_ex(("127.0.0.1", port)) != 0:
                return port
    raise RuntimeError("没有空闲端口")


def clean_tmp_db(retries=6, wait=0.5):
    left = []
    for suffix in ("", "-wal", "-shm"):
        p = TMP_DB + suffix
        if not os.path.exists(p):
            continue
        for i in range(retries):
            try:
                os.remove(p)
                break
            except Exception:
                if i == retries - 1:
                    left.append(os.path.basename(p))
                else:
                    time.sleep(wait)
    if left:
        print(f"  [警告] 临时库未删净: {left}")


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


PORT = pick_free_port()
BASE = f"http://127.0.0.1:{PORT}"

# 可选：TEST_AUTH=1 以「鉴权已开启」姿态压测，量出验签带来的真实损耗
if os.getenv("TEST_AUTH", "0").strip().lower() in ("1", "true", "yes"):
    _auth_secret = os.getenv("TEST_AUTH_SECRET", "").strip() or ("bench-" + uuid.uuid4().hex)
    sign_helper.override_secret(_auth_secret)
    env_auth = {"AUTH_ENABLED": "true", "AUTH_SECRET": _auth_secret,
                "AUTH_TIME_WINDOW": os.getenv("AUTH_TIME_WINDOW", "600")}
    print("鉴权模式：开启（TEST_AUTH=1），压测数值含签名校验开销")
else:
    # 显式关闭：.env 里默认 AUTH_ENABLED=true（演示/生产开鉴权）。
    # 不覆盖的话被测服务会开鉴权、而压测客户端不带签名 → 全量 401，
    # 无鉴权基线会被静默压测成 0 QPS。
    env_auth = {"AUTH_ENABLED": "false"}

# 本次压测服务端是否真的开着鉴权：决定客户端要不要挂签名 hook。
# 必须看 TEST_AUTH 标志，而不是 bool(env_auth)——后者在「显式关闭」时同样非空。
AUTH_ON = os.getenv("TEST_AUTH", "0").strip().lower() in ("1", "true", "yes")


def http_client(timeout=30):
    """建一个 client；只有在 TEST_AUTH=1 的鉴权模式下才挂签名 hook。

    每个线程自己建 client（连接池不跨线程共享），所以工厂函数比全局 client 更合适；
    签名用 hook 现签，不能一次性写进 headers——服务端防重放，一个签名只认一次。

    为什么 hook 要跟着 TEST_AUTH 走：hook 每发一个请求都要解析 params、算 HMAC，
    鉴权关闭时挂上去纯属白烧 CPU，会把这个「无鉴权基线」压测得偏低、与历史数据不可比。
    """
    c = httpx.Client(base_url=BASE, timeout=timeout)
    if AUTH_ON:
        sign_helper.install_declared_identity(c)
    return c
env = dict(os.environ)
env["PYTHONIOENCODING"] = "utf-8"
env["DB_BACKEND"] = BACKEND
if BACKEND == "mysql":
    env["DB_URL"] = mysql_dsn(MYSQL_TEST_DB)
    env.pop("SQLITE_PATH", None)
else:
    env["SQLITE_PATH"] = TMP_DB
env.update(env_auth)   # TEST_AUTH=1 时把鉴权参数透给被测服务

# ---------- 建库 + 灌种子 + 把商品 2 库存压到 50（方便验证超卖） ----------
clear_redis_cache()
if BACKEND == "mysql":
    prepare_mysql_db()
    print(f"准备数据：MySQL 测试库 {MYSQL_TEST_DB}")
else:
    clean_tmp_db()
    print("准备临时库...")
r = subprocess.run([PY, SEED], cwd=SRC, env=env, capture_output=True, text=True,
                   encoding="utf-8", errors="replace")
if r.returncode != 0:
    print(r.stdout[-1000:], r.stderr[-1000:])
    raise SystemExit(3)

db_exec("UPDATE product SET stock = 50 WHERE id = 2")
db_exec("UPDATE product SET stock = 500 WHERE id = 3")   # 幂等场景要用充足库存，否则撞上"库存不足"干扰判断
print("商品2（星海入门降噪耳机）库存已设为 50，用于超卖验证")

log = open(SERVER_LOG, "w", encoding="utf-8")
proc = subprocess.Popen(
    [PY, "-m", "uvicorn", "main:app", "--host", "127.0.0.1", "--port", str(PORT)],
    cwd=SRC, env=env, stdout=log, stderr=subprocess.STDOUT,
)

try:
    ready = False
    t0 = time.time()
    for _ in range(40):
        try:
            if httpx.get(BASE + "/health", timeout=2).status_code == 200:
                ready = True
                break
        except Exception:
            pass
        time.sleep(0.5)
    print(f"服务就绪: {ready} (port {PORT}, {time.time() - t0:.1f}s)")
    if not ready:
        raise SystemExit(1)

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
            return True   # 库存不足返回 400，属于预期的业务拒绝，不算异常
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
        # 分布式锁取证：加锁成功次数 = 实际下的单数，加锁失败次数 = 排队超时的并发数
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
                idem_fail.append((r.status_code, r.text[:120]))
            return False
    s3_before = cache_stats()
    lats_i, errs_i, wall_i = run_threads(idem_task, 20)
    s3_after = cache_stats()
    _r = db_query("SELECT COUNT(*), COALESCE(SUM(quantity),0) FROM `order_item` WHERE product_id=3")
    rows = (int(_r[0] or 0), float(_r[1] or 0))
    RESULTS["s3_idem"] = {
        "scenario": "并发幂等下单",
        "concurrent_threads": 20,
        "http_200": len(idem_nos),
        "distinct_order_no": len(set(idem_nos)),
        "db_order_rows": rows[0],
        "db_stock_units": rows[1],
        "idempotent_ok": len(set(idem_nos)) == 1 and rows[0] == 1,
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
    stop_at = time.time() + 10
    ml_lats, ml_err, ml_cnt = [], [0], [0]
    ml_fail = []
    mlock = threading.Lock()
    def mixed_task(i):
        my_pid = 4 + (i % 8)          # 每个线程独占一个商品，避免多线程对同一 (user,product) 先加后删互相踩踏
        with http_client(30) as c:
            k = 0
            while time.time() < stop_at:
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
                    ok = r.status_code == 200
                except Exception as e:
                    ok = False
                    with mlock:
                        if len(ml_fail) < 8:
                            ml_fail.append(("EXC", str(e)[:100]))
                dt = time.perf_counter() - t0
                with mlock:
                    ml_lats.append(dt)
                    ml_cnt[0] += 1
                    if not ok:
                        ml_err[0] += 1
                        if len(ml_fail) < 8:
                            ml_fail.append((r.status_code, r.text[:120]))
        return True
    run_threads(mixed_task, 8)
    RESULTS["s5_mixed"] = summarize("混合负载（读7:写3，8线程，10秒）",
                                    ml_lats, ml_err[0], 10.0)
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
    pack = len(hot_ids)
    print(f"   后端={RESULTS['s6_cache']['backend']} 读 {d_reads} 次 / 命中 {d_hits} / 穿透 {d_miss}"
          f" / 命中率 {RESULTS['s6_cache']['hit_rate_pct']}%（理论穿透上限 {pack} 次）")

    # ================= 数据库落库核对 =================
    tables = {}
    for t in ["product", "user", "order", "order_item", "stock_log", "idempotency_key", "cart_item"]:
        tables[t] = int(db_query("SELECT COUNT(*) FROM `%s`" % t)[0] or 0)
    RESULTS["db"] = tables
    RESULTS["db_backend"] = "mysql" if BACKEND == "mysql" else "sqlite"
    try:
        hd = httpx.get(BASE + "/health", timeout=10).json().get("data", {})
        RESULTS["cache_mode"] = hd.get("cache_mode")
        RESULTS["db_health"] = hd.get("database")
    except Exception:
        RESULTS["cache_mode"] = s6_after.get("backend")

finally:
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except Exception:
        proc.kill()
        try:
            proc.wait(timeout=5)
        except Exception:
            pass
    log.close()
    print("\n服务已停止")
    time.sleep(1)
    if BACKEND == "mysql":
        drop_mysql_db()
    else:
        clean_tmp_db()

print("\n===== RESULT_JSON_BEGIN =====")
print(json.dumps(RESULTS, ensure_ascii=False, indent=2))
print("===== RESULT_JSON_END =====")
