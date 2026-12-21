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


from celery import Celery
from celery.schedules import crontab

# ---------- Redis 5.x 兼容补丁（必须在 transport 首次使用前导入）----------
# Celery / kombu 5.7 给 control、reply、event 队列加了 x-expires，worker 启动后
# 会用一段 Lua 脚本刷新绑定表过期时间，脚本里用了 ZADD GT（Redis 6.2+ 语法）。
# 本机 Redis 是 5.0.14.1，不打补丁 worker 启动阶段直接
# ResponseError: @user_script:5: ERR syntax error 退出。
# 补丁把该脚本换成 5.0~7.x 通用的等价实现，细节见 04_文档\Celery二开说明.md。
import celery_patch.redis_lua_compat  # noqa: F401,E402

import config as _config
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
    beat_max_loop_interval=30,
    enable_utc=False,
    # 结果保留 1 小时就够了，省内存
    result_expires=3600,
    # ★ 这两个超时在「Windows + --pool=solo」部署下**不产生保护作用**，别当兜底用：
    #   celery/concurrency/solo.py 的 TaskPool.apply_async 只是同步调用 on_apply，
    #   池类上只有 on_hard_timeout / on_soft_timeout 两个日志回调，不做硬超时中断。
    #   也就是说任务卡在一条 SQL 上时，Celery 不会掐断它，只会一直等。
    #   保留这两项是因为换到 prefork/gevent 池（Linux 部署）时它们才真正生效。
    #   本项目真正的兜底在两处，且都有测试：
    #     1) db.apply_connection_guards：锁等待 ≤5s、单条 SQL ≤15s、SQLite busy_timeout 5s
    #     2) tasks/scan_guard.py：单轮预算 45s + 运行标记 + 卡死证据
    task_time_limit=60,
    task_soft_time_limit=50,
    # ★ 任务确认时机：默认 False 是「取到任务就 ack」，worker 被杀 / 崩溃 / 断电时
    #   消息已经被确认，任务直接丢失且无人知晓，属于静默失败。
    #   改为 True 后 ack 推迟到执行结束，语义从 at-most-once 变成 at-least-once：
    #   崩溃后任务会被重新投递，代价是可能重复执行。
    #   本项目所有任务都是幂等的（订单状态机二次判定 + ScanRunGuard 互斥 + 库存回补前查状态），
    #   所以这里的取舍是明确的：宁可重投一次，不能丢。
    task_acks_late=True,
    # worker 被强杀（OOM / kill -9 / 任务管理器结束进程）时让任务重返队列，
    # 与 acks_late 配套，否则进程被杀这一路径仍然会丢任务。
    task_reject_on_worker_lost=True,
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
# 这里改用本项目对 celery_patch 的定制实现 RedisScheduler：
#   调度表存 Redis，任务定义带版本号，beat 每次 tick 前比对版本，
#   外部增删改后下一个 tick 内生效，**不需要重启 beat**。
# 想退回官方行为时，设置环境变量：
#   CELERY_BEAT_SCHEDULER=celery.beat:PersistentScheduler
celery_app.conf.beat_scheduler = _config.CELERY_BEAT_SCHEDULER
# RedisScheduler 的命名空间与连接复用 broker 配置
celery_app.conf.redis_beat_namespace = _config.CELERY_BEAT_NAMESPACE

#: 扫描任务的过期时间（秒）。必须小于 beat 的触发间隔（60 秒）：
#: 如果上一轮任务在队列里躺了 50 秒还没被 worker 消费（说明 worker 正卡着），
#: 这一单再执行也只会让队列更长、业务更慢，直接让 broker 作废掉。
#: 这是「排队堆积」的第一道闸；第二道是 tasks/scan_guard.py 的运行标记
#: （上一轮还活着时本轮直接跳过）。
# 值本身在 config.py 里定义（配置只有一个入口，改默认值不用满仓库找）。
from config import SCAN_TASK_EXPIRES_SECONDS

# ---------- 定时调度表 ----------
celery_app.conf.beat_schedule = {
    "scan-timeout-orders-every-minute": {
        "task": "tasks.scan_timeout_orders",
        "schedule": crontab(minute="*"),  # 每分钟的第 0 秒触发
        # 注意：expires 必须写在 options 里，它会原样传给 apply_async。
        # 写成 entry 的顶层键会直接 TypeError（ScheduleEntry 没有 expires 参数）。
        "options": {"expires": SCAN_TASK_EXPIRES_SECONDS},
    },
}

# ---------- worker 启动自检 ----------
# solo 池不做超时中断这件事，只在代码注释里写没人看得见：worker 一起来就要在
# 日志里说清楚「你配的 task_time_limit 在这里不管用，兜底在 scan_guard」，
# 否则线上卡任务时第一反应一定是「不是设了 60 秒超时吗」。
from celery.signals import worker_init  # noqa: E402


@worker_init.connect
def _startup_selfcheck(**_kwargs):
    from logging_setup import get_logger

    log = get_logger("celery.startup")
    log.info("worker 启动：版本 %s（构建 %s）",
             _config.APP_VERSION, _config.BUILD_ID)
    try:
        import startup_checks

        for w in startup_checks.check_worker_pool(
            pool=celery_app.conf.worker_pool,
            time_limit=celery_app.conf.task_time_limit,
            soft_time_limit=celery_app.conf.task_soft_time_limit,
        ):
            log.warning("[自检] %s", w)
    except Exception as exc:                     # 自检不能反过来搞崩 worker
        log.warning("[自检] 跳过：%s", exc)

