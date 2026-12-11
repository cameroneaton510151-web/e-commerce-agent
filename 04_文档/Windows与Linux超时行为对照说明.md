---
AIGC:
    Label: "1"
    ContentProducer: 001191440300708461136T1XGW3
    ProduceID: d395bae86d72a7602bf70095c3493e3a_7f4d4c18f4be11f195f5525400f8a581
    ReservedCode1: VXMK+RIQTpwlKZhA+ikecaZDOlRh4L1GIJZ2cjPOM7m9bsppfT9OVCh3ndMQWh71duesq2kUssRDK4AJPQbHj4pUKHJwnkSvqdIjXfGXqwRIkz91r1vTf0+TtyoW+OWNfzXOJuJiDYXx5FjqhM0ymmvjf60Mi+l3ZcpWJ2fCDi50UtiSRhPFrWbxBgw=
    ContentPropagator: 001191440300708461136T1XGW3
    PropagateID: d395bae86d72a7602bf70095c3493e3a_7f4d4c18f4be11f195f5525400f8a581
    ReservedCode2: VXMK+RIQTpwlKZhA+ikecaZDOlRh4L1GIJZ2cjPOM7m9bsppfT9OVCh3ndMQWh71duesq2kUssRDK4AJPQbHj4pUKHJwnkSvqdIjXfGXqwRIkz91r1vTf0+TtyoW+OWNfzXOJuJiDYXx5FjqhM0ymmvjf60Mi+l3ZcpWJ2fCDi50UtiSRhPFrWbxBgw=
---

# Windows solo 与 Linux prefork 超时行为对照说明

> 补写原因：`tasks/celery_app.py` 注释、`tasks/scan_guard.py` 文档串、`startup_checks.check_worker_pool`
> 都提到「Windows 上 `task_time_limit` 不管用」，但此前**没有任何一份文档把两套池的实际行为对照写清**，
> 也没人真的跑过一次超时实验。本文补齐源码取证 + 本机实测，供验收与运维对照。
>
> 取证时间：2026-12-11 凌晨 ｜ 环境：Windows 11 22631 / Python 3.11 / Celery 5.7.0 / Redis 5.0.14.1:6380

---

## 一、结论

1. **Windows 部署只能用 solo 池，而 solo 池不执行任何超时中断**：`task_time_limit=60`、
   `task_soft_time_limit=50` 在本机部署下**不是「保守配置」，是完全无效**。
2. **Windows 上 prefork 也不是退路**：进程能起来，但任务 `received` 之后不执行、不回写结果——
   连 5 秒的短任务都拿不到返回值（实测 B）。这比「没有超时」更糟，属于结果黑洞。
3. 真正的兜底是**四道闸**（见第四节），与 Celery 超时参数无关；换到 Linux prefork 后
   `task_time_limit` / `soft_time_limit` 才真正生效，但任务体未捕获 `SoftTimeLimitExceeded`，
   这是切换平台时的待办（见第五节）。

---

## 二、三套池行为对照

| 池 / 平台 | soft limit（50s） | hard limit（60s） | 任务是否执行 | 结果能否回写 | 本项目可用性 |
|---|---|---|---|---|---|
| `solo` / Windows | 不生效 | 不生效 | 执行 | 正常 | **唯一可用**（当前部署） |
| `prefork`(spawn) / Windows | 启动即警告不支持 | 名义存在，实际任务不执行 | **不执行** | 无终态 | 不可用 |
| `prefork` / Linux | 生效（`SIGUSR1` → `SoftTimeLimitExceeded`） | 生效（销毁子进程 + `TimeLimitExceeded`） | 执行 | 正常 | CI `ubuntu-latest` 用这个 |

---

## 三、源码证据

### 3.1 solo 池不挂超时

`00_运行环境\celery-5.7.0-src\celery\concurrency\solo.py`

- `TaskPool.__init__`：`self.limit = 1`、`self.on_apply = apply_target`
  —— `apply_async` 就是**同步调用**，没有独立进程可杀。
- `_get_info()` 返回 `'timeouts': ()` —— 池自报「本池不管理任何超时」。

### 3.2 超时回调是空实现

`00_运行环境\celery-5.7.0-src\celery\concurrency\base.py`

```python
def on_soft_timeout(self, job):
    pass

def on_hard_timeout(self, job):
    pass
```

solo 的 `TaskPool` 未覆写这两个方法 —— 即便上层判断出「超时」，落到池上也是**什么都不做**。

### 3.3 超时能力实际长在 billiard 进程池里

`00_运行环境\celery-5.7.0-src\celery\concurrency\prefork.py` L289

```python
'timeouts': (self._pool.soft_timeout or 0, self._pool.timeout or 0),
```

`prefork` 把 time limit 交给 billiard 的进程池；`solo` 没有 `self._pool`，这条链路根本不存在。

### 3.4 Windows 缺 `SIGUSR1`，软超时被明文禁用

`00_运行环境\python虚拟环境\Lib\site-packages\billiard\pool.py:1123` 与 `:1611`

```text
UserWarning: Soft timeouts are not supported: on this platform:
It does not have the SIGUSR1 signal.
```

所以即使在 Windows 上强上 prefork，`soft_time_limit` 也是被 billiard 直接声明不支持的。

---

## 四、本机实测记录

