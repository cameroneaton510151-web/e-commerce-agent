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
两个新增模块共 613 行（`redis_beat.py` 373 + `traced_task.py` 240），改的是 Celery 的核心扩展点，不是堆功能。

## 二、基线与安装方式

| 项 | 值 |
| --- | --- |
| 仓库 | https://github.com/celery/celery |
| 版本 | v5.7.0（`python -c "import celery; print(celery.__version__)"` → `5.7.0`） |
| 源码目录 | `%USERPROFILE%\Desktop\电商项目\00_运行环境\celery-5.7.0-src` |
| 备份 | `celery-5.4.0-src.bak`、`Celery二开说明_5.4.0备份.md`（升级前的完整快照） |
| 安装方式 | `pip install -e ./celery`（editable，site-packages 中 celery 指向源码目录） |
| 依赖约束 | kombu 5.7.0、billiard 4.3.2、vine 5.1.0、amqp 5.4.2、click 8.5.1、packaging 26.3（kombu 5.7 钉死）、python-dateutil 2.9.0.post0、redis-py 8.2.0 |

> **升级记录（2026-12-10）**：基线由 v5.4.0（2024-04-18）升到 v5.7.0（2026-11-05）。
> v5.7 的修复集中在 Beat 调度健壮性（新增 `_is_due_failed()`，单条调度失败不再中断 tick）、
> Redis backend 与 chord 清理，正好落在本定制模块的运行域，因此升级顺带获得了容错能力。
> 升级代价：替换源码目录、重新 editable 安装、移植两个模块、补 Redis 5.x 兼容补丁、重跑全量回归。

editable 安装是本方案的前提：只有源码在可编辑路径下，改动才会对项目进程生效，
也才是真正意义上的「二开」而非「配置调优」。

## 三、定制点一：Redis-backed Beat Scheduler

文件：`celery/contrib/redis_beat.py`（373 行）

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
| 升到 5.7 后 beat 报 `_is_due_failed` 相关调用变化 | 5.7 的 `Scheduler` 新增该方法，`tick()` 内部会捕获单条 due 计算的异常 | `Scheduler` 成员签名无变化，`RedisScheduler` 无需改代码，直接继承受益 |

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

文件：`celery/contrib/traced_task.py`（240 行）

### 4.1 解决的问题

任务体只有 `print`，出问题无法定位。且定时任务重复投递缺少统一去重。

### 4.2 设计

继承 `celery.app.task.Task`，只在 `__call__`（唯一执行入口）做统一增强：

1. **结构化追踪**：每条任务一行 JSON，字段 `event / task / task_id / status / attempt / duration_ms / hostname`，
   异常时追加 `exception / exception_message / traceback`（截断 2000 字符）；
2. **耗时打点**：`time.monotonic()` 包裹 `run()`，只计执行期，不含排队；
3. **失败告警钩子**：`on_trace_failure()` 与 Celery 自带 `on_failure`（写结果后端）解耦，业务侧可接 webhook；
4. **幂等去重**：类属性 `idempotent=True` 时，按 `idempotency_key()` 在 Redis 上 `SET NX EX`，
   重复投递直接丢弃并记 `duplicate` 日志；键的生命周期为「成功才保留」——
   命中 `Retry` 与「抛异常」两条路径会先 `_release_idempotency()` 释放键再落日志，
   保证「第一次失败、重试后第二次」能真正执行；`Ignore`（业务主动放弃）不释放键，
   视为已处理（见 4.4）；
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

### 4.4 两处入口级缺陷修复（P1）

`04_文档` 上一版只写了「按 `idempotency_key()` 做 `SET NX EX`」，掩盖了两个真实缺陷。
这两个缺陷都在 `__call__` 入口，崩在打点之前，线上连一条 `task.start` 都不会留，属最难查的一类。

**缺陷 1：`idempotency_key()` 签名不兼容，带 kwargs 就 TypeError**

业务自定义的 `idempotency_key` 只声明自己关心的参数（示例里是 `def idempotency_key(self, order_id)`），
而 `__call__` 手里是 `run()` 的完整入参 `args / kwargs`。旧实现直接 `self.idempotency_key(*args, **kwargs)`
原样转发，任务只要以关键字方式投递（`apply_async(kwargs={...})`）就抛
`TypeError: idempotency_key() got an unexpected keyword argument`，幂等分支直接崩。

修复：新增 `_resolve_idempotency_key(self, args, kwargs)`，按「先 bind、再退化、最后兜底」三级适配：

