"""1.2.22：channel_health 第五态 hub_absent（USB 掉线 / 端口不存在）。"""
from __future__ import annotations

import json
from datetime import timedelta

import pytest
from sqlalchemy import inspect, text

from app.constants import DeviceStatus, HealthLevel
from app.domain import powerres, powerres_lease, wirelog
from app.domain.catalog import DomainError
from app.migrations import migrate
from app.models import Device, PowerResChangeLog, PowerResInventory
from app import serial_tcp
from app.utils import utcnow


@pytest.fixture
def session(db):
    s = db.session()
    migrate(s)
    yield s
    s.close()


def _add_device(session, device_id: str = "dev_abs") -> Device:
    now = utcnow()
    d = Device(
        device_id=device_id,
        display_name=device_id,
        model_class=None,
        status=DeviceStatus.AVAILABLE,
        health_level=HealthLevel.L3,
        owner="t",
        source="mock",
        ip="10.0.0.72",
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


def _fail_result(*, error_code: str = "SERIAL_TIMEOUT", error: str = "timeout"):
    return serial_tcp.ActionResult(
        ok=False, transport="tcp", target="tcp://x",
        steps=[], response_tail="", duration_ms=1,
        error_code=error_code, error=error,
    )


def _sync_absent(session, nid, *, state: str = "off", ch: int = 4):
    return powerres.sync_inventory(session, nid, [{
        "id": "relay1",
        "device_state": "absent",
        "error_code": "COM_NOT_FOUND",
        "error": "COM14 不存在（USB 掉线）",
        "last_probe_at_ms": 1_700_000_000_000,
        "online": None,
        "channels": [{
            "ch": ch,
            "endpoint": "tcp://127.0.0.1:9904",
            "state": state,
            "present": False,
            "last_query_error": "port gone",
        }],
    }])


# ---- 五态优先级 -------------------------------------------------------------

def test_channel_health_five_states_priority(session):
    """判定顺序：unregistered > hub_absent > hub_offline > stale_unknown > ok。"""
    assert powerres.channel_health(None) == "unregistered"

    node = wirelog.provision_host(session, display_name="abs-prio", operator="t")
    nid = node["node_id"]
    powerres.sync_inventory(session, nid, [{
        "id": "relay1",
        "channels": [{"ch": 1, "endpoint": "tcp://127.0.0.1:9901", "state": "on"}],
    }])
    inv = session.query(PowerResInventory).filter_by(
        node_id=nid, power_dev="relay1", channel=1).one()

    inv.registered = False
    assert powerres.channel_health(inv) == "unregistered"
    inv.registered = True

    # absent 压过 hub_offline（即使 state=offline）
    inv.device_state = "absent"
    inv.state = "offline"
    assert powerres.channel_health(inv) == "hub_absent"

    # busy/faulted → hub_offline
    inv.device_state = "busy"
    inv.state = "on"
    assert powerres.channel_health(inv) == "hub_offline"
    inv.device_state = "faulted"
    assert powerres.channel_health(inv) == "hub_offline"

    # 失败类 channel state → hub_offline
    inv.device_state = "ok"
    inv.state = "offline"
    assert powerres.channel_health(inv) == "hub_offline"

    # 停更 → stale_unknown
    inv.state = "on"
    inv.device_state = "ok"
    inv.updated_at = utcnow() - timedelta(
        seconds=powerres.power_state_stale_ttl_s() + 10)
    assert powerres.channel_health(inv) == "stale_unknown"

    # 正常 → ok；updated_at=None → ok（不得 KeyError）
    inv.updated_at = utcnow()
    assert powerres.channel_health(inv) == "ok"
    inv.updated_at = None
    assert powerres.channel_health(inv) == "ok"


def test_absent_beats_hub_offline_in_inventory(session):
    """absent + state=offline → channel_health=hub_absent，online=False。"""
    node = wirelog.provision_host(session, display_name="abs-beat", operator="t")
    nid = node["node_id"]
    _sync_absent(session, nid, state="offline")
    row = powerres.list_inventory(session, nid)[0]
    assert row["channel_health"] == "hub_absent"
    assert row["device_state"] == "absent"
    assert row["error_code"] == "COM_NOT_FOUND"
    assert row["error"]
    assert row["probe_at"] == 1_700_000_000_000
    assert row["online"] is False
    assert row["disabled_reason"] == "device_absent"


# ---- bind -------------------------------------------------------------------

def test_bind_rejects_hub_absent(session):
    node = wirelog.provision_host(session, display_name="abs-bind", operator="t")
    nid = node["node_id"]
    _add_device(session)
    _sync_absent(session, nid, state="off", ch=4)

    with pytest.raises(DomainError) as ei:
        powerres.bind(
            session, nid, "relay1", 4, "tcp://127.0.0.1:9904",
            device_id="dev_abs",
        )
    assert ei.value.code == "POWERRES_BIND_DEVICE_ABSENT"
    assert "设备缺失" in ei.value.message
    assert "COM_NOT_FOUND" in ei.value.message
    assert "USB" in ei.value.message or "掉线" in ei.value.message
    detail = ei.value.detail or {}
    assert detail.get("channel_health") == "hub_absent"
    assert detail.get("device_state") == "absent"
    assert detail.get("error_code") == "COM_NOT_FOUND"


def test_stale_unknown_still_allows_bind(session):
    """防回归：停更仍放行 bind（1.2.21）。"""
    node = wirelog.provision_host(session, display_name="abs-stale-bind", operator="t")
    nid = node["node_id"]
    _add_device(session)
    powerres.sync_inventory(session, nid, [{
        "id": "relay1",
        "channels": [{
            "ch": 4, "endpoint": "tcp://127.0.0.1:9904", "state": "on",
        }],
    }])
    inv = session.query(PowerResInventory).filter_by(
        node_id=nid, power_dev="relay1", channel=4).one()
    inv.updated_at = utcnow() - timedelta(
        seconds=powerres.power_state_stale_ttl_s() + 30)
    session.commit()

    out = powerres.bind(
        session, nid, "relay1", 4, "tcp://127.0.0.1:9904",
        device_id="dev_abs",
    )
    assert out["channel_health"] == "stale_unknown"
    assert out["state_stale"] is True


# ---- 动作闸门 ---------------------------------------------------------------

def test_action_hub_absent_rejects_without_probe(session, monkeypatch):
    node = wirelog.provision_host(session, display_name="abs-act", operator="t")
    nid = node["node_id"]
    _add_device(session)
    # 先以 ok 绑定，再 sync 为 absent
    powerres.sync_inventory(session, nid, [{
        "id": "relay1",
        "device_state": "ok",
        "channels": [{
            "ch": 4, "endpoint": "tcp://127.0.0.1:9904", "state": "on",
        }],
    }])
    powerres.bind(
        session, nid, "relay1", 4, "tcp://127.0.0.1:9904", device_id="dev_abs",
    )
    powerres_lease.acquire(session, nid, "relay1", 4, "web:a@x")
    _sync_absent(session, nid, state="off", ch=4)

    calls = {"n": 0}

    def _exec(*a, **k):
        calls["n"] += 1
        return _ok_result()

    monkeypatch.setattr(serial_tcp, "execute_steps", _exec)

    with pytest.raises(DomainError) as ei:
        powerres.channel_action(
            session, nid, "relay1", 4, "power_on", by="web:a@x")
    assert ei.value.code == "POWERRES_CHANNEL_DEVICE_ABSENT"
    assert "设备缺失" in ei.value.message
    assert calls["n"] == 0  # 不得 probe


def test_action_busy_hub_offline_with_error_code(session, monkeypatch):
    node = wirelog.provision_host(session, display_name="abs-busy", operator="t")
    nid = node["node_id"]
    _add_device(session)
    # 先以 ok 绑定，再 sync busy（busy 本身也会拒 bind）
    powerres.sync_inventory(session, nid, [{
        "id": "relay1",
        "device_state": "ok",
        "channels": [{
            "ch": 1, "endpoint": "tcp://127.0.0.1:9901", "state": "on",
        }],
    }])
    powerres.bind(
        session, nid, "relay1", 1, "tcp://127.0.0.1:9901", device_id="dev_abs",
    )
    powerres_lease.acquire(session, nid, "relay1", 1, "web:a@x")
    powerres.sync_inventory(session, nid, [{
        "id": "relay1",
        "device_state": "busy",
        "error_code": "COM_BUSY",
        "error": "端口占用",
        "channels": [{
            "ch": 1, "endpoint": "tcp://127.0.0.1:9901", "state": "on",
        }],
    }])

    monkeypatch.setattr(
        serial_tcp, "execute_steps", lambda *a, **k: _ok_result())

    with pytest.raises(DomainError) as ei:
        powerres.channel_action(
            session, nid, "relay1", 1, "power_on", by="web:a@x")
    assert ei.value.code == "POWERRES_CHANNEL_OFFLINE"
    assert "COM_BUSY" in ei.value.message
    assert (ei.value.detail or {}).get("channel_health") == "hub_offline"


def test_stale_probe_connect_fail_and_no_reply(session, monkeypatch):
    node = wirelog.provision_host(session, display_name="abs-probe", operator="t")
    nid = node["node_id"]
    _add_device(session)
    powerres.sync_inventory(session, nid, [{
        "id": "relay1",
        "channels": [{
            "ch": 2, "endpoint": "tcp://127.0.0.1:9902", "state": "on",
        }],
    }])
    powerres.bind(
        session, nid, "relay1", 2, "tcp://127.0.0.1:9902", device_id="dev_abs",
    )
    inv = session.query(PowerResInventory).filter_by(
        node_id=nid, power_dev="relay1", channel=2).one()
    inv.updated_at = utcnow() - timedelta(
        seconds=powerres.power_state_stale_ttl_s() + 30)
    session.commit()

    monkeypatch.setattr(
        serial_tcp, "execute_steps",
        lambda *a, **k: _fail_result(error_code="SERIAL_CONNECT", error="refused"),
    )
    with pytest.raises(DomainError) as ei:
        powerres.channel_action(
            session, nid, "relay1", 2, "power_on", by="web:a@x")
    assert ei.value.code == "POWERRES_CHANNEL_ENDPOINT_UNREACHABLE"

    inv.updated_at = utcnow() - timedelta(
        seconds=powerres.power_state_stale_ttl_s() + 30)
    session.commit()
    monkeypatch.setattr(
        serial_tcp, "execute_steps",
        lambda *a, **k: _fail_result(error_code="SERIAL_TIMEOUT", error="timeout"),
    )
    with pytest.raises(DomainError) as ei2:
        powerres.channel_action(
            session, nid, "relay1", 2, "power_on", by="web:a@x")
    assert ei2.value.code == "POWERRES_CHANNEL_NO_REPLY"


# ---- 老 hub 兼容 / 归一 -----------------------------------------------------

def test_old_hub_without_device_state_behaves_as_1_2_21(session):
    """老 hub 无 device_state：行为与 1.2.21 完全一致。"""
    node = wirelog.provision_host(session, display_name="abs-old", operator="t")
    nid = node["node_id"]
    _add_device(session)
    powerres.sync_inventory(session, nid, [{
        "id": "relay1",
        "channels": [{
            "ch": 1, "endpoint": "tcp://127.0.0.1:9901", "state": "on",
        }],
    }])
    row = powerres.list_inventory(session, nid)[0]
    assert row["device_state"] is None
    assert row["error_code"] is None
    assert row["channel_health"] == "ok"
    assert row["online"] is True

    out = powerres.bind(
        session, nid, "relay1", 1, "tcp://127.0.0.1:9901", device_id="dev_abs",
    )
    assert out["channel_health"] == "ok"
    assert out["state_stale"] is False

    # state=offline 仍 hub_offline
    powerres.sync_inventory(session, nid, [{
        "id": "relay1",
        "channels": [{
            "ch": 2, "endpoint": "tcp://127.0.0.1:9902", "state": "offline",
        }],
    }])
    row2 = [
        r for r in powerres.list_inventory(session, nid) if r["channel"] == 2
    ][0]
    assert row2["channel_health"] == "hub_offline"
    assert row2["device_state"] is None


def test_invalid_device_state_normalizes_unknown(session, caplog):
    node = wirelog.provision_host(session, display_name="abs-norm", operator="t")
    nid = node["node_id"]
    with caplog.at_level("WARNING"):
        powerres.sync_inventory(session, nid, [{
            "id": "relay1",
            "device_state": "WeIrD_State",
            "channels": [{
                "ch": 1, "endpoint": "tcp://127.0.0.1:9901", "state": "on",
            }],
        }])
        # 再次非法值：只 warning 一次（同原文）
        powerres.sync_inventory(session, nid, [{
            "id": "relay1",
            "device_state": "WeIrD_State",
            "channels": [{
                "ch": 1, "endpoint": "tcp://127.0.0.1:9901", "state": "on",
            }],
        }])
    inv = session.query(PowerResInventory).filter_by(
        node_id=nid, power_dev="relay1", channel=1).one()
    assert inv.device_state == "unknown"
    assert powerres.channel_health(inv) == "ok"
    warns = [r for r in caplog.records if "device_state" in r.getMessage()]
    assert len(warns) == 1

    # 大小写混杂合法值
    powerres.sync_inventory(session, nid, [{
        "id": "relay1",
        "device_state": "AbSeNt",
        "error_code": "COM_NOT_FOUND",
        "channels": [{
            "ch": 1, "endpoint": "tcp://127.0.0.1:9901", "state": "off",
        }],
    }])
    session.refresh(inv)
    assert inv.device_state == "absent"
    assert powerres.channel_health(inv) == "hub_absent"


def test_online_null_not_bool_coerced(session):
    """online=null 不抛异常、不 bool() 成 False 影响落库。"""
    node = wirelog.provision_host(session, display_name="abs-online", operator="t")
    nid = node["node_id"]
    powerres.sync_inventory(session, nid, [{
        "id": "relay1",
        "device_state": "ok",
        "online": None,
        "channels": [{
            "ch": 1, "endpoint": "tcp://127.0.0.1:9901", "state": "on",
        }],
    }])
    row = powerres.list_inventory(session, nid)[0]
    assert row["channel_health"] == "ok"
    assert row["online"] is True  # 由 state 推导，非 bool(None)


# ---- change_log -------------------------------------------------------------

@pytest.mark.parametrize("interval", [0.05, 1.05])
def test_change_log_device_lost_recover_and_conflict(session, monkeypatch, interval):
    now = utcnow()
    monkeypatch.setattr(powerres, "utcnow", lambda: now)
    node = wirelog.provision_host(session, display_name="abs-ev", operator="t")
    nid = node["node_id"]
    powerres.sync_inventory(session, nid, [{
        "id": "relay1",
        "device_state": "ok",
        "channels": [{
            "ch": 1, "endpoint": "tcp://127.0.0.1:9901", "state": "on",
        }],
    }])
    now += timedelta(seconds=interval)
    # ok → absent + state=on → lost + conflict
    powerres.sync_inventory(session, nid, [{
        "id": "relay1",
        "device_state": "absent",
        "error_code": "COM_NOT_FOUND",
        "error": "gone",
        "channels": [{
            "ch": 1, "endpoint": "tcp://127.0.0.1:9901", "state": "on",
        }],
    }])
    rows = (
        session.query(PowerResChangeLog)
        .filter_by(node_id=nid, power_dev="relay1", channel=1)
        .order_by(PowerResChangeLog.id.asc())
        .all()
    )
    events = []
    for r in rows:
        p = json.loads(r.payload_json or "{}")
        if p.get("event"):
            events.append(p["event"])
            if p["event"] == "power_device_lost":
                assert p.get("error_code") == "COM_NOT_FOUND"
                assert p.get("device_state") == "absent"
            if p["event"] == "power_state_conflict":
                assert p.get("state") == "on"
    assert "power_device_lost" in events
    assert "power_state_conflict" in events

    now += timedelta(seconds=interval)
    # absent → ok → recover
    powerres.sync_inventory(session, nid, [{
        "id": "relay1",
        "device_state": "ok",
        "channels": [{
            "ch": 1, "endpoint": "tcp://127.0.0.1:9901", "state": "on",
        }],
    }])
    rows2 = (
        session.query(PowerResChangeLog)
        .filter_by(node_id=nid, power_dev="relay1", channel=1)
        .order_by(PowerResChangeLog.id.asc())
        .all()
    )
    events2 = [
        json.loads(r.payload_json or "{}").get("event")
        for r in rows2
        if json.loads(r.payload_json or "{}").get("event")
    ]
    assert "power_device_recover" in events2
    # 既有 lost/conflict 不被 recover 覆盖
    assert "power_device_lost" in events2
    assert "power_state_conflict" in events2


# ---- 迁移幂等 ---------------------------------------------------------------

def test_migration_idempotent_device_state_columns(session):
    migrate(session)
    migrate(session)  # 重复执行
    engine = session.get_bind()
    cols = {c["name"] for c in inspect(engine).get_columns("power_res_inventory")}
    for name in ("device_state", "error_code", "error", "probe_at"):
        assert name in cols

    # 老行 NULL 可查
    node = wirelog.provision_host(session, display_name="abs-mig", operator="t")
    nid = node["node_id"]
    powerres.sync_inventory(session, nid, [{
        "id": "relay1",
        "channels": [{"ch": 1, "endpoint": "tcp://127.0.0.1:9901", "state": "on"}],
    }])
    inv = session.query(PowerResInventory).filter_by(
        node_id=nid, power_dev="relay1", channel=1).one()
    assert inv.device_state is None
    assert inv.error_code is None
    assert inv.probe_at is None

    # 手工确认列可写 NULL
    session.execute(
        text(
            "UPDATE power_res_inventory SET device_state=NULL, "
            "error_code=NULL, probe_at=NULL WHERE id=:id"
        ),
        {"id": inv.id},
    )
    session.commit()
    session.refresh(inv)
    assert inv.device_state is None


def test_aggregate_and_inventory_expose_fields(session):
    node = wirelog.provision_host(session, display_name="abs-agg", operator="t")
    nid = node["node_id"]
    _sync_absent(session, nid, state="off", ch=1)
    items = powerres.list_inventory(session, nid)
    devices = powerres.aggregate_devices(items)
    assert len(devices) == 1
    d = devices[0]
    assert d["device_state"] == "absent"
    assert d["error_code"] == "COM_NOT_FOUND"
    assert d["probe_at"] == 1_700_000_000_000
    assert d["error"]


def test_admin_remove_absent_keeps_device_blocks_replay_and_allows_return(session):
    from app.domain.resource_removal import remove_absent
    from app.models import DeviceSerialPort, PowerResBinding
    n = wirelog.provision_host(session, display_name="gone", operator="t")["node_id"]
    dev = _add_device(session)
    endpoint = "tcp://127.0.0.1:9904"
    raw = [{"id": "relay1", "device_state": "ok",
            "channels": [{"ch": 4, "endpoint": endpoint, "state": "on"}]}]
    powerres.sync_inventory(session, n, raw)
    powerres.bind(session, n, "relay1", 4, endpoint, device_id=dev.device_id)
    expected = [dict(channel=4, endpoint=endpoint, com=None, device_id=dev.device_id)]
    with pytest.raises(DomainError):
        remove_absent(session, n, "relay1", expected, "admin")
    _sync_absent(session, n)
    with pytest.raises(DomainError):
        remove_absent(session, n, "relay1", [], "admin")
    assert remove_absent(session, n, "relay1", expected, "admin") == {"deleted": 1, "unbound": 1}
    assert session.get(Device, dev.device_id)
    assert not session.query(DeviceSerialPort).filter_by(device_id=dev.device_id).one().enabled
    assert not session.query(PowerResBinding).filter_by(node_id=n).count()
    _sync_absent(session, n)
    assert not powerres.list_inventory(session, n)
    powerres.sync_inventory(session, n, raw)
    assert not powerres.list_inventory(session, n)[0]["bound"]


def test_remove_absent_protects_lease_and_retired_node(session):
    from app.domain.resource_removal import remove_absent
    from app.models import PowerResNodeCap, WireLogNode, PowerResLease
    n = wirelog.provision_host(session, display_name="same", operator="t")["node_id"]
    other = wirelog.provision_host(session, display_name="same", operator="t")["node_id"]
    _sync_absent(session, n)
    powerres.sync_inventory(session, n, [], mode="delta", incremental_declared=True)
    assert session.get(PowerResNodeCap, n)
    session.add(PowerResLease(node_id=n, lease_id="pr-test", power_dev="relay1", channel=4,
        holder="a", expire_at=utcnow()+timedelta(minutes=1), created_at=utcnow(), updated_at=utcnow(), ttl_sec=60))
    session.get(WireLogNode, n).status = "retired"
    session.commit()
    with pytest.raises(DomainError, match="电源租约"):
        remove_absent(session, n, "relay1", [], "admin")
    with pytest.raises(DomainError, match="电源租约"):
        wirelog.delete_node(session, n)
    session.get(PowerResLease, "pr-test").state = "released"
    session.commit()
    assert wirelog.delete_node(session, n)["deleted"]
    assert not session.get(WireLogNode, n)
    assert session.get(WireLogNode, other)
