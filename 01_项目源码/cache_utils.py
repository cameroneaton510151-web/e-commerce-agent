# -*- coding: utf-8 -*-
"""
缓存工具（Redis 封装 + 自动降级）
=================================
项目里商品详情要缓存、下单要加分布式锁，这些都依赖 Redis。
但开发调试时 Redis 经常没开，如果直接调 redis 客户端，一报错整个接口就 500。

所以这里做了「降级」：连不上 Redis 就自动用进程内字典顶上，
接口照常能跑，只是缓存不跨进程、重启就丢。生产环境 Redis 正常时走真缓存。

★ 降级的真实限制（面试要主动说清楚，别说成"等价替代"）：
降级到进程内字典后，多进程（uvicorn 开多个 worker）之间缓存不共享，
分布式锁也只在单进程内有效。所以降级只是「让开发不被阻塞」，不是「替代 Redis」。
"""

import json
import logging
import config
import threading
import time
import uuid
from typing import Any, Dict, Optional, Tuple

from config import REDIS_URL, PRODUCT_CACHE_PREFIX

logger = logging.getLogger(__name__)


def product_key(product_id: int) -> str:
    return f"{PRODUCT_CACHE_PREFIX}{product_id}"



# ==================== 降级用的进程内存储 ====================
_local_store: Dict[str, Tuple[Any, float]] = {}  # 键 -> (值, 过期时间戳)
_local_locks: Dict[str, float] = {}              # 锁名 -> 过期时间戳
_local_store_lock = threading.Lock()                 # 保护上面两个字典的线程锁


# ==================== 运行统计（给健康检查 / 验收用） ====================
# 只要能说出「命中了多少次、穿透了多少次」，缓存到底有没有起作用就不用猜。
# 这几个计数器只增不减，进程重启归零，够用来做验收和压测取证。
_stats = {
    "hits": 0,           # 读缓存命中
    "misses": 0,         # 读缓存未命中（穿透到数据库）
    "writes": 0,         # 写缓存
    "deletes": 0,        # 删缓存
    "lock_acquired": 0,  # 分布式锁加锁成功
    "lock_failed": 0,    # 分布式锁等待超时失败
}
_stats_lock = threading.Lock()


def _bump(name: str, n: int = 1) -> None:
    """线程安全地给计数器加数"""
    with _stats_lock:
        _stats[name] = _stats.get(name, 0) + n


def get_cache_stats() -> Dict[str, Any]:
    """
    返回缓存运行统计：命中次数、穿透次数、命中率、当前后端。
    命中率 = hits / (hits + misses)，还没读过时返回 None（不是 0，避免误读成"命中率为 0"）。
    """
    _get_redis()
    with _stats_lock:
        snapshot = dict(_stats)
    total = snapshot["hits"] + snapshot["misses"]
    return {
        "backend": _conn_mode,
        "hits": snapshot["hits"],
        "misses": snapshot["misses"],
        "reads": total,
        "hit_rate_pct": round(snapshot["hits"] * 100.0 / total, 2) if total else None,
        "writes": snapshot["writes"],
        "deletes": snapshot["deletes"],
        "lock_acquired": snapshot["lock_acquired"],
        "lock_failed": snapshot["lock_failed"],
    }


# ==================== Redis 客户端（懒加载单例） ====================
_redis_client: Optional[Any] = None
_conn_mode = "未初始化"
_connect_guard = threading.Lock()
_next_retry = 0.0


def _get_redis():
    """冷启动串行连接，临时失败后限频重试。"""
    global _redis_client, _conn_mode, _next_retry
    if _redis_client is not None:
        return _redis_client
    if not REDIS_URL:
        _conn_mode = "进程内字典（降级）"
        return None
    with _connect_guard:
        if _redis_client is not None or time.monotonic() < _next_retry:
            return _redis_client
        try:
            import redis
            from redis.backoff import NoBackoff
            from redis.retry import Retry
            client = redis.from_url(REDIS_URL, socket_connect_timeout=1, socket_timeout=2,
                                    decode_responses=False, protocol=2,
                                    retry=Retry(NoBackoff(), 0))
            client.ping()
            _redis_client = client
            _conn_mode = "Redis"
            logger.info("Redis 已连接")
        except Exception as exc:
            _next_retry = time.monotonic() + 10
            _conn_mode = "进程内字典（降级）"
            logger.warning("Redis 不可用 error=%s", type(exc).__name__)
        return _redis_client