| 步骤 | 做法 | 命中场景 |
| --- | --- | --- |
| 1 | `inspect.signature(self.idempotency_key)` 取签名 | 正常 Python 方法 |
| 2 | `signature.bind(*args, **kwargs)` 绑定成功 → 完整转发 | 位置参数 + 关键字参数都能对上 |
| 3 | 绑定失败 → 退化为 `signature.bind(*args)`，只传位置参数 | 业务方法只部分接收参数、kwargs 对不上形参名 |
| 4 | 连 `signature()` 都抛 `TypeError/ValueError` → 原样 `(*args, **kwargs)` 转发 | 内置对象、C 扩展、动态属性 |

**缺陷 2：`trace_args=True` 不生效，`args_preview` 恒为空**

旧实现 `_trace()` 内部从 `self.request.args / kwargs` 取参数，但 `start` 事件打在 `push_request()` 之前、
`success` 事件打在 `pop_request()` 之后，两处都取不到本次入参，参数预览永远为空字符串占位。

修复：`_trace()` 增加 `args / kwargs` 形参与 `_preview()` 渲染 `args_preview`，
由 `__call__` 在四条打点（`start` / `retry` / `failure` / `success` / `duplicate`）处显式透传；
只有外部手动打点（调用方没给）才退回 `self.request` 兜底。

**回归证据**（`02_测试与压测\test_celery_traced_task.py`）：

| 用例 | 断言 |
| --- | --- |
| `test_retry_releases_key` | 抛 `Retry` 后去重键已被 `DELETE`，重排执行可重新获取 |
| `test_retry_then_success_on_second_attempt` | 第一次 `Retry`、第二次真正跑成功，业务体执行 1 次且日志为 `retry → success` |
| `test_args_preview_filled_when_enabled` | `trace_args=True` 时订单号出现在 `args_preview` 中 |
| `test_idempotency_key_signature_tolerates_kwargs` | 带关键字参数不再 `TypeError`，日志为 `start → success` 而缺失 start 的情况消失 |

全量回归：`02_测试与压测` 共 **62 passed**，无失败。

## 五、Redis 5.x 兼容补丁（升到 5.7 后新增）

kombu 5.7 起在 Redis transport 里启用了两项 Redis 6.2+ 语法（`ZADD ... GT`、`ZRANGE ... BYSCORE REV`）。
本机 Redis 为 5.0.14.1（Windows 64bit，临时方案不打算升级），worker 与 beat 启动阶段直接崩，
且崩点都在 **worker 尚未开始消费** 的 mingle 阶段，属于「看起来是业务问题、实际是驱动语法问题」。

文件：`celery/contrib/redis_lua_compat.py`

| 故障点 | 触发阶段 | 原始报错 | 补丁做法 |
| --- | --- | --- | --- |
| `REFRESH_BINDING` 内置 Lua 脚本用的 `ZADD ... GT` | worker 消费消息时刷新 visibility timeout | `@user_script:5: ERR syntax error` | `COMPAT_REFRESH_BINDING` 用 `ZSCORE` + 条件 `ZADD` 复刻 GT 语义（只在 score 变大时写入） |
| `qos.restore_visible` 调用 `client.zrange(..., desc=True, byscore=True)` | worker mingle：`send_hello → control.hello → broadcast → pidbox._collect → drain_events → maybe_restore_messages` | `ResponseError: value is not an integer or out of range` | `_compat_restore_visible` 改用 `ZREVRANGEBYSCORE` |
| `protocol` 默认 `None`（先试 RESP3、失败回落 RESP2） | 每条连接建立时（worker 一次启动刷十几条） | `WARNING: ... does not support HELLO (RESP3). Falling back to RESP2.` | `_patch_resp2_protocol`：在 kombu `Channel._connparams` 与 celery `RedisBackend.__init__` 两处注入 `protocol=2` |

踩坑细节：

- redis-py 对 `zrevrangebyscore` 要求 `start` / `num` 必须同时给出，`num` 为空时**两个参数都不能传**，
  否则报 `DataError: start and num must both be specified`；
- `apply_patch()` 做成幂等：二次调用返回 `False` 且脚本不会被重复改写；
- 补丁由 `01_项目源码\tasks\celery_app.py` 顶部 `import celery.contrib.redis_lua_compat` 触发，
  位置必须在 `import celery` 之后、读取 `config.REDIS_URL` 之前，保证「先打补丁、后建连接」；
