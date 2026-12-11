# AI 电商平台

基于 FastAPI + LangGraph 的电商后端与智能导购 Agent，含原生前端页面、端到端测试、并发压测与完整验收文档。

- 运行模式：**生产模式**（MySQL 8.0.46 端口 3307 + Redis 5.0.14.1 端口 6380）
- 降级模式：MySQL / Redis 不可用时自动降级为 SQLite + 进程内字典，业务不中断
- 大模型：已接入智谱在线推理，**主用 `glm-5.3-flash`**（针对并发吞吐选型：48 并发 QPS 3.855 / P95 10.09 s，同并发下 `glm-4-flash` 仅 0.771/1.337 QPS 且 P95 高约 3 s；单轮耗时两者打平，差异落在云端抖动区间）。未填 `LLM_API_KEY` 时 Agent 自动降级为离线规则模式（`run_mode=offline_demo`），不报错
- 已知限制：Windows 下 Celery 只能跑 `--pool=solo`，`task_time_limit` 不会真正中断任务（只有 Linux 的 prefork/gevent 池才会），任务卡死由 `scan_guard.py` 的运行标记 + 每分钟超时扫描兜底，代价是「卡死到被接管」最长约 2 分钟

## 快速开始

双击 **`一键启动.bat`**：自动检查虚拟环境与依赖 → 自动拉起 MySQL / Redis 并等待端口就绪 → 连得上 MySQL 走生产模式，连不上自动切 SQLite 并灌种子数据 → 启动服务并打开浏览器。

启动后：

| 入口 | 地址 |
|---|---|
| 图形界面 | http://127.0.0.1:8000/ui/ |
| 接口文档（Swagger） | http://127.0.0.1:8000/docs |
| 健康检查 | http://127.0.0.1:8000/health |
| 缓存统计 | http://127.0.0.1:8000/api/cache/stats |
| 扫描任务状态（异步链路健康度） | http://127.0.0.1:8000/api/scan/status |

页面能力：商品列表（关键词 / 类目 / 价格区间 / 分页）→ 加购 → 下单（幂等键自动生成）→ 支付 / 取消 → 我的订单 → 智能导购对话，顶栏实时显示数据库 / 缓存 / 大模型三项状态。

## 目录结构

| 目录 | 内容 |
|---|---|
| `00_运行环境` | Python 3.11.8 虚拟环境、依赖清单、环境安装脚本 |
| `01_项目源码` | FastAPI 应用：`main.py`、`api/`、`agent/`、`tasks/`（Celery 定时任务）、`auth.py`（签名验签 + 防重放）、`auth_bff.py`（浏览器侧 BFF 补签与演示登录）、`startup_checks.py`（启动自检）、`db.py`、`cache_utils.py`、`config.py`（唯一配置入口）、`scripts/sign_helper.py`（签名辅助与脚本侧签名注入）、`rag/` |
| `02_测试与压测` | `一键回归测试.bat` / `run_regression.ps1`（全量回归入口）、`pytest.ini` + `conftest.py`（用例隔离：全量跑时钉 SQLite 临时库）、`http_e2e.py`（HTTP 端到端）、`ui_smoke.py`（前端自检）、`压测.py`（6 场景并发压测）、`test_core_logic.py`（核心逻辑）、`test_auth.py`（签名 / 多密钥 / 防重放 / nonce）、`test_auth_bff.py`（BFF 中间件与演示登录）、`test_startup_checks.py`（启动自检）、`test_version_trace.py`（版本标识贯穿）、`test_cancel_timeout_e2e.py`（超时取消）、`test_celery_traced_task.py`（二开任务分支）、`test_scan_mutex_and_status.py`（扫描任务跨进程互斥 + 状态接口）、`test_scan_timeout_protection.py`（扫描超时保护）、`scan_mutex_probe.py`（多进程互斥真并发探针，被上一个测试以子进程方式调用）、`test_redis_lua_compat_concurrency.py`（Redis 5.x 补丁并发压测）、`test_worker_real_e2e.py`（Celery worker 真机链路）、`e2e_tasks.py`（真机链路配套任务） |
| `03_数据` | SQLite 降级库 `电商数据库.db`、种子脚本 `seed_products.py` |
| `04_文档` | `运行与验收报告.md`、`压测报告.md`、`RAG商品检索评估报告.md`、`RAG商品检索接入说明.md`、`服务化部署说明.md`、`Docker容器化部署说明.md`、`Celery二开说明.md`、`Windows与Linux超时行为对照说明.md`、`images/` 三张真实页面截图 |
| `05_前端页面` | `index.html` + `style.css` + `app.js`（原生 JS，无构建），挂载于 `/ui` |
| `服务化` | `celery_guard.ps1`（worker/beat 守护循环）、`安装计划任务.ps1` / `卸载计划任务.ps1` / `查看状态.ps1`，见 `04_文档\服务化部署说明.md` |
| 根目录 | `Dockerfile` / `docker-compose.yml` / `.dockerignore`（容器化交付，见 `04_文档\Docker容器化部署说明.md`）、四个 `.bat` 一键入口 |

