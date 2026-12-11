"""res_db_upgrade：回退机型 db_project_name + 叶名/adb_port 分离（fb_57c19ed83d40 / t1202）。"""
from __future__ import annotations

from app import db_source
from app.mcp import server
from app.models import Device, ProductType


class _FakePT:
    def __init__(self, db_project_name: str | None):
        self.db_project_name = db_project_name
        self.type_code = "QM10XD"


class _FakeDevice:
    def __init__(
        self,
        ip: str = "10.0.0.9",
        adb_port: int = 5557,
        model_class: str | None = "QM10XD",
        product_type: _FakePT | None = None,
    ):
        self.ip = ip
        self.adb_port = adb_port
        self.model_class = model_class
        self.product_type = product_type


class _FakeSession:
    def __init__(self, device: _FakeDevice | None = None):
        self._device = device

    def get(self, model, key):
        if model is Device or getattr(model, "__name__", None) == "Device":
            return self._device
        if model is ProductType or getattr(model, "__name__", None) == "ProductType":
            if self._device and self._device.model_class == key:
                return self._device.product_type
            return None
        return None

    def close(self) -> None:
        pass


def _stub_pipeline(monkeypatch, calls: dict, *, device: _FakeDevice | None = None):
    """打桩升级链路；记录 find_versions / device_db_version / download_package 入参。"""
    monkeypatch.setattr(server, "require_auth", lambda: object())
    monkeypatch.setattr(server, "SessionLocal", lambda: _FakeSession(device))
    # 候选探测不打真实网络；单测只关心解析优先级
    monkeypatch.setattr(db_source, "url_ok", lambda *a, **k: True)
    # 不用 stub _resolve_addr：走真实现以验证 adb_port 解析
    if device is None:
        # 无 device 时靠 ip/port
        pass

    def _find_versions(project_url, version=None):
        calls.setdefault("find_versions", []).append(
            {"project_url": project_url, "version": version}
        )
        return {
            "selected": 160,
            "version_url": project_url.rstrip("/") + "/160/",
            "strategy": "specified",
        }

    def _device_db_version(ip, port=5555, project=None):
        calls.setdefault("device_db_version", []).append(
            {"ip": ip, "port": port, "project": project}
        )
        return {"ip": ip, "version": 159}

    def _download_package(url, label):
        calls.setdefault("download_package", []).append({"url": url, "label": label})
        return {"package": "/tmp/pkg.tgz", "name": "CURRENT.tar.gz"}

    monkeypatch.setattr(db_source, "find_versions", _find_versions)
    monkeypatch.setattr(db_source, "device_db_version", _device_db_version)
    monkeypatch.setattr(db_source, "list_packages",
                        lambda *a, **k: [{"name": "CURRENT.tar.gz",
                                          "url": "http://x/160/CURRENT.tar.gz"}])
    monkeypatch.setattr(db_source, "download_package", _download_package)
    monkeypatch.setattr(db_source, "extract_and_find_ini",
                        lambda *a, **k: {"extract_dir": "/tmp/ext",
                                         "script_ini": "/tmp/ext/qmimages/script.ini"})
    monkeypatch.setattr(db_source, "upgrade", lambda *a, **k: {"ok": True})
    monkeypatch.setattr(db_source, "discard_work",
                        lambda *a, **k: {"removed": [], "freed_bytes": 0})
    monkeypatch.setattr(db_source, "prune_work_root",
                        lambda *a, **k: {"deleted_count": 0, "freed_bytes": 0})


DB_HTTP = "http://172.16.1.201/SDKbuild/SDKbuild-xos-sdk-DB/10xd_ld/"


