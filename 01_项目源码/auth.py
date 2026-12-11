# -*- coding: utf-8 -*-
"""
最简鉴权（防越权）
------------------
改造前的真实问题：所有接口只挂 ``Depends(get_db)``，``user_id`` / ``order_no``
全部由请求自行传入。任何人把 ``user_id`` 改成别人的，就能看别人的购物车、
用别人的身份下单、查到别人的订单，属于典型的**水平越权（IDOR）**。

为什么不引入完整的 JWT / OAuth：本项目是单机演示项目，没有用户表、没有密码、
没有登录态。上一整套 JWT 需要先造用户体系，成本远大于收益，且会把「鉴权」
这个点淹在一堆脚手架里。所以这里只做**身份签名**这一件事，把「身份不能由
客户端随便声明」这条铁律补上：

    签名 = HMAC-SHA256(AUTH_SECRET, f"{user_id}:{timestamp}")

请求头三件套：

    X-User-Id     声明身份（整数）
    X-Timestamp   秒级时间戳，服务端校验 ±AUTH_TIME_WINDOW 秒，防重放
    X-Sign        上述签名的小写十六进制

三层防线（缺一层都会留洞）
--------------------------
1. **身份不能被伪造**：签名必须对得上，比对用 ``hmac.compare_digest`` 常数时间；
2. **签名不能被无限复用**：时间戳窗口收窄到 ±AUTH_TIME_WINDOW，
   且同一组 (user_id, timestamp, sign) 在有效期内只能用一次（Redis SET NX EX）；
3. **身份不能被声明成别人**：请求体/查询参数里的 ``user_id`` 必须与签名身份一致，
   否则 403 —— 这一刀才是真正堵 IDOR 的地方。

密钥管理
--------
- 默认关闭（``AUTH_ENABLED=false``），保持改造前行为，本地演示不受影响；
- 开启但**没配密钥**时拒绝放行（500），绝不静默降级成「不校验」；
- 支持**轮换**：``AUTH_SECRET`` 可写成 ``新密钥,旧密钥``，用首项签发、
  用全部项校验。换密钥不再需要「全站客户端同时生效」这种不可能的配合。

浏览器怎么签（BFF-lite）
------------------------
浏览器的 JS 里放 ``AUTH_SECRET`` 等于公开密钥，所以浏览器**不签**：
服务端用 HttpOnly Cookie 记住身份，收到请求时自己补签三头（见 ``auth_bff.py``）。
Cookie 里的身份串同样是签过名的，客户端改 ``user_id`` 会直接验签失败。

生成签名
--------
命令行：``python 01_项目源码/scripts/sign_helper.py <user_id>``
代码里：``from auth import sign_headers``（每次请求现签，不要缓存复用，
        重放防护会把复用同一签名视为重放）
"""

import hashlib
import hmac
import uuid
import time
from typing import List, Optional, Tuple

from fastapi import Header, HTTPException, Request

import cache_utils
import config
from logging_setup import get_logger

logger = get_logger(__name__)

#: Cookie 身份串的格式版本号，将来换算法时靠它区分新旧
SESSION_TOKEN_VERSION = "v1"


# ==================== 密钥 ====================

def secret_candidates() -> List[str]:
    """返回可用于**校验**的密钥列表，首项是当前签发密钥。

    ``config.AUTH_SECRETS`` 是拆分后的完整列表；旧代码/旧测试可能只设了
    ``config.AUTH_SECRET``（单个字符串），这里做一次兜底，保证两种写法都认。
    """
    secrets = list(getattr(config, "AUTH_SECRETS", None) or [])
    if not secrets and config.AUTH_SECRET:
        secrets = [config.AUTH_SECRET]
    return [s for s in secrets if s]


# ==================== 请求签名 ====================