## 验证结果（生产模式实测）

| 项 | 结果 |
|---|---|
| HTTP 端到端（`http_e2e.py`） | 默认 **PASS=19 / FAIL=0**（鉴权自检按设计 SKIP）；`TEST_AUTH=1` 下 **PASS=20 / FAIL=0** |
| 前端自检（`ui_smoke.py`） | 默认 **PASS=33 / FAIL=0**（鉴权与 Redis 断言按设计 SKIP）；`TEST_AUTH=1` 下 **PASS=34 / FAIL=0**（含 BFF 演示登录、401 自动重试链路） |
| 全量回归（`pytest` 全部 11 个用例文件） | **233 passed / 0 failed**，连续两轮结果一致（无状态残留）；分布：核心逻辑 27、鉴权 31、BFF 20、超时取消 11、二开任务分支 24、Redis 补丁并发 25、扫描互斥与状态 31、扫描超时保护 27、启动自检 15、版本追溯 6、worker 真机链路 16 |
| 并发压测（6 场景，MySQL，鉴权**关闭**） | S1 读 400 请求 **140.4 QPS / P95 86 ms**；S5 混合负载 1339 请求 **133.9 QPS / P95 117 ms**，**0 个 5xx**；未超卖、幂等有效 |
| 并发压测（MySQL，鉴权**开启**） | S1 **129.3 QPS**、S5 **126.3 QPS**，验签开销 **6%~8%**，业务语义不变（仍不超卖、幂等仍只落 1 单） |
| 缓存命中率 | **97.0%**（Redis，200 次读穿透 6 次，等于理论下限） |
| 订单超时自动取消（Celery） | worker + beat 实测：beat 触发 → 0.266 s 完成 → 订单转 `cancelled`、库存回补 2 件、`stock_log` +1 行 |
| Celery 崩溃不丢任务（强杀实证） | `taskkill /F /T` 杀掉执行中 worker → 消息留在 broker unacked、队列为空（**未被 ack**）；恢复投递后重跑，任务标记出现第 2 条、执行 pid 变化。`task_acks_late` + `task_reject_on_worker_lost` 的 at-least-once 语义成立 |
| Agent 单轮稳定性（GLM-5.3-Flash，20 次在线调用） | **20/20 成功**，intent 一致率 **90%**、工具一致率 **95%**、平均 **4.1 步**；提示词约束单轮工具次数后，购物车类问句从 6 步 / 2 工具压到 4 步 / 1 工具（18/18 达标） |
| 鉴权开关实证（`.env` 置 `AUTH_ENABLED=true`） | 真实服务实测：无签名 **401**、正确签名 **200**、错密钥 **401**、过期时间戳 **401**、同签名重放 **401**、非整数 uid **401**；`/api/products` 商品浏览按设计保持公开。`http_e2e` 带签名 **PASS=20 / FAIL=0** |
| 依赖升级后回归 | `http_e2e` 19/20/0、`ui_smoke` 33/34/0（默认 / 开鉴权）、`pytest` 233 passed、压测 6 场景全过，无退化 |
| RAG 商品检索（54 条人工语义标注评估集） | Top-5 **recall 88.3%**、hit@3 **83.3%**、hit@1 **77.8%**、**空召回率 0%**；同集对照「整句 LIKE」基线**空召回率 100%**（完全不可用）、「关键词 LIKE」基线 hit@1 61.1% / 空召回率 9.3%。**已知短板**：12 条零字面重合的语义改写子集 hit@1 仅 **33.3%**（反而低于关键词基线的 41.7%），这是字符级 TF-IDF 没有语义能力导致的，已作为引入 embedding 混合检索的依据，详见 [04_文档\RAG商品检索评估报告.md](04_文档/RAG商品检索评估报告.md) |

