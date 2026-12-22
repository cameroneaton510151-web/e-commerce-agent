# Celery 二开补丁评审与面试要点

> 评审对象：`01_项目源码/celery_patch/` 三个模块 + [Celery二开说明.md](file:///workspace/e-commerce-agent-r81narde/04_%E6%96%87%E6%A1%A3/Celery%E4%BA%8C%E5%BC%80%E8%AF%B4%E6%98%8E.md)
> 基线：`main` @ `cbd6b0f`
> 方式：代码静态核对 + 在 celery 5.7.0 / kombu 5.7.0 / redis-py 8.1.0 真实上游源码上比对 + 假 Redis 跑边界用例（本沙箱无 Redis 服务端，见第 8 节）

## 1. 一句话结论

三个模块**与描述基本一致，且能跑**：`RedisScheduler` / `TracedTask` 都走 Celery 官方扩展点（子类 + `base=`），`redis_lua_compat` 是运行时猴子补丁——**没有改动任何上游文件，但替换了两处上游代码路径**。真正需要修正的是 5 个实现缺陷（1 个会污染调度状态）、4 处文档与代码不一致，以及一个说法上的偏差：「源码级二开」应当讲成「基于官方扩展点的扩展 + 针对低版本 Redis 的运行时兼容补丁」。

| 维度 | 事实判断 |
| --- | --- |
| 描述是否成立 | 主体成立（持久化、version 单调、tick 前比对、热更新、SET NX EX 去重、RESP2 固定） |
| 是否改了上游文件 | 没有。但 `redis_lua_compat` 在 import 时改写了 kombu 的 `REFRESH_BINDING`、`QoS.restore_visible`、`Channel._connparams`、celery `RedisBackend.__init__` |
| 与 Celery 版本耦合 | 中高：依赖 `Scheduler` 生命周期、`ScheduleEntry.update` 语义、`crontab._orig_*` 私有属性、kombu 私有常量与方法签名 |
| 维护成本 | 2 份上游逻辑的手工副本（Lua 脚本 + `restore_visible`），升级时必须重跑兼容回归 |
| 并发/多 Beat | 官方无锁，**明确只支持单 Beat**；多 Beat 会重复投递、状态互踩（文档已写，代码里没有防护） |

## 2. 描述 vs 代码事实（逐条核对）

| 描述 | 代码事实 | 结论 |
| --- | --- | --- |
| 调度表持久化到 Redis | `entries`（定义）/ `state`（运行状态）/ `version` 三个 key，[redis_beat.py](file:///workspace/e-commerce-agent-r81narde/01_%E9%A1%B9%E7%9B%AE%E6%BA%90%E7%A0%81/celery_patch/redis_beat.py#L188-L199) | 一致 |
| version 单调计数 | `_bump_version()` 走 `INCR`，[L286-L288](file:///workspace/e-commerce-agent-r81narde/01_%E9%A1%B9%E7%9B%AE%E6%BA%90%E7%A0%81/celery_patch/redis_beat.py#L286-L288)；`sync()` 只写定义与状态、不动 version，[L257-L269](file:///workspace/e-commerce-agent-r81narde/01_%E9%A1%B9%E7%9B%AE%E6%BA%90%E7%A0%81/celery_patch/redis_beat.py#L257-L269) | 一致，且「状态刷新不抬版本」这点做对了 |
| 外部改任务下一 tick 生效 | `tick()` 先 `maybe_reload()` 再走官方逻辑，[L341-L364](file:///workspace/e-commerce-agent-r81narde/01_%E9%A1%B9%E7%9B%AE%E6%BA%90%E7%A0%81/celery_patch/redis_beat.py#L341-L364)；实测外部 `add_entry` 后 reload 生效 | 一致，但例外见 3.1「边界」与第 4 节 |
| 定义与运行时状态分离 | `_entry_to_payload` 只导出 `task/args/kwargs/options/schedule`，[L204-L212](file:///workspace/e-commerce-agent-r81narde/01_%E9%A1%B9%E7%9B%AE%E6%BA%90%E7%A0%81/celery_patch/redis_beat.py#L204-L212) | 一致 |
| Redis 5.0 兼容层三类不兼容 | 上游 kombu 5.7.0 确实只有两处 6.2+ 语法（`REFRESH_BINDING` 的 `ZADD GT`、`restore_visible` 的 `ZRANGE ... BYSCORE REV`），`SWEEP_BINDINGS` 用的是 `ZRANGEBYSCORE`（5.0 可用）；`from_transport_options` 白名单里确实没有 `protocol` | 一致，注释里的技术判断都经得起查 |
| redis-py 8.x 固定回 RESP2 | 实测 redis-py 8.1.0 默认 `protocol=None`；kombu `_connparams()` 打补丁前无 `protocol` 键、打补丁后为 2；`RedisBackend.connparams` 同样为 2 | 一致且有效 |
| traced_task 统一执行记录 + 可选幂等 | `__call__` 单点包裹，Retry/Ignore/其他异常三分流，[L197-L242](file:///workspace/e-commerce-agent-r81narde/01_%E9%A1%B9%E7%9B%AE%E6%BA%90%E7%A0%81/celery_patch/traced_task.py#L197-L242) | 一致 |
| 文档行号 | `redis_lua_compat.py:64–179` 漏掉了真正修复的那段 Lua 常量（L52-61）；`traced_task.py:56–139` 只覆盖追踪、不含幂等（L197-241） | 部分过期 |
| 文档「无需修改虚拟环境内第三方包」 | 与当前 Dockerfile（`PYTHONPATH=/app/01_项目源码`，不再 COPY 进 site-packages）、`config.py` 的 `celery_patch.redis_beat:RedisScheduler` 一致 | 一致；但 [celery_patch/README.md](file:///workspace/e-commerce-agent-r81narde/01_%E9%A1%B9%E7%9B%AE%E6%BA%90%E7%A0%81/celery_patch/README.md) 与 [Docker容器化部署说明.md](file:///workspace/e-commerce-agent-r81narde/04_%E6%96%87%E6%A1%A3/Docker%E5%AE%B9%E5%99%A8%E5%8C%96%E9%83%A8%E7%BD%B2%E8%AF%B4%E6%98%8E.md) 仍是旧说法（见 6.2） |

## 3. 三个模块：问题 / 实现 / 边界（面试可直接讲）

### 3.1 redis_beat.py — RedisScheduler

**解决什么问题**：官方 `PersistentScheduler` 把调度表写本地 shelve，进程外改不了；改一条 cron 要改代码重启 beat。

**关键实现**（面试讲这 5 句就够）：

1. 继承 `celery.beat.Scheduler`，只覆写 `setup_schedule / sync / tick` 三个钩子，`tick()` 里「先热更新再 `super().tick()`」是唯一侵入官方流程的位置；
2. 三 key 分离：`entries`（定义 JSON）、`state`（`last_run_at`/`total_run_count`）、`version`（`INCR`）；只改定义才 `INCR`，写状态不抬版本——否则会「自己写状态 → 自己检测到变更 → 反复重载」；
3. `reload()` 逐条比定义，**没变的条目直接复用内存对象**，这样刚 `reserve()` 过的任务不会因重载被重复触发（`sync()` 3 分钟一次，Redis 里的状态天然滞后）；
4. `_definition_equal` 只比 `task/args/kwargs/options/schedule` 五个字段（和上游 `ScheduleEntry.__eq__` → `editable_fields_equal` 的口径一致），之所以比 JSON payload 而不是对象，是因为右边本来就是从 Redis 读出来的 dict，顺带让编码归一化（比如 `_orig_minute` 的 str/int）两边对得上；
5. 序列化只支持 `crontab / schedule / timedelta / 数字秒`，其余抛 `TypeError`，**宁可启动失败也不静默降级成错调度**——这是这个模块最值得讲的设计取舍。

**边界与已知限制**：

- 只支持单 Beat。官方没有选举/租约，两个 beat 同时跑会各发一份任务、并互相覆盖 `state`；
- 热更新「运行期内」有效：代码里的 `beat_schedule` 在启动时是权威源（`_apply_definition_overrides`，[L146-L169](file:///workspace/e-commerce-agent-r81narde/01_%E9%A1%B9%E7%9B%AE%E6%BA%90%E7%A0%81/celery_patch/redis_beat.py#L146-L169)），线上手工改过的同名任务**重启后会被改回代码定义**；只有 Redis 独有条目（运营新加的）保留；
- 生效延迟 = beat 的 tick 间隔（本仓库 `beat_max_loop_interval=30`，最坏 30s），不是「立即」；
- 没有 HTTP 入口：`add_entry/remove_entry/list_entries` 是调度器实例方法，仓库里**没有任何 API 调用它们**，且构造一个 `RedisScheduler` 会连带执行 `setup_schedule` + 定义覆盖（有写副作用），不适合被 web 进程直接调用。面试里应说成「预留了运维接口」而不是「已接入运营后台」。

### 3.2 redis_lua_compat.py — Redis 5.0 兼容层

**解决什么问题**：本机 Redis 是 5.0.14.1，而 celery/kombu 5.7 用了 6.2+ 语法和 RESP3 探测：
（1）worker 启动即 `ResponseError: @user_script:5: ERR syntax error`（control/reply/event 队列的 `x-expires` 绑定刷新脚本）；
（2）消息超 `visibility_timeout` 后恢复时报 `value is not an integer or out of range`；
（3）redis-py 8 默认先发 `HELLO 3`，5.0 没有该命令，每建一条连接刷一条 WARNING。

**关键实现**：

1. `COMPAT_REFRESH_BINDING`：`ZADD ... GT` 换成「`ZSCORE` 读 → 比大小 → 条件 `ZADD`」。**Lua 脚本整体原子**，所以读-判-写不引入竞态，语义与 `GT` 等价。我也核对了 ARGV 映射（`ARGV[1]`=member、`ARGV[2]`=exchange、`ARGV[3]`=TTL 毫秒），与 `_refresh_bindings()` 的传参一致；
2. `_compat_restore_visible`：把 `ZRANGE key max min BYSCORE REV LIMIT` 换回 `ZREVRANGEBYSCORE`，其余逻辑（`Mutex` 互斥、`interval` 节流、`start/num` 同时给）与上游逐行对齐；
3. `_patch_resp2_protocol`：kombu `Channel._connparams()` 与 celery `RedisBackend.__init__` 都是硬编码字段表，`transport_options={'protocol': 2}` **写了不生效**（白名单里没有 `protocol`），所以只能在这两个函数返回值上 `setdefault('protocol', 2)`——用 `setdefault` 而不是赋值，给未来上游支持留了活路；
4. 三个补丁各自幂等，`PATCHED = apply_patch()` 在 import 时生效，因此 `tasks/celery_app.py` 必须在建 `Celery()` 之前 import。

**边界与已知限制**：

- 补丁 1 靠 `"'GT'" in REFRESH_BINDING` 做内容探测，上游改成双引号就静默失配；补丁 2 **完全不探测**，无条件覆盖 `QoS.restore_visible`；
- 补丁 2 是上游函数的**手工副本**：kombu 后续修的 bug、新增参数（签名一改就 `TypeError`）都不会自动继承，等于自己维护一个分叉；
- 只覆盖这两个命令。如果上游再引入 6.2+ 语法，补丁不会报警，只会在运行时炸；
- 反向约束：`protocol=2` 需要 redis-py ≥ 5（kombu 5.7 的 extra 要求 `redis>=6.4.0`，当前无冲突）。

### 3.3 traced_task.py — TracedTask

**解决什么问题**：任务体只有 `print`，失败无从定位；重复投递没有通用去重手段。

**关键实现**：

1. 只覆写 `Task.__call__`（唯一执行入口），`duration_ms` 用 `monotonic()` 包住 `super().__call__()`，**只计执行期不含排队**；
2. 异常三分流：`Retry` → 释放幂等键 + 记 WARNING + 原样上抛（否则 Celery 重试机制失效）；`Ignore` → 记 `ignored`；其他 → 释放键 + 记 ERROR + 调 `on_trace_failure` + 上抛。顺序不能反（`Ignore`/`Retry` 在 `Exception` 之前）；实测 Retry/Ignore 分支行为与注释一致；
3. `_trace()` 的 `args/kwargs` 必须由 `__call__` 显式传入：`start` 打在 `push_request` 之前、`success` 打在 `pop_request` 之后，从 `self.request` 取不到（仓库里有专门的回归用例锁这条）；
4. 幂等：`SET NX EX` + 失败/重试释放，Redis 挂掉时降级为「不去重」并告警，不阻断业务；
5. `_resolve_idempotency_key` 先按签名 `bind` 再转发，解决「业务只声明部分参数」时 `TypeError` 崩在打点之前——这个细节说明作者踩过坑，是很好的面试素材。

**边界与已知限制**：

- 去重是「尽力而为」：`SET NX EX` 只在执行期持锁，任务跑超过 `idempotency_ttl`（默认 3600s）后重复投递仍会并发执行；释放用 `DELETE` 没有 owner 校验（不是 compare-and-delete），**理论上会误删后来者持有的键**；
- 重复投递「丢弃」= 返回 `None`，实测结果后端记为 `SUCCESS`（`run` 只执行 1 次）——监控上看起来像成功，语义上更严谨的做法是 `raise Ignore()`（记为 IGNORED）；
- `payload['exception_message']` 被写死成 `'任务执行失败'`（[L165-L172](file:///workspace/e-commerce-agent-r81narde/01_%E9%A1%B9%E7%9B%AE%E6%BA%90%E7%A0%81/celery_patch/traced_task.py#L165-L172)），真实异常文本没进日志，只有类型名 + 栈帧链；排查时信息量打了折扣；
- `idempotency_prefix = 'celery:idem'` **声明了但从未参与拼键**（实测键就是 `order:A1`），多项目共用 Redis 的去重命名空间隔离实际不存在。

## 4. 我实测到的 5 个缺陷（按严重度）

> 复现方式：内存版假 Redis（只实现 `hset/hgetall/hdel/get/set/incr/pipeline`）+ 真实 celery 5.7.0。结论都是跑出来的，不是读出来的。

| # | 现象 | 证据 | 影响 |
| --- | --- | --- | --- |
| 1 | **beat 启动横幅会写 Redis 并清运行状态** | 把 `total_run_count` 置 5 后，再实例化 `RedisScheduler(lazy=True)`（`celery/apps/beat.py:142` 打印 banner 时就是 `lazy=True`）：version 1→2，`state.total_run_count` 5→0 | `_apply_definition_overrides()` 在 `__init__` 里无条件执行，**没判断 `lazy`**，此时 `setup_schedule` 未跑、`self.schedule` 为空，于是把代码定义当「新增」写回并 bump。每次 beat 启动都会重置一次 `total_run_count`/`last_run_at`，也解释了为什么「重复启动不 bump」只有非 lazy 路径的测试能覆盖（`test_scan_timeout_protection.py:710`） |
| 2 | **跨进程删掉最后一个任务不生效** | 另一个进程 `remove_entry` 后：`reload()` 因 `if not entries: return 0` 提前返回（[L310-L311](file:///workspace/e-commerce-agent-r81narde/01_%E9%A1%B9%E7%9B%AE%E6%BA%90%E7%A0%81/celery_patch/redis_beat.py#L310-L311)），内存里 1 个任务照跑；`_loaded_version` 停在旧值，之后**每个 tick 多 2 次 HGETALL**（3 个 tick 实测 6 次） | 清空调度表这种合法运维动作无法生效，且带持续读放大 |
| 3 | **Redis 里一条畸形条目会让 beat 起不来/退出** | 外部写入缺 `schedule` 的条目并 bump 后，`maybe_reload()` 抛 `KeyError: 'schedule'`，只有「读版本号」被 try 包住（[L343-L347](file:///workspace/e-commerce-agent-r81narde/01_%E9%A1%B9%E7%9B%AE%E6%BA%90%E7%A0%81/celery_patch/redis_beat.py#L343-L347)） | 一次手工写入错误 → 整个 beat 挂掉，没有「跳过坏条目 + 告警」的隔离 |
| 4 | **`sync()` 是无条件全量覆盖，会吞掉并发写** | 内存定义 `*`，外部改成 `*/7` 并 bump，随后 `sync()` 未先 reload：Redis 被写回 `*` | 定义与状态都没有 WATCH/CAS，外部写入与 3 分钟一次的 `sync()` 撞上就丢更新（窗口小但存在） |
| 5 | **crontab 编解码会把 `app`/`nowfun` 变成字符串** | `encode_schedule(crontab(minute='*/5', app=app))` → `orig_kwargs={'app': '<Celery ...>'}`；解码后又把字符串塞回 `crontab(app='<Celery ...>')` | 一旦有人给 `crontab` 传 `nowfun`/`app`，持久化的定义就是坏的（解码不报错，调度时才炸）。编码器注释写的是「保留 nowfun / app 之外的自定义参数」，**代码并没有排除它们**，与实际行为不符 |

另有 3 处死代码值得在面试里主动承认（说明自己知道取舍）：`_STATE_FIELDS`（[L129](file:///workspace/e-commerce-agent-r81narde/01_%E9%A1%B9%E7%9B%AE%E6%BA%90%E7%A0%81/celery_patch/redis_beat.py#L129)）从未使用；`_last_reload` 只写不读，注释里说的「兜底轮询」**没有实现**；`RedbeatLikeScheduler` 别名无人引用。

## 5. 设计质量评估（可以直接说的优缺点）

**做得好的**

- 扩展点选得准：`Scheduler` 子类 + `Task` 子类 + `base=TracedTask`，不改 `celery/beat.py`、`celery/app/task.py` 一行；
- 「状态不抬版本」「重载复用内存对象」「序列化失败就抛错」三个决策都指向同一个原则：**不制造静默行为改变**；
- 注释基本是「踩坑记录」而不是「函数说明书」，`_resolve_idempotency_key`、`_trace` 的 args 传递、`update()` 只覆盖可编辑字段这几处，注释和 5.7.0 源码都能对上；
- `redis_lua_compat` 对上游代码的还原是逐行级的（我比对了 `restore_visible` 的每个分支），不是「大概能跑」。

**该主动暴露的短板**

- 版本耦合面偏大：`crontab._orig_minute/_orig_kwargs`、`schedule.relative`、`Scheduler._maybe_entry`、`kombu.REFRESH_BINDING`、`QoS.restore_visible`、`RedisBackend.connparams` 全是私有/内部名，任何一次 minor 升级都可能静默失效；
- 补丁的「探测」不完整：脚本改动用字符串匹配，方法替换无探测，升级时没有任何「我在不支持的上游上运行」的自检；
- 多 Beat 只有文档约束、没有运行时约束（可以在 `setup_schedule` 里用 `SET NX` + TTL 抢一个 beat 租约，或至少在发现第二个心跳 key 时告警）；
- 生命周期没分清：`RedisScheduler` 同时承担「调度」和「调度表 CRUD API」，导致 web 进程想改任务就得付一次 `setup_schedule` 的副作用。更干净的做法是拆一个纯 Redis 读写的小 store，调度器与 HTTP 层都依赖它。

## 6. 文档与代码不一致（需要有人修）

1. [Celery二开说明.md](file:///workspace/e-commerce-agent-r81narde/04_%E6%96%87%E6%A1%A3/Celery%E4%BA%8C%E5%BC%80%E8%AF%B4%E6%98%8E.md) 现在是 12 行的表格，**不含用户描述里的设计说明**；带设计细节的是备份件 `Celery二开说明_5.4.0备份.md`（且那份写的是 5.4.0、`celery.contrib.*` 路径、editable 安装，均已不是现状）。行号引用也部分过期（见 2 节最后两行）。
2. [celery_patch/README.md](file:///workspace/e-commerce-agent-r81narde/01_%E9%A1%B9%E7%9B%AE%E6%BA%90%E7%A0%81/celery_patch/README.md) 说「本目录只是留档、不参与 import、请勿加入 PYTHONPATH」「两个文件」——现状是三个文件，且正是通过 `PYTHONPATH` + `celery_patch.*` 被 import。
3. [Docker容器化部署说明.md](file:///workspace/e-commerce-agent-r81narde/04_%E6%96%87%E6%A1%A3/Docker%E5%AE%B9%E5%99%A8%E5%8C%96%E9%83%A8%E7%BD%B2%E8%AF%B4%E6%98%8E.md) 仍写「COPY 两个文件进 site-packages 的 `celery/contrib/`」「`CELERY_BEAT_SCHEDULER=celery.contrib.redis_beat`」，当前 Dockerfile 已改为 `PYTHONPATH` 方案；仓库根还留着 `Dockerfile.bak_before_traced_task`、`docker-compose.yml.bak_before_pythonpath` 两个备份文件。
4. `celery_patch/README.md` 引用的 `00_运行环境/celery-5.7.0-src` 不存在；`01_项目源码/requirements.txt` 里 `redis==8.2.0` 在本沙箱索引里取不到（最高 8.1.0），照此文件装依赖会失败——**这条我无法确认真实 PyPI 是否有该版本，需要在你的环境里 `pip index versions redis` 复核**，但 CI 与 Dockerfile 都是 `pip install -r requirements.txt`，值得优先确认。

## 7. 面试怎么讲（按被问到的顺序准备）

- **30 秒版**：「线上是 Redis 5.0 + Celery 5.7，直接跑有两个真问题：beat 改一条 cron 要重启，worker 一启动就被 6.2 的 Lua 语法打挂。我做的是三件事：把 beat 调度表搬到 Redis 并用版本号做热更新；给低版本 Redis 做兼容层；给所有任务加统一追踪和可选幂等。三个模块都在项目目录里，没改上游一行代码。」
- **追问「为什么不用 redbeat」**：redbeat 是第三方依赖、默认一套自己的 key 结构；这里只有「调度表 + 版本号 + 状态分离」三个需求，自己实现能控制在 400 行内，并且能把「序列化不支持就报错」「状态不抬版本」这些约束写死。代价是没有分片、没有 beat 租约——单 Beat 场景够用，多 Beat 就不该用我这套。
- **追问「怎么保证热更新不会重复触发」**：定义变没变用五个字段比，没变就复用内存里的 entry 对象，`last_run_at` 不会被 Redis 里滞后的状态覆盖；变了才用 Redis 状态重建。
- **追问「补丁升级怎么办」**：`PATCHED` 只在上游仍含 `ZADD GT` 时才替换脚本，升级不会重复打补丁；但 `restore_visible` 是全量替换，升级 kombu 必须重跑 `02_测试与压测/test_redis_lua_compat_concurrency.py`（CI 用 `redis:5-alpine` + 15 号库专门跑这套）。
- **追问「幂等真的够吗」**：不够，它是执行期锁，不是业务唯一键。所以订单侧最终一致性仍靠状态机二次判定 + `ScanRunGuard` 互斥 + 数据库唯一键。
- **主动说局限**（能加分）：「多 Beat 会重复投递，我只能靠文档约束；beat 启动横幅那次 lazy 实例化会顺带写一次 Redis，这是我评审时才发现的问题，正确做法是 `_apply_definition_overrides` 里先判断 `lazy`。」

**不要这样说**（容易被追问翻车）：

| 别说 | 事实 |
| --- | --- |
| 「我改了 Celery 源码 / 源码级二开」 | 上游文件零改动；`redis_lua_compat` 是 import 期猴子补丁，`RedisScheduler`/`TracedTask` 是官方扩展点 |
| 「运营后台改 cron 立即生效」 | 代码里没有 HTTP 入口，且只保证运行期内生效，重启回退代码定义 |
| 「多 Beat 高可用」 | 没有选举/租约，会重复投递 |
| 「幂等保证不重复执行」 | 执行期锁 + TTL 3600 + 无 owner 校验的释放 |
| 「补丁已全量覆盖 Redis 5 不兼容点」 | 只覆盖两处命令 + RESP 协议，上游再加新语法不会报警 |

## 8. 已验证 / 未验证范围

已验证（本沙箱，Python 3.13 + celery 5.7.0 + kombu 5.7.0 + redis-py 8.1.0，**无 Redis 服务端、无 MySQL、无 Docker**）：

- 上游代码比对：`REFRESH_BINDING` / `SWEEP_BINDINGS` / `restore_visible` / `_connparams` / `Scheduler.__init__/tick/should_sync` / `ScheduleEntry.update`（确认只覆盖 5 个可编辑字段，注释正确）/ `crontab.__init__`（确认仍只有 5 个位置字段 + `**kwargs`）；
- 补丁有效性：`PATCHED=True`、`REFRESH_BINDING` 已替换、`QoS.restore_visible` 已替换、`apply_patch()` 二次调用返回 False、kombu/backend 连接参数均带 `protocol=2`；
- 调度器行为：播种、非 lazy 重启不 bump、外部 `add_entry` 热生效、跨进程 `remove_entry` 后任务残留、畸形条目崩溃、`sync()` 覆盖、lazy 实例化副作用（全部用假 Redis 跑通）；
- 编解码：`crontab/schedule/timedelta/number` 往返一致；`nowfun/app` 被字符串化的缺陷；
- 仓库自带用例：`test_celery_traced_task.py` → 23 passed、1 skipped（真实 Redis 用例）；`test_redis_lua_compat_concurrency.py` → 3 passed、其余 skip（需 `RUN_REDIS_COMPAT=1` + 15 号空库）。

未验证（环境不具备，不构成代码缺陷）：

- `RedisScheduler` 在真实 Redis 上的 `test_redis_scheduler_persists_expires`；
- 兼容 Lua 脚本在真实 Redis 5.0.14.1 上的行为与并发压测（`test_redis_lua_compat_concurrency.py` 的主体）；
- 真实 worker + beat 进程联调（`test_worker_real_e2e.py`、`async_smoke.py` 需要 Redis broker）；本沙箱 Celery 链路整体不可用；
- Docker 镜像构建、`docker compose` 三服务启动、MySQL 3307 / Redis 6380 端口映射。

## 9. 运行方式（复核用，均为现有脚本/配置，未改动）

```bash
# 依赖
cd 01_项目源码 && pip install -r requirements.txt    # 注意 redis==8.2.0 的真实可用性
# worker（Linux 用 prefork；Windows 必须 solo）
python -m celery -A tasks.celery_app worker --pool=prefork --concurrency=2 -l info
# beat（调度器由 config.CELERY_BEAT_SCHEDULER 决定）
python -m celery -A tasks.celery_app beat -l info
# 活性检查
python -m tasks.beat_health
```

相关环境变量：`CELERY_BEAT_SCHEDULER`（默认 `celery_patch.redis_beat:RedisScheduler`，设 `celery.beat:PersistentScheduler` 可退回官方）、`CELERY_BEAT_NAMESPACE`（默认 `celerybeat`，多环境共用 Redis 必须区分）、`REDIS_URL`、`DB_BACKEND=sqlite`（无 MySQL 时降级）、`RUN_REDIS_COMPAT=1` + `COMPAT_TEST_REDIS_URL=redis://.../15`（兼容回归）。
