# -*- coding: utf-8 -*-
"""
全局配置
--------- 所有需要你手动改的地方，都在这个文件里 ----------------

改三个地方就够了：
1. 数据库：默认连本地 MySQL（绿色版，端口 3307），用户名 root，密码空
2. Redis ：默认连本地 Redis（绿色版，端口 6380）
3. 大模型：醒来后把 API Key 填到「大模型Key」这一行

也可以用环境变量覆盖，不用改文件。
"""

import os
from pathlib import Path

# 项目根目录（01_项目源码 的上一层）
PROJECT_ROOT = Path(__file__).resolve().parent.parent

# ==================== 本地 .env 加载 ====================
# 需要改配置时不用动代码：把项目根目录的 .env.example 复制成 .env，改里面的值即可。
# 找不到 .env 或没装 python-dotenv 时静默跳过，全部走下面的默认值，
# 保证「刚 clone 下来什么都不配」也能直接跑起来。
_ENV_FILE = PROJECT_ROOT / ".env"
try:
    from dotenv import load_dotenv

    # override=False：已经存在的系统环境变量优先，方便临时用命令行覆盖
    load_dotenv(_ENV_FILE, override=False)
    DOTENV_LOADED = _ENV_FILE.is_file()
except ImportError:
    DOTENV_LOADED = False

# ==================== 数据库 ====================
# 绿色版 MySQL 我们统一用 3307 端口，避免和你系统上可能已有的 3306 冲突
MYSQL_URL = os.getenv(
    "DB_URL",
    "mysql+pymysql://root:@127.0.0.1:3307/dianshang?charset=utf8mb4",
)

# 备用方案：MySQL 没装/没起来时，用 SQLite 零依赖跑通全流程
# 默认用项目里的正式库；设置环境变量 SQLITE_PATH 可指向另一个库文件，
# 自动化测试（02_测试与压测\http_e2e.py）就是靠它把数据写到独立的临时库，
# 避免端到端测试污染正式数据。不设该变量时行为与原来完全一致。
_SQLITE_PATH = os.getenv("SQLITE_PATH", "").strip()
if _SQLITE_PATH:
    SQLITE_URL = f"sqlite:///{Path(_SQLITE_PATH).resolve().as_posix()}"
else:
    SQLITE_URL = f"sqlite:///{(PROJECT_ROOT / '03_数据' / '电商数据库.db').as_posix()}"

# 数据库后端开关：mysql（默认，生产用） / sqlite（本地演示，零依赖）
# 切换方式二选一：
#   1) 设环境变量 DB_BACKEND=sqlite
#   2) 直接改下面这行的默认值
DB_BACKEND = os.getenv("DB_BACKEND", "mysql").strip().lower()

# 当前使用的数据库地址
current_db_url = SQLITE_URL if DB_BACKEND == "sqlite" else MYSQL_URL

# ==================== Redis ====================
# 绿色版 Redis 用 6380 端口
REDIS_URL = os.getenv("REDIS_URL", "redis://127.0.0.1:6380/0")

# ==================== 大模型（云端 API） ====================
# ★★★ 只需改 API Key 这一处 ★★★
# 默认接智谱 AI 的 GLM-5.3-Flash：免费档、支持 Function Calling、
# OpenAI 兼容协议，手机号注册即可拿到 Key，不绑卡。
#   注册：https://open.bigmodel.cn  →  右上角「API Keys」→ 新建
#   把 Key 粘到下面 LLM_API_KEY（或用 .env 里的 LLM_API_KEY）
# 想换别家（DeepSeek / 通义千问 / Kimi 等）只要改下面三个默认值或对应环境变量即可，
# 因为它们都是 OpenAI 兼容协议，代码无需改动。
LLM_BASE_URL = os.getenv("LLM_BASE_URL", "https://open.bigmodel.cn/api/paas/v4")
LLM_API_KEY = os.getenv("LLM_API_KEY", "请在这里填写你的API-Key")
# 备选：glm-4-flash（128K 上下文，单轮往返与本模型基本持平，但高并发吞吐明显偏低——8/16 并发仅 0.771 / 1.337 QPS）
LLM_MODEL_NAME = os.getenv("LLM_MODEL", "glm-5.3-flash")

# 判断 Key 是否已填写（没填时 Agent 会走「离线演示模式」，不报错）
has_api_key = bool(LLM_API_KEY) and "请在这里填写" not in LLM_API_KEY