> **压测数字的口径**：表中 QPS 全部来自同一个 `压测.py`（S1 段 8 线程 × 50 = 400 请求、每线程一个 `httpx.Client`），**脚本口径一致，不存在统计方法分歧**。但本机不是专用压测机，同口径不同轮次实测 S1 落在 **140~254 QPS**（空载连跑三轮 240.6 / 250.1 / 253.6，极差仅 **5.2%**），差异来自机器负载与缓存冷热。140.4 / 133.9 与同轮的 129.3 / 126.3 构成**同批次 A/B**，「验签开销 6%~8%」这个结论成立；**跨轮次的 QPS 绝对值不做比较**，对外统一以 **P95 延迟 + 同批次倍数**为准。另有一轮 370.8 QPS 的混合负载复跑采用线程内连接复用口径，与基线不同口径，已从结论表剔除，详见 `04_文档/压测报告.md` 10.1 节。

> **鉴权默认值**：`.env.example` 里保持 `AUTH_ENABLED=false`（安全默认，开箱即可本地演示）；本仓 `.env` 已置为 `true` 并配好 64 位随机密钥，启动日志会打印「鉴权：已开启（需签名头）」，`/health` 的 `auth_enabled` 可用于外部核对。

## RAG 商品检索（Agent 的 `search_products` 工具后端）

链路：口语化 query → 结构化槽位（类目 + 价格区间）硬过滤 → TF-IDF（`char_wb` 2~3gram）余弦召回 → 0.7 文本 + 0.3 热度融合排序 → 空结果 LIKE 降级兜底。

**没有 embedding、没有向量库、没有重排**，是纯稀疏检索。下面所有数字都是这套方案的真实上限，不冒充语义检索的能力。

### 评估方法

自建 54 条评估集，ground truth 为**人工语义标注**的商品 id（不是规则拼出来的）：

| 分段 | 条数 | 构造方式 | 考察点 |
|---|---|---|---|
| C 段 | 42 | 覆盖 7 大品类的口语化需求 | 部分字面重合时的召回与排序 |
| S 段 | 12 | 刻意与商品文案**零实词重合**的语义改写（如「隔壁打呼噜吵得睡不着」→ 降噪耳机） | 纯语义迁移，字面检索的照妖镜 |

三组策略共用同一套结构化过滤，只对比文本召回这一个变量。

### 结果（全量 54 条）

| 策略 | hit@1 | hit@3 | recall@5 | MRR@5 | 空召回率 | P95 延迟 |
|---|---|---|---|---|---|---|
| **TF-IDF 混合（现方案）** | **77.8%** | **83.3%** | **88.3%** | **0.818** | **0%** | 0.56 ms |
| 整句 LIKE（原话直塞） | 0% | 0% | 0% | 0 | **100%** | 0.24 ms |
| 关键词 LIKE（jieba 实词 OR） | 61.1% | 79.6% | 83.3% | 0.709 | 9.3% | 0.62 ms |

### 三条结论

1. **整句 LIKE 方案在真实口语上完全不可用**——54 条全部空召回。延迟最低（0.24 ms）却返回空列表，「能跑」和「可用」是两件事。
2. **TF-IDF 相对关键词基线主要赢在「排第一」和「不漏召」**：hit@1 高 16.7 个百分点，空召回率从 9.3% 压到 0。
3. **语义改写是明确短板，不掩饰**：S 段 hit@1 只有 33.3%，反而低于关键词基线的 41.7%——它能「把对的找进 Top-5」（recall@5 79.2% vs 54.2%），但不擅长「把它排第一」。这正是字符级 TF-IDF 的固有局限。