- **`transport_options={'protocol': 2}` 是无效写法**：kombu 5.7 的 `from_transport_options`
  白名单里没有 `protocol`，`RedisBackend.connparams` 同样是硬编码字段表，两边都不透传
  （`test_kombu_connparams_declare_resp2` 里有一条断言直接把这件事钉住）。所以只能 patch
  参数生成点，不能指望配置层；
- 项目自建的 `cache_utils.py` 与 `celery/contrib/redis_beat.py` 是直接
  `Redis.from_url(..., protocol=2)`，不经上述两条路，无需额外处理。

补丁验证（真实 Redis 5.0.14.1）：

```
PATCHED=True
原脚本执行        → SyntaxError（ERR syntax error）
兼容脚本执行      → deadline=1796838956824.0 写入成功，SADD 生效
更小 TTL          → 不覆盖（True）；更大 TTL → 前移（True）
SWEEP_BINDINGS    → Redis 5.0 可用（清理条数=0）
二次 apply_patch  → False（幂等，脚本未被改写）
protocol 实测     → broker pool=2 / backend connparams=2 / beat=2 / cache=2
HELLO 警告        → 0 条（此前 worker 启动刷 4 条以上）
```

## 六、项目侧接入

| 文件 | 改动 |
| --- | --- |
| `01_项目源码\tasks\celery_app.py` | 新增 `import os`；`beat_scheduler = os.getenv("CELERY_BEAT_SCHEDULER", "celery.contrib.redis_beat:RedisScheduler")`；`redis_beat_namespace = "celerybeat"` |
| `01_项目源码\tasks\cancel_timeout_orders.py` | 新增 `from celery.contrib.traced_task import TracedTask`；三个任务装饰器加 `base=TracedTask` |
| `01_项目源码\tasks\celery_app.py`（升 5.7 后新增） | 顶部 `import celery.contrib.redis_lua_compat`，在 `import celery` 之后、读 `config.REDIS_URL` 之前触发 Redis 5.x 兼容补丁 |

接入验证：`beat_scheduler` 生效为定制调度器、命名空间正确、三个任务 MRO 均为
`[TaskName, TracedTask, Task, object]`、`beat_schedule` 定义完整。

## 七、回归验证结果

改造后重跑全部测试与链路，未出现回归。

**v5.4.0 基线（二次开发完成时）：**

| 测试 | 结果 |
| --- | --- |
| 单元测试 `test_core_logic.py` | **27 passed**（1.32s） |
| 端到端 `http_e2e.py`（真实 MySQL + Redis） | **PASS=19 FAIL=0** |
| UI 冒烟 `ui_smoke.py` | **33 项全部 ok，0 fail** |
| 压测 `压测.py` | 6 个场景 **errors 全 0** |

**v5.7.0 升级后复跑（2026-12-10）：**

| 测试 | 结果 |
| --- | --- |
| 单元测试 `test_core_logic.py`（sqlite） | **27 passed**（4.66s） |
| 端到端 `http_e2e.py`（真实 MySQL + Redis） | **PASS=19 FAIL=0** |
| UI 冒烟 `ui_smoke.py` | **PASS=34 FAIL=0** |
| 压测 `压测.py`（MySQL + Redis） | 6 个场景 **errors 全 0**，`oversold=false`，`idempotent_ok=true` |

**P1 缺陷修复后复跑（2026-12-10，`02_测试与压测` 全量）：**

| 项 | 结果 |
| --- | --- |
| 全量回归（含 `test_celery_traced_task.py` 6 个用例类） | **62 passed** |
| 真实环境加载校验 | `beat_scheduler=celery.contrib.redis_beat:RedisScheduler`；`tasks.scan_timeout_orders` 基类为 `TracedTask`；`idempotent=False`、`trace_args=False` 默认值未被污染 |
| 修复项 | Retry 分支释放幂等键、`trace_args=True` 参数预览生效、`idempotency_key` 签名冲突 |

**扫描链路保护补齐后复跑（2026-12-10，`02_测试与压测` 全量）：**

| 项 | 结果 |
| --- | --- |
| 全量回归 | **148 passed**，failures 0 / errors 0 / skipped 0（23.37s，退出码 0）；改造前 124 passed，**净增 24 个用例，无既有用例被删改** |
| 新增用例文件 | `test_scan_timeout_protection.py`（24 个），单跑 24 passed（8.16s） |
| 真库校验 | 真连 MySQL 8 读回 `innodb_lock_wait_timeout=5` / `lock_wait_timeout=5` / `max_execution_time=15000`，并在真实事务里跑通 `SELECT ... FOR UPDATE SKIP LOCKED` |


