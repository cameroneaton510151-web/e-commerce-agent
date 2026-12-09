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

import threading
import time
from typing import Any, Dict, Optional, Tuple

from config import REDIS_URL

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
_conn_attempted = False      # 只尝试连一次，避免每次都卡 1 秒超时
_conn_mode = "未初始化"


def _get_redis():
    """返回 Redis 客户端；连不上返回 None（触发降级）"""
    global _redis_client, _conn_attempted, _conn_mode

    if _conn_attempted:
        return _redis_client

    _conn_attempted = True
    try:
        import redis

        # socket_connect_timeout 设小一点：连不上要快速失败，不能让接口卡住
        client = redis.from_url(
            REDIS_URL,
            socket_connect_timeout=1,
            socket_timeout=2,
            decode_responses=False,  # 存的是 pickle，不解码
            # 显式用 RESP2：本地 Redis 5.0 不支持 RESP3 的 HELLO 握手，
            # 不写这一行会每次连接都打一条 fallback 警告
            protocol=2,
        )
        client.ping()
        _redis_client = client
        _conn_mode = "Redis"
        print(f"[缓存] 已连接 Redis：{REDIS_URL}")
    except Exception as e:
        _redis_client = None
        _conn_mode = "进程内字典（降级）"
        print(f"[缓存] Redis 不可用，降级为进程内字典：{type(e).__name__}")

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
            import pickle

            client.setex(key, ttl_seconds, pickle.dumps(value))
            return True
        except Exception as e:
            print(f"[缓存] Redis 写入失败，改走本地：{e}")

    with _local_store_lock:
        _local_store[key] = (value, time.time() + ttl_seconds)
    return True


def read_value(key: str) -> Any:
    """读缓存，不存在或已过期返回 None（同时记录命中/未命中）"""
    client = _get_redis()

    if client is not None:
        try:
            import pickle

            raw = client.get(key)
            if raw is not None:
                _bump("hits")
                return pickle.loads(raw)
            _bump("misses")
            return None
        except Exception as e:
            print(f"[缓存] Redis 读取失败，改走本地：{e}")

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
            pass

    with _local_store_lock:
        _local_store.pop(key, None)
    return True


# ==================== 分布式锁 ====================
def try_lock(lock_name: str, ttl_seconds: int = 10, wait_seconds: int = 3) -> bool:
    """
    加锁。成功返回 True，被别处占用返回 False。
    过期秒是兜底：万一程序崩了没释放锁，到期自动释放，不会永久死锁。
    等待秒是重试窗口：在这段时间内每隔 100 毫秒重试一次。
    """
    client = _get_redis()
    deadline = time.time() + wait_seconds

    while True:
        if client is not None:
            try:
                # SET NX EX 是 Redis 里加锁的原子操作
                success = client.set(lock_name, b"1", nx=True, ex=ttl_seconds)
                if success:
                    _bump("lock_acquired")
                    return True
            except Exception:
                pass
        else:
            with _local_store_lock:
                holder_expire = _local_locks.get(lock_name)
                if holder_expire is None or time.time() > holder_expire:
                    _local_locks[lock_name] = time.time() + ttl_seconds
                    _bump("lock_acquired")
                    return True

        if time.time() >= deadline:
            _bump("lock_failed")
            return False
        time.sleep(0.1)


def release_lock(lock_name: str) -> None:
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