def build_signature(user_id: int, timestamp: str, secret: Optional[str] = None,
                    nonce: Optional[str] = None) -> str:
    """按约定算出签名；供服务端校验与客户端工具共用同一份实现。

    不传 ``secret`` 时用**当前签发密钥**（``AUTH_SECRET``，即候选列表首项）。

    ``nonce`` 是可选的随机串，传了就会一起进 HMAC。**为什么需要它**：
    签名只精确到秒，同一秒内对同一身份算出来的签名完全一样——开着防重放时，
    页面首屏那几个并发请求会互相判成重放（第二个起全 401）。带上 nonce 后，
    同一秒里的每个请求签名都不同，防重放既能生效又不会误杀。
    """
    key = (secret if secret is not None else config.AUTH_SECRET) or ""
    if nonce:
        message = f"{int(user_id)}:{timestamp}:{nonce}".encode("utf-8")
    else:
        message = f"{int(user_id)}:{timestamp}".encode("utf-8")
    return hmac.new(key.encode("utf-8"), message, hashlib.sha256).hexdigest()


def _replay_key(user_id: int, timestamp: str, signature: str,
                nonce: Optional[str] = None) -> str:
    """重放判重用的键。

    带 nonce（且 nonce 确实参与了签名）时用 nonce 做键：它天生唯一，
    同一秒多个请求各用各的。没有 nonce 时退回用签名做键（旧客户端兼容路径）。
    """
    if nonce:
        return "auth:nonce:%d:n:%s" % (int(user_id), str(nonce))
    return "auth:nonce:%d:%s:%s" % (int(user_id), timestamp, str(signature)[:16])


def _check_replay(user_id: int, timestamp: str, signature: str,
                  nonce: Optional[str] = None) -> None:
    """同一组签名在时间窗内只允许出现一次。

    为什么必须做：时间窗内签名是「静态可用」的，抓一次包就能在窗口内重放
    任意次。下单有 ``request_id`` 幂等兜底，购物车加减没有，重放就是刷单/刷库存。

    后端不可用时**放行并告警**（fail-open）：这是权衡后的选择——
    缓存抖动导致全站 401 的代价，比「短暂少一层防护」更大；但必须留日志，
    否则真出事时无法证明降级发生过。
    """
    if not config.AUTH_REPLAY_PROTECTION:
        return

    ttl = max(int(config.AUTH_TIME_WINDOW) * 2, 60)
    state = cache_utils.set_if_absent(_replay_key(user_id, timestamp, signature, nonce), ttl)
    if state is False:
        raise HTTPException(status_code=401, detail="签名已被使用（疑似重放），请重新生成签名")
    if state is None:
        logger.warning("防重放判重后端不可用，本次请求放行（降级），userId=%s", user_id)


def verify_signature(user_id: int, timestamp: str, signature: str,
                     check_replay: bool = True, nonce: Optional[str] = None) -> None:
    """校验时间戳、签名与唯一性，不通过直接抛 401。

    ``nonce`` 来自 ``X-Nonce`` 头，可缺省（旧客户端/手工调试）。注意下面这条：
    **只有 nonce 真的参与了签名，才允许拿它当防重放键**——否则任何人改一下
    ``X-Nonce`` 就能把同一个签名重放无数次，等于把防护关了。
    """
    secrets = secret_candidates()
    if not secrets:
        # 开关打开了却没有密钥：宁可全拒，也不能静默放行。
        raise HTTPException(status_code=500, detail="服务端未配置 AUTH_SECRET，鉴权不可用")

    if not timestamp:
        raise HTTPException(status_code=401, detail="缺少 X-Timestamp")
    try:
        timestamp_int = int(str(timestamp).strip())
    except (TypeError, ValueError):
        raise HTTPException(status_code=401, detail="X-Timestamp 必须是秒级整数")

    skew = abs(time.time() - timestamp_int)
    if skew > config.AUTH_TIME_WINDOW:
        raise HTTPException(
            status_code=401,
            detail=f"签名已过期（偏差 {int(skew)} 秒，上限 {config.AUTH_TIME_WINDOW} 秒）",
        )

    provided = str(signature or "").strip().lower()
    if not provided:
        raise HTTPException(status_code=401, detail="缺少 X-Sign")

    ts_str = str(timestamp).strip()
    nonce_str = str(nonce).strip() if nonce else ""

    # 逐个密钥试：首项命中是常态，后面的命中说明客户端还在用旧密钥（轮换期）
    matched_index = None
    nonce_bound = False
    for index, secret in enumerate(secrets):
        # 带了 nonce 先按「含 nonce」的消息验，验过了才算 nonce 绑定成立
        if nonce_str and hmac.compare_digest(
                build_signature(user_id, ts_str, secret, nonce=nonce_str), provided):
            matched_index = index
            nonce_bound = True
            break
        if hmac.compare_digest(build_signature(user_id, ts_str, secret), provided):
            matched_index = index
            break

    if matched_index is None:
        raise HTTPException(status_code=401, detail="签名校验失败")
    if matched_index > 0:
        logger.info("命中轮换期旧密钥（第 %d 个），该客户端应尽快更新 AUTH_SECRET",
                    matched_index + 1)

    if check_replay:
        _check_replay(user_id, ts_str, provided, nonce_str if nonce_bound else None)


