# AI 电商平台

基于 FastAPI + LangGraph 的电商后端与智能导购 Agent，含原生前端页面、端到端测试、并发压测与完整验收文档。

- 运行模式：**生产模式**（MySQL 8.0.46 端口 3307 + Redis 5.0.14.1 端口 6380）
- 降级模式：MySQL / Redis 不可用时自动降级为 SQLite + 进程内字典，业务不中断
- 唯一遗留项：大模型 API Key 未填写，Agent 走离线规则模式（`run_mode=offline_demo`）

## 快速开始

双击 **`一键启动.bat`**：自动检查虚拟环境与依赖 → 自动拉起 MySQL / Redis 并等待端口就绪 → 连得上 MySQL 走生产模式，连不上自动切 SQLite 并灌种子数据 → 启动服务并打开浏览器。

启动后：

| 入口 | 地址 |
|---|---|
| 图形界面 | http://127.0.0.1:8000/ui/ |
| 接口文档（Swagger） | http://127.0.0.1:8000/docs |
| 健康检查 | http://127.0.0.1:8000/health |
| 缓存统计 | http://127.0.0.1:8000/api/cache/stats |

页面能力：商品列表（关键词 / 类目 / 价格区间 / 分页）→ 加购 → 下单（幂等键自动生成）→ 支付 / 取消 → 我的订单 → 智能导购对话，顶栏实时显示数据库 / 缓存 / 大模型三项状态。

## 目录结构

| 目录 | 内容 |
|---|---|
| `00_运行环境` | Python 3.11.8 虚拟环境、依赖清单、环境安装脚本 |
| `01_项目源码` | FastAPI 应用：`main.py`、`api/`、`agent/`、`tasks/`（Celery 定时任务）、`db.py`、`cache_utils.py`、`config.py`、单元测试 |
| `02_测试与压测` | `一键回归测试.bat` / `run_regression.ps1`（全量回归入口）、`http_e2e.py`（HTTP 端到端）、`ui_smoke.py`（前端自检）、`压测.py`（6 场景并发压测）、`test_core_logic.py`（单元测试）、`test_auth.py`（鉴权）、`test_cancel_timeout_e2e.py`（超时取消）、`test_celery_traced_task.py`（二开任务分支）、`test_redis_lua_compat_concurrency.py`（Redis 5.x 补丁并发压测）、`test_worker_real_e2e.py`（Celery worker 真机链路）、`e2e_tasks.py`（真机链路配套任务） |
| `03_数据` | SQLite 降级库 `电商数据库.db`、种子脚本 `seed_products.py` |
| `04_文档` | `运行与验收报告.md`、`压测报告.md`、`images/` 三张真实页面截图 |
| `05_前端页面` | `index.html` + `style.css` + `app.js`（原生 JS，无构建），挂载于 `/ui` |

## 验证结果（生产模式实测）

| 项 | 结果 |
|---|---|
| HTTP 端到端（`http_e2e.py`） | **PASS=19 / FAIL=0** |
| 前端自检（`ui_smoke.py`） | **PASS=34 / FAIL=0** |
| 单元测试（`test_core_logic.py`） | **27 passed** |
| 全量回归（`pytest` 全部用例，含二开任务分支 / Redis 补丁并发 / worker 真机链路） | **124 passed**（1 warning，13.5~14.5 s，视 Redis 探活耗时） |
| 并发压测（6 场景） | 2600+ 请求，**0 个 5xx**，未超卖、幂等有效 |
| 缓存命中率 | **97.0%**（Redis，穿透等于理论下限） |
| 混合负载吞吐 | QPS **190.6**、P95 **75.6 ms**（MySQL，对比 SQLite 19.1 / 2081 ms） |
| 订单超时自动取消（Celery） | worker + beat 实测：beat 触发 → 0.266 s 完成 → 订单转 `cancelled`、库存回补 2 件、`stock_log` +1 行 |
| 依赖升级后回归 | `http_e2e` 19/0、`ui_smoke` 34/0、压测 6 场景全过，无退化 |

## 定时任务（可选，订单超时自动取消）

Web 服务之外再开两个窗口，双击即可：

- **`启动异步任务.bat`** → Celery worker（`--pool=solo`，真正干活）
- **`启动定时调度.bat`** → Celery beat（每分钟触发超时订单扫描）

前提：Redis 必须运行，broker 与结果后端均为 `redis://127.0.0.1:6380/0`。不开这两个窗口不影响主业务，只是超时订单不会自动取消。

