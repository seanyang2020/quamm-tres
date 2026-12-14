"""1.2.21：电源通道 channel_health —— 停更 ≠ 离线。"""
from __future__ import annotations

from datetime import timedelta

import pytest

from app.constants import DeviceStatus, HealthLevel
from app.domain import powerres, powerres_lease, wirelog
from app.domain.catalog import DomainError
from app.migrations import migrate
from app.models import Device, PowerResInventory
from app import serial_tcp
from app.utils import utcnow


@pytest.fixture
def session(db):
    s = db.session()
    migrate(s)
    yield s
    s.close()


def _add_device(session, device_id: str = "dev_ch") -> Device:
    now = utcnow()
    d = Device(
        device_id=device_id,
        display_name=device_id,
        model_class=None,
        status=DeviceStatus.AVAILABLE,
        health_level=HealthLevel.L3,
        owner="t",
        source="mock",
        ip="10.0.0.71",
        adb_port=5555,
        created_at=now,
        last_seen_at=now,
    )
    session.add(d)
    session.flush()
    return d


def _ok_result(tail: str = "A00201A3"):
    return serial_tcp.ActionResult(
        ok=True, transport="tcp", target="tcp://x",
        steps=[], response_tail=tail, duration_ms=1,
    )


def _fail_result():
    return serial_tcp.ActionResult(
        ok=False, transport="tcp", target="tcp://x",
        steps=[], response_tail="", duration_ms=1,
        error_code="SERIAL_TIMEOUT", error="timeout",
    )


def test_stale_under_hard_allows_bind_with_state_stale(session):
    """停更未超硬阈值 → 允许 bind，回执 state_stale=true。"""
    node = wirelog.provision_host(session, display_name="ch-bind", operator="t")
    nid = node["node_id"]
    _add_device(session)
    powerres.sync_inventory(session, nid, [{
        "id": "relay1",
        "channels": [{
            "ch": 4, "endpoint": "tcp://127.0.0.1:9904", "state": "on",
        }],
    }])
    soft, hard = powerres.channel_thresholds()
    inv = session.query(PowerResInventory).filter_by(
        node_id=nid, power_dev="relay1", channel=4).one()
    # 现场常见：停更约 5 分钟，仍远低于 hard（默认 ~660s）
    age = min(300, hard - 10)
    assert age > soft
    inv.updated_at = utcnow() - timedelta(seconds=age)
    session.commit()

    row = powerres.list_inventory(session, nid)[0]
    assert row["channel_health"] == "stale_unknown"
    assert row["online"] is True
    assert row["disabled_reason"] is None
    assert row["state_age_s"] >= age - 1

    out = powerres.bind(
        session, nid, "relay1", 4, "tcp://127.0.0.1:9904",
        device_id="dev_ch",
    )
    assert out["state_stale"] is True
    assert out["channel_health"] == "stale_unknown"
    assert out["state_age_s"] is not None and out["state_age_s"] >= age - 1


def test_hub_state_offline_still_rejects_bind(session):
    """明确 state=offline → 仍拒绝，错误码保持 POWERRES_BIND_CHANNEL_OFFLINE。"""
    node = wirelog.provision_host(session, display_name="ch-off", operator="t")
    nid = node["node_id"]
    _add_device(session)
    powerres.sync_inventory(session, nid, [{
        "id": "relay1",
        "channels": [{
            "ch": 1, "endpoint": "tcp://127.0.0.1:9901", "state": "on",
        }],
    }])
    inv = session.query(PowerResInventory).filter_by(
        node_id=nid, power_dev="relay1", channel=1).one()
    inv.state = "offline"
    inv.updated_at = utcnow()
    session.commit()

    with pytest.raises(DomainError) as ei:
        powerres.bind(
            session, nid, "relay1", 1, "tcp://127.0.0.1:9901",
            device_id="dev_ch",
        )
    assert ei.value.code == "POWERRES_BIND_CHANNEL_OFFLINE"
    assert "hub 报离线" in ei.value.message


def test_stale_action_probe_ok_updates_and_allows(session, monkeypatch):
    """停更 + status 有回包 → 动作放行且刷新 updated_at。"""
    node = wirelog.provision_host(session, display_name="ch-probe-ok", operator="t")
    nid = node["node_id"]
    _add_device(session)
    powerres.sync_inventory(session, nid, [{
        "id": "relay1",
        "channels": [{
            "ch": 2, "endpoint": "tcp://127.0.0.1:9902", "state": "on",
        }],
    }])
    powerres.bind(
        session, nid, "relay1", 2, "tcp://127.0.0.1:9902", device_id="dev_ch",
    )
    powerres_lease.acquire(session, nid, "relay1", 2, "web:a@x")

    inv = session.query(PowerResInventory).filter_by(
        node_id=nid, power_dev="relay1", channel=2).one()
    inv.updated_at = utcnow() - timedelta(
        seconds=powerres.power_state_stale_ttl_s() + 30)
    session.commit()
    old_at = inv.updated_at

    calls = {"n": 0}

    def _exec(*a, **k):
        calls["n"] += 1
        return _ok_result("A00201A3")

    monkeypatch.setattr(serial_tcp, "execute_steps", _exec)
    monkeypatch.setattr(serial_tcp, "acquire_wait", lambda *a, **k: None)
    monkeypatch.setattr(serial_tcp, "release", lambda *a, **k: None)

    out = powerres.channel_action(
        session, nid, "relay1", 2, "power_on", by="web:a@x")
    assert out["result"] == "ok"
    assert calls["n"] >= 2  # probe + action
    session.refresh(inv)
    assert inv.updated_at > old_at
    assert inv.state == "on"


def test_stale_action_probe_fail_unreachable(session, monkeypatch):
    """停更 + 无回包（SERIAL_TIMEOUT）→ POWERRES_CHANNEL_NO_REPLY（1.2.22 细分）。"""
    node = wirelog.provision_host(session, display_name="ch-probe-fail", operator="t")
    nid = node["node_id"]
    _add_device(session)
    powerres.sync_inventory(session, nid, [{
        "id": "relay1",
        "channels": [{
            "ch": 2, "endpoint": "tcp://127.0.0.1:9902", "state": "on",
        }],
    }])
    powerres.bind(
        session, nid, "relay1", 2, "tcp://127.0.0.1:9902", device_id="dev_ch",
    )

    inv = session.query(PowerResInventory).filter_by(
        node_id=nid, power_dev="relay1", channel=2).one()
    inv.updated_at = utcnow() - timedelta(
        seconds=powerres.power_state_stale_ttl_s() + 30)
    session.commit()

    monkeypatch.setattr(
        serial_tcp, "execute_steps", lambda *a, **k: _fail_result())

    with pytest.raises(DomainError) as ei:
        powerres.channel_action(
            session, nid, "relay1", 2, "power_on", by="web:a@x")
    assert ei.value.code == "POWERRES_CHANNEL_NO_REPLY"
    assert "无回包" in ei.value.message


def test_channel_thresholds_prefer_hub_cadence():
    soft, hard = powerres.channel_thresholds({
        "heartbeat_s": 30,
        "full_reconcile_sec": 600,
    })
    assert soft == 90
    assert hard == max(600 + 60, 90 + 60) == 660

    soft2, hard2 = powerres.channel_thresholds({
        "heartbeat_s": 10,
        "full_reconcile_sec": 120,
    })
    assert soft2 == 90  # max(30, 90)
    assert hard2 == max(120 + 20, 90 + 60) == 150
