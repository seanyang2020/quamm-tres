"""DB 工程解析一致性、候选回退与错误语义（201 上 nxf7e 反馈）。"""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from app import db_source
from app.domain.catalog import DomainError
from app.mcp import server


# 生产现场样例只作为单测数据；脚本本身不含任何机型/URL 硬编码。
BROKEN = "http://172.16.1.201/versions/nxf7e/nxf7e/"
WORKING = "http://172.16.1.201/nxf7e/nxf7e/"
SRC = "http://172.16.1.201/nxf7e/"


class _FakePT:
    def __init__(self, db_project_name: str | None):
        self.db_project_name = db_project_name
        self.type_code = "nxf7e"


class _FakeDevice:
    ip = "10.0.0.9"
    adb_port = 5557
    model_class = "nxf7e"

    def __init__(self, db_project_name: str | None):
        self.product_type = _FakePT(db_project_name)


class _FakeSession:
    def __init__(self, device):
        self._device = device

    def get(self, model, key):
        from app.models import Device, ProductType

        if model is Device:
            return self._device
        if model is ProductType:
            return self._device.product_type if self._device else None
        return None

    def close(self):
        pass


def _stub_upgrade(monkeypatch, db_project_name: str | None):
    """升级链路全打桩；候选探测由各用例自行 monkeypatch url_ok/url_status。"""
    monkeypatch.setattr(server, "require_auth", lambda: object())
    monkeypatch.setattr(server, "SessionLocal",
                        lambda: _FakeSession(_FakeDevice(db_project_name)))
    monkeypatch.setattr(db_source, "device_db_version",
                        lambda *a, **k: {"version": 1})
    monkeypatch.setattr(db_source, "find_versions",
                        lambda url, version=None: {
                            "selected": 1, "version_url": url.rstrip("/") + "/latest/"})
    monkeypatch.setattr(db_source, "list_packages",
                        lambda *a, **k: [{"name": "CURRENT.tar.gz",
                                          "url": "http://x/1/CURRENT.tar.gz"}])
    monkeypatch.setattr(db_source, "download_package",
                        lambda *a, **k: {"package": "/tmp/pkg.tgz", "name": "CURRENT.tar.gz"})
    monkeypatch.setattr(db_source, "extract_and_find_ini",
                        lambda *a, **k: {"extract_dir": "/tmp/e",
                                         "script_ini": "/tmp/e/script.ini"})
    monkeypatch.setattr(db_source, "upgrade", lambda *a, **k: {"ok": True})
    monkeypatch.setattr(db_source, "discard_work", lambda *a, **k: {"removed": []})
    monkeypatch.setattr(db_source, "prune_work_root",
                        lambda *a, **k: {"deleted_count": 0, "freed_bytes": 0})


@pytest.mark.parametrize(
    "product, source, path, expected_url, origin",
    [
        # a. 绝对 project_path 显式覆盖
        (BROKEN, "daily", WORKING, WORKING, "project_path"),
        # b. source 为 http(s) + 相对 project_path：调用方意图优先于机型配置
        (BROKEN, SRC, "nxf7e", WORKING, "source"),
        # c. project_path 空 → 机型 db_project_name
        (BROKEN, "daily", "", BROKEN, "db_project_name"),
        # d. 无机型配置 → normalize_source(source, project_path)
        (None, "daily", "XOS_SDK_Daily/10xv_lv", None, "source"),
    ],
)
def test_resolve_priority_matrix(product, source, path, expected_url, origin):
    if expected_url is None:
        # 期望值按当前生效配置派生，测试里不再写死内网地址
        expected_url = db_source.get_sources()["daily"].rstrip("/") + "/XOS_SDK_Daily/10xv_lv/"
    resolved = db_source.resolve_db_project(product, source, path)
    assert resolved["project_url"] == expected_url
    assert resolved["origin"] == origin
    assert resolved["candidates"][0]["url"] == expected_url


def test_versions_and_upgrade_resolve_identically(monkeypatch):
    """同一 (source, project_path) 下两个 MCP 工具解析出完全相同的工程 URL。"""
    _stub_upgrade(monkeypatch, BROKEN)
    monkeypatch.setattr(db_source, "url_ok", lambda *a, **k: True)

    upgraded = server.res_db_upgrade(device_id="dev1", source=SRC, project_path="nxf7e")
    versions = server.res_db_versions(source=SRC, project_path="nxf7e")

    assert upgraded.get("error") is None
    assert versions.get("error") is None
    assert upgraded["resolved_project_url"] == WORKING
    assert versions["resolved_project_url"] == upgraded["resolved_project_url"]


