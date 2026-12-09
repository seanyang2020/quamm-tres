"""knock v2：多轮预算、通配、L2 不敲、名单/PENDING 降级、patrol 快路径。"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.constants import DeviceStatus, HealthLevel
from app.domain import device_recovery as rec
from app.domain.probe import ProbeResult, probe_device
from app.runtime_config import set_runtime_value


@pytest.fixture(autouse=True)
def _reset_knock():
    rec.reset_cooldown()
    yield
    rec.reset_cooldown()


def test_knock_probe_budget_stops_new_round(monkeypatch):
    """总预算 45s：模拟耗时后不再开新一轮。"""
    rec.reset_cooldown()
    monkeypatch.setattr(rec, "tcp_open", lambda *a, **k: False)
    sent = []

    def fake_send(host, ports, interval=0.5):
        sent.append(list(ports))

    sleeps = []

    def fake_sleep(s):
        sleeps.append(s)

    # 人为推进「已耗时」：每次 time.time 调用步进，使第 1 轮结束后超过预算
    clock = {"t": 1000.0}

    def fake_time():
        return clock["t"]

    # knock_probe 在每轮开头检查预算；送 knock 后轮询；再 gap
    # 让第 1 轮 wait 结束时 elapsed>=45
    orig_knock = rec.knock_probe

    monkeypatch.setattr(rec, "_send_knock", fake_send)
    monkeypatch.setattr(rec.time, "sleep", fake_sleep)
    monkeypatch.setattr(rec.time, "time", fake_time)

    # 序列：start=1000；send；wait 循环立刻因 deadline；然后 gap 检查
    # 手动：第一轮开始时 elapsed=0；结束后把 clock 拉到 46，第二轮不开
    calls = {"n": 0}

    def send_and_advance(host, ports, interval=0.5):
        sent.append(list(ports))
        calls["n"] += 1
        if calls["n"] >= 1:
            clock["t"] = 1000.0 + 46.0

    monkeypatch.setattr(rec, "_send_knock", send_and_advance)
    out = rec.knock_probe(
        "1.2.3.4", "2223", wait_timeout=5, max_rounds=3,
        use_cooldown=False, total_budget_s=45,
    )
    assert out["rounds_attempted"] == 1
    assert out.get("budget_exhausted") is True
    assert not out["adb_ready"]
    assert len(sent) == 1


def test_wildcard_only_when_allowed(db):
    s = db.session()
    set_runtime_value(s, "pending_auto_recover_enabled", True)
    set_runtime_value(s, "knock_projects", [{"project_name": "*", "eventcode": "2223"}])
    s.commit()

    assert rec.should_knock_for(
        s, source="real", project_name=None, allow_wildcard=True,
    )
    assert not rec.should_knock_for(
        s, source="real", project_name=None, allow_wildcard=False,
    )
    # 有精确名时不命中 *
    assert not rec.should_knock_for(
        s, source="real", project_name="other", allow_wildcard=False,
    )
    s.close()


def test_empty_list_non_pending_no_knock(db):
    s = db.session()
    set_runtime_value(s, "pending_auto_recover_enabled", True)
    set_runtime_value(s, "knock_projects", [])
    s.commit()
    assert not rec.should_knock_for(
        s, source="real", project_name="bm88",
        device_status=DeviceStatus.AVAILABLE, allow_wildcard=False,
    )
    assert rec.should_knock_for(
        s, source="real", project_name="bm88",
        device_status=DeviceStatus.PENDING, allow_wildcard=False,
    )
    s.close()


def test_l2_port_open_skips_knock(db, monkeypatch):
    """端口已监听（unauthorized/L2）不得敲门。"""
    s = db.session()
    set_runtime_value(s, "pending_auto_recover_enabled", True)
    set_runtime_value(s, "knock_projects", [{"project_name": "bm88", "eventcode": "2223"}])
    s.commit()

    knocked = []

    def fake_probe(self, host, port, timeout=5):
        return ProbeResult(level=HealthLevel.L0, error="unauthorized")

    monkeypatch.setattr("app.domain.prober_real.RealXosProber.probe", fake_probe)
    monkeypatch.setattr(rec, "tcp_open", lambda *a, **k: True)  # 端口开
    monkeypatch.setattr(rec, "ping_ok", lambda *a, **k: True)
    monkeypatch.setattr(
        rec, "knock_probe",
        lambda *a, **k: knocked.append(1) or {"adb_ready": False},
    )

    r = probe_device(
        "10.0.0.1", 5555, source="real", session=s,
        project_name="bm88", device_status=DeviceStatus.AVAILABLE,
        use_knock_cooldown=False,
    )
    assert r.level == HealthLevel.L0
    assert knocked == []
    s.close()


def test_patrol_fast_path_does_not_swallow_knock(db, monkeypatch):
    """port_open=False 且可 knock 时必须进入 probe_device（不走合成 L0 快路径）。"""
    from app.domain import patrol as patrol_mod
    from app.models import Device
    from app.utils import new_id, utcnow

    s = db.session()
    set_runtime_value(s, "pending_auto_recover_enabled", True)
    set_runtime_value(s, "knock_projects", [{"project_name": "bm88", "eventcode": "2223"}])
    s.commit()

    did = new_id("d")
    s.add(Device(
        device_id=did,
        display_name="knock-test",
        model_class="QM102V",
        owner="owner@corp.com",
        status=DeviceStatus.PENDING,
        health_level=HealthLevel.L0,
        ip="172.16.60.198",
        adb_port=5555,
        source="real",
        project_name="bm88",
        created_at=utcnow(),
    ))
    s.commit()
    s.close()

    probes = []

    def fake_probe_device(*args, **kwargs):
        probes.append(kwargs)
        return ProbeResult(level=HealthLevel.L0, error="port closed")

    monkeypatch.setattr(patrol_mod, "probe_device", fake_probe_device)
    monkeypatch.setattr(patrol_mod, "tcp_port_open", lambda *a, **k: False)

    session = db.session()
    patrol_mod.run_patrol_round(session, device_ids=[did])
    session.close()

    assert len(probes) == 1
    assert probes[0].get("project_name") == "bm88"


def test_exact_project_preferred_over_star(db):
    s = db.session()
    set_runtime_value(s, "knock_projects", [
        {"project_name": "*", "eventcode": "2223"},
        {"project_name": "bm88", "eventcode": "3223"},
    ])
    s.commit()
    cfg = rec.resolve_knock_cfg(s, "bm88", allow_wildcard=True)
    assert cfg["eventcode"] == "3223"
    cfg2 = rec.resolve_knock_cfg(s, None, allow_wildcard=True)
    assert cfg2["eventcode"] == "2223"
    cfg3 = rec.resolve_knock_cfg(s, None, allow_wildcard=False)
    assert cfg3 is None
    s.close()


def test_knock_projects_validation(db):
    from app.runtime_config import validate_runtime_value

    ok, err = validate_runtime_value("knock_projects", [{"project_name": "a"}])
    assert err is None and ok == [{"match": "project", "project_name": "a"}]
    _, err = validate_runtime_value("knock_projects", [
        {"project_name": "*"}, {"project_name": "*"},
    ])
    assert err and ("any" in err or "*" in err)
    _, err = validate_runtime_value("knock_projects", [{"project_name": "a", "wait_timeout": 99}])
    assert err
    # type 与 project 同名不冲突；显式 match=any
    ok2, err2 = validate_runtime_value("knock_projects", [
        {"match": "type", "device_type": "a"},
        {"match": "project", "project_name": "a"},
        {"match": "any"},
    ])
    assert err2 is None and len(ok2) == 3
    assert ok2[2]["match"] == "any"


def test_probe_device_knocks_when_port_closed(db, monkeypatch):
    s = db.session()
    set_runtime_value(s, "pending_auto_recover_enabled", True)
    set_runtime_value(s, "knock_projects", [{"project_name": "bm88", "eventcode": "2223"}])
    set_runtime_value(s, "pending_knock_timeout", 5)
    s.commit()

    states = {"n": 0}

    def fake_probe(self, host, port, timeout=5):
        states["n"] += 1
        if states["n"] == 1:
            return ProbeResult(level=HealthLevel.L0, error="closed")
        return ProbeResult(level=HealthLevel.L3, mac="aa:bb:cc:dd:ee:ff", sn="SN1", model="M")

    tcp_calls = {"n": 0}

    def fake_tcp(host, port, timeout=1.0):
        tcp_calls["n"] += 1
        # probe_device 门禁：未敲前 False；knock_probe 内部轮询 True
        return tcp_calls["n"] > 2

    monkeypatch.setattr("app.domain.prober_real.RealXosProber.probe", fake_probe)
    monkeypatch.setattr(rec, "tcp_open", fake_tcp)
    monkeypatch.setattr(rec, "ping_ok", lambda *a, **k: True)
    monkeypatch.setattr(rec, "_send_knock", lambda *a, **k: None)
    monkeypatch.setattr(rec.time, "sleep", lambda *a, **k: None)

    r = probe_device(
        "10.0.0.2", 5555, source="real", session=s,
        project_name="bm88", use_knock_cooldown=False,
    )
    assert r.reachable_l3
    assert (r.extra or {}).get("knock", {}).get("adb_ready")
    s.close()
