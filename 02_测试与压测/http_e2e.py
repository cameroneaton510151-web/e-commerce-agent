# -*- coding: utf-8 -*-
"""
真实 HTTP 端到端验证（归档版）
==============================
流程：自动选端口 -> 建独立临时库并灌种子数据 -> 起真实 uvicorn 进程
      -> 走真实网络请求验证 16 项业务闭环 -> 关服务 -> 删临时库

与旧版的区别（旧版散落在会话临时目录里）：
1. 路径全部基于本文件位置推导，项目整体搬到别的磁盘/别的电脑也能直接跑
2. 使用独立临时库（03_数据\\_e2e_临时.db），不再往正式库写测试数据，
   跑完自动删除，正式库不会被污染
3. 端口自动避让，8000/8002 被占用时自动往上找空位，不会撞端口
4. 退出码：全通过为 0，有失败为 1，方便接 CI

运行方式（在项目根目录执行，用虚拟环境的 python）：
    00_运行环境\\python虚拟环境\\Scripts\\python.exe 02_测试与压测\\http_e2e.py
"""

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

try:
    import httpx
except ImportError:
    print("缺少 httpx，请用项目的虚拟环境运行，例如：")
    print(r"  00_运行环境\python虚拟环境\Scripts\python.exe 02_测试与压测\http_e2e.py")
    sys.exit(2)

# ---------- 路径（全部自适应，不含任何绝对路径） ----------
THIS_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(THIS_DIR)
SRC = os.path.join(ROOT, "01_项目源码")
DATA_DIR = os.path.join(ROOT, "03_数据")
PY = os.path.join(ROOT, "00_运行环境", "python虚拟环境", "Scripts", "python.exe")
SEED = os.path.join(DATA_DIR, "seed_products.py")
TMP_DB = os.path.join(DATA_DIR, "_e2e_临时.db")
SERVER_LOG = os.path.join(THIS_DIR, "_e2e_server.log")

# 鉴权签名辅助：与业务代码共用同一份实现（auth.py），避免算法在两边各写一遍后漂移
sys.path.insert(0, SRC)
sys.path.insert(0, os.path.join(SRC, "scripts"))
import sign_helper  # noqa: E402  (路径设置后再导入)

# ---------- 后端选择（默认 sqlite，设 TEST_BACKEND=mysql 则跑真实 MySQL） ----------
# sqlite：用 03_数据\_e2e_临时.db，跑完删除，零依赖，任何人拿到项目都能一键复跑
# mysql ：用独立库 dianshang_e2e（端口 3307），跑完 DROP，正式库 dianshang 不受影响
BACKEND = os.getenv("TEST_BACKEND", "sqlite").strip().lower()
MYSQL_TEST_DB = os.getenv("TEST_MYSQL_DB", "dianshang_e2e").strip()
MYSQL_BASE_URL = os.getenv("TEST_MYSQL_BASE", "mysql+pymysql://root:@127.0.0.1:3307")


def mysql_dsn(db_name: str) -> str:
    return f"{MYSQL_BASE_URL}/{db_name}?charset=utf8mb4"


def mysql_exec(sql: str, db_name: str = "", timeout: int = 30):
    """用项目虚拟环境里的 pymysql 执行一条管理类 SQL（建库/删库/清表）"""
    code = (
        "import sys,pymysql;"
        f"c=pymysql.connect(host='127.0.0.1',port=3307,user='root',password='',charset='utf8mb4',autocommit=True"
        + (f",database='{db_name}'" if db_name else "")
        + ");"
        f"cur=c.cursor();cur.execute({sql!r});c.close();print('SQL_OK')"
    )
    r = subprocess.run([PY, "-c", code], capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=timeout)
    return r.returncode == 0, (r.stdout or "") + (r.stderr or "")


def prepare_mysql_db():
    """建一个干净的测试库：不存在就建，存在就清空所有表"""
    ok, out = mysql_exec(f"CREATE DATABASE IF NOT EXISTS {MYSQL_TEST_DB} "
                         "DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci")
    if not ok:
        print(f"建库失败：{out[-500:]}")
        raise SystemExit(4)
    # 取出现有表名逐个 DROP（首次跑时表还不存在，忽略失败）
    code = (
        "import pymysql;"
        "c=pymysql.connect(host='127.0.0.1',port=3307,user='root',password='',"
        f"charset='utf8mb4',database='{MYSQL_TEST_DB}',autocommit=True);"
        "cur=c.cursor();cur.execute('SHOW TABLES');ts=[r[0] for r in cur.fetchall()];"
        "cur.execute('SET FOREIGN_KEY_CHECKS=0');"
        "[cur.execute('DROP TABLE IF EXISTS `%s`' % t) for t in ts];"
        "c.close();print('CLEARED',len(ts))"
    )
    r = subprocess.run([PY, "-c", code], capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=60)
    print(f"  MySQL 测试库 {MYSQL_TEST_DB} 已重置：{(r.stdout or '').strip() or (r.stderr or '')[-200:]}")


def drop_mysql_db():
    ok, out = mysql_exec(f"DROP DATABASE IF EXISTS {MYSQL_TEST_DB}")
    print(f"  测试库 {MYSQL_TEST_DB} {'已删除' if ok else '删除失败：' + out[-200:]}")


