# -*- coding: utf-8 -*-
"""版本可追溯性测试。

为什么单独一个文件：这三项（版本号、构建标识、响应头）作用是「出问题时能回答
『跑的是哪一版代码』」。它们平时不影响任何业务逻辑，一旦没人测就会悄悄退化回
「代码里写着 1.0.0，但线上到底是哪一次构建谁也说不清」。

覆盖：
1. ``config.APP_VERSION`` 是唯一来源，FastAPI 的 version 必须跟着它走；
2. ``/health`` 里带 app_name / version / build_id；
3. 任意响应都带 ``X-App-Version`` 头（抓一个包就能确认版本）；
4. ``BUILD_ID`` 环境变量优先，未设置时也能退化成 git 提交号或文件指纹，不会为空。
"""

import pytest
from fastapi.testclient import TestClient

import config
import main


@pytest.fixture(scope="module")
def client():
    with TestClient(main.app) as c:
        yield c


class TestVersionSource:
    def test_app_version_is_single_source(self):
        """FastAPI 的 version 必须来自 config，不能各写各的。"""
        assert config.APP_VERSION
        assert main.app.version == config.APP_VERSION

    def test_build_id_never_empty(self):
        """构建标识必须有值：空串等于「查不出来是哪一版」。"""
        assert config.BUILD_ID
        assert config.BUILD_ID != "unknown" or config.APP_VERSION

    def test_env_build_id_wins(self, monkeypatch):
        """CI / 打包注入的 BUILD_ID 优先级最高。"""
        monkeypatch.setenv("BUILD_ID", "ci-build-20261210")
        assert config._detect_build_id() == "ci-build-20261210"


class TestVersionSurfaces:
    def test_health_exposes_version(self, client):
        body = client.get("/health").json()
        data = body["data"]          # /health 统一包一层 {code, message, data}
        assert data["version"] == config.APP_VERSION
        assert data["build_id"] == config.BUILD_ID
        assert data["app_name"] == config.APP_NAME

    def test_every_response_carries_version_header(self, client):
        """挑三个不同类型的响应（业务接口 / 健康检查 / 静态资源）都要带头。"""
        for path in ("/health", "/", "/ui/"):
            resp = client.get(path)
            assert resp.headers.get("X-App-Version") == config.APP_VERSION, path

    def test_openapi_documents_version(self, client):
        """Swagger 上显示的版本也得是真的，方便联调时对版本。"""
        info = client.get("/openapi.json").json()["info"]
        assert info["version"] == config.APP_VERSION
