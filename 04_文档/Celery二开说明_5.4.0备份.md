---
AIGC:
    Label: "1"
    ContentProducer: 001191440300708461136T1XGW3
    ProduceID: d395bae86d72a7602bf70095c3493e3a_28a855bcf3f611f1b65e52540072b1e8
    ReservedCode1: RZQvneATPg/9HUNpnCZ/bQcddZsuu3Tmz9p7s2O76/T/SMQ2yUDq//dw9sc63TeR1VWzgt1UVMC8rUFP4Vf1HDYSDRUga4RETZuM03qX0V0fnvKeRMy7DLMMpZyNptmsA/6sGUZFEjJ9uYHKkUUzEsUtoP5DvPIzOuiKmyRlTmf8q1FzjyRDkM/x2SM=
    ContentPropagator: 001191440300708461136T1XGW3
    PropagateID: d395bae86d72a7602bf70095c3493e3a_28a855bcf3f611f1b65e52540072b1e8
    ReservedCode2: RZQvneATPg/9HUNpnCZ/bQcddZsuu3Tmz9p7s2O76/T/SMQ2yUDq//dw9sc63TeR1VWzgt1UVMC8rUFP4Vf1HDYSDRUga4RETZuM03qX0V0fnvKeRMy7DLMMpZyNptmsA/6sGUZFEjJ9uYHKkUUzEsUtoP5DvPIzOuiKmyRlTmf8q1FzjyRDkM/x2SM=
---

# Celery 二次开发说明

> 本文记录本项目如何从「调用 Celery 官方 API」升级为「基于 celery/celery 源码的定制改造」，
> 以及改造后在真实环境中的验证数据。所有结论均来自本机实跑，不含推测。

## 一、改造背景

项目初期的异步任务（超时订单自动取消、每日统计）只用了 Celery 的公开接口：
`@celery_app.task` 装饰器 + `beat_schedule` 配置。这属于「使用」而非「二开」，
源码目录未被触碰。存在三个实际痛点：

| 痛点 | 具体表现 |
| --- | --- |
| 定时任务无法运行时调整 | 官方 `PersistentScheduler` 把调度表写本地 shelve 文件，改一条 cron 只能改代码重启 beat |
| 任务零日志 | 任务体里只有 `print`，生产环境出问题无法定位耗时、重试次数、失败堆栈 |
| 无通用幂等 | 定时任务重复投递时，业务侧没有统一的去重手段 |

因此选定两个改点：**调度器**（`celery/beat.py` 的 `Scheduler` 子类定制）与
**Task 基类**（`celery/app/task.py` 的 `Task` 子类定制）。原则是「改得少、改得深」：
两个新增模块共 568 行，改的是 Celery 的核心扩展点，不是堆功能。

## 二、基线与安装方式

| 项 | 值 |
| --- | --- |
| 仓库 | https://github.com/celery/celery |
| 版本 | v5.4.0（`celery beat --version` → `5.4.0 (opalescent)`） |
| 源码目录 | `%USERPROFILE%\Desktop\电商项目\00_运行环境\celery-5.4.0-src` |
| 安装方式 | `pip install -e ./celery`（editable，site-packages 中 celery 指向源码目录） |
| 依赖约束 | kombu 锁定 5.3.7（兼容 Redis 5.0），不随 celery 升级联动 |

editable 安装是本方案的前提：只有源码在可编辑路径下，改动才会对项目进程生效，
也才是真正意义上的「二开」而非「配置调优」。

## 三、定制点一：Redis-backed Beat Scheduler

文件：`celery/contrib/redis_beat.py`（374 行）

### 3.1 解决的问题

官方 `celery.beat.PersistentScheduler` 的调度表只存在于进程内 + 本地文件，
进程外无法修改。本项目需要「运营侧改一条定时任务后不重启 beat 就生效」。

### 3.2 设计

`RedisScheduler` 继承官方 `celery.beat.Scheduler`，接管三件事：

1. **调度表持久化到 Redis**，多进程/多机共享同一份定义；
2. **引入单调递增的 `version`**，beat 每次 `tick()` 前比对版本号；
3. **定义与运行时状态分离存储**，状态刷新不会抬高 `version`，
   杜绝「自己写状态 → 自己检测到变更 → 反复重载」的自触发死循环。

Redis key 约定（`<ns>` 由 `redis_beat_namespace` 配置，默认 `celerybeat`）：