def current_cache_mode() -> str:
    """给健康检查接口用，返回当前实际生效的缓存模式"""
    _get_redis()
    return _conn_mode


# ==================== 基础读写 ====================
def write_value(key: str, value: Any, ttl_seconds: int = 300) -> bool:
    """写入缓存，过期秒数默认 5 分钟"""
    client = _get_redis()
    _bump("writes")

    if client is not None:
        try:
            client.setex(key, ttl_seconds, json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8"))
            return True
        except Exception as exc:
            logger.warning("缓存写入失败 error=%s", type(exc).__name__)
            return False

    with _local_store_lock:
        _local_store[key] = (value, time.time() + ttl_seconds)
    return True


def set_if_absent(key: str, ttl_seconds: int = 300) -> Optional[bool]:
    """仅当键不存在时写入（等价 ``SET key val NX EX ttl``）。

    返回值是三态，调用方必须三种都处理，不能当布尔用：
    - ``True``  ：本次写入成功，说明「第一次见」
    - ``False`` ：键已存在，说明「重复了」
    - ``None``  ：读写后端整体不可用，**判断不了**

    为什么要三态：鉴权的防重放（nonce 去重）依赖这个原语。若把 ``None``
    当成 ``False``，Redis 一抖动就会把所有正常请求判成重放；若当成 ``True``，
    就等于静默关掉了防护。两种「猜」都是错的，所以必须让调用方显式决策。

    Redis 不可用时降级到进程内字典——注意此时只在**本进程内**去重，
    多 worker 之间不共享，属于已知的降级边界（见 04_文档/鉴权与BFF说明.md）。
    """
    client = _get_redis()
    _bump("writes")

    if client is not None:
        try:
            # nx=True + ex 保证「判重 + 占位 + 过期」是一步原子操作，
            # 拆成 get 再 set 会在并发下双双通过，防重放就形同虚设。
            return bool(client.set(key, b"1", nx=True, ex=ttl_seconds))
        except Exception as e:
            logger.warning("缓存判重失败 error=%s", type(e).__name__)
            return None

    if config.REDIS_REQUIRED:
        return None
    with _local_store_lock:
        entry = _local_store.get(key)
        if entry and time.time() <= entry[1]:
            return False
        _local_store[key] = (True, time.time() + ttl_seconds)
        return True


def read_value(key: str) -> Any:
    """读缓存，不存在或已过期返回 None（同时记录命中/未命中）"""
    client = _get_redis()

    if client is not None:
        try:
            raw = client.get(key)
            if raw is not None:
                value = json.loads(raw)
                _bump("hits")
                return value
        except Exception as exc:
            logger.warning("缓存不可用 error=%s", type(exc).__name__)
        _bump("misses")
        return None

    with _local_store_lock:
        entry = _local_store.get(key)
        if not entry:
            _bump("misses")
            return None
        value, expire_time = entry
        if time.time() > expire_time:
            _local_store.pop(key, None)  # 惰性删除：读的时候发现过期才删
            _bump("misses")
            return None
        _bump("hits")
        return value


def delete(key: str) -> bool:
    """删除缓存（商品改价、库存变动后要调这个，否则前端读到脏数据）"""
    client = _get_redis()
    _bump("deletes")

    if client is not None:
        try:
            client.delete(key)
            return True
        except Exception:
            return False

    with _local_store_lock:
        _local_store.pop(key, None)
    return True


# ==================== 分布式锁 ====================
# ★ 为什么锁的值必须是「持有者 token」而不是常量 b"1"：
#   锁有 TTL。一旦持有者跑得比 TTL 还久（比如扫描任务卡在一条慢 SQL 上），
#   Redis 会自动释放，另一个 worker 合法地抢到锁；此时原来那个早已过期的
#   持有者如果直接 DELETE 键，删掉的是**别人**的锁 —— 第三个 worker 立刻也能进，
#   互斥彻底失效。所以：加锁写入唯一 token，释放 / 续期都用 Lua 比较 token 再操作，
#   把「读-比较-删除」压成一次原子操作。
_UNLOCK_SCRIPT = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('del', KEYS[1])
end
return 0
"""

_REFRESH_SCRIPT = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('expire', KEYS[1], tonumber(ARGV[2]))
end
return 0
"""

#: 锁名 -> 本进程通过 try_lock / try_lock_owned 拿到的 token（供 release_lock 安全释放）
_local_lock_tokens: Dict[str, str] = {}

#: 是否发生过「Redis 锁操作异常 → 退回进程内锁」。只增不减，给状态接口如实披露用。
_lock_degraded = False


def _acquire_once(lock_name: str, ttl_seconds: int):
    """不等待、不计统计地抢一次锁。成功返回持有者 token，失败返回 None。

    单独抽出来是为了让 ``try_lock`` 的 3 秒重试窗口不会把每次重试都算成一次
    「加锁失败」，否则 ``lock_failed`` 统计会被重试放大几十倍，验收时失真。
    """
    global _lock_degraded
    token = uuid.uuid4().hex
    client = _get_redis()

    if client is not None:
        try:
            # SET NX EX 是 Redis 里加锁的原子操作：不存在才写入，同时带上过期时间
            if client.set(lock_name, token.encode("utf-8"), nx=True, ex=max(int(ttl_seconds), 1)):
                with _local_store_lock:
                    _local_lock_tokens[lock_name] = token
                return token
            return None
        except Exception as e:
            # 命令本身失败（连接断了 / 权限不对）：不再继续重试，退回下面的进程内锁，
            # 保证业务不至于全面停摆；同时打上降级标记，让状态接口把这件事说出来。
            _lock_degraded = True
            print(f"[缓存] Redis 加锁异常，退回进程内锁：{type(e).__name__}")

    # 降级：进程内字典。只在单进程内有效，跨进程无能为力（下面 lock_state 会说明）
    with _local_store_lock:
        holder_expire = _local_locks.get(lock_name)
        if holder_expire is None or time.time() > holder_expire:
            _local_locks[lock_name] = time.time() + ttl_seconds
            _local_lock_tokens[lock_name] = token
            return token
    return None


def try_lock_owned(lock_name: str, ttl_seconds: int = 10, wait_seconds: float = 0) -> Optional[str]:
    deadline = time.monotonic() + max(0, wait_seconds)
    while True:
        token = _acquire_once(lock_name, ttl_seconds)
        if token or time.monotonic() >= deadline:
            _bump("lock_acquired" if token else "lock_failed")
            return token
        time.sleep(0.03)


def refresh_lock(lock_name: str, token: str, ttl_seconds: int = 10) -> bool:
    """续期（只有 token 匹配才续）。返回 True 表示锁仍归本持有者。

    返回 False 是重要信号：说明本轮的锁已经过期并被别人拿走了，
    调用方应当停止工作（scan_guard 会据此中止本轮并留下证据）。
    """
    if not token:
        return False
    client = _get_redis()

    if client is not None:
        try:
            # tonumber 之后 expire 需要整数秒，向上取整避免 0 秒直接删键
            result = client.eval(_REFRESH_SCRIPT, 1, lock_name, token, int(max(ttl_seconds, 1)))
            return bool(result)
        except Exception as e:
            global _lock_degraded
            _lock_degraded = True
            print(f"[缓存] Redis 锁续期异常，退回进程内续期：{type(e).__name__}")
            with _local_store_lock:
                if _local_lock_tokens.get(lock_name) != token:
                    return False
                _local_locks[lock_name] = time.time() + ttl_seconds
                return True

    with _local_store_lock:
        if _local_lock_tokens.get(lock_name) != token:
            return False
        _local_locks[lock_name] = time.time() + ttl_seconds
        return True


def release_lock_owned(lock_name: str, token: str) -> bool:
    """只释放自己持有的锁（token 不匹配就什么都不做）。返回是否真的删掉了。"""
    if not token:
        return False
    client = _get_redis()

    if client is not None:
        try:
            deleted = bool(client.eval(_UNLOCK_SCRIPT, 1, lock_name, token))
            if deleted:
                with _local_store_lock:
                    if _local_lock_tokens.get(lock_name) == token:
                        _local_lock_tokens.pop(lock_name, None)
            return deleted
        except Exception as e:
            global _lock_degraded
            _lock_degraded = True
            print(f"[缓存] Redis 释放锁异常，退回进程内释放：{type(e).__name__}")
            with _local_store_lock:
                matched = _local_lock_tokens.get(lock_name) == token
                if matched:
                    _local_lock_tokens.pop(lock_name, None)
                    _local_locks.pop(lock_name, None)
                return matched

    with _local_store_lock:
        if _local_lock_tokens.get(lock_name) != token:
            return False
        _local_lock_tokens.pop(lock_name, None)
        _local_locks.pop(lock_name, None)
        return True


def lock_state(lock_name: str) -> Dict[str, Any]:
    """只读地查一把锁当前的状态（给可观测接口用，不改任何东西）。

    返回 ``backend``（Redis / 降级模式）、``held``、``ttl_seconds``、``scope``、``error``。
    ``held=None`` 表示**查不到**（Redis 命令异常），绝不冒充 False ——
    「确认没人持有」和「不知道谁持有」在排障时是两件完全不同的事。
    """
    client = _get_redis()

    if client is not None:
        try:
            held = bool(client.exists(lock_name))
            ttl_ms = client.pttl(lock_name)
            ttl_seconds = (
                round(ttl_ms / 1000.0, 3)
                if isinstance(ttl_ms, int) and ttl_ms >= 0
                else None
            )
            return {
                "backend": _conn_mode,
                "scope": "shared",  # 跨进程 / 跨机器共享
                "held": held,
                "ttl_seconds": ttl_seconds,
                "degraded": _lock_degraded,
                "error": None,
            }
        except Exception as e:
            with _local_store_lock:
                expire = _local_locks.get(lock_name)
                held_local = expire is not None and time.time() <= expire
            return {
                "backend": _conn_mode,
                "scope": "process",  # 此刻只能看到本进程的锁
                # ★ 跨进程到底有没有人持锁，这里**查不到**，所以给 None 而不是 False。
                #   把「不知道」返回成「没人持有」，是排障时最坑的一种谎报。
                "held": None,
                "local_held": held_local,
                "ttl_seconds": None,
                "degraded": True,
                "error": type(e).__name__,
            }

    with _local_store_lock:
        expire = _local_locks.get(lock_name)
        held = expire is not None and time.time() <= expire
        ttl_seconds = round(expire - time.time(), 3) if held else None
    return {
        "backend": _conn_mode,
        "scope": "process",  # 只在当前进程内有效，看不到别的进程
        "held": held,
        "ttl_seconds": ttl_seconds,
        "degraded": True,
        "error": None,
    }


def try_lock(lock_name: str, ttl_seconds: int = 10, wait_seconds: int = 3) -> bool:
    """
    加锁。成功返回 True，被别处占用返回 False。
    过期秒是兜底：万一程序崩了没释放锁，到期自动释放，不会永久死锁。
    等待秒是重试窗口：在这段时间内每隔 100 毫秒重试一次。

    需要 token 去做「安全释放 / 续期」的场景请用 :func:`try_lock_owned`；
    本函数保留原签名给下单防连点这类「只要互斥、不需要续期」的调用方用。
    """
    deadline = time.time() + wait_seconds

    while True:
        if _acquire_once(lock_name, ttl_seconds) is not None:
            _bump("lock_acquired")
            return True
        if time.time() >= deadline:
            _bump("lock_failed")
            return False
        time.sleep(0.1)


def release_lock(lock_name: str) -> None:
    """释放锁。若本进程记录过这把锁的 token，则只删自己的锁；
    没有 token 记录（旧调用路径）时退化为直接删除，保持既有行为。"""
    with _local_store_lock:
        token = _local_lock_tokens.get(lock_name)

    if token:
        release_lock_owned(lock_name, token)
        return

    client = _get_redis()

    if client is not None:
        try:
            client.delete(lock_name)
            return
        except Exception:
            pass

    with _local_store_lock:
        _local_locks.pop(lock_name, None)


# ==================== 自检 ====================
if __name__ == "__main__":
    print(f"当前模式：{current_cache_mode()}\n")

    print("1. 测试读写")
    write_value("自检键", {"Product": "耳机", "price": 599}, ttl_seconds=60)
    print(f"   读回：{read_value('自检键')}")

    print("2. 测试过期（等 2 秒，设 1 秒过期）")
    write_value("短期键", "会过期", ttl_seconds=1)
    time.sleep(2)
    print(f"   读回：{read_value('短期键')}（None 表示已过期，正确）")

    print("3. 测试删除")
    delete("自检键")
    print(f"   读回：{read_value('自检键')}（None 表示已删，正确）")

    print("4. 测试锁")
    print(f"   第一次加锁：{try_lock('测试锁')}")
    print(f"   第二次加锁（应失败）：{try_lock('测试锁', wait_seconds=0)}")
    release_lock("测试锁")
    print(f"   释放后再加锁（应成功）：{try_lock('测试锁')}")

    print("\n自检结束")