def clear_redis_cache():
    """
    清掉 Redis 里的商品缓存（只删 product:* 前缀，不动别的键）。
    为什么必须清：商品详情缓存 TTL 300 秒会跨脚本运行存活，数据库重置了、缓存还是上一轮的值，
    会出现「下单前库存 118、扣减后还是 118」这种假失败。Redis 不可用时静默跳过。
    """
    code = (
        "import redis;"
        "r=redis.Redis(host='127.0.0.1',port=6380,decode_responses=False);"
        "ks=list(r.scan_iter('product:*'));"
        "[r.delete(k) for k in ks];print('CLEARED_CACHE',len(ks))"
    )
    try:
        r = subprocess.run([PY, "-c", code], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=30)
        msg = (r.stdout or "").strip() or (r.stderr or "").strip()[-120:]
        print(f"  Redis 商品缓存清理：{msg}")
    except Exception as e:
        print(f"  Redis 缓存清理跳过（{e}）")


def pick_free_port(start=8010, end=8099):
    """从 start 开始找一个没被占用的端口，避免撞上 8000 标配端口"""
    for port in range(start, end + 1):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            if s.connect_ex(("127.0.0.1", port)) != 0:
                return port
    raise RuntimeError(f"{start}-{end} 之间没有空闲端口")


def clean_tmp_db(retries=6, wait=0.5):
    """删临时库。Windows 上刚结束的服务进程可能还占着文件句柄，所以要重试几次"""
    remaining = []
    for suffix in ("", "-wal", "-shm"):
        p = TMP_DB + suffix
        if not os.path.exists(p):
            continue
        for i in range(retries):
            try:
                os.remove(p)
                break
            except Exception as e:
                if i == retries - 1:
                    remaining.append(f"{os.path.basename(p)}: {e}")
                else:
                    time.sleep(wait)
    if remaining:
        for msg in remaining:
            print(f"  [警告] 临时库删除失败（可手动删除 03_数据\\{msg}）")


def build_tmp_db(env):
    """准备干净数据：sqlite 建临时库，mysql 重置独立测试库，然后灌种子"""
    clear_redis_cache()
    if BACKEND == "mysql":
        prepare_mysql_db()
        print(f"灌种子数据 -> MySQL 库 {MYSQL_TEST_DB}")
    else:
        clean_tmp_db()
        print(f"灌种子数据 -> {os.path.basename(TMP_DB)}")
    r = subprocess.run([PY, SEED], cwd=SRC, env=env, capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    if r.returncode != 0:
        print("种子数据灌入失败：")
        print((r.stdout or "")[-1500:])
        print((r.stderr or "")[-1500:])
        raise SystemExit(3)
    tail = [ln for ln in (r.stdout or "").splitlines() if ln.strip()][-3:]
    for ln in tail:
        print("  " + ln)


PORT = pick_free_port()
BASE = f"http://127.0.0.1:{PORT}"

env = dict(os.environ)
env["PYTHONIOENCODING"] = "utf-8"
env["DB_BACKEND"] = BACKEND
if BACKEND == "mysql":
    env["DB_URL"] = mysql_dsn(MYSQL_TEST_DB)   # 关键：指向独立测试库，不是正式库
    env.pop("SQLITE_PATH", None)
else:
    env["SQLITE_PATH"] = TMP_DB                 # 关键：把测试数据写到独立临时库

# 可选：TEST_AUTH=1 让这一轮以「鉴权已开启」的姿态跑，用来验证鉴权不会打断业务闭环
# （默认不开：什么都不设时，跑的就是最贴近用户本机默认配置的那条路径）
TEST_AUTH = os.getenv("TEST_AUTH", "0").strip().lower() in ("1", "true", "yes")
if TEST_AUTH:
    # 临时密钥：写死常量会让「换个密钥就整体失效」这类问题永远测不出来
    auth_secret = os.getenv("TEST_AUTH_SECRET", "").strip() or ("e2e-" + uuid.uuid4().hex)
    sign_helper.override_secret(auth_secret)   # 脚本进程用同一把密钥签名
    env["AUTH_ENABLED"] = "true"
    env["AUTH_SECRET"] = auth_secret
    env["AUTH_TIME_WINDOW"] = env.get("AUTH_TIME_WINDOW", "600")
    env["AUTH_REPLAY_PROTECTION"] = env.get("AUTH_REPLAY_PROTECTION", "true")
    print("鉴权模式: 开启（TEST_AUTH=1）")
else:
    # 显式关闭：.env 默认 AUTH_ENABLED=true（演示/生产开鉴权）。
    # 不覆盖的话被测服务会开鉴权、而脚本不带签名 → 全部 401，
    # 业务用例会成片失败且看不出根因。
    env["AUTH_ENABLED"] = "false"

build_tmp_db(env)

log = open(SERVER_LOG, "w", encoding="utf-8")
proc = subprocess.Popen(
    [PY, "-m", "uvicorn", "main:app", "--host", "127.0.0.1", "--port", str(PORT)],
    cwd=SRC, env=env, stdout=log, stderr=subprocess.STDOUT,
)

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
    print(f"服务就绪: {ready} (port {PORT}, 用时 {time.time() - t0:.1f}s)")
    if not ready:
        raise SystemExit(1)

    with httpx.Client(base_url=BASE, timeout=20) as c:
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
        b2_no = b2.get("order_no") or body.get("order_no")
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
    time.sleep(1)          # 等文件句柄释放，否则 Windows 上删不掉临时库
    if BACKEND == "mysql":
        drop_mysql_db()
        print("MySQL 测试库已清理（正式库 dianshang 未被改动）")
    else:
        clean_tmp_db()
        print("临时库已清理（正式库未被改动）")

print(f"\n结果: PASS={ok} FAIL={fail}")
sys.exit(0 if fail == 0 else 1)
