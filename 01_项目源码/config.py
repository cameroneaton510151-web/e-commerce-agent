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
