# syntax=docker/dockerfile:1
# ============================================================
# AI 电商平台 —— 容器镜像（API / Celery Worker / Beat 共用一份镜像）
# ------------------------------------------------------------
# 设计取舍说明（面试可讲的三点）：
#
# 1) 三个角色共用一份镜像，靠 compose 的 command 区分。
#    它们依赖完全相同的源码与依赖，拆成三个镜像只会让构建时间×3、
#    并且出现「worker 跑的是旧版本、api 是新版本」这类版本漂移。
#
# 2) Celery 二开补丁通过 COPY 覆盖 site-packages，而不是 pip install -e 本地源码。
#    宿主机上是「解压源码 + editable 安装」，镜像里若照搬，需要把
#    861 个文件（含 .git/e2e 用例）一起塞进上下文，构建缓存全废。
#    官方 PyPI 有 celery==5.7.0，装官方包再把两个定制文件覆盖进
#    celery/contrib/ 即可等价复现，镜像层也更小。
#
# 3) 依赖先装、源码后拷。docker 分层缓存按指令顺序命中，
#    源码改动不会让 pip 那一层失效，日常改代码重建只需 2~3 秒。
# ============================================================

FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    TZ=Asia/Shanghai

# curl 给 healthcheck 用；tzdata 保证 Asia/Shanghai 生效（slim 默认无时区库）
RUN apt-get update \
 && apt-get install -y --no-install-recommends curl tzdata \
 && ln -snf /usr/share/zoneinfo/$TZ /etc/localtime && echo $TZ > /etc/timezone \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# ---------- 依赖层（源码变更不影响这一层缓存）----------
COPY 00_运行环境/requirements.txt /app/requirements.txt
RUN pip install -r /app/requirements.txt

# ---------- Celery 源码级二开补丁 ----------
# redis_beat.py       : RedisScheduler，调度表存 Redis，改 cron 不用重启 beat
# redis_lua_compat.py : Redis 5.x 兼容层（ZADD GT / ZRANGE BYSCORE REV + 强制 RESP2）
# 注意：官方包里的 celery/contrib/ 目录已存在，这里是新增文件，不覆盖任何官方文件。
COPY 01_项目源码/celery_patch/redis_beat.py      /usr/local/lib/python3.11/site-packages/celery/contrib/redis_beat.py
COPY 01_项目源码/celery_patch/redis_lua_compat.py /usr/local/lib/python3.11/site-packages/celery/contrib/redis_lua_compat.py

# ---------- 源码层 ----------
COPY 01_项目源码 /app/01_项目源码
COPY 03_数据     /app/03_数据
COPY 05_前端页面 /app/05_前端页面

RUN mkdir -p /app/logs /app/03_数据

WORKDIR /app/01_项目源码

# 默认角色：API。worker / beat 由 compose 覆盖 command。
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD curl -fsS http://127.0.0.1:8000/health || exit 1

CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]
