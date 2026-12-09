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
| `02_测试与压测` | `http_e2e.py`（HTTP 端到端）、`ui_smoke.py`（前端自检）、`压测.py`（6 场景并发压测）、`test_core_logic.py`（单元测试） |
| `03_数据` | SQLite 降级库 `电商数据库.db`、种子脚本 `seed_products.py` |
| `04_文档` | `运行与验收报告.md`、`压测报告.md`、`images/` 三张真实页面截图 |
| `05_前端页面` | `index.html` + `style.css` + `app.js`（原生 JS，无构建），挂载于 `/ui` |

## 验证结果（生产模式实测）

| 项 | 结果 |
|---|---|
| HTTP 端到端（`http_e2e.py`） | **PASS=19 / FAIL=0** |
| 前端自检（`ui_smoke.py`） | **PASS=34 / FAIL=0** |
| 单元测试 | **27 passed** |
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

三个测试脚本均自动选空闲端口、使用独立测试库（MySQL 为 `dianshang_e2e`，SQLite 为 `_e2e_临时.db`），跑完自动清理，**不污染正式库**。

## 配置说明

`01_项目源码\config.py`：

| 变量 | 说明 |
|---|---|
| `DB_BACKEND` | `mysql`（默认）/ `sqlite`，一键切换数据库 |
| `MYSQL_URL` | `mysql+pymysql://root:@127.0.0.1:3307/dianshang?charset=utf8mb4` |
| `REDIS_URL` | `redis://127.0.0.1:6380/0` |
| `LLM_API_KEY` | 占位文本；填入 DeepSeek Key 后 Agent 自动切在线模式 |

MySQL 与 Redis 为绿色版（`C:\mysql8-3307`、`C:\redis-6380`），未注册 Windows 服务，由 `一键启动.bat` 负责拉起。

依赖定版提醒：`redis==8.2.0` + `kombu==5.3.7`（Celery 5.4.0 的可用组合）。`kombu 5.7.0` 会因 Redis 5.0 不支持其 Lua 脚本而报 `ERR syntax error`，`redis-py < 6.1.0` 会被 Celery 直接判定版本不匹配，重装环境时请按 `01_项目源码\依赖清单.txt` 安装。