```
<ns>:entries    hash   任务名 -> 定义 JSON（task / args / kwargs / options / schedule）
<ns>:state      hash   任务名 -> 运行时状态（last_run_at / total_run_count）
<ns>:version    str    定义版本号，仅定义变更时 INCR
```

关键实现点：

- `setup_schedule()`：Redis 有数据则加载，为空则用 `app.conf.beat_schedule` 播种后回写；
- `sync()`：只写 entries 与 state，**不动 version**；
- `maybe_reload()`：`_read_version()` 与 `_loaded_version` 不一致才 `reload()`；
- `reload()`：重建时若同名任务定义未变，**沿用内存中的 `last_run_at` / `total_run_count`**，
  避免刚执行完的任务因重载被重复触发；判定用 `_definition_equal()` 只比定义字段；
- `tick()`：先 `maybe_reload()` 再走官方调度逻辑，是唯一侵入官方流程的位置；
- `add_entry()` / `remove_entry()` / `list_entries()`：面向 HTTP 接口与运维脚本的增删查。

### 3.3 踩坑记录（源码级细节）

| 现象 | 原因 | 处理 |
| --- | --- | --- |
| `AttributeError: 'ScheduleEntry' object has no attribute 'relative'` | 5.4.0 的 `relative` 不是 `ScheduleEntry` 属性，它被烘焙进 schedule 对象 | 从序列化字段移除，改用 `maybe_schedule(schedule, relative, app=self.app)` |
| `AttributeError: 'crontab' object has no attribute '_orig_day_of_year'` | 5.4.0 的 `crontab` 只有 5 个位置字段，其余走 `_orig_kwargs` | `_CRONTAB_FIELDS` 只保留 5 个字段 |
| 断言 `_orig_hour` 为 str 失败 | 实际是 int（crontab 内部归一化） | 比较前统一 `str()` |

### 3.4 实测验证（真实 beat 进程）

新增任务（外部进程调用 `add_entry`，beat 不重启）：

```
01:20:23  RedisScheduler: 已加载 1 个任务，version=1
01:21:10  RedisScheduler: 检测到调度表变更，已热重载 2 个任务      <- 外部写入 version 1→2
01:22:00  Scheduler: Sending due task probe-stats-every-minute (tasks.stats_today)   <- 新任务按时触发
01:22:00  Task tasks.stats_today[...] succeeded: {'order_count': 0, ...}
```

删除任务（`remove_entry`，version 2→3）：

```
01:22:50  RedisScheduler: 检测到调度表变更，已热重载 1 个任务
01:23:00  Sending due task scan-timeout-orders-every-minute   <- 只剩原任务
01:24:00  Sending due task scan-timeout-orders-every-minute
```

删除后 `stats_today` 累计触发次数保持 1 次，未再触发。
另有 8 项编解码/版本/重启恢复联调全部通过（含「无变更时不重载」「重启后定义一致」）。

## 四、定制点二：TracedTask 任务基类

文件：`celery/contrib/traced_task.py`（195 行）

### 4.1 解决的问题

任务体只有 `print`，出问题无法定位。且定时任务重复投递缺少统一去重。

### 4.2 设计

继承 `celery.app.task.Task`，只在 `__call__`（唯一执行入口）做统一增强：

1. **结构化追踪**：每条任务一行 JSON，字段 `event / task / task_id / status / attempt / duration_ms / hostname`，
   异常时追加 `exception / exception_message / traceback`（截断 2000 字符）；
2. **耗时打点**：`time.monotonic()` 包裹 `run()`，只计执行期，不含排队；
3. **失败告警钩子**：`on_trace_failure()` 与 Celery 自带 `on_failure`（写结果后端）解耦，业务侧可接 webhook；
4. **幂等去重**：类属性 `idempotent=True` 时，按 `idempotency_key()` 在 Redis 上 `SET NX EX`，
   重复投递直接丢弃并记 `duplicate` 日志；失败时释放键以允许重试；
5. **降级安全**：Redis 不可用时幂等检查降级为「不去重」并告警，绝不阻断业务。

可配置类属性：`idempotent`（默认 False）、`idempotency_ttl`（3600）、
`idempotency_prefix`（`celery:idem`）、`trace_args`（默认 False，避免打敏感参数）。

### 4.3 实测日志