# ==================== Agent 安全约束 ====================
# 最大步数：防止 Agent 陷入死循环。
# 注意口径：step_count 是「工作流节点执行次数」，不是「LLM 推理轮数」——
#   理解意图 +1、计划决策 +1、执行工具 +1、生成回复 +1，
#   所以走完一次「计划→调工具」循环要吃掉 2 步。
# 原值 5 只够 2 次工具调用，会把下面的 AGENT_MAX_TOOL_CALLS=8 直接架空，
# 且撞顶后模型只能凭已有结果硬答、对没查到的部分编造。
# 取 12 对应约 5 次工具调用，实测多意图问句（搜索+查购物车+查订单）可完整走完。
AGENT_MAX_STEPS = 12
# 单次对话最多调用工具次数：防止疯狂调工具烧钱
AGENT_MAX_TOOL_CALLS = 8
# 单次工具返回的最大字符数：防止塞爆上下文
TOOL_RESULT_MAX_LEN = 2000


# ==================== 业务参数 ====================
# 订单创建后多少分钟未支付自动取消
ORDER_TIMEOUT_MINUTES = 30
# 分页默认条数
DEFAULT_PAGE_SIZE = 20


# ==================== 最简鉴权（防越权） ====================
# 关闭（默认）：行为与改造前完全一致，user_id 由请求自行声明，便于本地演示与自动化测试；
# 开启：所有带身份的接口必须携带 X-User-Id / X-Timestamp / X-Sign 三个请求头，
#       签名 = HMAC-SHA256(AUTH_SECRET, f"{user_id}:{timestamp}")，
#       且请求体或查询参数里的 user_id 必须与签名身份一致，否则 403 拒绝。
# 对外演示或生产环境请把 AUTH_ENABLED 置为 true，并配置足够随机的 AUTH_SECRET。
AUTH_ENABLED = os.getenv("AUTH_ENABLED", "false").strip().lower() in ("1", "true", "yes", "on")

# 签名密钥：开启鉴权后必须配置，代码内不设默认值，
# 避免「以为开了鉴权、实际用的是源码里公开的密钥」这种假安全。
#
# 支持密钥轮换：AUTH_SECRET 可用逗号分隔写多个密钥，
#   AUTH_SECRET=<新密钥>,<旧密钥>,<更旧的密钥>
# **第一个是当前签发密钥**（服务端与 sign_helper 都用它签），
# 其余为轮换期内仍可校验的旧密钥。这样换密钥时不会把在线客户端一次性全部踢下线，
# 等所有客户端都换完，把旧的从列表里删掉即可完成轮换。
_raw_auth_secret = os.getenv("AUTH_SECRET", "").strip()
AUTH_SECRETS = [s.strip() for s in _raw_auth_secret.split(",") if s.strip()]
# 兼容旧代码：AUTH_SECRET 始终等于「当前签发密钥」（列表首项），无密钥时为空串
AUTH_SECRET = AUTH_SECRETS[0] if AUTH_SECRETS else ""

# 签名有效期（秒），双向容忍客户端与服务端的时钟偏差。
# 默认 600 而不是 300：演示机/虚拟机常见 5 分钟量级的时钟漂移，
# 窗口太窄会导致「代码没问题但全站 401」，排查成本极高。
AUTH_TIME_WINDOW = int(os.getenv("AUTH_TIME_WINDOW", "600") or 600)

# 重放防护：同一个 (user_id, timestamp, sign) 在有效期内只允许使用一次。
# 用 Redis SET NX EX 做 nonce 去重；Redis 不可用时降级为「进程内去重 + 告警」，
# 不阻断请求（宁可少一层防护，也不能让缓存故障演变成全站不可用）。
AUTH_REPLAY_PROTECTION = os.getenv("AUTH_REPLAY_PROTECTION", "true").strip().lower() in (
    "1",
    "true",
    "yes",
    "on",
)

