"""1.2.5 第三批：版本号契约 —— code/文件一致性、逐级降级、/api/version 不 500。"""
from __future__ import annotations

from pathlib import Path

from starlette.testclient import TestClient

from app import _version, constants


def _missing_file(monkeypatch) -> None:
    """把 VERSION 指向不存在的路径；不依赖真实文件布局。"""
    monkeypatch.setattr(constants, "_VERSION_FILE", Path("/nonexistent/quamm-tres/VERSION"))


def test_code_version_matches_version_file():
    """app/_version.py 与仓库根 VERSION 必须一致，防止两边漂移。"""
    import app

    root_version = (Path(app.__file__).resolve().parent.parent / "VERSION").read_text(
        encoding="utf-8"
    ).strip()
    assert _version.__version__.strip() == root_version


def test_version_file_missing_falls_back_to_code(monkeypatch):
    _missing_file(monkeypatch)
    assert constants.get_version() == _version.__version__
    info = constants.version_info()
    assert info["version_source"] == "code"
    assert set(info) == {"version", "name", "stage", "version_source"}


def test_code_missing_uses_version_file(monkeypatch, tmp_path):
    version_file = tmp_path / "VERSION"
    version_file.write_text("1.2.4\n", encoding="utf-8")
    monkeypatch.setattr(constants, "_VERSION_FILE", version_file)
    monkeypatch.setattr(_version, "__version__", "")
    info = constants.version_info()
    assert info["version"] == "1.2.4"
    assert info["version_source"] == "file"


def test_both_missing_returns_unknown_without_raise(monkeypatch):
    _missing_file(monkeypatch)
    monkeypatch.setattr(_version, "__version__", "")
    assert constants.get_version() == "unknown"
    assert constants.version_info()["version_source"] == "unknown"


def test_api_version_stays_200_when_version_file_missing(monkeypatch, db):
    _missing_file(monkeypatch)
    from app.main import app

    with TestClient(app) as client:
        resp = client.get("/api/version")
    assert resp.status_code == 200
    data = resp.json()
    assert data["version"] == _version.__version__
    assert data["version_source"] == "code"
