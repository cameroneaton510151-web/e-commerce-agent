# Docker 容器化部署说明

> 状态：**配置已交付，尚未在本机实机构建验证**。
> 原因：本机未安装 Docker / Docker Desktop（`docker` 命令不存在），且 WSL 下无已安装发行版。
> 因此本文所有内容属于「按项目实际依赖推导出的可执行方案」，不宣称已跑通。
> 实机验证步骤见第 5 节，跑通后请把本文状态行改为「已验证」。

---

## 1. 与「Windows 绿色版」部署的关系

项目默认部署方式仍是**绿色版零安装**：双击 `一键启动.bat`，mysql/redis 用项目内绿色版，不污染系统。

本文面向的是另外两种场景：

| 场景 | 为什么需要容器 |
|---|---|
| 换一台机器/交给别人跑 | 绿色版要凑齐 python 3.11 + MySQL 5.7 + Redis 5.0 三件套，环境差异会变成「我这能跑」 |
| 交付/演示/上云 | 需要一份可版本化、可重复构建的运行单元 |

两者不冲突：绿色版用于本地开发，容器用于交付与演示。

---

## 2. 文件构成

| 文件 | 作用 |
|---|---|
| `Dockerfile` | 单镜像，含 API / worker / beat 三个角色的运行环境 |
| `docker-compose.yml` | 编排 api + worker + beat + mysql + redis 五个服务 |
| `.dockerignore` | 把 360MB+ 虚拟环境、数据库文件、日志、git 历史挡在构建上下文外 |

### 2.1 为什么三个角色共用一个镜像

API、Celery worker、Celery beat 的依赖与源码完全相同，只有启动命令不同。拆成三个镜像的代价是：构建时间×3、镜像层重复、以及最要命的**版本漂移**（worker 还跑着上一版代码，API 已经是新版）。所以镜像只有一个，compose 用 `command` 区分角色。

### 2.2 Celery 二开补丁怎么进镜像

宿主机上 Celery 是「解压源码 + `pip install -e`」安装的，两个定制文件放在
`00_运行环境/celery-5.7.0-src/celery/contrib/`。镜像里不能照搬这条路径——那 861 个文件（含 `.git`、官方测试用例）会全部进构建上下文。

镜像里的做法：

```dockerfile
# 1. 装官方包（PyPI 上 celery==5.7.0 已发布，已核实）
RUN pip install -r /app/requirements.txt
# 2. 把两个定制文件覆盖进 site-packages 的 celery/contrib/（新增文件，不覆盖官方文件）
COPY 01_项目源码/celery_patch/redis_beat.py       .../site-packages/celery/contrib/
COPY 01_项目源码/celery_patch/redis_lua_compat.py .../site-packages/celery/contrib/
```

结果与宿主机 editable 安装**加载的是同一份代码**，且 `config.py` 里的
`CELERY_BEAT_SCHEDULER=celery.contrib.redis_beat:RedisScheduler` 无需改动即生效。

### 2.3 Linux 下不再需要 `--pool=solo`

宿主机是 Windows，Celery 的 prefork 池依赖 fork，Windows 没有，只能退到 `--pool=solo`（单进程单线程），代价是 `task_time_limit` / `task_soft_time_limit` **不生效**（`solo.py` 的 `apply_async` 只做同步调用，不掐断任务）。

容器是 Linux，有真正的 fork，所以 compose 里 worker 用 `--pool=prefork --concurrency=2`，那两个超时才开始真正起作用。这是容器化带来的一处实质收益，不只是「换个地方跑」。

---

## 3. 服务与端口映射

| 服务 | 容器名 | 端口（宿主→容器） | 说明 |
|---|---|---|---|
| api | ecom-api | 8000→8000 | FastAPI，`/docs` 有 Swagger |
| worker | ecom-worker | — | Celery worker，执行超时取消任务 |
| beat | ecom-beat | — | 每分钟触发一次超时扫描 |
| mysql | ecom-mysql | 3307→3306 | 沿用宿主机绿色版端口习惯 |
| redis | ecom-redis | 6380→6379 | 沿用宿主机绿色版端口习惯 |