> 第一版评估用规则生成的 GT，hit@1 拿到 1.0 的完美分——因为规则 GT 和检索逻辑共享了同样的字面特征，等于用答案出题。改成人工标注后回落到 77.8%，**这个数字才是能对外说的**。评估集有偏比指标低危险得多。

完整报告（含逐条失败案例、按性价比排序的下一步优化）：[04_文档\RAG商品检索评估报告.md](04_文档/RAG商品检索评估报告.md)

## 部署方式

| 方式 | 命令 | 适用 | 自动重启 | 状态 |
|---|---|---|---|---|
| 绿色版 | 双击 `一键启动.bat` | 本地开发 | ✗ | 实测可用（默认方式） |
| Windows 服务化 | `服务化\安装计划任务.ps1 -RunNow` | 无人值守常驻 | ✓（指数退避守护） | 已实现，见 `04_文档\服务化部署说明.md` |
| Docker Compose | `docker compose up -d --build` | 交付 / 演示 / 上云 | ✓（restart policy） | 配置已交付，**未在本机实机构建验证**（本机无 Docker），验证清单见 `04_文档\Docker容器化部署说明.md` 第 5 节 |

容器化不只是「换个地方跑」：Linux 有真正的 fork，worker 可以用 `--pool=prefork`，Windows 下不生效的 `task_time_limit` / `task_soft_time_limit` 在容器里才真正起作用。

## 定时任务（可选，订单超时自动取消）

Web 服务之外再开两个窗口，双击即可：

- **`启动异步任务.bat`** → Celery worker（`--pool=solo`，真正干活）
- **`启动定时调度.bat`** → Celery beat（每分钟触发超时订单扫描）

前提：Redis 必须运行，broker 与结果后端均为 `redis://127.0.0.1:6380/0`。不开这两个窗口不影响主业务，只是超时订单不会自动取消。

### 让它无人值守地常驻（可选）

上面两个窗口关掉就停、崩了不重启。需要长期跑就注册成计划任务，由守护脚本负责「退出即重启」：

```powershell
# 登录后自动启动（不需要管理员）
powershell -ExecutionPolicy Bypass -File 服务化\安装计划任务.ps1 -RunNow

# 看状态：任务状态 + 进程 + worker ping + 守护日志
powershell -ExecutionPolicy Bypass -File 服务化\查看状态.ps1

# 卸载（停进程 + 删任务）
powershell -ExecutionPolicy Bypass -File 服务化\卸载计划任务.ps1
```

Windows 没有 systemd，这里用「计划任务 + PowerShell 守护循环」做到等价效果，零第三方依赖（不装 NSSM/WinSW）。
注册后**不要**再双击 `启动异步任务.bat`——两个 worker 会抢同一个队列，守护脚本会检测并拒绝重复启动。
完整说明见 [04_文档\服务化部署说明.md](04_文档/服务化部署说明.md)（含与 systemd 的能力对照、已知坑、验证边界）。

## 复跑测试

**一条命令跑完全部用例（推荐）**：双击项目根目录的 **`一键回归测试.bat`**，或命令行调用：

```bat
cd /d %USERPROFILE%\Desktop\电商项目
一键回归测试.bat                            rem 全量（当前 233 项）
一键回归测试.bat -Keyword auth              rem 只跑名称/内容匹配关键字的用例
一键回归测试.bat -SkipEnvCheck -OpenReport  rem 跳过环境预检，跑完自动打开报告
```

脚本会预检 Python / pytest / Redis 端口 → 执行 `02_测试与压测` 下所有 `test_*.py` → 汇总 tests / failures / errors / skipped → 生成 `02_测试与压测\_reports\junit.xml` 与带时间戳日志。退出码 **0 = 通过 / 1 = 有失败 / 2 = 环境不满足**。Redis 未启动时不直接判失败：真机链路与 Redis 压测自动跳过（skip），其余用例照常给结论。

**单独跑某个脚本**：