def test_fallback_from_broken_product_to_caller_source(monkeypatch):
    """机型 db_project_name 404、调用方 source 200 → 自动切换并标记 fallback。"""
    _stub_upgrade(monkeypatch, BROKEN)
    monkeypatch.setattr(db_source, "url_ok",
                        lambda url, timeout=8: url == WORKING)
    monkeypatch.setattr(db_source, "url_status",
                        lambda url, timeout=8: 200 if url == WORKING else 404)

    # project_path 空 → 机型配置是主候选；调用方只给 source URL 时它作为备选
    result = server.res_db_upgrade(device_id="dev1", source=WORKING, project_path="")

    assert result.get("error") is None
    assert result["resolved_project_url"] == WORKING
    assert result["fallback_from"] == BROKEN
    assert result["fallback_to"] == WORKING
    assert result["candidates"] == [
        {"url": BROKEN, "origin": "db_project_name", "leaf": "nxf7e",
         "reachable": False, "status": 404},
        {"url": WORKING, "origin": "source", "leaf": "nxf7e",
         "reachable": True, "status": 200},
    ]


def test_all_candidates_unreachable_reports_hint(monkeypatch):
    """两个候选都不可达 → SOURCE_UNREACHABLE，message 含双 URL，hint 指向机型配置。"""
    _stub_upgrade(monkeypatch, BROKEN)
    monkeypatch.setattr(db_source, "url_ok", lambda *a, **k: False)
    monkeypatch.setattr(db_source, "url_status", lambda *a, **k: 404)

    result = server.res_db_upgrade(device_id="dev1", source=WORKING, project_path="")

    assert result["error"] == "SOURCE_UNREACHABLE"
    assert BROKEN in result["message"] and WORKING in result["message"]
    assert "HTTP 404" in result["message"]
    assert f"机型 nxf7e 的 db_project_name={BROKEN} 不可达（HTTP 404）" in result["hint"]
    assert "请到 TRES 机型配置修正" in result["hint"]
    assert [c["url"] for c in result["candidates"]] == [BROKEN, WORKING]
    assert result["fallback_from"] is None and result["fallback_to"] is None


def test_source_without_versions_reports_source_unsupported(monkeypatch):
    """显式 source 派生目录找不到版本 → 报「该 source 升级未实现」，不伪装 versions 404。"""
    _stub_upgrade(monkeypatch, None)

    def _no_version(url, version=None):
        raise DomainError("NO_VERSION", f"未找到任何可用版本：{url}")

    monkeypatch.setattr(db_source, "url_ok", lambda *a, **k: True)
    monkeypatch.setattr(db_source, "find_versions", _no_version)

    result = server.res_db_upgrade(ip="10.0.0.9", source=SRC, project_path="nxf7e")
    assert result["error"] == "SOURCE_UNSUPPORTED"
    assert "该 source 升级未实现" in result["message"]


def test_bad_source_spec_is_source_unsupported():
    with pytest.raises(DomainError) as exc:
        db_source.resolve_db_project(None, "not-a-source", "nxf7e")
    assert exc.value.code == "SOURCE_UNSUPPORTED"
    assert "该 source 升级未实现" in exc.value.message


def test_fix_script_suggests_same_named_directory(monkeypatch):
    """数据修正脚本的列表页启发式：找到同级同名可达目录（仅用 nxf7e 作样例）。"""
    path = Path(__file__).resolve().parent.parent / "scripts" / "fix_db_project_names.py"
    spec = importlib.util.spec_from_file_location("fix_db_project_names", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    def _entries(parent):
        names = {
            "http://172.16.1.201/": ["versions", "nxf7e"],
            "http://172.16.1.201/versions/": ["nxf7e"],
            "http://172.16.1.201/versions/nxf7e/": ["nxf7e"],
            "http://172.16.1.201/nxf7e/": ["nxf7e"],
        }.get(parent, [])
        return [{"name": n, "is_dir": True, "href": n + "/"} for n in names]

    monkeypatch.setattr(db_source, "_entries", _entries)
    monkeypatch.setattr(db_source, "url_ok",
                        lambda url, timeout=8: url == WORKING)
    assert module.suggest_candidates(BROKEN) == [WORKING]