端口刻意对齐宿主机绿色版的 3307 / 6380，好处是 `.env` 里的连接串在两种部署方式下不用改。

---

## 4. 快速开始

```powershell
# 1. 准备密钥（不要用 compose 里的占位值对外）
#    生成：python -c "import secrets;print(secrets.token_urlsafe(32))"
#    在项目根建 .env，写：
#    AUTH_SECRET=<上面生成的串>
#    LLM_API_KEY=<智谱 key，可不填，不填则 Agent 走离线规则模式>

# 2. 构建并启动
docker compose up -d --build

# 3. 看状态（等 mysql 变 healthy，首次约 30 秒）
docker compose ps

# 4. 初始化商品数据（首次必做，否则查不到商品）
docker compose exec api python ..\03_数据\seed_products.py

# 5. 验证
#    浏览器打开 http://127.0.0.1:8000/docs
#    curl http://127.0.0.1:8000/health
```

停止：

```powershell
docker compose down        # 保留数据
docker compose down -v     # 连数据一起清掉
```

---

## 5. 实机验证清单（未完成，按序执行）

| # | 步骤 | 通过标准 |
|---|---|---|
| 1 | `docker compose build` | 镜像构建成功，无 pip 解析失败 |
| 2 | `docker compose up -d` | 五个容器全部 Up，mysql/redis 为 healthy，api 为 healthy |
| 3 | `docker compose exec api python -c "import celery.contrib.redis_beat"` | 无 ImportError，证明二开补丁正确进镜像 |
| 4 | `docker compose exec api python ..\03_数据\seed_products.py` | 商品入库成功 |
| 5 | `curl http://127.0.0.1:8000/health` | 200，且返回 `app_version=1.0.0` |
| 6 | `docker compose logs worker` | 出现 `celery@... ready`，且无 `ERR syntax error`（Lua 兼容层生效） |
| 7 | `docker compose logs beat` | 出现 `Sending due task` |
| 8 | 下单后等 30 分钟（或临时改超时） | worker 日志出现取消任务，订单状态变为已取消，库存回补 |

> 第 6 步是最容易出问题的一条：若官方 Redis 7 镜像下 Lua 兼容层行为异常，需要回退 `CELERY_BEAT_SCHEDULER` 到 `celery.beat:PersistentScheduler` 做对照。

---

## 6. 已知风险

| 风险 | 说明 | 应对 |
|---|---|---|
| 依赖无 wheel 导致构建失败 | `python:3.11-slim` 无 gcc，若某包只有源码分发会编译失败 | 主要依赖（cryptography / numpy / uvloop）在 PyPI 均有 manylinux wheel，风险低；若失败换成 `python:3.11` 完整镜像 |
| 时区 | slim 镜像默认无 tzdata | Dockerfile 已装 tzdata 并写入 `/etc/timezone` |
| 密钥进镜像层 | `AUTH_SECRET` 若写死在 compose 里会被提交 | 用 `${AUTH_SECRET}` 从宿主机 `.env` 注入，`.env` 已在 `.dockerignore` 与 `.gitignore` 中 |
| 单机资源占用 | mysql+redis+3 个应用容器，8GB 内存机器偏紧 | worker `--concurrency=2`、redis 限 256MB；必要时只起 `api + redis`，mysql 用宿主机的 |
| Windows 宿主差异 | Docker Desktop 走 WSL2，文件挂载（`./logs`）跨文件系统 IO 较慢 | 日志目录可改为命名卷 |

---

## 7. 与其它部署方式的对照

| 方式 | 适用 | 自动重启 | 环境一致性 | 本项目状态 |
|---|---|---|---|---|
| 绿色版 `.bat` 双窗口 | 本地开发调试 | ✗ | 依赖本机 | 默认方式，实测可用 |
| `schtasks` + PowerShell 守护 | Windows 无人值守 | ✓（指数退避） | 依赖本机 | 已实现，见 `04_文档/服务化部署说明.md` |
| Docker Compose | 交付、演示、上云 | ✓（restart policy） | 强 | 配置已交付，待实机验证 |