```bat
cd /d %USERPROFILE%\Desktop\电商项目

rem 全量用例（在 02_测试与压测 目录下跑；pytest.ini 已固定 testpaths/addopts，不用带参数）
%USERPROFILE%\Desktop\电商项目\00_运行环境\python虚拟环境\Scripts\python.exe -m pytest 02_测试与压测 -q

rem 端到端（MySQL 生产后端；去掉 set 行则走 SQLite）
set TEST_BACKEND=mysql
00_运行环境\python虚拟环境\Scripts\python.exe 02_测试与压测\http_e2e.py

rem 端到端 + 全链路鉴权（服务端开 AUTH，脚本自动带三头签名）
set TEST_AUTH=1
00_运行环境\python虚拟环境\Scripts\python.exe 02_测试与压测\http_e2e.py

rem 前端自检（会真起 uvicorn + 驱动页面逻辑；TEST_AUTH=1 时走 BFF 演示登录）
00_运行环境\python虚拟环境\Scripts\python.exe 02_测试与压测\ui_smoke.py

rem 并发压测（TEST_AUTH=0/不设 = 无鉴权基线；TEST_AUTH=1 = 含验签开销）
00_运行环境\python虚拟环境\Scripts\python.exe 02_测试与压测\压测.py

rem 单元测试
cd 02_测试与压测
..\00_运行环境\python虚拟环境\Scripts\python.exe -m pytest test_core_logic.py -q
```

上述脚本均自动选空闲端口、使用独立测试库（MySQL 为 `dianshang_e2e`，SQLite 为 `_e2e_临时.db`），跑完自动清理，**不污染正式库**。真机链路用例（`test_worker_real_e2e.py`）同样自建临时库 + 专用队列 `e2e_q_<run_id>`，不碰正式库、不干扰正在运行的 worker。

用例之间互不影响，靠 `02_测试与压测\pytest.ini` + `conftest.py` 保证：**全量跑时数据库后端被统一钉成 SQLite**（临时库放 `--basetemp`，跑完即删），不依赖 MySQL 是否启动、也不会把鉴权相关用例写得依赖某台机器的库状态；Redis 未启动时，只有真机链路与 Redis 并发用例自动 skip，其余照常给结论。

远程 CI：`.github\workflows\ci.yml` 在 push / PR 时用同一套 pytest 命令跑全量，Redis 固定为 **5.0.14** service——兼容补丁本身就是为 5.x 缺 `ZADD ... GT` 而存在，换高版本等于没测。

## 配置说明

配置分两层：**默认值在 `01_项目源码\config.py`，本地覆盖用项目根目录的 `.env`**。
改配置不必动代码——把 `.env.example` 复制一份改名成 `.env` 即可：

```bat
copy .env.example .env
```

`.env` 已被 `.gitignore` 忽略，不会误提交；没有 `.env` 时全部走内置默认值，clone 下来直接能跑。