def sign_headers(user_id: int, timestamp: Optional[int] = None,
                 nonce: Optional[str] = None) -> dict:
    """生成一组可直接放进请求头的签名（脚本 / 手工调试 / Swagger 用）。

    **不要缓存复用**：每次请求都要重新调用。理由见 ``_check_replay``——
    同一个签名在时间窗内只能成功一次。

    默认会带一个随机 ``X-Nonce``：同一秒里连续发多个请求也不会被自己的
    防重放机制误杀（不带 nonce 时，同秒同身份算出来的签名必然一模一样）。
    """
    ts = str(int(time.time()) if timestamp is None else int(timestamp))
    nonce_value = uuid.uuid4().hex if nonce is None else str(nonce)
    headers = {
        "X-User-Id": str(int(user_id)),
        "X-Timestamp": ts,
        "X-Sign": build_signature(user_id, ts, nonce=nonce_value or None),
    }
    if nonce_value:
        headers["X-Nonce"] = nonce_value
    return headers


# ==================== 浏览器会话令牌（给 auth_bff 用） ====================

def _session_signature(user_id: int, expires_at: int) -> str:
    key = config.AUTH_SECRET or ""
    message = f"session.{SESSION_TOKEN_VERSION}.{int(user_id)}.{int(expires_at)}".encode("utf-8")
    return hmac.new(key.encode("utf-8"), message, hashlib.sha256).hexdigest()[:32]


def make_session_token(user_id: int, ttl_seconds: Optional[int] = None) -> Tuple[str, int]:
    """签发「登录态」令牌，返回 ``(token, 过期时间戳)``。

    为什么不直接把 ``user_id`` 明文放进 Cookie：那样客户端把 1 改成 2 就变成了别人。
    令牌里带签名，服务端解析时验签，改一个字符就失效。

    令牌格式：``v1.<user_id>.<过期时间戳>.<签名>``
    """
    if not config.AUTH_SECRET:
        raise HTTPException(status_code=500, detail="服务端未配置 AUTH_SECRET，无法签发会话")

    ttl = config.AUTH_SESSION_TTL if ttl_seconds is None else int(ttl_seconds)
    expires_at = int(time.time()) + int(ttl)
    token = "%s.%d.%d.%s" % (
        SESSION_TOKEN_VERSION,
        int(user_id),
        expires_at,
        _session_signature(user_id, expires_at),
    )
    return token, expires_at


