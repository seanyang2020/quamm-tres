"""R9：knock 名单按设备类型匹配 + 校验兼容。"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.constants import DeviceStatus, HealthLevel
from app.domain import device_recovery as rec
from app.domain.probe import ProbeResult, probe_device
from app.runtime_config import set_runtime_value, validate_runtime_value


@pytest.fixture(autouse=True)
def _reset_knock():
    rec.reset_cooldown()
    yield
    rec.reset_cooldown()


def test_legacy_config_compat_no_match_field(db):
    """老数据无 match 字段：按 project 解释，不报错不丢配置。"""
    ok, err = validate_runtime_value(
        "knock_projects",
        [{"project_name": "bm88", "eventcode": "2223"}],
    )
    assert err is None
    assert ok == [{"match": "project", "project_name": "bm88", "eventcode": "2223"}]

    ok2, err2 = validate_runtime_value(
        "knock_projects",
        [{"project_name": "*", "eventcode": "3223", "wait_timeout": 8}],
    )
    assert err2 is None
    assert ok2 == [{"match": "any", "eventcode": "3223", "wait_timeout": 8}]

    s = db.session()
    set_runtime_value(s, "pending_auto_recover_enabled", True)
    # 直接写入老 JSON（模拟未重新保存的 KV）
    from app.models import Setting
    from app.utils import utcnow
    import json

    row = s.get(Setting, "knock_projects")
    payload = json.dumps(
        [{"project_name": "legacy_proj", "eventcode": "2223"}],
        ensure_ascii=False,
    )
    if row is None:
        s.add(Setting(key="knock_projects", value=payload, updated_at=utcnow()))
    else:
        row.value = payload
        row.updated_at = utcnow()
    s.commit()

    assert rec.should_knock_for(
        s, source="real", project_name="legacy_proj", allow_wildcard=False,
    )
    cfg = rec.resolve_knock_cfg(s, "legacy_proj")
    assert cfg["eventcode"] == "2223"
    assert cfg["match"] == "project"
    s.close()


def test_type_preferred_over_project(db):
    s = db.session()
    set_runtime_value(s, "pending_auto_recover_enabled", True)
    set_runtime_value(s, "knock_projects", [
        {"match": "project", "project_name": "bm88", "eventcode": "2223"},
        {"match": "type", "device_type": "wx01", "eventcode": "3333"},
    ])
    s.commit()

    cfg = rec.resolve_knock_cfg(
        s, "bm88", device_type="wx01", allow_wildcard=False,
    )
    assert cfg["eventcode"] == "3333"
    assert cfg["match"] == "type"

    cfg_proj = rec.resolve_knock_cfg(
        s, "bm88", device_type="other", allow_wildcard=False,
    )
    assert cfg_proj["eventcode"] == "2223"
    assert cfg_proj["match"] == "project"
    s.close()


def test_any_only_when_allow_wildcard(db):
    s = db.session()
    set_runtime_value(s, "pending_auto_recover_enabled", True)
    set_runtime_value(s, "knock_projects", [
        {"match": "any", "eventcode": "2223"},
    ])
    s.commit()

    assert rec.should_knock_for(
        s, source="real", project_name=None, device_type=None, allow_wildcard=True,
    )
    assert not rec.should_knock_for(
        s, source="real", project_name=None, device_type=None, allow_wildcard=False,
    )
    # 有 type/project 未命中时，无 allow_wildcard 不得用 any
    assert not rec.should_knock_for(
        s, source="real", project_name="x", device_type="y", allow_wildcard=False,
    )
    s.close()


def test_same_name_type_and_project_not_conflict():
    ok, err = validate_runtime_value("knock_projects", [
        {"match": "type", "device_type": "bm88", "eventcode": "1111"},
        {"match": "project", "project_name": "bm88", "eventcode": "2222"},
    ])
    assert err is None
    assert len(ok) == 2
    assert {(e["match"], e.get("device_type") or e.get("project_name")) for e in ok} == {
        ("type", "bm88"), ("project", "bm88"),
    }


def test_reject_duplicate_and_illegal():
    _, err = validate_runtime_value("knock_projects", [
        {"match": "type", "device_type": "wx01"},
        {"match": "type", "device_type": "wx01"},
    ])
    assert err and "重复" in err

    _, err = validate_runtime_value("knock_projects", [
        {"match": "any"}, {"match": "any"},
    ])
    assert err and "any" in err

    _, err = validate_runtime_value("knock_projects", [
        {"match": "type", "device_type": ""},
    ])
    assert err and "device_type" in err

    _, err = validate_runtime_value("knock_projects", [
        {"match": "any", "project_name": "x"},
    ])
    assert err and "any" in err

    _, err = validate_runtime_value("knock_projects", [
        {"match": "type", "device_type": "wx01", "project_name": "nope"},
    ])
    assert err and "project_name" in err

    _, err = validate_runtime_value("knock_projects", [
        {"match": "weird", "project_name": "a"},
    ])
    assert err and "match" in err


def test_should_knock_extracts_device_type(db):
    s = db.session()
    set_runtime_value(s, "pending_auto_recover_enabled", True)
    set_runtime_value(s, "knock_projects", [
        {"match": "type", "device_type": "moto_ld", "eventcode": "2223"},
    ])
    s.commit()

    # product_type 关系对象
    device = SimpleNamespace(
        source="real",
        project_name="other_proj",
        status=DeviceStatus.AVAILABLE,
        product_type=SimpleNamespace(type_code="moto_ld"),
        device_type=None,
        model_class=None,
    )
    assert rec.should_knock_for(s, device, allow_wildcard=False)

    # 回退 device_type 字段
    device2 = SimpleNamespace(
        source="real",
        project_name=None,
        status=DeviceStatus.AVAILABLE,
        product_type=None,
        device_type="moto_ld",
        model_class=None,
    )
    assert rec.should_knock_for(s, device2, allow_wildcard=False)

    # 回退 model_class
    device3 = SimpleNamespace(
        source="real",
        project_name=None,
        status=DeviceStatus.AVAILABLE,
        product_type=None,
        device_type=None,
        model_class="moto_ld",
    )
    assert rec.should_knock_for(s, device3, allow_wildcard=False)
    s.close()


def test_probe_type_hit_knocks_then_reprobe(db, monkeypatch):
    """ping 通 + adb 关 + 命中 type → knock → adb 就绪（重探 knock=False）。"""
    s = db.session()
    set_runtime_value(s, "pending_auto_recover_enabled", True)
    set_runtime_value(s, "knock_projects", [
        {"match": "type", "device_type": "wx01", "eventcode": "2223"},
        {"match": "project", "project_name": "bm88", "eventcode": "9999"},
    ])
    set_runtime_value(s, "pending_knock_timeout", 5)
    s.commit()

    states = {"n": 0}
    knock_codes = []

    def fake_probe(self, host, port, timeout=5):
        states["n"] += 1
        if states["n"] == 1:
            return ProbeResult(level=HealthLevel.L0, error="closed")
        return ProbeResult(level=HealthLevel.L3, mac="aa:bb:cc:dd:ee:ff", sn="SN1", model="M")

    tcp_calls = {"n": 0}

    def fake_tcp(host, port, timeout=1.0):
        tcp_calls["n"] += 1
        return tcp_calls["n"] > 2

    orig_knock = rec.knock_probe

    def wrap_knock(host, eventcode, **kwargs):
        knock_codes.append(eventcode)
        return orig_knock(host, eventcode, **kwargs)

    monkeypatch.setattr("app.domain.prober_real.RealXosProber.probe", fake_probe)
    monkeypatch.setattr(rec, "tcp_open", fake_tcp)
    monkeypatch.setattr(rec, "ping_ok", lambda *a, **k: True)
    monkeypatch.setattr(rec, "_send_knock", lambda *a, **k: None)
    monkeypatch.setattr(rec.time, "sleep", lambda *a, **k: None)
    monkeypatch.setattr(rec, "knock_probe", wrap_knock)

    r = probe_device(
        "10.0.0.3", 5555, source="real", session=s,
        project_name="bm88", device_type="wx01",
        use_knock_cooldown=False,
    )
    assert r.reachable_l3
    assert knock_codes == ["2223"]  # type 优先，非 project 的 9999
    assert (r.extra or {}).get("knock", {}).get("adb_ready")
    s.close()


def test_probe_no_match_no_knock(db, monkeypatch):
    s = db.session()
    set_runtime_value(s, "pending_auto_recover_enabled", True)
    set_runtime_value(s, "knock_projects", [
        {"match": "type", "device_type": "wx01", "eventcode": "2223"},
    ])
    s.commit()

    knocked = []
    monkeypatch.setattr(
        "app.domain.prober_real.RealXosProber.probe",
        lambda self, host, port, timeout=5: ProbeResult(level=HealthLevel.L0, error="closed"),
    )
    monkeypatch.setattr(rec, "tcp_open", lambda *a, **k: False)
    monkeypatch.setattr(rec, "ping_ok", lambda *a, **k: True)
    monkeypatch.setattr(
        rec, "knock_probe",
        lambda *a, **k: knocked.append(1) or {"adb_ready": False},
    )

    r = probe_device(
        "10.0.0.4", 5555, source="real", session=s,
        project_name="bm88", device_type="other",
        use_knock_cooldown=False,
    )
    assert r.level == HealthLevel.L0
    assert knocked == []
    s.close()


def test_mock_source_never_knocks(db, monkeypatch):
    s = db.session()
    set_runtime_value(s, "pending_auto_recover_enabled", True)
    set_runtime_value(s, "knock_projects", [
        {"match": "type", "device_type": "wx01", "eventcode": "2223"},
    ])
    s.commit()

    knocked = []
    monkeypatch.setattr(
        "app.domain.probe.MockProber.probe",
        lambda self, host, port, timeout=5: ProbeResult(level=HealthLevel.L0, error="closed"),
    )
    monkeypatch.setattr(rec, "tcp_open", lambda *a, **k: False)
    monkeypatch.setattr(rec, "ping_ok", lambda *a, **k: True)
    monkeypatch.setattr(
        rec, "knock_probe",
        lambda *a, **k: knocked.append(1) or {"adb_ready": False},
    )

    r = probe_device(
        "10.0.0.5", 5555, source="mock", session=s,
        project_name="bm88", device_type="wx01",
        use_knock_cooldown=False,
    )
    assert knocked == []
    assert (r.extra or {}).get("knock") is None
    s.close()


def test_missing_device_type_degrades_to_project(db):
    s = db.session()
    set_runtime_value(s, "pending_auto_recover_enabled", True)
    set_runtime_value(s, "knock_projects", [
        {"match": "type", "device_type": "wx01", "eventcode": "1111"},
        {"match": "project", "project_name": "bm88", "eventcode": "2223"},
    ])
    s.commit()
    cfg = rec.resolve_knock_cfg(s, "bm88")  # 无 device_type
    assert cfg["eventcode"] == "2223"
    assert cfg["match"] == "project"
    s.close()
