# -*- coding: utf-8 -*-
"""
浏览器端鉴权适配（BFF-lite）
============================

要解的问题
----------
``auth.py`` 的签名方案要求客户端持有 ``AUTH_SECRET``。浏览器拿不到它——
一旦把密钥写进 ``app.js``，任何人打开 F12 就能读到，等于没鉴权。
但前端页面（``/ui``）又必须能用，且它轮询 ``/api/scan/status``、
每次操作都带 ``user_id``。

三条路只有一条能走通：

===========================  ==========================  ==================
方案                         密钥是否出服务端             前端是否可用
===========================  ==========================  ==================
前端 JS 自己签名              否（直接公开）               可用，但鉴权形同虚设
后端把签名结果算好发给前端     否（等于发临时密钥）         可用，但过期/刷新逻辑复杂
浏览器只持有 HttpOnly Cookie， 是                          可用
服务端收到请求时补签三头
===========================  ==========================  ==================

这里实现第三条（BFF-lite）：浏览器只拿一个**签过名、HttpOnly、JS 读不到**的
Cookie；服务端在请求进入路由前，用 Cookie 里的身份把这套请求头补上。
最关键的一点——**补出来的头走的是 ``auth.py`` 原有的校验路径**，
不是另开一套「浏览器免检」的后门。所以脚本、Swagger、浏览器三种客户端的
防越权能力完全一致。

安全边界（写清楚，比藏着强）
--------------------------
1. Cookie 里不是明文 ``user_id``，而是 ``v1.<uid>.<过期时间>.<HMAC>``，
   客户端改 uid 会验签失败；
2. ``HttpOnly``：XSS 拿不到令牌；``SameSite=Lax``：跨站表单 POST 不带令牌，
   挡掉大部分 CSRF（真正严格的场景还应加 CSRF Token，本项目演示级止步于此）；
3. ``/api/auth/demo-login`` 允许「自报 user_id 换身份」——这是**演示项目**的
   刻意取舍（没有用户表、没有密码）。正式环境接上真实登录后必须
   ``AUTH_DEMO_LOGIN_ENABLED=false`` 关掉它，否则等于谁都能冒充别人；
4. 中间件只在**没有** ``X-User-Id`` 头时才补签：客户端自己带签名时一律不动，
   避免「服务端覆盖客户端身份」这种更隐蔽的越权。
"""

from typing import Optional

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field

import auth
import config
from logging_setup import get_logger

logger = get_logger(__name__)

router = APIRouter(prefix="/api/auth", tags=["auth"])


# ==================== 请求/响应模型 ====================

class DemoLoginRequest(BaseModel):
    """演示登录：自报一个 user_id 换取会话 Cookie。"""

    user_id: int = Field(..., ge=1, description="要登录的身份 ID（演示用，不校验密码）")


# ==================== Cookie 工具 ====================

def _cookie_options() -> dict:
    """集中一处生成 Cookie 属性，避免登录/登出两处写法不一致。"""
    return {
        "key": config.AUTH_COOKIE_NAME,
        "httponly": True,
        "samesite": config.AUTH_COOKIE_SAMESITE,
        "secure": config.AUTH_COOKIE_SECURE,
        "path": "/",
    }


def _read_cookie(headers, name: str) -> Optional[str]:
    """从原始 ASGI headers 里取 Cookie 值（不依赖框架，中间件也能用）。"""
    prefix = name.encode("utf-8") + b"="
    for key, value in headers:
        if key.lower() != b"cookie":
            continue
        for item in value.split(b";"):
            item = item.strip()
            if item.startswith(prefix):
                return item[len(prefix):].decode("latin-1").strip()
    return None


# ==================== 接口 ====================

@router.get("/session", summary="auth_session")
def auth_session(request: Request):
    """当前会话状态：鉴权是否开启、我是不是已经登录、登录成了谁。

    前端首屏先打这个接口决定「要不要先登录」，避免每个请求都盲试一次 401。
    该接口**不需要**鉴权：它本身就是用来询问鉴权状态的。
    """
    token = request.cookies.get(config.AUTH_COOKIE_NAME)
    user_id = auth.verify_session_token(token)
    return {
        "code": 0,
        "message": "ok",
        "data": {
            "auth_enabled": config.AUTH_ENABLED,
            "bff_enabled": config.AUTH_BFF_ENABLED,
            "demo_login_enabled": bool(config.AUTH_ENABLED and config.AUTH_DEMO_LOGIN_ENABLED),
            "logged_in": user_id is not None,
            "user_id": user_id,
            "session_ttl": config.AUTH_SESSION_TTL,
        },
    }