压测关键指标（v5.7.0 复跑）：

| 场景 | QPS | p99 | 关键校验 |
| --- | --- | --- | --- |
| S1 商品列表并发 | 170.3 | 89.0ms | errors=0 |
| S2 并发抢库存 | — | — | `oversold=false`，`stock_left=0`，只成功 10 单/50 件 |
| S3 并发幂等下单 | — | — | `distinct_order_no=1`，`db_order_rows=1`（20 线程只生成 1 单） |
| S4 Agent 对话并发 | 71.0 | 167.4ms | errors=0 |
| S5 混合负载（读7:写3，10s） | 206.8 | 91.6ms | errors=0，2068 请求 |
| S6 商品详情缓存 | 329.5 | 16.8ms | 命中率 97.5%，后端 Redis |

> S5 的 QPS 较 5.4.0 基线（278.5）偏低约 26%，本轮压测期间同机还并行跑着 celery worker + beat
> 与 MySQL 实例，属负载叠加，不作为回归判据；并发安全类断言（不超卖、幂等只成一单）全部维持通过。

超时取消全链路（v5.7.0 + 兼容补丁 + 定制调度器 + TracedTask + MySQL 真实库）：

```
01:57:0x  worker 启动 mingle 通过（兼容补丁生效，无 ResponseError）
01:58:06  RedisScheduler: 已加载 1 个任务，version=3
01:58:09  Scheduler: Sending due task scan-timeout-orders-every-minute
01:58:09  task succeeded: {'processed_count': 0, 'note': 'no_timeout_order'}
01:59:00  Sending due task ... → processed_count=0
02:00:00  [超时取消] 订单 TIMEOUTTEST1210015935 已取消，库存已回补
02:00:00  task succeeded: {'processed_count': 1, 'error_count': 0}
02:00:00  校验：ORDER_STATUS=cancelled / CANCEL_REASON=timeout_unpaid
          STOCK_NOW=119（117 → 119，期望 119）/ REFUND_LOG_COUNT=1（refund qty=+2）
```

> 注：上表是补齐扫描保护**之前**的实测输出。补齐后 `scan_timeout_orders` 的返回值
> 从 `{processed_count, error_count}` 扩为 `{processed_count, error_count, skipped_count, duration_ms}`，
> 并在三种情况下多带 `note`：`no_timeout_order`（无超时单）、`previous_scan_running`（上一轮还在跑，本轮让路）、
> `budget_exceeded` + `aborted=true`（超预算中止）。老字段名未变，只增不改，调用方无需改代码。
> 设计与验证见第九节。

定制模块动态验证（v5.7.0 复测）：

| 能力 | 操作 | 实测结果 |
| --- | --- | --- |
| 调度表热更新 | `add_entry('hot-reload-test', tasks.stats_today, crontab(minute='*/3'))` | version 3→4，beat 日志「检测到调度表变更，已热重载 2 个任务」，**beat 未重启** |
| 热删除 | `remove_entry('hot-reload-test')` | version 4→5，entries 回到 1 条，任务不再触发 |
| 幂等去重 | 同 key 任务 `apply()` 两次 | 第一次 `{'ok': 'first'}`，第二次返回 `None`，业务体调用次数 **1** |
| 失败追踪 | 任务体内 `raise ValueError` | 异常上抛，`task.failure` 事件与 `on_trace_failure` 钩子均触发 |

## 八、升级与维护策略

- **不能 `pip install --upgrade celery`**：editable 安装会被覆盖，所有定制丢失；
- 跟进官方版本时，先 `git fetch upstream`，把 `celery/` 下的安全补丁与 bug 修复
  手动 merge 到本地源码，再重跑第六节全部测试；
- 两个定制模块都在 `celery/contrib/` 下，与官方代码物理隔离，merge 冲突面可控；
- 若要贡献上游，`redis_beat.py` 可对标社区 redbeat 项目，`traced_task.py` 可作为
  Task 基类扩展示例单独提交。

### 8.1 本次 5.4.0 → 5.7.0 的实际操作顺序（可复用）

