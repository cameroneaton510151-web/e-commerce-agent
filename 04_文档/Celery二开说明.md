# Celery 项目扩展

项目依赖按 `01_项目源码/requirements.txt` 安装，扩展代码在 `01_项目源码/celery_patch/`。无需修改虚拟环境内的第三方包。

| 入口 | 责任和限制 |
| --- | --- |
| `tasks/celery_app.py:24–111` | 启动前加载 Redis 兼容逻辑，登记每分钟一次的超时扫描任务并配置消息过期、延后确认和预取限制 |
| `celery_patch/redis_lua_compat.py:64–179` | 处理 Redis 5 和客户端协议兼容性。升级 Celery、Kombu 或 Redis 时复跑独立 15 号测试库的兼容回归 |
| `celery_patch/redis_beat.py:125,358–363` | 调度状态保存在 Redis 中，按命名空间和主机记录调度心跳。一个业务环境只运行一个调度器 |
| `celery_patch/traced_task.py:56–139` | 统一任务执行记录和可选幂等保护。不能凭一次成功记录断言队列绝无重投 |
| `tasks/cancel_timeout_orders.py:96–203,230–271` | 扫描候选订单，按订单在事务内变更状态、回补库存并写流水，失败回滚 |
| `services/orders.py:25–90` | 用户取消与定时任务使用相同的条件更新和库存回补规则 |

开发时务必先配置专用库、专用 Redis 和工作目录，再在 `01_项目源码/` 下分终端启动。Linux Worker 可用 `python -m celery -A tasks.celery_app worker --pool=prefork --concurrency=2 -l info`，Beat 可用 `python -m celery -A tasks.celery_app beat -l info`。Windows 的 solo 模式不具备同样的进程级超时保护。

在同一环境中检查 Worker ping 和 `python -m tasks.beat_health`，再核对扫描状态、实际订单和库存流水。进程存活不能证明业务任务已完成。可复现的 Linux 端到端验证详见根目录的审查报告及 `02_测试与压测/async_smoke.py`。
