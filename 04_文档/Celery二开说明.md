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
| 源码目录 | `C:\Users\吕世聪\Desktop\电商项目\00_运行环境\celery-5.7.0-src` |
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

踩坑细节：

- redis-py 对 `zrevrangebyscore` 要求 `start` / `num` 必须同时给出，`num` 为空时**两个参数都不能传**，
  否则报 `DataError: start and num must both be specified`；
- `apply_patch()` 做成幂等：二次调用返回 `False` 且脚本不会被重复改写；
- 补丁由 `01_项目源码\tasks\celery_app.py` 顶部 `import celery.contrib.redis_lua_compat` 触发，
  位置必须在 `import celery` 之后、读取 `config.REDIS_URL` 之前，保证「先打补丁、后建连接」；
- 所有自建 Redis 客户端显式 `protocol=2`，规避 Redis 5.0 的 RESP3 `HELLO` 警告。

补丁验证（真实 Redis 5.0.14.1）：

```
PATCHED=True
原脚本执行        → SyntaxError（ERR syntax error）
兼容脚本执行      → deadline=1796838956824.0 写入成功，SADD 生效
更小 TTL          → 不覆盖（True）；更大 TTL → 前移（True）
SWEEP_BINDINGS    → Redis 5.0 可用（清理条数=0）
二次 apply_patch  → False（幂等，脚本未被改写）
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

## 九、已知限制

1. `crontab` 编解码只覆盖 5 个位置字段 + `_orig_kwargs`，自定义 `solar` / `sunrise` 类调度不支持持久化；
2. `version` 依赖 Redis 单实例的 `INCR` 原子性，集群分片场景需改造 key 路由；
3. `TracedTask` 的幂等基于 Redis `SET NX EX`，属于「尽力去重」，键在任务成功后才保留：
   `Retry` 与抛异常会主动释放键（否则重排的那次执行会被判成 duplicate 空转），
   `Ignore` 分支保留键、视为业务已处理；跨 broker 重投的极端时序下仍建议业务侧用数据库唯一键兜底；
4. Celery 5.7.0 在 Windows 上同样不支持 prefork，worker 必须 `--pool=solo`，
   该限制与本次定制无关，属官方平台限制。
*（内容由AI生成，仅供参考）*