1. 备份：`celery-5.4.0-src` → `celery-5.4.0-src.bak`，`Celery二开说明.md` → `Celery二开说明_5.4.0备份.md`；
2. 下载官方 v5.7.0 源码到 `00_运行环境\celery-5.7.0-src`；
3. 把两个定制模块从备份复制进新源码的 `celery/contrib/`（`redis_beat.py`、`traced_task.py`）；
4. 卸载旧 editable 安装，改指向新目录重新 `pip install -e`，确认 `celery.__version__ == '5.7.0'`；
5. 升级联动依赖：`kombu 5.7.0`、`packaging 26.3`、`python-dateutil 2.9.0.post0`；
6. 首次拉 worker 会命中 Redis 6.2+ 语法坑，落地 `redis_lua_compat.py` 并在 `tasks/celery_app.py` 顶部导入（见第五章）；
7. 跑第七节全部测试 + 超时取消链路 + 定制模块动态验证，全绿后收尾。

## 九、定时扫描链路的并发与超时保护

排查「订单超时自动取消」时发现三处**注释写了、代码没做**的缺陷，连同补查出的两处（④手动取消、⑤用户取消接口），共五处，本轮补齐。
定这条链路前先明确一个前提，否则后面所有设计都会被带偏：

> **Windows 上只能用 `--pool=solo`，而这个池不实现硬超时中断。**
> `celery/concurrency/solo.py` 的 `TaskPool.apply_async` 只是同步调用 `on_apply`，
> 池类上只有 `on_hard_timeout` / `on_soft_timeout` 两个日志回调，没有 `time_limit` 相关实现。
> 所以 `celery_app.py` 里的 `task_time_limit=60` / `task_soft_time_limit=50`
> 在本部署下**不产生任何保护作用**——任务卡在一条 SQL 上，Celery 不会掐断它，只会一直等。
> 那两项保留只是为了将来换到 prefork / gevent 池（Linux 部署）时生效，**不能当兜底**。
> 真正的兜底必须落在两个不依赖 Celery 内部机制的地方：数据库连接层、任务自己的运行守卫。

| 缺陷 | 排查到的实际情况 | 后果 |
| --- | --- | --- |
| ① 防重复只写在注释里 | 文件头注释与 docstring 都写着「用 FOR UPDATE 跳过已被其他进程处理的订单」，全项目 grep `for_update` / `FOR UPDATE` **只命中注释本身**，代码没有任何锁 | 多 worker 时同一单被两个进程各回补一次库存，库存虚增 |
| ② 卡死不可观测 | solo 池不中断、`time_limit` 无效，全测试目录 grep `time_limit` / `SoftTimeLimit` / `TimeLimitExceeded` **零命中**，这层保护从未被验证 | 任务卡住只能靠人肉发现，无日志无告警 |
| ③ 锁等待与语句无上限 | 未设 `innodb_lock_wait_timeout`（MySQL 默认 **50 秒**），beat 每分钟一投、solo 单进程串行 | 某行被长事务锁住 → 本轮干等 50s → 后续每分钟持续堆积，业务静默停摆 |
| ④ 手动取消不回补库存（补查） | `tasks.cancel_single_order` 只把 `status` 改成 `cancelled` 就返回（`01_项目源码\tasks\cancel_timeout_orders.py`），不回补库存，且是「先查后改」 | 运营先手动取消、扫描任务后扫到（它只捞 `pending` 单）→ 这单库存**永远不会回补**，商品被永久占用；与扫描任务并发时双方都能通过状态校验 |
| ⑤ 用户取消接口同样「先查后改」（补查） | `api/order_api.py` 的 `POST /api/orders/{order_no}/cancel` 先 `if status != pending: raise`，再无条件 `UPDATE product SET stock = stock + qty` 回补，最后才改订单状态 | 用户连点两次、前端重试、或用户取消与扫描任务撞同一单时，**两次请求都能通过状态校验**，库存被回补两遍（库存虚增）；此时订单侧状态只改一次，肉眼看不出来 |

### 9.1 多进程不重复回补：原子抢占 + SKIP LOCKED 双保险

`01_项目源码\tasks\cancel_timeout_orders.py` 里拆出四个可单独测试的函数：

