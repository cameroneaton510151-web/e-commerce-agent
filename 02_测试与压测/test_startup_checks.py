# -*- coding: utf-8 -*-
"""启动自检测试。

为什么值得单独测：自检的价值全在「配错的那一刻就炸」，而它的失败模式恰恰是
「判断写错了但没人发现」——配置正确时它静默通过，配置错误时又只有出问题才知道。
所以这里把每种配置组合都钉一遍，包括：
* 开了鉴权却没密钥 → 必须抛 StartupError（服务宁可不启动，也不能带假安全跑）；
* 各类降级组合（鉴权关闭、弱密钥、演示登录开放、重放防护关闭、solo 池）
  → 必须给出可检索的告警文案；
* 自检本身对「可运行配置」不能误报成致命错误。
"""

import pytest
from fastapi.testclient import TestClient

import config
import main
import startup_checks
from startup_checks import StartupError


@pytest.fixture
def auth_on(monkeypatch):
    """鉴权开启 + 一个强度足够的密钥。"""
    monkeypatch.setattr(config, "AUTH_ENABLED", True, raising=False)
    monkeypatch.setattr(config, "AUTH_SECRETS", ["x" * 40], raising=False)
    monkeypatch.setattr(config, "AUTH_SECRET", "x" * 40, raising=False)
    monkeypatch.setattr(config, "AUTH_REPLAY_PROTECTION", True, raising=False)
    monkeypatch.setattr(config, "AUTH_DEMO_LOGIN_ENABLED", False, raising=False)
    monkeypatch.setattr(config, "AUTH_COOKIE_SECURE", True, raising=False)
    return config


class TestFatalConfig:
    def test_auth_on_without_secret_blocks_startup(self, monkeypatch):
        monkeypatch.setattr(config, "AUTH_ENABLED", True, raising=False)
        monkeypatch.setattr(config, "AUTH_SECRETS", [], raising=False)
        monkeypatch.setattr(config, "AUTH_SECRET", "", raising=False)
        with pytest.raises(StartupError) as ei:
            startup_checks.check_auth_config()
        msg = str(ei.value)
        # 报错必须直接告诉用户怎么修，否则只是把 500 换成了启动失败
        assert "AUTH_SECRET" in msg and "AUTH_ENABLED" in msg

    def test_missing_secret_makes_app_refuse_to_start(self, monkeypatch):
        """自检接进 lifespan 之后，启动过程本身就应当失败。"""
        monkeypatch.setattr(config, "AUTH_ENABLED", True, raising=False)
        monkeypatch.setattr(config, "AUTH_SECRETS", [], raising=False)
        monkeypatch.setattr(config, "AUTH_SECRET", "", raising=False)
        with pytest.raises(Exception) as ei:
            with TestClient(main.app):
                pass
        assert "AUTH_SECRET" in str(ei.value)


class TestWarnings:
    def test_auth_off_warns_about_missing_boundary(self, monkeypatch):
        monkeypatch.setattr(config, "AUTH_ENABLED", False, raising=False)
        warnings = startup_checks.check_auth_config()
        assert any("鉴权未开启" in w for w in warnings)
        # 关鉴权时 BFF 开着等于白开，必须点出来
        assert any("AUTH_BFF_ENABLED" in w for w in warnings)

    def test_healthy_config_has_no_auth_warnings(self, auth_on):
        """配置齐全时不能乱告警，否则告警会被无视。"""
        assert startup_checks.check_auth_config() == []

    def test_weak_secret_warns_but_runs(self, auth_on, monkeypatch):
        monkeypatch.setattr(config, "AUTH_SECRETS", ["short"], raising=False)
        warnings = startup_checks.check_auth_config()
        assert any("长度不足" in w for w in warnings)

    def test_rotation_warns(self, auth_on, monkeypatch):
        monkeypatch.setattr(config, "AUTH_SECRETS", ["y" * 40, "x" * 40], raising=False)
        warnings = startup_checks.check_auth_config()
        assert any("轮换" in w for w in warnings)

    def test_demo_login_warns(self, auth_on, monkeypatch):
        monkeypatch.setattr(config, "AUTH_DEMO_LOGIN_ENABLED", True, raising=False)
        warnings = startup_checks.check_auth_config()
        assert any("demo-login" in w for w in warnings)

    def test_insecure_cookie_warns(self, auth_on, monkeypatch):
        monkeypatch.setattr(config, "AUTH_COOKIE_SECURE", False, raising=False)
        warnings = startup_checks.check_auth_config()
        assert any("AUTH_COOKIE_SECURE" in w for w in warnings)

    def test_replay_off_warns(self, auth_on, monkeypatch):
        monkeypatch.setattr(config, "AUTH_REPLAY_PROTECTION", False, raising=False)
        warnings = startup_checks.check_auth_config()
        assert any("重放" in w for w in warnings)


class TestWorkerPool:
    def test_solo_pool_warns_time_limit_useless(self):
        warnings = startup_checks.check_worker_pool(
            pool="solo", time_limit=60, soft_time_limit=50)
        assert any("不生效" in w for w in warnings)

    def test_solo_pool_always_warns_serial_execution(self):
        warnings = startup_checks.check_worker_pool(pool="solo")
        assert any("串行" in w or "只处理一个任务" in w for w in warnings)

    def test_prefork_pool_quiet(self):
        """Linux prefork 下 time_limit 真生效，不该再告警。"""
        assert startup_checks.check_worker_pool(
            pool="prefork", time_limit=60, soft_time_limit=50) == []


class TestPaths:
    def test_missing_dir_warns(self, monkeypatch, tmp_path):
        monkeypatch.setattr(config, "LOG_DIR", str(tmp_path / "nope" / "logs"), raising=False)
        warnings = startup_checks.check_paths()
        assert any("不存在" in w for w in warnings)

    def test_existing_dir_quiet(self, monkeypatch, tmp_path):
        monkeypatch.setattr(config, "LOG_DIR", str(tmp_path), raising=False)
        monkeypatch.setattr(config, "SCAN_STATE_DIR", str(tmp_path), raising=False)
        assert startup_checks.check_paths() == []


class TestAggregate:
    def test_run_startup_checks_collects_all(self, monkeypatch, tmp_path):
        monkeypatch.setattr(config, "AUTH_ENABLED", False, raising=False)
        monkeypatch.setattr(config, "LOG_DIR", str(tmp_path), raising=False)
        monkeypatch.setattr(config, "SCAN_STATE_DIR", str(tmp_path), raising=False)
        warnings = startup_checks.run_startup_checks(["额外告警"])
        assert any("鉴权未开启" in w for w in warnings)
        assert "额外告警" in warnings
