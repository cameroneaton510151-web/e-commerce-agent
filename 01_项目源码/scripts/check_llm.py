# -*- coding: utf-8 -*-
"""
大模型连通性自检
-----------------
填完 API Key 后跑这一条，确认「在线模式」真的通了：

    python scripts/check_llm.py

它会依次验证三件事：
1. 配置读到了什么（base_url / model / key 是否已填）
2. 纯文本对话能不能通，顺带报出耗时
3. Function Calling 能不能通（Agent 链路的核心，只有文本通不算数）

任一步失败都会打印明确的失败原因，不吞异常。
"""

import sys
import time
from pathlib import Path

# 允许直接 python scripts/check_llm.py 运行（把 01_项目源码 加进 sys.path）
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config  # noqa: E402


def main() -> int:
    print("=" * 58)
    print("大模型配置")
    print("=" * 58)
    print(f"BASE_URL : {config.LLM_BASE_URL}")
    print(f"MODEL    : {config.LLM_MODEL_NAME}")
    print(f"KEY      : {'已填写（' + config.LLM_API_KEY[:6] + '...）' if config.has_api_key else '未填写'}")
    print(f"运行模式 : {'在线推理' if config.has_api_key else '离线演示模式（offline_demo）'}")

    if not config.has_api_key:
        print()
        print("Key 还没填，Agent 会一直走离线规则模式。填写方式二选一：")
        print("  1) 在项目根目录建 .env，写 LLM_API_KEY=你的key")
        print("  2) 直接改 01_项目源码/config.py 里 LLM_API_KEY 的默认值")
        print("拿 Key：https://open.bigmodel.cn → API Keys → 新建")
        return 1

    try:
        from openai import OpenAI
    except ImportError:
        print("\n[失败] 没装 openai 包，先执行：pip install openai")
        return 1

    client = OpenAI(api_key=config.LLM_API_KEY, base_url=config.LLM_BASE_URL, timeout=60)

    # ---------- 第一关：纯文本对话 ----------
    print()
    print("=" * 58)
    print("[1/2] 纯文本对话")
    print("=" * 58)
    t0 = time.time()
    try:
        resp = client.chat.completions.create(
            model=config.LLM_MODEL_NAME,
            messages=[{"role": "user", "content": "只回两个字：你好"}],
        )
    except Exception as exc:  # noqa: BLE001 - 要把真实错误原样打给用户看
        print(f"[失败] {type(exc).__name__}: {exc}")
        print("常见原因：Key 写错或已失效 / base_url 与 Key 所属平台不匹配 / 账号被限流")
        return 1
    cost = time.time() - t0
    print(f"[通过] 耗时 {cost:.2f}s")
    print(f"       回复：{resp.choices[0].message.content.strip()[:80]}")

    # ---------- 第二关：Function Calling ----------
    print()
    print("=" * 58)
    print("[2/2] Function Calling（Agent 链路核心）")
    print("=" * 58)
    tools = [
        {
            "type": "function",
            "function": {
                "name": "search_products",
                "description": "按关键词搜索商品",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "keyword": {"type": "string", "description": "搜索关键词"}
                    },
                    "required": ["keyword"],
                },
            },
        }
    ]
    t0 = time.time()
    try:
        resp = client.chat.completions.create(
            model=config.LLM_MODEL_NAME,
            messages=[{"role": "user", "content": "帮我找一下蓝牙耳机"}],
            tools=tools,
            tool_choice="auto",
        )
    except Exception as exc:  # noqa: BLE001
        print(f"[失败] {type(exc).__name__}: {exc}")
        print("说明该模型在传入 tools 时报错，Agent 无法调用工具，需换模型")
        return 1
    cost = time.time() - t0
    msg = resp.choices[0].message
    calls = msg.tool_calls or []
    if not calls:
        print(f"[警告] 耗时 {cost:.2f}s，接口没报错，但模型选择直接文字回答而非调工具")
        print(f"       回复：{(msg.content or '').strip()[:80]}")
        print("       Agent 仍能跑，但导购链路可能不按预期调工具，建议换 glm-5.3-flash 再试")
        return 2
    fn = calls[0].function
    print(f"[通过] 耗时 {cost:.2f}s")
    print(f"       模型决定调用：{fn.name}")
    print(f"       参数：{fn.arguments}")

    print()
    print("=" * 58)
    print("全部通过，Agent 已可走在线推理")
    print("=" * 58)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