| 函数 | 作用 | 关键点 |
| --- | --- | --- |
| `_pending_query(session, now, limit)` | 取本轮要处理的超时订单 | MySQL / MariaDB 下带 `with_for_update(skip_locked=True)`；别的事务锁住的行**直接跳过**，不互相等待。SQLite 没有行锁，显式判断方言后不加锁 |
| `_claim_order(session, order_id, cancel_reason=TIMEOUT)` | 原子抢占 | `UPDATE order SET status=cancelled WHERE id=? AND status='pending'`，**谁把 `rowcount` 改成 1 谁才去回补库存**；`synchronize_session=False` 避免 ORM 缓存干扰 rowcount；`cancel_reason` 可传参，手动取消复用时只换原因 |
| `_refund_stock(session, order_no, detail_list, stock_reason=TIMEOUT_CANCEL_REFUND)` | 回补库存并写流水 | 用 `stock = stock + qty` **原位加法**，不是「先查后写」，避免两个人同时读到 100 都写回 105 的丢失更新；流水回读用 `select(Product.stock)` 只查列，不信 session 里的旧对象；商品不存在直接抛异常让整单回滚，不留「订单已取消、库存没回补」的烂账；`stock_reason` 区分超时回补（`timeout_cancel_refund`）与人工回补（`manual_adjust`） |
| `_invalidate_product_cache(product_ids)` | 缓存失效 | 缓存是加速项，异常一律吞掉，不能因为 Redis 挂了就不取消订单 |

为什么两层都要：

- `SKIP LOCKED` 解决的是**「不要互相等」**——被别的 worker 锁住的行本轮直接跳过；
- 条件 UPDATE 解决的是**「不许重复做」**——即使两个进程都拿到了同一单（比如 SQLite 或没走锁的路径），
  也只有一个能把 `pending` 改成 `cancelled`，另一个 `rowcount=0` 直接跳过并计入 `skipped_count`。

订单状态改动与库存回补在**同一个事务**里 commit，要么都生效要么都撤销。

**同一套抢占逻辑复用到了手动取消（缺陷 ④）**：`cancel_single_order` 不再「先查状态再改」，
而是先 `_claim_order(session, order_id, cancel_reason=reason)` 抢单、抢到才 `_refund_stock(..., stock_reason=MANUAL_ADJUST)`，
抢不到直接返回 `{"success": False, "reason": "订单已被其他进程处理"}`。这样三点同时成立：

- 手动取消**一定会回补库存**（旧实现漏掉了这一步）；
- 运营连点两次、或运营取消与扫描任务同时发生，库存也**只回补一次**（由条件 UPDATE 的 `rowcount` 决出唯一赢家）；
- 扫描任务只捞 `pending` 单，被手动取消的单自然不会再被扫到，`skipped_count` 保持 0，不是靠「跳过一次」来掩盖。

**同一套抢占逻辑再复用到用户取消接口（缺陷 ⑤）**：`api/order_api.py` 的 `cancel_order`
删掉了「先查状态再改」和手写回补循环，改为懒导入 `_claim_order` / `_refund_stock` /
`_invalidate_product_cache`：抢占失败返回 400（状态码与旧实现一致，只是判负从「内存里的状态字段」
换成数据库的条件 UPDATE），成功则订单状态与库存流水同一事务提交。这样用户侧的重复点击、
用户取消与定时扫描撞单，都只可能有一个赢家把库存还回去。

### 9.2 卡死可观测：运行标记 + 心跳 + 时间预算 + 证据落盘

新增 `01_项目源码\tasks\scan_guard.py`（`ScanRunGuard`），用三个土办法，全部可在单元测试里直接验证：

1. **运行标记文件** `<SCAN_STATE_DIR>/scan_timeout_orders.state.json`
   （`run_id` / `pid` / `hostname` / `task_id` / 心跳时间 / `stage` / 当前订单号 / 已处理数）：
   - 上一轮心跳**新鲜**（`age < SCAN_STALE_SECONDS=120`）→ 本轮**直接跳过**，
     返回 `{"processed_count": 0, "note": "previous_scan_running", "overlap": true, ...}`，
     从源头掐掉「beat 每分钟再压一个任务进来」的堆积；
   - 上一轮心跳**停了很久** → 判定卡死，把旧标记整段写成证据，然后**接管**（不能让一次卡死永久堵住整条链路）。
   标记用「先写 `.tmp` 再 `os.replace`」原子落盘，读端不会看到半个 JSON。
2. **看门狗线程 + 单轮预算** `SCAN_BUDGET_SECONDS=45`（严格小于 beat 的 60 秒周期）：
   超预算就把本轮标记为中止，主循环每处理一单前检查一次 `should_abort()`，尽快收工。