# 浏览器端代理（BFF-lite）：浏览器不能持有 AUTH_SECRET（发到前端就等于公开），
# 所以由服务端在收到请求时用 HttpOnly Cookie 里的身份**补签**三个头。
# 关闭后必须由客户端自己签名（脚本 / Swagger 手填三头）。
AUTH_BFF_ENABLED = os.getenv("AUTH_BFF_ENABLED", "true").strip().lower() in (
    "1",
    "true",
    "yes",
    "on",
)
# 演示登录用的自助发号接口：仅在 AUTH_BFF_ENABLED 时开放，
# 正式环境接真实用户体系后应关掉（它会「谁都能自称任意 user_id」）。
AUTH_DEMO_LOGIN_ENABLED = os.getenv("AUTH_DEMO_LOGIN_ENABLED", "").strip().lower() in (
    "1",
    "true",
    "yes",
    "on",
) or AUTH_BFF_ENABLED
# Cookie 名与属性。SameSite=lax：跨站发起的 POST 不带 Cookie，
# 天然挡住大部分 CSRF；HttpOnly 让 JS 读不到，避免 XSS 直接偷走身份。
AUTH_COOKIE_NAME = os.getenv("AUTH_COOKIE_NAME", "demo_session").strip() or "demo_session"
AUTH_COOKIE_SAMESITE = (os.getenv("AUTH_COOKIE_SAMESITE", "lax").strip().lower() or "lax")
# 走 HTTPS 时置 true（浏览器只在 HTTPS 下回传 Secure Cookie）
AUTH_COOKIE_SECURE = os.getenv("AUTH_COOKIE_SECURE", "false").strip().lower() in (
    "1",
    "true",
    "yes",
    "on",
)
# 浏览器会话（Cookie）有效期（秒），默认 8 小时，覆盖一个工作日。
# 注意它与 AUTH_TIME_WINDOW 是两个概念：时间窗约束**单次签名**的新鲜度，
# 这个约束**登录态**能活多久。
AUTH_SESSION_TTL = int(os.getenv("AUTH_SESSION_TTL", "28800") or 28800)


# ==================== 日志 ====================
# 日志落盘目录：默认 项目根/logs（已被 .gitignore 忽略，只保留 .gitkeep）
LOG_DIR = os.getenv("LOG_DIR", "").strip() or str(PROJECT_ROOT / "logs")
# 日志级别：DEBUG / INFO / WARNING / ERROR
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").strip().upper()
# 是否写文件；关掉后只输出到控制台（交给容器/外部采集时用）
LOG_TO_FILE = os.getenv("LOG_TO_FILE", "true").strip().lower() in ("1", "true", "yes", "on")
# 单文件上限与保留份数，默认 10MB × 5 份，防止日志把磁盘写满
LOG_MAX_BYTES = int(os.getenv("LOG_MAX_BYTES", str(10 * 1024 * 1024)) or 10 * 1024 * 1024)
LOG_BACKUP_COUNT = int(os.getenv("LOG_BACKUP_COUNT", "5") or 5)


# ==================== Celery 调度器 ====================
# beat 用哪种调度器。默认用本项目源码级二开的 RedisScheduler（调度表放 Redis，
# 外部改 cron 不用重启 beat）；想退回 Celery 官方行为时设成
# celery.beat:PersistentScheduler 即可。
CELERY_BEAT_SCHEDULER = os.getenv("CELERY_BEAT_SCHEDULER", "").strip() or (
    "celery.contrib.redis_beat:RedisScheduler"
)
# RedisScheduler 在 Redis 里的命名空间前缀，多套环境共用一个 Redis 时必须区分
CELERY_BEAT_NAMESPACE = os.getenv("CELERY_BEAT_NAMESPACE", "").strip() or "celerybeat"