真实 worker 输出：

```json
{"event": "task.start",   "task": "tasks.stats_today", "status": "start",   "attempt": 0, "duration_ms": null, "hostname": "celery@LAPTOP-45KK2JOF"}
{"event": "task.success", "task": "tasks.stats_today", "status": "success", "attempt": 0, "duration_ms": 16.0, "hostname": "celery@LAPTOP-45KK2JOF"}
```

耗时 16.0ms 与 worker 自身记录的执行时间一致，说明打点口径正确。

## 五、项目侧接入

| 文件 | 改动 |
| --- | --- |
| `01_项目源码\tasks\celery_app.py` | 新增 `import os`；`beat_scheduler = os.getenv("CELERY_BEAT_SCHEDULER", "celery.contrib.redis_beat:RedisScheduler")`；`redis_beat_namespace = "celerybeat"` |
| `01_项目源码\tasks\cancel_timeout_orders.py` | 新增 `from celery.contrib.traced_task import TracedTask`；三个任务装饰器加 `base=TracedTask` |

接入验证：`beat_scheduler` 生效为定制调度器、命名空间正确、三个任务 MRO 均为
`[TaskName, TracedTask, Task, object]`、`beat_schedule` 定义完整。

## 六、回归验证结果

改造后重跑全部测试与链路，未出现回归。

| 测试 | 结果 |
| --- | --- |
| 单元测试 `test_core_logic.py` | **27 passed**（1.32s） |
| 端到端 `http_e2e.py`（真实 MySQL + Redis） | **PASS=19 FAIL=0** |
| UI 冒烟 `ui_smoke.py` | **33 项全部 ok，0 fail** |
| 压测 `压测.py` | 6 个场景 **errors 全 0** |

压测关键指标：

| 场景 | QPS | p95 | 关键校验 |
| --- | --- | --- | --- |
| S1 商品列表并发 | 184.4 | 55.3ms | — |
| S2 并发抢库存 | — | — | `oversold=false`，`stock_left=0`（不超卖） |
| S3 并发幂等下单 | — | — | `distinct_order_no=1`（20 线程只生成 1 单） |
| S4 Agent 对话并发 | 71.0 | 115.9ms | — |
| S5 混合负载（读7:写3，10s） | 19.1 | 2027.7ms | 写操作是瓶颈 |
| S6 商品详情缓存 | 335.6 | 10.4ms | 命中率 97.5%，后端 Redis |

超时取消全链路（定制调度器 + TracedTask + MySQL 真实库）：

```
01:27:31  下单 ORD20261210012731B4F933，库存 119 → 117，stock_log -2 order_deduct
01:27:31  人工把 expire_time 改为过去时间（模拟超时）
01:27:52  beat 启动：RedisScheduler 从 Redis 恢复 version=3，发出 scan 任务
01:27:53  worker 执行：[超时取消] 订单 ORD20261210012731B4F933 已取消，库存已回补
01:27:53  task.success duration_ms=203.0，processed_count=1，error_count=0
01:27:54  stock_log +2 timeout_cancel_refund，库存 117 → 119
```

## 七、升级与维护策略

- **不能 `pip install --upgrade celery`**：editable 安装会被覆盖，所有定制丢失；
- 跟进官方版本时，先 `git fetch upstream`，把 `celery/` 下的安全补丁与 bug 修复
  手动 merge 到本地源码，再重跑第六节全部测试；
- 两个定制模块都在 `celery/contrib/` 下，与官方代码物理隔离，merge 冲突面可控；
- 若要贡献上游，`redis_beat.py` 可对标社区 redbeat 项目，`traced_task.py` 可作为
  Task 基类扩展示例单独提交。

## 八、已知限制

1. `crontab` 编解码只覆盖 5 个位置字段 + `_orig_kwargs`，自定义 `solar` / `sunrise` 类调度不支持持久化；
2. `version` 依赖 Redis 单实例的 `INCR` 原子性，集群分片场景需改造 key 路由；
3. `TracedTask` 的幂等基于 Redis `SET NX EX`，属于「尽力去重」，
   跨 broker 重投的极端时序下仍建议业务侧用数据库唯一键兜底；
4. Celery 5.4.0 在 Windows 上不支持 prefork，worker 必须 `--pool=solo`，
   该限制与本次定制无关，属官方平台限制。
*（内容由AI生成，仅供参考）*
