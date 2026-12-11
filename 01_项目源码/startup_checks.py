# -*- coding: utf-8 -*-
"""启动自检：把「配错了要跑很久才发现」的问题挪到启动的第一秒暴露。

为什么需要这个模块
==================
这套项目里有几处配置组合的错误**不会报错，只会静默降级**，而且现象离原因很远：

* ``AUTH_ENABLED=true`` 但 ``AUTH_SECRET`` 为空 —— 请求来了才返回 500
  「服务端未配置 AUTH_SECRET」，看起来像接口坏了，实际是配置少了一样；
* ``AUTH_ENABLED=false`` 却以为自己在演示「带鉴权的版本」—— 任何调用方都能
  自称任意 ``user_id``，安全边界其实不存在；
* worker 用 ``--pool=solo`` 跑，却以为 ``task_time_limit`` 在保护任务 ——
  solo 池根本不做超时中断（见 ``tasks/celery_app.py`` 里的说明）；
* 日志目录不可写 —— 出了问题去翻日志，结果发现日志一条没有。

本模块的做法：**能判断出来的错误在启动时就抛 StartupError 让服务起不来**
（宁可起不来，也不要带着假安全跑），**判断为「可运行但需知情」的降级打成
显眼的 WARNING**，并统一带上 ``[自检]`` 前缀，方便在日志里 grep。

设计约束：
1. 只读配置、不产生副作用（不建目录、不建表、不发网络请求），保证在
   lifespan、worker、脚本里都能安全调用；
2. 幂等，可重复调用（``run_startup_checks`` 内部只做判断）；
3. 除 ``StartupError`` 外不抛其它异常 —— 自检本身不能成为新的故障源。
"""

from __future__ import annotations

import os
from typing import List

import config

__all__ = ("StartupError", "run_startup_checks", "check_auth_config",
           "check_worker_pool", "check_paths")


class StartupError(RuntimeError):
    """配置错误到「跑起来就是错的」程度，必须阻止启动。"""


#: 弱密钥长度阈值：低于这个长度视为「能被穷举/撞库」的强度，只告警不阻断。
_WEAK_SECRET_LEN = 16


def check_auth_config() -> List[str]:
    """检查鉴权相关的组合配置，返回告警文案列表。

    致命（抛 StartupError）：
    * 开启鉴权但一个密钥都没配 —— 所有带身份的接口都会 500，属于纯粹的配置事故。
    """
    warnings: List[str] = []
    secrets = list(getattr(config, "AUTH_SECRETS", None) or [])

    if config.AUTH_ENABLED and not secrets:
        raise StartupError(
            "AUTH_ENABLED=true 但没有配置 AUTH_SECRET。\n"
            "  开启鉴权必须先有签名密钥，否则所有带身份的接口都会返回 500。\n"
            "  生成一个：python -c \"import secrets;print(secrets.token_urlsafe(32))\"\n"
            "  然后写进项目根目录的 .env：AUTH_SECRET=<刚才生成的串>\n"
            "  如果只是本地演示，可以把 AUTH_ENABLED 改回 false。"
        )

    if not config.AUTH_ENABLED:
        warnings.append(
            "鉴权未开启：任何调用方都能在请求里自称任意 user_id，"
            "接口没有身份边界。仅限本地演示；对外演示/生产请设 AUTH_ENABLED=true。"
        )
        if config.AUTH_BFF_ENABLED:
            warnings.append(
                "AUTH_BFF_ENABLED=true 但 AUTH_ENABLED=false：浏览器端补签中间件不会生效"
                "（补了签名也没人校验），当前等价于完全无鉴权。"
            )
    else:
        weak = [s for s in secrets if len(s) < _WEAK_SECRET_LEN]
        if weak:
            warnings.append(
                "AUTH_SECRET 中有 %d 个密钥长度不足 %d 位，签名强度不足，"
                "建议换成 32 位以上的随机串。" % (len(weak), _WEAK_SECRET_LEN)
            )
        if len(secrets) > 1:
            warnings.append(
                "AUTH_SECRET 配了 %d 个密钥（轮换中）：签发用第 1 个，其余仅用于校验。"
                "所有客户端都换完后请把旧密钥删掉。" % len(secrets)
            )
        if config.AUTH_DEMO_LOGIN_ENABLED and config.AUTH_BFF_ENABLED:
            warnings.append(
                "演示登录接口已开放（POST /api/auth/demo-login）：任何人都能拿到任意 "
                "user_id 的登录态。接真实用户体系后请设 AUTH_DEMO_LOGIN_ENABLED=false。"
            )
        if config.AUTH_COOKIE_SECURE is False:
            warnings.append(
                "AUTH_COOKIE_SECURE=false：只有 HTTP 明文环境才该这样配。"
                "一旦上 HTTPS，请置为 true，否则 Cookie 会被浏览器拒收或明文回传。"
            )

    if config.AUTH_ENABLED and not config.AUTH_REPLAY_PROTECTION:
        warnings.append(
            "AUTH_REPLAY_PROTECTION=false：同一份签名在时间窗内可以被重复使用，"
            "重放防护已关闭。"
        )
    return warnings


