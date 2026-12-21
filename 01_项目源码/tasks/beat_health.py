"""调度器活性检查，订单完成情况另看扫描状态。"""
import socket


def heartbeat_key(namespace):
    return f"{namespace}:tick:{socket.gethostname()}"


def healthy():
    from redis import Redis
    from config import CELERY_BEAT_NAMESPACE, REDIS_URL

    with Redis.from_url(REDIS_URL, protocol=2, socket_connect_timeout=2, socket_timeout=2) as client:
        return client.ttl(heartbeat_key(CELERY_BEAT_NAMESPACE)) > 0


if __name__ == "__main__":
    try:
        ready = healthy()
    except Exception:
        ready = False
    raise SystemExit(0 if ready else 1)