def verify_session_token(token: Optional[str]) -> Optional[int]:
    """校验会话令牌，合法返回 ``user_id``，任何异常一律返回 ``None``。

    注意这里**不抛 HTTPException**：调用方是中间件，它的职责是「能补签就补签，
    补不了就放行给下游」，最后由真正的依赖决定 401——这样错误信息统一、
    不会出现「中间件先抛 500，接口却本该返回 401」的混乱。
    """
    if not token or not config.AUTH_SECRET:
        return None

    parts = str(token).split(".")
    if len(parts) != 4 or parts[0] != SESSION_TOKEN_VERSION:
        return None

    try:
        user_id = int(parts[1])
        expires_at = int(parts[2])
    except (TypeError, ValueError):
        return None

    expected = _session_signature(user_id, expires_at)
    if not hmac.compare_digest(expected, parts[3].strip().lower()):
        return None
    if time.time() > expires_at:
        return None
    return user_id


# ==================== FastAPI 依赖 ====================

def get_current_user_id(
    x_user_id: Optional[str] = Header(None, alias="X-User-Id"),
    x_timestamp: Optional[str] = Header(None, alias="X-Timestamp"),
    x_sign: Optional[str] = Header(None, alias="X-Sign"),
    x_nonce: Optional[str] = Header(None, alias="X-Nonce"),
    # 注解写 ``Request``（不能写 ``Optional[Request]``）：FastAPI 只认这个类型作为请求对象注入，
    # 写成 Optional 会被当成普通查询参数，进而在启动时炸出 response_model 错误。
    request: Request = None,  # type: ignore[assignment]
) -> Optional[int]:
    """FastAPI 依赖：返回可信身份。

    - 鉴权关闭：返回 ``None``，接口沿用请求里自带的 ``user_id``（改造前行为）；
    - 鉴权开启：三个头缺一不可，校验通过才返回 ``user_id``。

    浏览器请求能走到这里，说明 ``auth_bff`` 中间件已经从 Cookie 补好了三个头，
    与脚本自带签名走的是同一条校验路径——不需要两套鉴权逻辑。
    """
    if not config.AUTH_ENABLED:
        return None

    if x_user_id is None or str(x_user_id).strip() == "":
        raise HTTPException(status_code=401, detail="缺少 X-User-Id")
    try:
        user_id = int(str(x_user_id).strip())
    except ValueError:
        raise HTTPException(status_code=401, detail="X-User-Id 必须是整数")

    # 由 auth_bff 从 Cookie 补签的请求：签名从没离开过服务端，浏览器无法重放它，
    # 防重放对它没有意义；而且同一秒内多个并发请求会算出完全相同的签名，
    # 一旦按重放拦截，页面首屏那几个并发请求就会互相打架（表现为莫名 401）。
    # 这类请求的防重放职责由 Cookie 的 HttpOnly + TTL 承担。
    via_bff = bool(request is not None and request.scope.get("auth_via_bff"))
    verify_signature(user_id, x_timestamp or "", x_sign or "",
                     check_replay=not via_bff, nonce=x_nonce)
    return user_id


def resolve_user_id(declared_user_id: int, signed_user_id: Optional[int]) -> int:
    """把「请求声明的身份」换成「可信身份」。

    鉴权关闭时原样返回；开启时以签名身份为准，声明不一致一律 403（这就是堵越权的那一刀）。
    """
    if signed_user_id is None:
        return declared_user_id
    if int(declared_user_id) != int(signed_user_id):
        raise HTTPException(status_code=403, detail="越权：请求中的 user_id 与签名身份不一致")
    return signed_user_id


def ensure_order_owner(order_user_id: int, signed_user_id: Optional[int]) -> None:
    """订单类接口（按 order_no 访问）的归属校验。

    这类接口 url 里没有 user_id，越权表现为「拿着别人的订单号就能支付/取消/查看」。
    鉴权关闭时跳过（保持原行为）；开启时订单不属于当前身份直接 403。
    """
    if signed_user_id is None:
        return
    if int(order_user_id) != int(signed_user_id):
        raise HTTPException(status_code=403, detail="越权：该订单不属于当前身份")
