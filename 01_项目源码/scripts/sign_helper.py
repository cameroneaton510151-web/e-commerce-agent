# -*- coding: utf-8 -*-
"""
鉴权签名小工具（配合 01_项目源码/auth.py 使用）
================================================

两用：命令行手工调试 + 自动化脚本接入。

用法一：命令行生成一组可直接粘进 curl / Postman 的请求头
--------------------------------------------------------
    # 密钥优先取 .env 里的 AUTH_SECRET（config 会自动加载 .env），
    # 也可以用环境变量临时覆盖：
    set AUTH_SECRET=your-secret-here
    python 01_项目源码\\scripts\\sign_helper.py 1

    X-User-Id: 1
    X-Timestamp: 1796839000
    X-Sign: 8f2c...

    curl -H "X-User-Id: 1" -H "X-Timestamp: 1796839000" -H "X-Sign: 8f2c..." ^
         "http://127.0.0.1:8000/api/cart?user_id=1"

注意：签名只在 AUTH_TIME_WINDOW 内有效，且**只能用一次**（服务端做了重放判重）。
手工调试时过期了重新生成即可；不要把它存成常量反复粘贴。

用法二：给自动化脚本挂上「每次请求现签」
--------------------------------------
    import sign_helper
    c = httpx.Client(base_url=BASE)
    sign_helper.install_declared_identity(c)      # 之后所有请求自动带签名

    # 想发一个「裸请求」验证服务端确实在拦（不带任何签名）：
    c.get("/api/cart?user_id=1", headers={"X-Auth-Skip": "1"})

``install_declared_identity`` 的身份取自请求自己声明的 ``user_id``
（先看 query、再看 JSON body，都没有就用默认值）。这是**测试脚本专用**的便利：
联调脚本本来就是在扮演不同用户，不该为每个用例手写签名。
生产客户端必须由真实登录态提供身份，不能"声明谁就签谁"。

也可以直接 import 复用服务端同一份实现，避免两边算法漂移：
    from auth import build_signature
"""

import json
import sys
import time
from pathlib import Path
from typing import Optional

# 允许脚本从项目源码目录导入 auth / config
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import auth  # noqa: E402  (路径设置后再导入)
import config  # noqa: E402


# ==================== 基础 ====================

def auth_headers(user_id: int) -> dict:
    """生成一组签名头（每次调用都是新时间戳，不要缓存复用）。"""
    return auth.sign_headers(int(user_id))


def override_secret(secret: str):
    """强制指定签名密钥。

    场景：测试脚本自己拉起一个服务进程并给它塞一份临时密钥，
    脚本进程必须用**同一个**密钥签名，否则每个请求都是 401。
    这里改 ``config`` 而不是改环境变量：``config`` 在导入时就读完了环境，
    之后再 ``os.environ[...] = ...`` 不会回读，属于「看着生效其实不生效」的坑。
    """
    config.AUTH_SECRET = secret
    config.AUTH_SECRETS = [secret]
    return secret


def server_auth_state(client) -> Optional[bool]:
    """询问服务端「鉴权到底开没开」。

    返回 ``True`` / ``False``；服务端没有该接口（老版本）或异常时返回 ``None``。
    为什么需要：脚本要自适应两种状态——关闭时不该额外带签名头，开启时又必须带，
    靠本地配置猜容易和服务端实际部署不一致（脚本读的是自己的 .env，
    服务端可能是另一份），所以直接问服务端。
    """
    try:
        resp = client.get("/api/auth/session", headers={"X-Auth-Skip": "1"})
        if resp.status_code == 200:
            return bool(resp.json()["data"]["auth_enabled"])
    except Exception:
        pass
    return None


def probe_auth(client, sample_path: str = "/api/cart?user_id=1") -> Optional[int]:
    """用「不带签名的裸请求」打一个需要身份的接口，返回它的状态码。

    这是对服务端的**反向验证**：鉴权开着时它必须是 401/403，
    否则所谓「已开启鉴权」只是配置项里的一行字。
    """
    try:
        resp = client.get(sample_path, headers={"X-Auth-Skip": "1"})
        return resp.status_code
    except Exception:
        return None


# ==================== 脚本接入：自动签名 ====================

#: hook 里用来识别「这次请求不要签名」的标记头，发请求前会被删掉
SKIP_FLAG = "X-Auth-Skip"


def _declared_user_id(request, default_user_id: int) -> int:
    """从请求里推断「这次声明的是谁」：query 优先，其次 JSON body。"""
    try:
        raw = request.url.params.get("user_id")
        if raw not in (None, ""):
            return int(raw)
    except Exception:
        pass

    try:
        if request.content:
            payload = json.loads(request.content)
            if isinstance(payload, dict) and payload.get("user_id") is not None:
                return int(payload["user_id"])
    except Exception:
        pass

    return int(default_user_id)


def install_declared_identity(client, default_user_id: int = 1):
    """给 httpx.Client 挂请求钩子：每次请求按它声明的身份现签三头。

    为什么挂在 hook 上而不是 ``client.headers.update(...)`` 一次性设置：
    签名有时效、且**同一签名只能用一次**（服务端防重放），
    一次设置到处复用会让第二个请求就被判重放——这是这套机制最容易踩的坑。
    """
    def _hook(request):
        if request.headers.pop(SKIP_FLAG, None):
            # 调用方显式要求裸请求：不签名，用于验证服务端确实在拦
            return
        for key, value in auth_headers(_declared_user_id(request, default_user_id)).items():
            request.headers[key] = value

    client.event_hooks["request"].append(_hook)
    return client


# ==================== 命令行 ====================

def _resolve_secret() -> str:
    """取当前签发密钥：环境变量 / .env 都算，由 config 统一加载。"""
    return config.AUTH_SECRET or ""


def main() -> int:
    if len(sys.argv) < 2:
        print("用法: python sign_helper.py <user_id>")
        return 2

    try:
        user_id = int(sys.argv[1])
    except ValueError:
        print("user_id 必须是整数")
        return 2

    if not _resolve_secret():
        print("没有可用的 AUTH_SECRET：请在项目根 .env 里配置，或设置同名环境变量")
        return 2

    headers = auth_headers(user_id)
    timestamp = headers["X-Timestamp"]
    signature = headers["X-Sign"]

    print("X-User-Id: %d" % user_id)
    print("X-Timestamp: %s" % timestamp)
    print("X-Sign: %s" % signature)
    print()
    print('curl -H "X-User-Id: %d" -H "X-Timestamp: %s" -H "X-Sign: %s" '
          '"http://127.0.0.1:8000/api/cart?user_id=%d"' % (user_id, timestamp, signature, user_id))
    print()
    print("（有效期 %d 秒，且同一组签名只能用一次）" % config.AUTH_TIME_WINDOW)
    return 0


if __name__ == "__main__":
    sys.exit(main())
