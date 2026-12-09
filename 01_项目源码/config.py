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
# ★★★ 醒来后只需改这里 ★★★
# 支持任何 OpenAI 兼容接口：DeepSeek / 通义千问 / 智谱 / Kimi 等
LLM_BASE_URL = os.getenv("LLM_BASE_URL", "https://api.deepseek.com/v1")
LLM_API_KEY = os.getenv("LLM_API_KEY", "请在这里填写你的API-Key")
LLM_MODEL_NAME = os.getenv("LLM_MODEL", "deepseek-chat")

# 判断 Key 是否已填写（没填时 Agent 会走「离线演示模式」，不报错）
has_api_key = bool(LLM_API_KEY) and "请在这里填写" not in LLM_API_KEY


# ==================== Agent 安全约束 ====================
# 最大推理步数：防止 Agent 陷入死循环
AGENT_MAX_STEPS = 5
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
AUTH_SECRET = os.getenv("AUTH_SECRET", "").strip()
# 签名有效期（秒），双向容忍客户端与服务端的时钟偏差
AUTH_TIME_WINDOW = int(os.getenv("AUTH_TIME_WINDOW", "300") or 300)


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