| 环境变量 | 默认值 | 说明 |
|---|---|---|
| `DB_BACKEND` | `mysql` | `mysql` / `sqlite`，一键切换数据库 |
| `DB_URL` | `mysql+pymysql://root:@127.0.0.1:3307/dianshang?charset=utf8mb4` | MySQL 连接串 |
| `SQLITE_PATH` | 空（用 `03_数据\电商数据库.db`） | sqlite 模式下可指定库文件 |
| `REDIS_URL` | `redis://127.0.0.1:6380/0` | 缓存 / 分布式锁 / 幂等 |
| `LLM_BASE_URL` | `https://open.bigmodel.cn/api/paas/v4` | 任意 OpenAI 兼容接口（默认智谱） |
| `LLM_API_KEY` | 空 | 留空则 Agent 走离线演示模式，不报错 |
| `LLM_MODEL` | `glm-5.3-flash` | 模型名（智谱免费档，可选 `glm-4-flash` / `glm-4.7-flash`） |
| `AUTH_ENABLED` | `false` | 见下节「最简鉴权」 |
| `AUTH_SECRET` | 空 | 开启鉴权后必填；支持逗号分隔多把密钥（轮换用） |
| `AUTH_TIME_WINDOW` | `600` | 签名有效期（秒） |
| `AUTH_REPLAY_PROTECTION` | `true` | 时间窗内同一签名/nonce 只认一次（Redis `SET NX EX`） |
| `AUTH_BFF_ENABLED` | `true` | 浏览器侧 BFF 补签开关，见「浏览器怎么用」 |
| `AUTH_DEMO_LOGIN_ENABLED` | `true` | 演示登录接口开关，接真实用户体系后必须置 `false` |
| `AUTH_COOKIE_NAME` / `AUTH_COOKIE_SAMESITE` / `AUTH_COOKIE_SECURE` | `demo_session` / `lax` / `false` | 会话 Cookie 属性（HTTPS 下必须开 `secure`） |
| `AUTH_SESSION_TTL` | `28800` | 浏览器会话有效期（秒），8 小时 |
| `APP_NAME` / `APP_VERSION` / `BUILD_ID` | `AI 电商平台` / `1.0.0` / 自动 | 版本标识，见「版本与部署标识」 |
| `CELERY_BEAT_SCHEDULER` | `celery.contrib.redis_beat:RedisScheduler` | beat 调度器实现 |
| `CELERY_BEAT_NAMESPACE` | `celerybeat` | 调度表在 Redis 的命名空间 |
| `SCAN_BUDGET_SECONDS` / `SCAN_STALE_SECONDS` / `SCAN_LOCK_TTL_SECONDS` / `SCAN_TASK_EXPIRES_SECONDS` | `45` / `120` / `90` / `50` | 定时扫描任务的预算、卡死判定、锁 TTL、排队过期 |
| `SCAN_LOCK_NAME` / `SCAN_STATE_DIR` | `lock:scan:timeout_orders` / 同 `LOG_DIR` | 互斥锁名（多套环境共用 Redis 必须改）、状态与卡死证据落盘目录 |
| `DB_LOCK_WAIT_TIMEOUT` / `DB_STATEMENT_TIMEOUT_MS` / `DB_BUSY_TIMEOUT_MS` | `5` / `15000` / `5000` | 数据库侧保护上限 |
| `LOG_LEVEL` | `INFO` | `DEBUG` / `INFO` / `WARNING` / `ERROR` |
| `LOG_TO_FILE` / `LOG_MAX_BYTES` / `LOG_BACKUP_COUNT` | `true` / `10485760` / `5` | 是否写文件、单文件上限、保留份数 |
| `LOG_DIR` | `<项目根>\logs` | 日志目录 |

### 最简鉴权（防越权）

默认关闭（`AUTH_ENABLED=false`），行为与改造前完全一致，本地演示和自动化测试不受影响。
对外演示时打开：

```bat
set AUTH_ENABLED=true
set AUTH_SECRET=换成32位以上随机串
rem 生成随机密钥：00_运行环境\python虚拟环境\Scripts\python.exe -c "import secrets;print(secrets.token_urlsafe(32))"
```

开启后带身份的接口必须携带四个请求头，签名算法 `HMAC-SHA256(AUTH_SECRET, "user_id:timestamp:nonce")`：

| 请求头 | 含义 |
|---|---|
| `X-User-Id` | 当前用户 id |
| `X-Timestamp` | 秒级时间戳，超出 `AUTH_TIME_WINDOW`（默认 600 秒）拒绝（401） |
| `X-Nonce` | 一次性随机串，绑进签名防重放；不传则按旧格式 `user_id:timestamp` 验签 |
| `X-Sign` | 上面的签名 |

请求体/查询参数里的 `user_id` 必须与签名身份一致，否则 403；按订单号操作的支付、取消、详情同样校验订单归属，
堵住「拿到别人的订单号就能操作」。不想手算签名，用现成脚本：

```bat
00_运行环境\python虚拟环境\Scripts\python.exe 01_项目源码\scripts\sign_helper.py 1001
```

它会打印四个请求头和一条可直接粘贴运行的 `curl` 示例。

**密钥轮换**：`AUTH_SECRET` 支持逗号分隔写多把（如 `新密钥,旧密钥`），验签时逐个试。
先加旧密钥、再切新密钥、旧密钥观察一段时间后删掉，客户端可以分批升级，不用一次性全断。

