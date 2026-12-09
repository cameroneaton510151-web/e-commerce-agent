# -*- coding: utf-8 -*-
"""
Celery 应用配置
================
Celery 是这个项目的异步任务框架，用来处理"不需要用户等待"的后台工作。
本项目用它做一件事：订单超时未支付，30 分钟后自动取消并回补库存。

★ Windows 上的坑（面试可以讲）：
Celery 官方不支持 Windows。写是能跑，但默认的 prefork 进程池会报
PermissionError / 句柄错误，因为 Windows 没有 fork。解决办法是启动 worker 时加 --pool=solo，
意思是单进程单线程执行，牺牲并发换取稳定。本地演示场景完全够用。

启动命令（Windows 必须带 --pool=solo）：
    celery -A tasks.celery_app worker --pool=solo -l info

启动定时调度器（另一个窗口）：
    celery -A tasks.celery_app beat -l info
"""

import os

from celery import Celery
from celery.schedules import crontab

# ---------- Redis 5.x 兼容补丁（必须在 transport 首次使用前导入）----------
# Celery / kombu 5.7 给 control、reply、event 队列加了 x-expires，worker 启动后
# 会用一段 Lua 脚本刷新绑定表过期时间，脚本里用了 ZADD GT（Redis 6.2+ 语法）。
# 本机 Redis 是 5.0.14.1，不打补丁 worker 启动阶段直接
# ResponseError: @user_script:5: ERR syntax error 退出。
# 补丁把该脚本换成 5.0~7.x 通用的等价实现，细节见 04_文档\Celery二开说明.md。
import celery.contrib.redis_lua_compat  # noqa: F401,E402

from config import REDIS_URL

# broker 用 Redis，结果后端也用 Redis
# 注意：Redis 没启动时，Celery 对象照样能创建成功，只是任务发不出去。
# 这样保证主服务不会因为 Redis 没起来就整个崩掉。
celery_app = Celery(
    "电商异步任务",
    broker=REDIS_URL,
    backend=REDIS_URL,
    include=["tasks.cancel_timeout_orders"],
)

celery_app.conf.update(
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],
    timezone="Asia/Shanghai",
    enable_utc=False,
    # 结果保留 1 小时就够了，省内存
    result_expires=3600,
    # 单个任务最长跑 60 秒，超时直接杀掉，防止卡死 worker
    task_time_limit=60,
    task_soft_time_limit=50,
    # 每次只预取 1 个任务：8GB 内存扛不住大批量预取
    worker_prefetch_multiplier=1,
    # Windows 下建议用 solo 池（启动命令里也会带）
    worker_pool="solo",
    # 启动阶段连不上 broker 时继续重试（Celery 6.0 起默认行为会变，这里显式声明）
    broker_connection_retry_on_startup=True,
)

# ---------- Beat 调度器：Celery 源码级二开 ----------
# 官方 PersistentScheduler 把调度表写在本地 shelve 文件里，进程外改不了，
# 想临时停一个周期任务或者改 cron 只能改代码再重启 beat。
# 这里改用本项目对 celery/contrib 的定制实现 RedisScheduler：
#   调度表存 Redis，任务定义带版本号，beat 每次 tick 前比对版本，
#   外部增删改后下一个 tick 内生效，**不需要重启 beat**。
# 想退回官方行为时，设置环境变量：
#   CELERY_BEAT_SCHEDULER=celery.beat:PersistentScheduler
celery_app.conf.beat_scheduler = os.getenv(
    "CELERY_BEAT_SCHEDULER",
    "celery.contrib.redis_beat:RedisScheduler",
)
# RedisScheduler 的命名空间与连接复用 broker 配置
celery_app.conf.redis_beat_namespace = "celerybeat"

# ---------- 定时调度表 ----------
celery_app.conf.beat_schedule = {
    "scan-timeout-orders-every-minute": {
        "task": "tasks.scan_timeout_orders",
        "schedule": crontab(minute="*"),  # 每分钟的第 0 秒触发
    },
}