## 复跑测试

**一条命令跑完全部用例（推荐）**：双击项目根目录的 **`一键回归测试.bat`**，或命令行调用：

```bat
cd /d C:\Users\吕世聪\Desktop\电商项目
一键回归测试.bat                            rem 全量（当前 124 项）
一键回归测试.bat -Keyword auth              rem 只跑名称/内容匹配关键字的用例
一键回归测试.bat -SkipEnvCheck -OpenReport  rem 跳过环境预检，跑完自动打开报告
```

脚本会预检 Python / pytest / Redis 端口 → 执行 `02_测试与压测` 下所有 `test_*.py` → 汇总 tests / failures / errors / skipped → 生成 `02_测试与压测\_reports\junit.xml` 与带时间戳日志。退出码 **0 = 通过 / 1 = 有失败 / 2 = 环境不满足**。Redis 未启动时不直接判失败：真机链路与 Redis 压测自动跳过（skip），其余用例照常给结论。

**单独跑某个脚本**：

```bat
cd /d C:\Users\吕世聪\Desktop\电商项目

rem 端到端（MySQL 生产后端；去掉 set 行则走 SQLite）
set TEST_BACKEND=mysql
00_运行环境\python虚拟环境\Scripts\python.exe 02_测试与压测\http_e2e.py

rem 前端自检
00_运行环境\python虚拟环境\Scripts\python.exe 02_测试与压测\ui_smoke.py

rem 并发压测
00_运行环境\python虚拟环境\Scripts\python.exe 02_测试与压测\压测.py

rem 单元测试
cd 02_测试与压测
..\00_运行环境\python虚拟环境\Scripts\python.exe -m pytest test_core_logic.py -q
```

上述脚本均自动选空闲端口、使用独立测试库（MySQL 为 `dianshang_e2e`，SQLite 为 `_e2e_临时.db`），跑完自动清理，**不污染正式库**。真机链路用例（`test_worker_real_e2e.py`）同样自建临时库 + 专用队列 `e2e_q_<run_id>`，不碰正式库、不干扰正在运行的 worker。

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
| `LLM_BASE_URL` | `https://api.deepseek.com/v1` | 任意 OpenAI 兼容接口 |
| `LLM_API_KEY` | 空 | 留空则 Agent 走离线演示模式，不报错 |
| `LLM_MODEL` | `deepseek-chat` | 模型名 |
| `AUTH_ENABLED` | `false` | 见下节「最简鉴权」 |
| `AUTH_SECRET` | 空 | 开启鉴权后必填 |
| `AUTH_TIME_WINDOW` | `300` | 签名有效期（秒） |
| `LOG_LEVEL` | `INFO` | `DEBUG` / `INFO` / `WARNING` / `ERROR` |
| `LOG_TO_FILE` | `true` | 是否写文件 |
| `LOG_DIR` | `<项目根>\logs` | 日志目录 |

### 最简鉴权（防越权）

默认关闭（`AUTH_ENABLED=false`），行为与改造前完全一致，本地演示和自动化测试不受影响。
对外演示时打开：

```bat
set AUTH_ENABLED=true
set AUTH_SECRET=换成32位以上随机串
rem 生成随机密钥：00_运行环境\python虚拟环境\Scripts\python.exe -c "import secrets;print(secrets.token_urlsafe(32))"
```

开启后带身份的接口必须携带三个请求头，签名算法 `HMAC-SHA256(AUTH_SECRET, "user_id:timestamp")`：

| 请求头 | 含义 |
|---|---|
| `X-User-Id` | 当前用户 id |
| `X-Timestamp` | 秒级时间戳，超出 `AUTH_TIME_WINDOW` 拒绝（401） |
| `X-Sign` | 上面的签名 |

请求体/查询参数里的 `user_id` 必须与签名身份一致，否则 403；按订单号操作的支付、取消、详情同样校验订单归属，
堵住「拿到别人的订单号就能操作」。不想手算签名，用现成脚本：

```bat
00_运行环境\python虚拟环境\Scripts\python.exe 01_项目源码\scripts\sign_helper.py 1001
```

它会打印三个请求头和一条可直接粘贴运行的 `curl` 示例。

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

Redis 5.x 服务端的 Lua 脚本差异由 `01_项目源码\redis_lua_compat.py` 打补丁兼容（否则 kombu 会报 `ERR syntax error`），重装环境后先按上表装齐，再跑一遍 `02_测试与压测` 的单元测试确认。