**防重放**：时间窗内同一个签名只能成功一次，键是 `auth:nonce:<uid>:n:<nonce>`（带 nonce）
或 `auth:nonce:<uid>:<ts>`（旧格式），Redis `SET NX EX 600`。幂等下单另有 `request_id` 兜底，
购物车加减没有业务幂等键，靠这一层挡住重复提交。Redis 不可用时自动降级为进程内字典（单机仍有效）。

**浏览器怎么用（BFF-lite）**：`AUTH_SECRET` 绝不能下发到浏览器，所以页面不自己签名。
前端带着 HttpOnly Cookie 请求同源接口 → 服务端 BFF 中间件验 Cookie、补上三个签名头 → 下游照旧走
`auth.py` 校验。演示环境用 `POST /api/auth/demo-login` 拿 Cookie（**谁都能自称任意 user_id，
只配演示**），接真实用户体系时把 `AUTH_DEMO_LOGIN_ENABLED` 置 `false`。
接口清单：`GET /api/auth/session`（查当前会话）、`POST /api/auth/demo-login`、`POST /api/auth/logout`。

**排查 401 第一步是校时**：签名带时间戳，演示机时间偏超过 10 分钟就会全 401。
Swagger `/docs` 手动调接口需要自己填四个头，用上面的 `sign_helper.py` 生成。

### 启动自检与版本标识

服务启动时会跑一遍 `startup_checks.py`：数据库能否连通、Redis 能否连通、鉴权配置是否自相矛盾
（开了 `AUTH_ENABLED` 却没配 `AUTH_SECRET` 这类）、日志目录可写、Celery broker 可达。
配置致命错误直接拒绝启动，避免「起来了但一用就 500」。

版本信息一手可查：`/health` 返回 `app_name` / `version` / `build_id`，响应头带 `X-App-Version`，
启动日志第一屏也会打印。`BUILD_ID` 优先取环境变量，其次 git 提交号，没有 `.git` 时退化为源码文件指纹——
排查「线上到底是哪一版」不用再猜。

### 日志

日志同时输出到控制台和文件，默认落在 `logs\app.log`，单文件 10MB、保留 5 份（约 50MB 上限），
UTF-8 编码，uvicorn 访问日志一并落盘。记录内容：

- 启动时的数据库 / 缓存 / 大模型 / 鉴权 / 日志配置摘要；
- 每次接口调用的方法、路径、状态码、耗时，静态资源不记；
- 超过 1000ms 的慢请求单独记 `WARNING`；
- 关键业务节点：下单成功、幂等命中、分布式锁冲突、扣库存失败、支付成功、购物车主键冲突降级；
- 全局异常处理记录完整堆栈（改造前只有一句「服务器内部错误」）。

`logs` 目录只保留 `.gitkeep` 入库，日志文件本身不提交。


MySQL 与 Redis 为绿色版（`C:\mysql8-3307`、`C:\redis-6380`），未注册 Windows 服务，由 `一键启动.bat` 负责拉起。

依赖版本（当前实测可用组合，完整清单见 `01_项目源码\依赖清单.txt`）：

| 包 | 版本 | 说明 |
|---|---|---|
| `celery` | 5.7.0 | **从 `00_运行环境\celery-5.7.0-src` 用 `pip install -e` 安装**，直接 `pip install celery` 会覆盖掉二开代码 |
| `kombu` | 5.7.0 | 跟随 Celery 5.7.0 |
| `redis` | 8.2.0 | `redis-py` 低于 6.1.0 会被 Celery 直接判定版本不匹配 |
| `python-dotenv` | 1.2.4 | 读取项目根 `.env` |
| `amqp` / `billiard` / `vine` | 5.4.2 / 4.3.2 / 5.1.0 | Celery 自动带入 |

Redis 5.x 服务端的 Lua 脚本差异由二开包内的 `00_运行环境\celery-5.7.0-src\celery\contrib\redis_lua_compat.py` 打补丁兼容（否则 kombu 会报 `ERR syntax error`，worker 直接退出），它由 `01_项目源码\tasks\celery_app.py` 在 import 阶段自动加载，不需要手动调用。重装环境后先按上表装齐（celery 必须用 `-e` 指向二开源码目录），再跑一遍 `02_测试与压测` 的用例确认。