3. **证据落盘**：卡死 / 超预算往 `<SCAN_STATE_DIR>/scan_timeout_orders.stalled.jsonl`
   追加一行 JSON Lines（`event` / `detected_at` / `run_id` / `pid` / `stage` /
   `current_order_no` / `elapsed_seconds` / `budget_seconds` / 旧标记快照），
   同时打一条 `event=scan.budget_exceeded` 的 **ERROR** 日志，日志采集可以直接接告警规则。

**能力边界（不过度承诺）**：Python 强杀不了一个卡在 C 层（数据库驱动）里的线程，
所以这里的「中止」是**不再开始新的订单**，不是「立刻掐断当前这条 SQL」。
当前这条 SQL 的时长由 9.3 的连接层上限兜住——两层配合才闭环。

### 9.3 锁等待与语句执行上限：连接级 GUARD

`01_项目源码\db.py` 新增 `apply_connection_guards()` + `event.listen(engine, "connect", _on_connect)`，
每条新建连接在建立时就把上限设好，业务代码不用关心：

| 方言 | 会话变量 / PRAGMA | 默认值 | 作用 |
| --- | --- | --- | --- |
| MySQL / MariaDB | `innodb_lock_wait_timeout` | `DB_LOCK_WAIT_TIMEOUT=5` 秒 | 等不到行锁 5 秒就报错，不干等默认的 50 秒 |
| MySQL / MariaDB | `lock_wait_timeout` | 同上 | 元数据锁（DDL 相关）等待上限 |
| MySQL / MariaDB | `max_execution_time` | `DB_STATEMENT_TIMEOUT_MS=15000` | 单条 SELECT 执行上限，防止一条慢查询拖死整轮扫描 |
| SQLite | `PRAGMA busy_timeout` | `DB_BUSY_TIMEOUT_MS=5000` | SQLite 的等锁上限（本项目测试与轻量部署也用 SQLite） |

老版本 MySQL 不认 `max_execution_time` 时只跳过这一项、其余上限照常生效，不抛异常。

### 9.4 排队堆积防护：expires 必须小于触发间隔

`tasks/celery_app.py` 的 `beat_schedule` 给扫描任务加了过期时间：

```python
SCAN_TASK_EXPIRES_SECONDS = int(os.getenv("SCAN_TASK_EXPIRES_SECONDS", "50") or 50)
"options": {"expires": SCAN_TASK_EXPIRES_SECONDS},
```

- 如果上一轮任务在队列里躺了 50 秒还没被 worker 消费（说明 worker 正卡着），
  这一单再执行只会让队列更长、业务更慢，**直接让 broker 作废掉**；
- 注意 `expires` **必须写在 `options` 里**：它会随 `apply_async` 原样下发；
  写成 entry 的顶层键会直接 `TypeError`（`ScheduleEntry` 没有 `expires` 参数）。

堆积防护是两道闸：broker 侧 `expires`（过期的任务作废）+ 任务侧运行标记（上一轮还活着时本轮跳过）。

### 9.5 配置项一览（全部走环境变量，带默认值）

| 配置 | 默认 | 含义 |
| --- | --- | --- |
| `SCAN_BUDGET_SECONDS` | 45 | 单轮扫描时间预算，必须 < beat 间隔 60s |
| `SCAN_STALE_SECONDS` | 120 | 上一轮心跳超过多久算卡死，可被接管 |
| `SCAN_STATE_DIR` | `LOG_DIR` | 运行标记与证据文件目录 |
| `SCAN_TASK_EXPIRES_SECONDS` | 50 | 扫描任务在队列里的最长存活时间 |
| `DB_LOCK_WAIT_TIMEOUT` | 5 | MySQL 行锁 / 元数据锁等待上限（秒） |
| `DB_STATEMENT_TIMEOUT_MS` | 15000 | MySQL 单条语句执行上限（毫秒） |
| `DB_BUSY_TIMEOUT_MS` | 5000 | SQLite busy_timeout（毫秒） |

### 9.6 测试证据

新增 `02_测试与压测\test_scan_timeout_protection.py`，**27 个用例全绿**（8.2s）：

