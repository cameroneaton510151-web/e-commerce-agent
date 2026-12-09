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

设计要点
--------
1. **默认关闭**（``AUTH_ENABLED=false``）：保持改造前行为，62 个测试用例、
   UI 冒烟、端到端脚本不用改任何一行；
2. **开关是环境变量**，不改代码就能在演示环境打开；
3. **开启后以签名身份为准**：请求体/查询参数里的 ``user_id`` 只要与签名不一致
   就直接 403，不再"以请求为准"；
4. 用 ``hmac.compare_digest`` 做常数时间比较，避免计时攻击；
5. 密钥缺失时**拒绝放行**（500），绝不静默降级成"不校验"。

生成签名：``python 01_项目源码/scripts/sign_helper.py <user_id>``
"""

import hashlib
import hmac
import time
from typing import Optional

from fastapi import Header, HTTPException

import config


def build_signature(user_id: int, timestamp: str, secret: Optional[str] = None) -> str:
    """按约定算出签名；供服务端校验与客户端工具共用同一份实现。"""
    key = (secret if secret is not None else config.AUTH_SECRET) or ""
    message = f"{int(user_id)}:{timestamp}".encode("utf-8")
    return hmac.new(key.encode("utf-8"), message, hashlib.sha256).hexdigest()


def verify_signature(user_id: int, timestamp: str, signature: str) -> None:
    """校验时间戳与签名，不通过直接抛 401。"""
    if not config.AUTH_SECRET:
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

    expected = build_signature(user_id, str(timestamp).strip())
    if not signature or not hmac.compare_digest(expected, str(signature).strip().lower()):
        raise HTTPException(status_code=401, detail="签名校验失败")


def get_current_user_id(
    x_user_id: Optional[str] = Header(None, alias="X-User-Id"),
    x_timestamp: Optional[str] = Header(None, alias="X-Timestamp"),
    x_sign: Optional[str] = Header(None, alias="X-Sign"),
) -> Optional[int]:
    """FastAPI 依赖：返回可信身份。

    - 鉴权关闭：返回 ``None``，接口沿用请求里自带的 ``user_id``（改造前行为）；
    - 鉴权开启：三个头缺一不可，校验通过才返回 ``user_id``。
    """
    if not config.AUTH_ENABLED:
        return None

    if x_user_id is None or str(x_user_id).strip() == "":
        raise HTTPException(status_code=401, detail="缺少 X-User-Id")
    try:
        user_id = int(str(x_user_id).strip())
    except ValueError:
        raise HTTPException(status_code=401, detail="X-User-Id 必须是整数")

    verify_signature(user_id, x_timestamp or "", x_sign or "")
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
