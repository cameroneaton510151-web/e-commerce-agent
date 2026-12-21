# 电商项目 · 修订版

建议先用 Python 3.11 在解压根目录演示。Linux 或 macOS 可运行以下命令，Windows cmd 将激活行改为 `.venv\Scripts\activate.bat`。

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -r 01_项目源码/requirements.txt
python -m pip check
python run_demo.py --temporary
```

打开 [本机演示页](http://127.0.0.1:8000/ui/)，按 Ctrl+C 退出。该入口使用合成商品、演示用户和模拟支付，默认无需 MySQL、Redis、模型密钥或在线服务。只运行网页与 API，超时取消需另启专用 Worker 和 Beat。去掉 `--temporary` 后数据保存在 `.demo/`。

从根目录执行 `python -m pytest 02_测试与压测 -q -o addopts= -ra` 可运行默认回归。服务型用例需要专用临时实例。详细环境、限制和迁移前提请见 [审查与验证说明](电商项目-审查与验证说明.md)，另附 [三个已验证改动](04_文档/三个改动案例.md) 与 [Celery 扩展说明](04_文档/Celery二开说明.md)。