# ==================== 定时扫描任务的保护上限 ====================
# 为什么需要这几项：
# Windows 上 Celery 只能用 --pool=solo（没有 fork）。官方 solo 池的 apply_async
# 只是同步调用 on_apply（见 celery/concurrency/solo.py），池子类上只有
# on_hard_timeout / on_soft_timeout 两个日志回调，不做硬超时中断。
# 也就是说 celery_app.py 里的 task_time_limit / task_soft_time_limit
# 在这套部署里不产生任何保护作用。真正的兜底只能落在两处：
#   1) 数据库连接层：锁等待、单条语句执行都有明确上限（下面三个 DB_* 配置）
#   2) 任务内部：单轮时间预算 + 运行标记 + 卡死证据（下面三个 SCAN_* 配置）
# 细节见 04_文档\Celery二开说明.md「定时扫描链路的并发与超时保护」。
#
# 单轮扫描的时间预算（秒）：必须小于 beat 的触发间隔（60 秒），
# 否则上一轮还没跑完下一轮就到，任务只会在队列里越堆越多。
SCAN_BUDGET_SECONDS = float(os.getenv("SCAN_BUDGET_SECONDS", "45") or 45)
# 运行标记超过这么多秒没刷新就判定「上一轮卡死」，接管并留证据。
# 正常一轮扫描远小于 120 秒，只有真卡住才会命中。
SCAN_STALE_SECONDS = float(os.getenv("SCAN_STALE_SECONDS", "120") or 120)
# 运行标记 / 卡死证据的落盘目录，默认跟日志同目录
SCAN_STATE_DIR = os.getenv("SCAN_STATE_DIR", "").strip() or LOG_DIR
# beat 投递扫描任务时带的 expires（秒）：任务在队列里排队超过这个时间就直接作废，
# 而不是补跑一遍过期的工作。定 50 秒 = 略小于 beat 的 60 秒间隔，
# 保证「上一轮还没跑完」时不会在队列里堆出第二份待执行任务。
# 这一项原先写在 tasks/celery_app.py 里直接读环境变量，配置入口不唯一，已收到这里。
SCAN_TASK_EXPIRES_SECONDS = int(os.getenv("SCAN_TASK_EXPIRES_SECONDS", "50") or 50)
# 扫描任务的互斥锁名。互斥语义由这把 Redis 锁（SET NX EX）承担，
# 运行标记文件只作为「可观测信息」，不再兼任互斥判据。
# 多机部署时只要连的是同一个 Redis，锁天然跨机生效，不必共享状态目录。
SCAN_LOCK_NAME = os.getenv("SCAN_LOCK_NAME", "").strip() or "lock:scan:timeout_orders"
# 锁的存活时间（秒）：必须明显大于「单轮预算 45s + 收尾」，否则还没跑完锁就过期，
# 另一个 worker 会合法抢到并开跑。看门狗在持有期内按 TTL/2 周期续期，
# 所以这个值只需覆盖「最长一次续期空档」，不需要覆盖整轮时长。
SCAN_LOCK_TTL_SECONDS = float(os.getenv("SCAN_LOCK_TTL_SECONDS", "90") or 90)
# MySQL 行锁等待上限（秒）：MySQL 默认是 50 秒，solo 单进程干等近一分钟，
# 后面的扫描任务全部排队。压到 5 秒，宁可本轮失败也不让 worker 卡住。
DB_LOCK_WAIT_TIMEOUT = int(os.getenv("DB_LOCK_WAIT_TIMEOUT", "5") or 5)
# 单条 SQL 的执行上限（毫秒）：MySQL 5.7.8+ 的 max_execution_time，只作用于 SELECT
DB_STATEMENT_TIMEOUT_MS = int(os.getenv("DB_STATEMENT_TIMEOUT_MS", "15000") or 15000)
# SQLite 忙等上限（毫秒）：等价于连接参数 timeout，统一用 PRAGMA busy_timeout 设
DB_BUSY_TIMEOUT_MS = int(os.getenv("DB_BUSY_TIMEOUT_MS", "5000") or 5000)


# ==================== 版本与部署标识 ====================
# 为什么要专门做一块：排查线上问题第一个要问的是「这是哪一版」，第二个是「哪一次构建」。
# 之前版本号只写在 FastAPI(version="1.0.0") 里，没有任何地方输出它，
# 等于「看起来有版本，实际查不出部署的是哪一份代码」。
# 现在这三项会被写进 /health、响应头 X-App-Version 和启动日志，能直接对上。
APP_NAME = os.getenv("APP_NAME", "").strip() or "ai-ecom-platform"

# 语义化版本：发版时手动改，或用环境变量覆盖
APP_VERSION = os.getenv("APP_VERSION", "").strip() or "1.0.0"


def _detect_build_id() -> str:
    """算一个「这次到底跑的是哪份代码」的标识。

    优先级：环境变量 BUILD_ID（打包/CI 时注入） > git 提交号 > 磁盘文件指纹。
    为什么不只用环境变量：本地直接跑 python 时没人会设它，那时靠 git 提交号
    就能准确回答「现在跑的是哪一版」；没有 .git（拷出去的部署包）时退化为
    源码文件指纹，至少能判断「两次部署的代码是否相同」。
    """
    env_build = os.getenv("BUILD_ID", "").strip()
    if env_build:
        return env_build

    git_dir = PROJECT_ROOT / ".git"
    if git_dir.is_dir():
        try:
            head = (git_dir / "HEAD").read_text(encoding="utf-8").strip()
            if head.startswith("ref:"):
                ref_path = git_dir / head.split(":", 1)[1].strip()
                if ref_path.is_file():
                    return ref_path.read_text(encoding="utf-8").strip()[:12]
                # 打包仓库常见：ref 指向的分支文件不存在，退回 packed-refs
                packed = git_dir / "packed-refs"
                if packed.is_file():
                    target = head.split(":", 1)[1].strip()
                    for line in packed.read_text(encoding="utf-8").splitlines():
                        if line and not line.startswith("#") and line.endswith(target):
                            return line.split()[0][:12]
            elif len(head) >= 12:
                return head[:12]      # 分离头指针：HEAD 里直接就是提交号
        except Exception:
            pass

    try:
        stamp = (Path(__file__).resolve().parent / "main.py").stat()
        return "src-%x-%x" % (int(stamp.st_mtime), int(stamp.st_size))
    except Exception:
        return "unknown"


BUILD_ID = _detect_build_id()