def test_fallback_to_product_db_project_name_http(monkeypatch):
    """project_path 空 + device_id + 机型有 HTTP db_project_name → 命中该 project_url。"""
    calls: dict = {}
    pt = _FakePT(DB_HTTP)
    dev = _FakeDevice(adb_port=5557, product_type=pt)
    _stub_pipeline(monkeypatch, calls, device=dev)

    result = server.res_db_upgrade(
        device_id="dev1", project_path="", source="daily")

    assert result.get("error") is None
    assert result["upgrade"] == {"ok": True}
    assert calls["find_versions"][0]["project_url"] == DB_HTTP
    # 叶名，不是整段 URL
    assert calls["device_db_version"][0]["project"] == "10xd_ld"
    assert calls["device_db_version"][1]["project"] == "10xd_ld"
    assert calls["download_package"][0]["label"] == "10xd_ld_160"
    # resolved adb_port
    assert calls["device_db_version"][0]["port"] == 5557
    assert calls["device_db_version"][1]["port"] == 5557


def test_relative_project_path_with_source_overrides_db_project_name(monkeypatch):
    """相对 project_path + 调用方 source → 显式意图优先，不再被机型 db_project_name 覆盖。"""
    calls: dict = {}
    pt = _FakePT(DB_HTTP)
    dev = _FakeDevice(adb_port=5557, product_type=pt)
    _stub_pipeline(monkeypatch, calls, device=dev)

    result = server.res_db_upgrade(
        device_id="dev1", project_path="qm10xd_full", source="daily")

    # 期望值按生效配置派生（测试不写死内网地址）
    expected = db_source.get_sources()["daily"].rstrip("/") + "/qm10xd_full/"
    assert result.get("error") is None
    assert calls["find_versions"][0]["project_url"] == expected
    assert result["resolved_project_url"] == expected
    assert result["fallback_from"] is None
    assert calls["device_db_version"][0]["project"] == "qm10xd_full"


def test_missing_db_project_name_and_empty_path(monkeypatch):
    """机型无 db_project_name 且 path 空 → MISSING_PROJECT。"""
    calls: dict = {}
    pt = _FakePT(None)
    dev = _FakeDevice(product_type=pt)
    _stub_pipeline(monkeypatch, calls, device=dev)

    result = server.res_db_upgrade(device_id="dev1", project_path="", source="daily")

    assert result["error"] == "MISSING_PROJECT"
    assert "find_versions" not in calls


def test_absolute_url_overrides_db_project_name(monkeypatch):
    """project_path 传绝对 URL → 显式覆盖机型 db_project_name。"""
    calls: dict = {}
    pt = _FakePT(DB_HTTP)
    dev = _FakeDevice(adb_port=5557, product_type=pt)
    _stub_pipeline(monkeypatch, calls, device=dev)

    override = "http://172.16.1.201/Daily/XOS/other_proj/"
    result = server.res_db_upgrade(
        device_id="dev1", project_path=override, source="daily")

    assert result.get("error") is None
    assert calls["find_versions"][0]["project_url"] == override
    assert calls["device_db_version"][0]["project"] == "other_proj"
    assert calls["download_package"][0]["label"] == "other_proj_160"


def test_leaf_name_and_resolved_adb_port(monkeypatch):
    """label / device_db_version.project 用叶名；adb_port 来自 _resolve_addr。"""
    calls: dict = {}
    pt = _FakePT(DB_HTTP)
    dev = _FakeDevice(ip="10.1.2.3", adb_port=6666, product_type=pt)
    _stub_pipeline(monkeypatch, calls, device=dev)

    result = server.res_db_upgrade(device_id="dev1")

    assert result.get("error") is None
    for entry in calls["device_db_version"]:
        assert entry["ip"] == "10.1.2.3"
        assert entry["port"] == 6666
        assert entry["project"] == "10xd_ld"
        assert "http" not in (entry["project"] or "")
    assert calls["download_package"][0]["label"] == "10xd_ld_160"


def test_project_leaf_name_helper():
    assert server._project_leaf_name(DB_HTTP) == "10xd_ld"
    assert server._project_leaf_name("XOS_SDK_Daily/10xv_lv") == "10xv_lv"
    assert server._project_leaf_name("") == ""
    assert server._is_absolute_project_path(DB_HTTP) is True
    assert server._is_absolute_project_path(r"\\172.16.1.201\Daily\XOS\esl2") is True
    assert server._is_absolute_project_path("qm10xd_full") is False