实验用的独立探针 app（与项目任务队列隔离，队列名 `tmprobe*`），配置与项目一致：
`task_time_limit=60`、`task_soft_time_limit=50`，任务体为纯 `time.sleep()`。

### 实验 A：solo 池 + 75 秒任务（超 hard limit 25 秒）

```
[2026-12-11 01:09:09] Task probe.sleep[...] received
[01:09:09] [probe] 任务开始，计划睡 75s
[01:10:24] [probe] 任务正常结束，实际耗时 75.0s
[01:10:24] Task probe.sleep[...] succeeded in 75.016s: {'elapsed': 75.0, 'interrupted': False}
```

**结果：正常成功，零中断，无任何超时告警。** 客户端墙钟 75.0 s 拿到结果。

### 实验 B：prefork(spawn) + 5 秒短任务（远小于 limit）

启动阶段两个子进程均正常拉起：

```
[01:18:51] INFO/SpawnPoolWorker-1 child process 19624 calling self.run()
[01:18:51] INFO/SpawnPoolWorker-2 child process 10812 calling self.run()
[01:18:51] celery@probe-pf4 ready.
[01:19:10] Task probe.sleep[...] received
[01:19:10] UserWarning: Soft timeouts are not supported ...
```

之后**再无任何日志**：没有「任务开始」、没有 `succeeded`、没有 `failed`。客户端等满 90 秒，`TimeoutError`。

**结果：任务没被执行，结果永不回写。** 说明这不是超时导致的丢结果，而是 Windows prefork 本身跑不了任务。

### 实验 C：prefork(spawn) + 75 秒任务

```
[01:11:43] Task probe.sleep[...] received
（此后无 succeeded / failed / TimeLimitExceeded / terminated）
```

客户端等满 180 秒无结果，worker 日志中该任务 id 只有 `received` 一行。

**结果：与实验 B 一致，黑洞。**

> 交叉印证：worker 启动横幅把池显示成 `concurrency: 16 (solo)`，只是读了 `app.conf.worker_pool`
> 的配置值，与实际生效的池无关 —— 光看横幅会误判并发与池类型，运维排查时别信这一行。

---

## 五、这对项目配置意味着什么

1. **`task_time_limit=60` / `task_soft_time_limit=50` 在 Windows 部署下不构成任何保护。**
   不要把「任务卡死」的判定依据放在这两个参数上。
2. 真正的兜底是四道闸，且都有测试覆盖：

   | 闸 | 位置 | 阈值 / 机制 |
   |---|---|---|
   | 连接层超时 | `db.apply_connection_guards` | `innodb_lock_wait_timeout=5s`、`max_execution_time=15s`、SQLite `busy_timeout=5s` |
   | 单轮预算 | `tasks/scan_guard.py`（`SCAN_BUDGET_SECONDS`） | 45 秒超预算 → `budget_exceeded` 落证据 |
   | 运行标记 / 卡死接管 | `tasks/scan_guard.py` | `scan_timeout_orders.state.json` + `stalled.jsonl`，beat 每分钟投递一次，事后接管 |
   | 防重复回补 | `tasks/cancel_timeout_orders.py::_claim_order` | 条件 UPDATE `WHERE id=? AND status='pending'`，MySQL 下带 `FOR UPDATE SKIP LOCKED` |

3. 启动时 `startup_checks.check_worker_pool` 会在日志里明确告警「worker 使用 solo 池：
   `task_time_limit` / `soft_time_limit` **不生效**」—— 这是刻意留的提示，不是噪音。

---

## 六、切换到 Linux（CI / 生产）时的两处待办

1. **任务体未捕获 `SoftTimeLimitExceeded`**：全仓 `01_项目源码` 检索无任何 `SoftTimeLimitExceeded`
   引用。prefork 下 50 秒会真的抛这个异常，若任务体内没有 `except`，会以未处理异常终止，
   可能留下半完成状态。`scan_timeout_orders` 有 45 秒预算兜在前头（先于 50 秒触发），
   但 `cancel_timeout_orders` 等**没有单轮预算保护**的任务需要逐个确认。
2. **CI 与本地行为不等价**：`ubuntu-latest` 跑 prefork，本机演示跑 solo，
   同样的代码在 CI 里会被 60 秒硬超时掐断、在本机不会。验收结论必须注明跑的是哪套池，
   否则「本地通过」不能代表 CI 通过。

---

## 七、如何复现

探针脚本仅用于本次取证，未纳入仓库（未污染项目任务队列，独立队列 `tmprobe*`）。复现要点：

1. 建独立 `Celery` app，broker/backend 指向本项目 Redis，`app.conf` 里设
   `task_time_limit=60`、`task_soft_time_limit=50`，注册一个纯 `time.sleep(n)` 的任务。
2. 起 worker：
   - solo：`python -m celery -A <probe_app> worker --pool=solo -Q tmprobe -l info`
   - prefork：`... --pool=prefork --concurrency=2 -Q tmprobe -l info`
3. 客户端 `apply_async(args=[75], queue='tmprobe').get(timeout=180)`，记录墙钟与最终状态。
4. 判定：solo 下 `elapsed≈75`、状态 `COMPLETED`；prefork 下 `received` 后无终态、客户端超时。

> 注意：不要在项目主队列上做这个实验；也不要把探针任务写进 `tasks/` 目录，会污染 beat 调度与统计。
*（内容由AI生成，仅供参考）*
