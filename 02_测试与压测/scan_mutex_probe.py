# -*- coding: utf-8 -*-
"""扫描任务互斥并发探针（由 test_scan_mutex_and_status.py 用独立进程启动）。

为什么要独立进程
----------------
``cache_utils`` 在 Redis 不可用时会退回**进程内**字典锁。同一进程里开多个线程
去抢，抢到的永远是同一个字典，测出来的「互斥」是假的。所以互斥这件事必须用
多个真实解释器进程去证明，不能靠 mock，也不能靠线程。

两种模式
--------
- ``guard``：跑现在的实现（``ScanRunGuard.start()`` → Redis SET NX EX）；
- ``legacy``：复刻改造前的三步流程「读标记 → 判断心跳 → 写标记」，
  用来证明这个流程在真并发下**确实**会让两个进程同时认为自己可以跑。

协议：所有进程先等到同一个 ``--start-at`` 时刻再动手，保证是同时发起；
结果以一行 ``RESULT {json}`` 打到 stdout，由父进程收集。
"""

import argparse
import json
import os
import sys
import time


def _wait_until(target):
    while True:
        remaining = target - time.time()
        if remaining <= 0:
            return
        # 最后 20ms 用忙等收窄误差，保证多进程尽可能同时发起
        time.sleep(0.02 if remaining > 0.02 else 0)


def _legacy_start(guard):
    """改造前的互斥流程：读标记 → 判断心跳新鲜度 → 写标记（三步非原子）。"""
    previous = guard._read_marker()
    return previous


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--src", required=True)
    parser.add_argument("--state-dir", required=True)
    parser.add_argument("--lock-name", required=True)
    parser.add_argument("--start-at", type=float, required=True)
    parser.add_argument("--hold", type=float, default=0.0)
    parser.add_argument("--mode", choices=["guard", "legacy"], default="guard")
    args = parser.parse_args()

    # 独立进程不继承 pytest 的 conftest，得自己把源码目录放进 sys.path
    sys.path.insert(0, args.src)
    os.chdir(args.src)

    from tasks.scan_guard import ScanRunGuard

    guard = ScanRunGuard(
        state_dir=args.state_dir,
        lock_name=args.lock_name,
        lock_ttl=30,
    )
    out = {"mode": args.mode, "pid": os.getpid()}

    if args.mode == "guard":
        _wait_until(args.start_at)
        result = guard.start()
        out.update({
            "overlap": result.overlap,
            "started": not result.overlap,
            "skip_reason": result.skip_reason,
            "lock_acquired": result.lock_acquired,
            "lock_backend": result.lock_backend,
        })
        if not result.overlap:
            # 持锁一小会儿：让别的进程在这段时间里真的去抢，而不是抢完了才跑
            time.sleep(args.hold)
            guard.stop(processed=1, completed=True)
            out["stopped"] = True
    else:
        # ★ 顺序是关键：先读（此时谁都还没写标记），再对齐时刻，最后才判断 + 写。
        #   这正是真实并发下的交错形态，也是旧实现的窗口期。
        previous = _legacy_start(guard)
        _wait_until(args.start_at)
        heartbeat_at = float((previous or {}).get("heartbeat_at") or 0)
        overlap = bool(
            previous
            and previous.get("state") == "running"
            and (time.time() - heartbeat_at) <= guard.stale_after
        )
        if not overlap:
            now = time.time()
            guard._marker = {
                "task": guard.task_name,
                "state": "running",
                "run_id": "legacy-%d" % os.getpid(),
                "pid": os.getpid(),
                "hostname": guard.hostname,
                "started_at": now,
                "heartbeat_at": now,
                "stage": "started",
                "current_order_no": "",
                "processed": 0,
                "error_count": 0,
            }
            guard._persist()
            time.sleep(args.hold)
        out.update({"overlap": overlap, "started": not overlap, "saw_previous": previous is not None})

    sys.stdout.write("RESULT " + json.dumps(out, ensure_ascii=False) + "\n")
    sys.stdout.flush()


if __name__ == "__main__":
    main()
