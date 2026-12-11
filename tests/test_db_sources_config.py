"""1.2.5 第三批：DB 源配置分层 —— env > 文件 > 旧变量 > 无默认地址。

全部 tmp_path + monkeypatch，不联网、不依赖内网 IP。
"""
from __future__ import annotations

import pytest
from starlette.testclient import TestClient

from app import db_source
from app.domain.catalog import DomainError


@pytest.fixture(autouse=True)
def _isolated_sources(monkeypatch, tmp_path):
    """覆盖 conftest 的中性源：本模块默认「没有任何地址配置」。"""
    from app.config import settings

    for key in ("RES_DB_SOURCES", "RES_DB_SOURCES_FILE", "RES_XOS_BASE_URL"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(settings, "db_sources", "")
    monkeypatch.setattr(settings, "db_sources_file", str(tmp_path / "absent.toml"))
    monkeypatch.setattr(settings, "xos_base_url", "")
    db_source.clear_sources_cache()
    yield
    db_source.clear_sources_cache()


def test_env_overrides_file_and_old_var(monkeypatch, tmp_path):
    cfg = tmp_path / "db_sources.toml"
    cfg.write_text(
        'base = "http://file.test/Daily/XOS"\n'
        "[sources]\n"
        'daily = "http://file.test/Daily/XOS/"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("RES_DB_SOURCES", "daily=http://env.test/a/;release=http://env.test/b/")
    monkeypatch.setenv("RES_DB_SOURCES_FILE", str(cfg))
    monkeypatch.setenv("RES_XOS_BASE_URL", "http://old.test/Daily/XOS")
    assert db_source.get_sources() == {
        "daily": "http://env.test/a/",
        "release": "http://env.test/b/",
    }


def test_file_overrides_old_var(monkeypatch, tmp_path):
    cfg = tmp_path / "db_sources.toml"
    cfg.write_text(
        'base = "http://file.test/Daily/XOS"\n'
        "[sources]\n"
        'daily = "http://file.test/Daily/XOS/"\n'
        'release = "http://file.test/release/XOS/"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("RES_DB_SOURCES_FILE", str(cfg))
    monkeypatch.setenv("RES_XOS_BASE_URL", "http://old.test/Daily/XOS")
    assert db_source.get_sources()["release"] == "http://file.test/release/XOS/"
    info = db_source.get_sources_info()
    assert info["aliases"] == ["daily", "release"]
    assert info["base"] == "http://file.test/Daily/XOS"


def test_old_var_creates_daily_source(monkeypatch):
    monkeypatch.setenv("RES_XOS_BASE_URL", "http://old.test/Daily/XOS")
    assert db_source.get_sources() == {"daily": "http://old.test/Daily/XOS/"}


def test_all_missing_raises_db_root_not_configured():
    with pytest.raises(DomainError) as ei:
        db_source.normalize_source("daily")
    assert ei.value.code == "DB_ROOT_NOT_CONFIGURED"
    assert "RES_DB_SOURCES" in ei.value.detail["hint"]
    assert db_source.get_sources_info()["configured"] is False
    with pytest.raises(DomainError):
        db_source.normalize_project_spec("esl2")


def test_health_marks_db_sources_not_configured(db):
    from app.main import app

    with TestClient(app) as client:
        resp = client.get("/api/health")
    assert resp.status_code == 200
    data = resp.json()["db_sources"]
    assert data["configured"] is False
    assert data["aliases"] == []


def test_invalid_toml_reports_field(monkeypatch, tmp_path):
    cfg = tmp_path / "bad.toml"
    cfg.write_text(
        '[sources]\ndaily = "http://a.test/"\ndaily = "http://b.test/"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("RES_DB_SOURCES_FILE", str(cfg))
    with pytest.raises(DomainError) as ei:
        db_source.validate_sources_config()
    assert ei.value.code == "DB_SOURCES_CONFIG_INVALID"
    assert ei.value.detail["field"] == "RES_DB_SOURCES_FILE"


def test_duplicate_env_alias_reports_field(monkeypatch):
    monkeypatch.setenv("RES_DB_SOURCES", "daily=http://a.test/;daily=http://b.test/")
    with pytest.raises(DomainError) as ei:
        db_source.validate_sources_config()
    assert ei.value.code == "DB_SOURCES_CONFIG_INVALID"
    assert ei.value.detail["field"] == "RES_DB_SOURCES"


def test_default_package_pattern_accepts_tgz_and_tar_gz():
    from app.config import settings

    assert settings.db_package_pattern == r"CURRENT.*\.(tar\.gz|tgz)$"
    pattern = db_source._package_re()
    assert pattern.search("CURRENT_esl2_100.tgz")
    assert pattern.search("CURRENT_esl2_100.tar.gz")
    assert not pattern.search("README.tgz")