@router.post("/demo-login", summary="auth_demo_login")
def demo_login(payload: DemoLoginRequest, response: Response):
    """演示登录：签发 HttpOnly 会话 Cookie。

    只做一件事——把一个**签过名的身份串**放进 Cookie，不查数据库、不校验密码。
    这是演示项目的刻意简化，不是遗漏；正式环境请接真实用户体系并关掉本接口。
    """
    if not config.AUTH_ENABLED:
        # 鉴权没开时不需要登录，明确告诉前端，别让它以为是自己没登进去
        raise HTTPException(status_code=409, detail="鉴权未开启（AUTH_ENABLED=false），无需登录")
    if not config.AUTH_DEMO_LOGIN_ENABLED:
        raise HTTPException(status_code=403, detail="演示登录已关闭（AUTH_DEMO_LOGIN_ENABLED=false）")
    if not config.AUTH_SECRET:
        raise HTTPException(status_code=500, detail="服务端未配置 AUTH_SECRET，无法签发会话")

    token, expires_at = auth.make_session_token(payload.user_id)
    options = _cookie_options()
    response.set_cookie(
        options["key"],
        token,
        max_age=config.AUTH_SESSION_TTL,
        expires=config.AUTH_SESSION_TTL,
        httponly=options["httponly"],
        samesite=options["samesite"],
        secure=options["secure"],
        path=options["path"],
    )
    logger.info("演示登录成功：userId=%s，过期时间=%s", payload.user_id, expires_at)
    return {
        "code": 0,
        "message": "ok",
        "data": {
            "user_id": payload.user_id,
            "expires_at": expires_at,
            "session_ttl": config.AUTH_SESSION_TTL,
        },
    }


@router.post("/logout", summary="auth_logout")
def logout(response: Response):
    """退出登录：清掉 Cookie。幂等，没登录过也返回 ok。"""
    options = _cookie_options()
    response.delete_cookie(
        options["key"],
        path=options["path"],
        httponly=options["httponly"],
        samesite=options["samesite"],
        secure=options["secure"],
    )
    return {"code": 0, "message": "ok", "data": {"logged_in": False}}


# ==================== 中间件 ====================

class AuthBffMiddleware:
    """纯 ASGI 中间件：Cookie → 请求头三件套。

    为什么不用 ``@app.middleware("http")`` / ``BaseHTTPMiddleware``：
    那两个会把请求与响应包成流，本项目里有 SSE（Agent 流式回复），
    包一层就有缓冲区泄漏和首字节延迟的风险。这里只改 ``scope["headers"]``，
    请求体一个字节都不碰，天然安全。
    """

    #: 这些前缀不补签：它们是「鉴权自身的入口」，补签了反而会自相矛盾
    SKIP_PREFIXES = ("/api/auth/",)

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if not self._should_handle(scope):
            return await self.app(scope, receive, send)

        headers = list(scope.get("headers") or [])

        # 客户端自带身份：一律尊重客户端，不做任何改写。
        # 若这里覆盖，脚本/第三方客户端就永远只能用 Cookie 那个身份，反而更危险。
        if any(key.lower() == b"x-user-id" for key, _ in headers):
            return await self.app(scope, receive, send)

        user_id = auth.verify_session_token(_read_cookie(headers, config.AUTH_COOKIE_NAME))
        if user_id is None:
            # 没登录 / 令牌坏了：不补签，交给下游依赖统一返回 401，错误信息只有一处
            return await self.app(scope, receive, send)

        for key, value in auth.sign_headers(user_id).items():
            headers.append((key.lower().encode("latin-1"), value.encode("latin-1")))

        new_scope = dict(scope)
        new_scope["headers"] = headers
        # 留个记号：排查时能一眼看出这条请求的身份是 Cookie 补的
        new_scope["auth_bff_user_id"] = user_id
        # 这条签名是服务端自己签给自己的，从未暴露给浏览器，因此不需要防重放校验
        # （同一秒内的并发请求会算出相同签名，硬拦会把正常页面打成 401）
        new_scope["auth_via_bff"] = True
        return await self.app(new_scope, receive, send)

    @staticmethod
    def _should_handle(scope) -> bool:
        if scope.get("type") != "http":
            return False
        if not config.AUTH_ENABLED or not config.AUTH_BFF_ENABLED:
            return False
        path = scope.get("path", "")
        if not path.startswith("/api/"):
            return False
        return not any(path.startswith(prefix) for prefix in AuthBffMiddleware.SKIP_PREFIXES)