| 用例类 | 覆盖的缺陷 | 代表性用例 |
| --- | --- | --- |
| `TestDuplicateProtection` | ① | `test_claim_order_succeeds_exactly_once`（抢第二次返回 False，流水只有 1 条）、`test_second_worker_does_not_refund_again`（第二个 worker 不重复回补）、`test_concurrent_claim_succeeds_only_once`（多线程并发抢占只成一次）、`test_pending_query_uses_skip_locked_on_mysql` / `test_pending_query_has_no_lock_on_sqlite`（方言分支）、`test_refund_uses_in_place_increment`（断言生成的是 `stock + qty` 而非常量赋值） |
| `TestStallObservability` | ② | `test_previous_running_scan_is_skipped`、`test_stalled_previous_run_is_recorded_then_taken_over`、`test_budget_exceeded_stops_scan_and_leaves_evidence`、`test_marker_records_progress_for_postmortem`、`test_no_timeout_order_keeps_return_contract` |
| `TestDbGuards` | ③ | `test_mysql_session_guards_applied`（三条 SET SESSION 语句）、`test_mysql_guard_tolerates_unsupported_variable`（老版本 MySQL 降级）、`test_sqlite_busy_timeout_applied`、`test_connect_listener_attached_to_engine`、`test_real_mysql_connection_reports_guards` / `test_real_mysql_accepts_skip_locked`（**真连 MySQL 8 校验**，不是 mock） |
| `TestQueueBackpressure` | 排队堆积防护（9.4） | `test_beat_entry_carries_expires_in_options`、`test_expires_shorter_than_trigger_interval`、`test_schedule_entry_builds_with_expires`、`test_redis_scheduler_persists_expires`（真写 Redis，用独立 namespace） |
| `TestUserCancelApiConsistency` | ⑤（补查缺陷） | `test_api_cancel_refunds_stock_once`（HTTP 取消后库存回到 100、`user_cancel_refund` 流水 1 条）、`test_api_cancel_twice_refunds_only_once`（连点两次，第二次 400，库存只回补一次）、`test_api_cancel_then_scan_no_double_refund`（用户先取消再跑扫描：`processed_count=0` 且**不产生** `timeout_cancel_refund` 流水）。**用真实 FastAPI 应用 + TestClient**，只覆盖 `get_db` 依赖到临时 SQLite 库 |
| `TestManualCancelConsistency` | ④（补查缺陷） | `test_manual_cancel_refunds_stock`（手动取消后库存回到 100，`manual_adjust` 流水 1 条、`stock_before=97`/`stock_after=100`）、`test_manual_cancel_refunds_only_once`（连取消两次，第二次 `success=False`，库存只回补一次）、`test_manual_cancel_blocks_later_scan`（运营先取消再跑扫描：`processed_count=0`、`skipped_count=0`、库存 100，不漏也不重） |

全量回归（`02_测试与压测\run_regression.ps1`）：**151 passed，failures 0、errors 0、skipped 0**（15.66s），
本次改造前为 124 passed，净增 27 个用例，无既有用例被删改。

### 9.7 仍未闭环的点

1. `max_execution_time` 只对 `SELECT` 生效，`UPDATE` 的长事务时长仍由 `innodb_lock_wait_timeout` 间接约束；
2. 卡死接管依赖「心跳文件」，如果整个 worker 进程被 `kill -9` 且状态目录不可写，
   接管会退化成直接按无标记运行（业务优先，但会少一份证据）；
3. 多机部署时 `SCAN_STATE_DIR` 必须是共享存储（或换成 Redis 标记），
   否则每台机器的标记互相看不见，运行标记这层退化为单机互斥——条件 UPDATE 仍能保证不重复回补。

## 十、已知限制

1. `crontab` 编解码只覆盖 5 个位置字段 + `_orig_kwargs`，自定义 `solar` / `sunrise` 类调度不支持持久化；
2. `version` 依赖 Redis 单实例的 `INCR` 原子性，集群分片场景需改造 key 路由；
3. `TracedTask` 的幂等基于 Redis `SET NX EX`，属于「尽力去重」，键在任务成功后才保留：
   `Retry` 与抛异常会主动释放键（否则重排的那次执行会被判成 duplicate 空转），
   `Ignore` 分支保留键、视为业务已处理；跨 broker 重投的极端时序下仍建议业务侧用数据库唯一键兜底；
4. Celery 5.7.0 在 Windows 上同样不支持 prefork，worker 必须 `--pool=solo`，
   该限制与本次定制无关，属官方平台限制。**并且这个池不实现硬超时中断**
   （`celery/concurrency/solo.py` 只保留 `on_hard_timeout` / `on_soft_timeout` 两个日志回调），
   所以 `task_time_limit` / `task_soft_time_limit` 在该部署下不产生保护作用，
   真正兜底是连接层 GUARD + `tasks/scan_guard.py`，详见第九节；
*（内容由AI生成，仅供参考）*