def check_worker_pool(pool: str | None = None,
                      time_limit: float | None = None,
                      soft_time_limit: float | None = None) -> List[str]:
    """检查「以为有超时保护、实际没有」的部署组合。

    solo 池的 ``apply_async`` 只是同步调用 ``on_apply``，池类上只有
    ``on_hard_timeout`` / ``on_soft_timeout`` 两个日志回调，不做硬超时中断。
    所以 Windows 上 ``task_time_limit`` 是**装饰品**，真正的兜底在
    ``db.apply_connection_guards`` 与 ``tasks/scan_guard.py``。
    这里只负责在启动日志里把这件事说破，避免有人拿它当兜底。
    """
    warnings: List[str] = []
    pool = pool or os.getenv("WORKER_POOL", "solo")
    soft = soft_time_limit

    if pool != "solo":
        return warnings

    if time_limit or soft:
        warnings.append(
            "worker 使用 solo 池：task_time_limit / soft_time_limit **不生效**"
            "（solo 不做超时中断，只在日志里回调）。真正的兜底是：数据库锁等待/语句超时"
            " + 单轮扫描预算 + 运行标记卡死接管。"
        )
    warnings.append(
        "worker 使用 solo 池（Windows 无 fork 只能如此）：同一时刻只处理一个任务，"
        "任务里任何一次阻塞都会让队列整体排队。"
    )
    return warnings


def check_paths() -> List[str]:
    """检查落盘路径的可用性（只读判断，不创建目录）。"""
    warnings: List[str] = []

    for label, path in (("日志目录", config.LOG_DIR),
                        ("扫描状态目录", getattr(config, "SCAN_STATE_DIR", ""))):
        if not path:
            continue
        p = str(path)
        probe = p if os.path.isdir(p) else os.path.dirname(p) or "."
        if not os.path.isdir(probe):
            warnings.append("%s不存在：%s（首次启动会自动创建，创建失败则相关日志不会落盘）"
                            % (label, p))
            continue
        if not os.access(probe, os.W_OK):
            warnings.append("%s不可写：%s（日志/状态标记会丢失，排查将缺少线索）"
                            % (label, p))
    return warnings


def run_startup_checks(extra_warnings: List[str] | None = None) -> List[str]:
    """跑完全部自检，返回告警列表。

    致命问题直接抛 ``StartupError``；其余问题返回给调用方去打日志
    （调用方决定用哪个 logger，避免本模块依赖 logging_setup 的环境）。
    """
    warnings: List[str] = []
    warnings.extend(check_auth_config())        # 可能抛 StartupError
    warnings.extend(check_worker_pool())
    warnings.extend(check_paths())
    if extra_warnings:
        warnings.extend(extra_warnings)
    return warnings
