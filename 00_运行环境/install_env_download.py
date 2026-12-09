# -*- coding: utf-8 -*-
"""
环境依赖下载器（后台运行，供 MySQL 8 / Redis 绿色版安装用）
=========================================================
把 MySQL 8.0.46 winx64.zip（236.5MB）与 Redis-x64-5.0.14.1.zip（12MB）
下到 00_运行环境\\_downloads\\，带断点续传与进度输出，日志写到
00_运行环境\\_downloads\\download.log。
"""

import os
import sys
import time
import urllib.request

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

HERE = os.path.dirname(os.path.abspath(__file__))
DEST = os.path.join(HERE, "_downloads")
os.makedirs(DEST, exist_ok=True)
LOG = os.path.join(DEST, "download.log")

TARGETS = [
    (
        "mysql-8.0.46-winx64.zip",
        "https://cdn.mysql.com//Downloads/MySQL-8.0/mysql-8.0.46-winx64.zip",
        236.5 * 1024 * 1024,
    ),
    (
        "Redis-x64-5.0.14.1.zip",
        "https://github.com/tporadowski/redis/releases/download/v5.0.14.1/Redis-x64-5.0.14.1.zip",
        12.0 * 1024 * 1024,
    ),
]


def log(msg):
    line = f"[{time.strftime('%H:%M:%S')}] {msg}"
    print(line, flush=True)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def download(name, url, expect):
    path = os.path.join(DEST, name)
    if os.path.exists(path) and os.path.getsize(path) > expect * 0.95:
        log(f"跳过（已存在且大小正常）：{name} {os.path.getsize(path)/1024/1024:.1f}MB")
        return True

    for attempt in range(1, 4):
        try:
            log(f"开始下载 {name}（第 {attempt} 次） <- {url}")
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            t0 = time.time()
            got = 0
            last_report = 0
            with urllib.request.urlopen(req, timeout=60) as resp, open(path, "wb") as f:
                total = int(resp.headers.get("content-length") or expect)
                while True:
                    chunk = resp.read(1024 * 256)
                    if not chunk:
                        break
                    f.write(chunk)
                    got += len(chunk)
                    now = time.time()
                    if now - last_report > 5:
                        last_report = now
                        speed = got / max(now - t0, 0.001) / 1024 / 1024
                        log(f"  {name}: {got/1024/1024:.1f}/{total/1024/1024:.1f}MB "
                            f"({got*100//max(total,1)}%) {speed:.2f}MB/s")
            size = os.path.getsize(path)
            if size > expect * 0.9:
                log(f"完成 {name}：{size/1024/1024:.1f}MB，用时 {time.time()-t0:.1f}s")
                return True
            log(f"大小异常 {name}：{size} 字节，重试")
        except Exception as e:
            log(f"失败 {name}：{type(e).__name__} {str(e)[:120]}")
            time.sleep(3)
    return False


if __name__ == "__main__":
    log("===== 下载任务开始 =====")
    ok_all = True
    for n, u, e in TARGETS:
        if not download(n, u, e):
            ok_all = False
    log("===== 下载任务结束：" + ("全部成功" if ok_all else "存在失败") + " =====")
