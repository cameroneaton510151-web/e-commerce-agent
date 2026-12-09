# -*- coding: utf-8 -*-
"""
鉴权签名小工具（配合 01_项目源码/auth.py 使用）
------------------------------------------------
用途：鉴权开关打开后，用命令行生成一组可直接粘进 curl / Postman 的请求头。

依赖环境变量：AUTH_SECRET（必须与服务端一致）。

用法：
    # 1) 先设密钥（同一个终端窗口）
    set AUTH_SECRET=your-secret-here

    # 2) 生成 user_id=1 的请求头
    python 01_项目源码\\scripts\\sign_helper.py 1

    # 3) 输出示例：
    #    X-User-Id: 1
    #    X-Timestamp: 1796839000
    #    X-Sign: 8f2c...
    #
    #    curl -H "X-User-Id: 1" -H "X-Timestamp: 1796839000" -H "X-Sign: 8f2c..." ^
    #         "http://127.0.0.1:8000/api/cart?user_id=1"

也可以直接 import 复用服务端同一份实现，避免两边算法漂移：
    from auth import build_signature
"""

import os
import sys
import time
from pathlib import Path

# 允许脚本从项目源码目录导入 auth / config
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from auth import build_signature  # noqa: E402  (路径设置后再导入)


def main() -> int:
    if len(sys.argv) < 2:
        print("用法: python sign_helper.py <user_id>")
        return 2

    try:
        user_id = int(sys.argv[1])
    except ValueError:
        print("user_id 必须是整数")
        return 2

    secret = os.getenv("AUTH_SECRET", "").strip()
    if not secret:
        print("请先设置环境变量 AUTH_SECRET，且必须与服务端一致")
        return 2

    timestamp = str(int(time.time()))
    signature = build_signature(user_id, timestamp, secret)

    print("X-User-Id: %d" % user_id)
    print("X-Timestamp: %s" % timestamp)
    print("X-Sign: %s" % signature)
    print()
    print('curl -H "X-User-Id: %d" -H "X-Timestamp: %s" -H "X-Sign: %s" '
          '"http://127.0.0.1:8000/api/cart?user_id=%d"' % (user_id, timestamp, signature, user_id))
    return 0


if __name__ == "__main__":
    sys.exit(main())
