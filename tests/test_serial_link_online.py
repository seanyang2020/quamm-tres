"""t1661：串口设备链路判活 / 事件驱动恢复 / 手动探测走 hub 缓存。"""
from __future__ import annotations

import json
from datetime import timedelta

import pytest

from app.constants import DeviceStatus, HealthLevel
from app.domain import catalog, comres, patrol, serial_link, wirelog
from app.migrations import migrate
from app.models import Device, WireLogNode, WireLogPortBinding
from app.utils import utcnow


@pytest.fixture
def session(db):
    s = db.session()
    migrate(s)
    yield s
    s.close()


def _seed_serial_device(session, *, name="link-n", com="COM28",
                        endpoint="tcp://127.0.0.1:20027",
                        status=DeviceStatus.OFFLINE,
                        health=HealthLevel.L0,
                        reach_ok=True,
                        shell_reachable=False,
                        health_state="no_response",
                        link_state=None,
                        fails=59):
    p = wirelog.provision_host(session, display_name=name, operator="t")
    node = session.get(WireLogNode, p["node_id"])
    node.status = "online"
    node.ip = "127.0.0.1"
    node.config_json = {
        **(node.config_json or {}),
        "http_port": 8787,
        "advertise_host": "127.0.0.1",
    }
    node.caps_json = {**(node.caps_json or {}), "local_token": "tok-test"}
    session.commit()

    comres.register(session, p["node_token"], {
        "node_id": p["node_id"], "local_ip": "127.0.0.1",
        "ports": [{"com": com, "endpoint": endpoint, "health_state": health_state}],
    })
    b = (
        session.query(WireLogPortBinding)
        .filter_by(node_id=p["node_id"], com_name=com)
        .one()
    )
    now = utcnow()
    d = Device(
        device_id="dev_link_test01",
        display_name="北觅眼镜测",
        model_class="QM102V",
        owner="owner@corp.com",
        status=status,
        health_level=health,
        source="serial",
        consecutive_failures=fails,
        last_seen_at=now - timedelta(hours=20),
        registered_by="t",
        register_channel="admin_web",
        created_at=now,
    )
    session.add(d)
    b.bound_device_id = d.device_id
    b.reach_ok = reach_ok
    b.shell_reachable = shell_reachable
    b.health_state = health_state
    b.link_state = link_state
    b.last_checked_at = now
    session.commit()
    return p, d.device_id, b.id


def test_probe_no_response_but_reach_ok_not_offline(session):
    """probe=no_response 但 reach_ok → 巡检判 L3，不因 probe 结论离线。"""
    _seed_serial_device(
        session,
        health_state="no_response",
        reach_ok=True,
        shell_reachable=False,
        status=DeviceStatus.OFFLINE,
        health=HealthLevel.L0,
        fails=59,
    )
    run = patrol.run_patrol_round(session, device_ids=["dev_link_test01"])
    d = session.get(Device, "dev_link_test01")
    assert d.status == DeviceStatus.AVAILABLE, d.status
    assert d.health_level == HealthLevel.L3
    assert d.consecutive_failures == 0
    assert run.l3_count >= 1

    reason = serial_link.device_status_reason(session, d)
    assert reason == serial_link.STATUS_REASON_PROBE_NO_RESPONSE


def test_event_driven_recover_on_heartbeat_link_ok(session):
    """心跳上报链路 ok → 立即 offline→available，不等巡检阈值。"""
    p, device_id, _bid = _seed_serial_device(
        session,
        health_state="no_response",
        reach_ok=False,
        shell_reachable=False,
        status=DeviceStatus.OFFLINE,
        fails=10,
    )
    d = session.get(Device, device_id)
    assert d.status == DeviceStatus.OFFLINE

    # 心跳带 shell_reachable=true（链路信号），应立即恢复
    comres.heartbeat(session, p["node_token"], {
        "node_id": p["node_id"], "local_ip": "127.0.0.1",
        "ports": [{
            "com": "COM28",
            "endpoint": "tcp://127.0.0.1:20027",
            "health_state": "no_response",
            "shell_reachable": True,
        }],
    })
    session.expire_all()
    d = session.get(Device, device_id)
    assert d.status == DeviceStatus.AVAILABLE, d.status
    assert d.consecutive_failures == 0


def test_event_driven_recover_on_link_state_ok(session):
    """hub 上报 link_state=ok（新鲜）→ 心跳恢复。"""
    p, device_id, _bid = _seed_serial_device(
        session,
        health_state="no_response",
        reach_ok=False,
        shell_reachable=False,
        status=DeviceStatus.OFFLINE,
        link_state=None,
    )
    comres.heartbeat(session, p["node_token"], {
        "node_id": p["node_id"], "local_ip": "127.0.0.1",
        "ports": [{
            "com": "COM28",
            "endpoint": "tcp://127.0.0.1:20027",
            "health_state": "no_response",
            "link_state": "ok",
        }],
    })
    session.expire_all()
    d = session.get(Device, device_id)
    assert d.status == DeviceStatus.AVAILABLE, d.status
    b = (
        session.query(WireLogPortBinding)
        .filter_by(bound_device_id=device_id)
        .one()
    )
    assert (b.link_state or "").lower() == "ok"


def test_manual_probe_uses_hub_cache_no_port(session, monkeypatch):
    """手动探测：hub 缓存新鲜 → via=hub_ports_cache，不调用 probe_binding。"""
    _seed_serial_device(
        session,
        health_state="probed",
        reach_ok=True,
        status=DeviceStatus.AVAILABLE,
        health=HealthLevel.L3,
        fails=0,
    )
    import time as _time

    now_ms = int(_time.time() * 1000)
    hub_port = {
        "com": "COM28",
        "probe": {
            "ts": now_ms,
            "status": "probed",
            "score": 0.9,
            "fingerprint": {
                "verdict": "ok",
                "identity": {"mac": "aa:bb:cc:dd:ee:01", "sn": "BMG26500099"},
                "system": {"project": "bmglass"},
            },
        },
        "fingerprint": {
            "verdict": "ok",
            "identity": {"mac": "aa:bb:cc:dd:ee:01", "sn": "BMG26500099"},
            "system": {"project": "bmglass"},
        },
    }

    called = {"probe_serial": 0}

    def _fake_fetch(session_, binding):
        return hub_port

    def _fake_probe_binding(*_a, **_k):
        called["probe_serial"] += 1
        raise AssertionError("不应占用端口走 probe-serial")

    monkeypatch.setattr(serial_link, "fetch_hub_port_for_binding", _fake_fetch)
    monkeypatch.setattr(
        "app.domain.serial_probe.probe_binding", _fake_probe_binding,
    )

    out = catalog.device_probe_registered(
        session, "dev_link_test01", actor_email="admin@corp.com",
    )
    assert out.get("via") == "hub_ports_cache"
    assert called["probe_serial"] == 0
    d = session.get(Device, "dev_link_test01")
    assert d.last_probe_at is not None
    assert d.sn == "BMG26500099" or d.probe_confidence >= 60
    assert d.status == DeviceStatus.AVAILABLE


def test_status_reason_on_device_info(session):
    """/api/devices/{id} 同源 device_info 带 status_reason。"""
    _seed_serial_device(
        session,
        health_state="no_response",
        reach_ok=True,
        status=DeviceStatus.AVAILABLE,
        health=HealthLevel.L3,
        fails=0,
    )
    info = catalog.device_info(session, "dev_link_test01", for_agent=False)
    assert info["status_reason"] == serial_link.STATUS_REASON_PROBE_NO_RESPONSE
    assert info["status"] == DeviceStatus.AVAILABLE


def test_old_node_without_link_state_uses_reach_ok(session):
    """旧节点无 link_state：仅 reach_ok 即可判活。"""
    _seed_serial_device(
        session,
        health_state="no_response",
        reach_ok=True,
        shell_reachable=False,
        link_state=None,
        status=DeviceStatus.OFFLINE,
    )
    result = serial_link.serial_device_probe_result(
        session, session.get(Device, "dev_link_test01"),
    )
    assert result.reachable_l3 is True


def test_multi_link_stale_heartbeat_and_detach(session):
    from app.domain import serial
    host, did, bid = _seed_serial_device(session, reach_ok=False,
                                        status=DeviceStatus.AVAILABLE)
    node = session.get(WireLogNode, host["node_id"])
    d = session.get(Device, did)
    first = session.get(WireLogPortBinding, bid)
    first.slot = 1
    session.flush()
    other = WireLogPortBinding(node_id=node.node_id, slot=2, com_name="COM2",
                               endpoint="tcp://127.0.0.1:20002", bound_device_id=did,
                               health_state="online", reach_ok=True)
    session.add(other)
    session.commit()
    assert serial_link.serial_device_probe_result(session, d).reachable_l3
    assert serial.caps(session, did)["log"]["slot"] == 2
    node.last_heartbeat_at = utcnow() - timedelta(days=1)
    session.flush()
    assert not serial_link.can_apply(session, d)
    assert catalog.device_info(session, did)["status_reason"] == "node_offline"
    node.last_heartbeat_at = utcnow()
    wirelog.detach_binding(session, node.node_id, 2)
    assert d.status == DeviceStatus.OFFLINE
    wirelog.detach_binding(session, node.node_id, 1)
    assert catalog.device_info(session, did)["status_reason"] == "no_binding"
    assert not serial.caps(session, did)["log"]["available"]


def test_late_reach_does_not_recover_replaced_port(session):
    _, did, bid = _seed_serial_device(session, reach_ok=False, status=DeviceStatus.OFFLINE)
    binding = session.get(WireLogPortBinding, bid)
    snapshot, = comres._reach_probe_snapshots([binding])
    binding.last_checked_at = utcnow() + timedelta(seconds=1)
    session.commit()
    assert comres._write_reach_row(bid, reach_ok=True, reach_error=None,
                                   reach_checked_at=utcnow(), snapshot=snapshot) is False
    session.expire_all()
    assert not binding.reach_ok
    assert session.get(Device, did).status == DeviceStatus.OFFLINE


def test_stale_status_filter_empty_heartbeat_and_adb(session):
    host, did, bid = _seed_serial_device(session, reach_ok=True,
                                        status=DeviceStatus.AVAILABLE, health=HealthLevel.L3)
    node = session.get(WireLogNode, host["node_id"])
    node.last_heartbeat_at = utcnow() - timedelta(days=1)
    session.commit()
    assert not catalog.list_devices(session, status="available")
    assert catalog.list_devices(session, status="offline")[0]["device_id"] == did
    assert not catalog.list_devices(session, claimable_only=True)
    comres.heartbeat(session, host["node_token"], {"node_id": host["node_id"], "ports": []})
    assert session.get(WireLogPortBinding, bid).bound_device_id == did
    d = session.get(Device, did)
    d.ip = "127.0.0.1"
    d.last_probe_at = utcnow()
    d.eng_config = json.dumps({"adb_verified_at": d.last_probe_at.isoformat()})
    session.get(WireLogPortBinding, bid).reach_ok = False
    session.flush()
    assert serial_link.can_apply(session, d)
    assert not catalog.device_info(session, did)["serial_openable"]


def test_adb_verification_is_independent_and_address_bound(session):
    host, did, bid = _seed_serial_device(session, reach_ok=True,
                                        status=DeviceStatus.AVAILABLE, health=HealthLevel.L3)
    session.get(WireLogNode, host["node_id"]).last_heartbeat_at = utcnow() - timedelta(days=1)
    d = session.get(Device, did)
    d.ip, d.adb_port = "192.0.2.1", 5555
    serial_link.record_adb_probe(d, utcnow() - timedelta(seconds=10))
    d.last_probe_at = utcnow()
    session.flush()
    info = catalog.device_info(session, did)
    assert info["status_reason"] == "ok"
    assert info["serial_status_reason"] == "node_offline"
    assert not info["serial_openable"]
    assert serial_link.can_apply(session, d)
    d.adb_port = 5556
    assert not serial_link.can_apply(session, d)
    d.ip, d.adb_port = "192.0.2.2", 5555
    assert not serial_link.can_apply(session, d)
    serial_link.record_adb_probe(d, utcnow() - timedelta(days=1))
    assert not serial_link.can_apply(session, d)
    serial_link.record_adb_probe(d, utcnow())
    serial_link.record_adb_probe(d, None)
    assert not serial_link.can_apply(session, d)
    assert session.get(WireLogPortBinding, bid).bound_device_id == did


def test_real_adb_reregistration_restores_serial_device_without_detach(session):
    from app.utils import new_form_id

    host, did, bid = _seed_serial_device(session, reach_ok=False)
    session.get(WireLogNode, host["node_id"]).last_heartbeat_at = utcnow() - timedelta(days=1)
    d = session.get(Device, did)
    d.mac = "fe:93:1a:fd:80:e0"
    session.commit()
    form_id = new_form_id()
    catalog.form_store.put(catalog._RegistrationForm(
        form_id=form_id, ip="192.0.2.7", port=5555,
        probe={"ip": "192.0.2.7", "adb_port": 5555, "source": "real",
               "level": "L3", "mac": d.mac, "sn": "real-board"},
        created_at=utcnow(), expires_at=utcnow() + timedelta(minutes=30),
    ))
    catalog.device_register(session, form_id, position_code="P1", owner="test",
                            actor_email="test@example.com", agent_info="tester/1.0")
    serial_link.reconcile_devices(session, [did])
    assert d.source == "serial"
    assert d.status == DeviceStatus.AVAILABLE
    assert d.health_level == HealthLevel.L3
    assert serial_link.can_apply(session, d)
    assert session.get(WireLogPortBinding, bid).bound_device_id == did


@pytest.mark.parametrize("history", [False, True])
@pytest.mark.parametrize("skew", [3, 120])
def test_ordinary_recovery_rejects_replay(db, session, monkeypatch, history, skew):
    from app.models import Lease
    host, did, bid = _seed_serial_device(session, reach_ok=False)
    now = utcnow()
    if history:
        session.add(Lease(lease_id="ordinary", device_id=did, state="RELEASED", force_offline=False,
                          principal_id=db.auth("user01@corp.com").principal.id,
                          ttl_minutes=5, granted_at=now, created_at=now))
        session.commit()
    cached = session.get(WireLogPortBinding, bid)
    cached.reach_ok, cached.reach_checked_at = True, now
    session.commit()
    stamp = now + timedelta(seconds=skew)
    port = dict(com="COM28", endpoint="tcp://127.0.0.1:20027", health_state="online",
                link_state="ok", shell_reachable=True, link_checked_at=stamp.isoformat())

    def heartbeat(report):
        comres.heartbeat(session, host["node_token"], dict(node_id=host["node_id"],
                         local_ip="127.0.0.1", ports=[report.copy()]))
        session.expire_all()
        assert session.get(Device, did).status == DeviceStatus.OFFLINE
        b = session.get(WireLogPortBinding, bid)
        assert b.link_rejected_until == stamp
        assert not serial_link.maybe_recover_binding_device(session, b)

    heartbeat(port)
    later = stamp + timedelta(seconds=1)
    for module in (comres, serial_link, patrol):
        monkeypatch.setattr(module, "utcnow", lambda: later)
    heartbeat({k: v for k, v in port.items() if k != "link_checked_at"})
    heartbeat(port)
    patrol.run_patrol_round(session, [did])
    d = session.get(Device, did)
    assert d.status == DeviceStatus.OFFLINE
    assert not serial_link.permits_offline_recovery(session, d)
    b = session.get(WireLogPortBinding, bid)
    if history:
        d.ip = "127.0.0.1"
        serial_link.record_adb_probe(d, later)
        assert serial_link.recover_device_if_offline(session, did)
    else:
        b.reach_ok, b.reach_checked_at = True, later
        session.flush()
        assert serial_link.maybe_recover_binding_device(session, b)
    assert d.status == DeviceStatus.AVAILABLE


@pytest.mark.parametrize("history", [None, "ordinary", "forced"])
@pytest.mark.parametrize("path", ["orm", "core", "heartbeat", "undated", "direct", "patrol", "migration"])
def test_legacy_rejection(db, session, monkeypatch, history, path):
    from app.domain import leasing
    from app.models import Lease

    host, did, bid = _seed_serial_device(session, link_state="ok")
    b = session.get(WireLogPortBinding, bid)
    now = utcnow()
    if history:
        session.add(Lease(lease_id="previous", device_id=did, state="RELEASED",
                          force_offline=history == "forced", ttl_minutes=5,
                          principal_id=db.auth("user01@corp.com").principal.id,
                          granted_at=now - timedelta(seconds=10), created_at=now - timedelta(seconds=10)))
    other = db.auth("user02@corp.com")
    q = leasing.enqueue(session, other.principal, other.credential.id, "device", did, None)
    stamp = now - timedelta(seconds=1)
    b.link_checked_at = b.link_rejected_until = stamp
    b.link_rejected_at = None
    b.last_checked_at = now - timedelta(seconds=4)
    b.reach_ok, b.reach_checked_at = True, now - timedelta(seconds=5)
    session.commit()
    session.expire_all()
    node = session.get(WireLogNode, host["node_id"])
    report = dict(com=b.com_name, endpoint=b.endpoint, health_state="online",
                  link_state="ok", shell_reachable=True, link_checked_at=stamp.isoformat())
    if path == "orm":
        comres._upsert_comres_binding(session, node, report, None)
    elif path == "core":
        comres._bulk_upsert_comres_bindings(session, node, [report], None)
    elif path in ("heartbeat", "undated"):
        if path == "undated":
            report.pop("link_checked_at")
        comres.heartbeat(session, host["node_token"], dict(node_id=node.node_id,
                         local_ip="127.0.0.1", ports=[report]))
    elif path == "patrol":
        patrol.run_patrol_round(session, [did])
    elif path == "migration":
        from sqlalchemy import text
        session.execute(text("ALTER TABLE wl_port_binding DROP COLUMN link_rejected_at"))
        session.commit()
        migrate(session)
        session.refresh(b)
        assert b.reach_checked_at is None and b.reach_ok is None
        boundary = b.link_rejected_at
        migrate(session)
        session.refresh(b)
        assert b.link_rejected_at == boundary
    assert session.get(Device, did).status == DeviceStatus.OFFLINE
    if path in ("orm", "core", "heartbeat", "undated"):
        assert b.link_rejected_at >= now and b.reach_ok is None
    assert not serial_link.maybe_recover_binding_device(session, b)
    session.commit()
    session.expire_all()
    d = session.get(Device, did)
    assert b.link_rejected_at >= now
    assert not serial_link.permits_offline_recovery(session, d)
    leasing._wake_queue(session, d)
    session.flush()
    session.refresh(q)
    assert d.status == DeviceStatus.OFFLINE and q.state == "QUEUED"
    assert session.query(Lease).count() == int(bool(history))
    session.commit()
    if history == "ordinary":
        d.ip = "127.0.0.1"
        serial_link.record_adb_probe(d, utcnow())
        assert serial_link.recover_device_if_offline(session, did)
    else:
        monkeypatch.setattr(comres, "_tcp_probe", lambda *args: (True, None))
        assert comres.probe_reach(session, node_id=host["node_id"])["ok"] == 1
        session.refresh(d)
    assert d.status == DeviceStatus.AVAILABLE


@pytest.mark.parametrize("bulk", [False, True])
def test_same_future_report_refreshes_boundary(session, monkeypatch, bulk):
    host, did, bid = _seed_serial_device(session)
    node = session.get(WireLogNode, host["node_id"])
    b = session.get(WireLogPortBinding, bid)
    now = utcnow()
    stamp = now + timedelta(days=1)
    for module in (comres, serial_link):
        monkeypatch.setattr(module, "utcnow", lambda: now)
    for _ in range(2):
        port = dict(com=b.com_name, endpoint=b.endpoint, health_state="online",
                    link_state="ok", link_checked_at=stamp.isoformat())
        if bulk:
            comres._bulk_upsert_comres_bindings(session, node, [port], None)
        else:
            comres._upsert_comres_binding(session, node, port, None)
        session.commit()
        session.refresh(b)
        assert b.link_rejected_at == now and b.reach_ok is None
        b.reach_ok, b.reach_checked_at = True, now
        assert not serial_link.maybe_recover_binding_device(session, b)
        now += timedelta(seconds=1)
        b.reach_checked_at = now
        session.commit()
        now += timedelta(seconds=1)
    assert serial_link.maybe_recover_binding_device(session, b)


def _heartbeat_before_lock(db, session, monkeypatch, host, report):
    from app.domain import serial_ownership

    lock = serial_ownership.lock
    boundaries = []

    def interleave(s):
        if s is session and not boundaries:
            with db.session() as other:
                comres.heartbeat(other, host["node_token"], dict(
                    node_id=host["node_id"], local_ip="127.0.0.1", ports=[report]))
                row = other.query(WireLogPortBinding).filter_by(node_id=host["node_id"]).one()
                assert row.link_rejected_at and row.reach_ok is None
                boundaries.append(row.link_rejected_at)
        lock(s)

    monkeypatch.setattr(serial_ownership, "lock", interleave)
    return boundaries


@pytest.mark.parametrize("history", [None, "ordinary", "forced"])
def test_patrol_concurrent_heartbeat(db, session, monkeypatch, history):
    from app.domain import leasing
    from app.models import Lease

    host, did, bid = _seed_serial_device(session)
    now = utcnow()
    if history:
        prior = Lease(lease_id="previous", device_id=did, state="RELEASED",
                      force_offline=history == "forced", ttl_minutes=5,
                      principal_id=db.auth("user01@corp.com").principal.id,
                      granted_at=now - timedelta(seconds=10), created_at=now - timedelta(seconds=10))
        session.add(prior)
    auth = db.auth("user02@corp.com")
    q = leasing.enqueue(session, auth.principal, auth.credential.id, "device", did, None)
    b = session.get(WireLogPortBinding, bid)
    b.reach_ok, b.reach_checked_at = True, now
    session.commit()
    rows = serial_link.links(session, did)
    assert serial_link.binding_link_ok(*rows[0])
    report = dict(com=b.com_name, endpoint=b.endpoint, health_state="online",
                  link_state="ok", link_checked_at=(now + timedelta(days=1)).isoformat())
    boundaries = _heartbeat_before_lock(db, session, monkeypatch, host, report)
    patrol.run_patrol_round(session, [did])
    d = session.get(Device, did)
    assert boundaries and (d.status, d.health_level) == (DeviceStatus.OFFLINE, HealthLevel.L0)
    assert not serial_link.permits_offline_recovery(session, d)
    leasing._wake_queue(session, d)
    session.commit()
    assert q.state == "QUEUED" and d.status == DeviceStatus.OFFLINE
    with db.session() as fresh:
        assert not serial_link.recover_device_if_offline(fresh, did)
        assert fresh.query(Lease).count() == int(bool(history))
        assert fresh.get(WireLogPortBinding, bid).reach_ok is None
    if history == "ordinary":
        d.ip = "127.0.0.1"
        serial_link.record_adb_probe(d, utcnow())
        assert serial_link.recover_device_if_offline(session, did)
    else:
        monkeypatch.setattr(comres, "_tcp_probe", lambda *args: (True, None))
        assert comres.probe_reach(session, node_id=host["node_id"])["ok"] == 1
        session.refresh(d)
    assert d.status == DeviceStatus.AVAILABLE


@pytest.mark.parametrize("retain", [True, False])
def test_patrol_concurrent_legacy_backfill(db, session, monkeypatch, retain):
    host, did, bid = _seed_serial_device(session)
    b = session.get(WireLogPortBinding, bid)
    stamp = utcnow() + timedelta(days=1)
    b.link_checked_at = b.link_rejected_until = stamp
    b.link_rejected_at = None
    b.reach_ok, b.reach_checked_at = True, utcnow()
    session.commit()
    report = dict(com=b.com_name, endpoint=b.endpoint, health_state="online",
                  link_state="ok", link_checked_at=stamp.isoformat())
    assert not serial_link.link_evidence_fresh(b)
    assert not session.dirty
    if not retain:
        del b
    boundaries = _heartbeat_before_lock(db, session, monkeypatch, host, report)
    patrol.run_patrol_round(session, [did])
    with db.session() as fresh:
        row = fresh.get(WireLogPortBinding, bid)
        assert [row.link_rejected_at] == boundaries
        assert row.reach_ok is None and row.reach_checked_at is None


@pytest.mark.parametrize("bulk", [True, False])
@pytest.mark.parametrize("future", [True, False])
def test_concurrent_upsert_preserves_newer_evidence(db, session, monkeypatch, bulk, future):
    host, did, bid = _seed_serial_device(session)
    node = session.get(WireLogNode, host["node_id"])
    b = session.get(WireLogPortBinding, bid)
    now = utcnow()
    stamp = now + timedelta(days=1)
    report = dict(com=b.com_name, endpoint=b.endpoint, health_state="online", link_state="ok")
    with db.session() as other:
        comres.heartbeat(other, host["node_token"], dict(node_id=node.node_id, local_ip="127.0.0.1",
                         ports=[dict(report, link_checked_at=stamp.isoformat())]))
        new = other.get(WireLogPortBinding, bid)
        boundary = new.link_rejected_at
        new.reach_ok, new.reach_checked_at = True, utcnow()
        other.commit()
    assert b.link_rejected_at is None
    monkeypatch.setattr(comres, "utcnow", lambda: now)
    if future:
        report["link_checked_at"] = (stamp - timedelta(hours=1)).isoformat()
    if bulk:
        comres._bulk_upsert_comres_bindings(session, node, [report], None)
    else:
        comres._upsert_comres_binding(session, node, report, None)
    session.commit()
    session.refresh(b)
    assert b.link_rejected_at == boundary > now
    assert b.link_rejected_until == stamp
    assert b.reach_ok and b.reach_checked_at == new.reach_checked_at > boundary


@pytest.mark.parametrize("change", ["node", "lease", "binding"])
def test_concurrent_offer_refreshes_evidence(db, session, change):
    from app.domain import leasing
    from app.models import Lease

    host, did, bid = _seed_serial_device(session)
    d = session.get(Device, did)
    auth = db.auth("user02@corp.com")
    q = leasing.enqueue(session, auth.principal, auth.credential.id, "device", did, None)
    now = utcnow()
    lease = Lease(lease_id="prior", device_id=did, state="RELEASED", force_offline=False,
                  ttl_minutes=5, principal_id=auth.principal.id, granted_at=now, created_at=now)
    session.add(lease)
    b, node = serial_link.links(session, did)[0]
    b.reach_ok, b.reach_checked_at = True, now - timedelta(seconds=5)
    session.commit()
    with db.session() as other:
        if change == "node":
            other.get(WireLogNode, host["node_id"]).status = "offline"
        elif change == "lease":
            other.get(Lease, lease.lease_id).force_offline = True
        else:
            other.get(WireLogPortBinding, bid).reach_ok = False
        other.commit()
    assert node.status == "online" and not lease.force_offline and b.reach_ok
    b.baud = 9600
    assert leasing._offer_to(session, d, q) is None
    session.commit()
    assert d.status == DeviceStatus.OFFLINE and q.state == "QUEUED"
    with db.session() as fresh:
        assert fresh.get(WireLogPortBinding, bid).baud == 9600
        assert fresh.query(Lease).count() == 1


@pytest.mark.parametrize("hub", [False, True])
def test_concurrent_manual_probe_rechecks_link(db, session, monkeypatch, hub):
    host, did, bid = _seed_serial_device(session)
    b = session.get(WireLogPortBinding, bid)
    report = dict(com=b.com_name, endpoint=b.endpoint, health_state="online",
                  link_state="ok", link_checked_at=(utcnow() + timedelta(days=1)).isoformat())
    boundaries = _heartbeat_before_lock(db, session, monkeypatch, host, report)
    cache = {"probe": {"status": "probed", "ts": utcnow().isoformat()}}
    monkeypatch.setattr(serial_link, "fetch_hub_port_for_binding", lambda *_: cache if hub else None)
    monkeypatch.setattr("app.domain.serial_probe.probe_binding", lambda *a, **kw: {"level": "L3"})
    out = catalog.device_probe_registered(session, did, actor_email="admin@corp.com")
    assert boundaries and out["status"] == DeviceStatus.OFFLINE
    assert out["level"] == HealthLevel.L0 and not out["promoted"]


@pytest.mark.parametrize("legacy_key", [False, True], ids=["core", "orm"])
@pytest.mark.parametrize("scenario", [
    "ordinary", "duplicate", "lower", "late", "invalid", "newer", "move", "port",
])
def test_mixed_endpoint_heartbeat(db, session, monkeypatch, legacy_key, scenario):
    host, did, bid = _seed_serial_device(
        session, status=DeviceStatus.AVAILABLE, health=HealthLevel.L3, health_state="online",
    )
    now = utcnow()
    boundary = now - timedelta(seconds=5)
    cutoff = now + timedelta(days=2)
    probe = boundary if scenario == "invalid" else now - timedelta(seconds=2)
    alias = "tcp://127.1:20027"
    canonical = "tcp://127.0.0.1:20027"
    with db.session() as writer:
        b = writer.get(WireLogPortBinding, bid)
        b.endpoint = "tcp://127.1:20028" if scenario == "move" else alias
        b.com_key = alias if legacy_key else "127.0.0.1:20027"
        b.tcp_port = 20028 if scenario == "port" else 20027
        b.link_rejected_at, b.link_rejected_until = boundary, cutoff
        b.reach_ok, b.reach_checked_at, b.reach_error = True, probe, None
        writer.commit()
        version = b.ownership_version or 0

    received = now
    report = dict(com="COM28", endpoint=canonical, health_state="online", link_state="ok")
    if scenario in ("duplicate", "lower", "late", "invalid", "newer"):
        received = boundary + timedelta(seconds={"late": -1, "invalid": -1, "newer": 5}.get(scenario, 1))
        delta = {"duplicate": 0, "newer": 1}.get(scenario, -1)
        report["link_checked_at"] = (cutoff + timedelta(hours=delta)).isoformat()
    monkeypatch.setattr(comres, "utcnow", lambda: received)
    session.expunge_all()
    comres.heartbeat(session, host["node_token"], dict(
        node_id=host["node_id"], local_ip="127.0.0.1", ports=[report],
    ))
    with db.session() as reader:
        b = reader.get(WireLogPortBinding, bid)
        d = reader.get(Device, did)
        assert b.endpoint == canonical and b.tcp_port == 20027
        assert b.com_key == "127.0.0.1:20027"
        assert (b.ownership_version or 0) == version + (scenario == "move")
        assert b.link_rejected_until == cutoff + timedelta(hours=int(scenario == "newer"))
        assert b.link_rejected_at == (max(boundary, received) if "link_checked_at" in report else boundary)
        if scenario in ("move", "port", "newer"):
            assert (b.reach_ok, b.reach_checked_at, b.reach_error) == (None, None, None)
        else:
            assert b.reach_ok is True and b.reach_checked_at == probe
        if scenario in ("move", "port", "newer", "invalid"):
            assert (d.status, d.health_level) == (DeviceStatus.OFFLINE, HealthLevel.L0)
        else:
            assert (d.status, d.health_level) == (DeviceStatus.AVAILABLE, HealthLevel.L3)


@pytest.mark.parametrize("change", ["probe", "endpoint", "tcp_port"])
def test_mixed_endpoint_conflict_row(db, session, change):
    host, _, bid = _seed_serial_device(session)
    node = session.get(WireLogNode, host["node_id"])
    stale = session.get(WireLogPortBinding, bid)
    report = dict(com=stale.com_name, endpoint=stale.endpoint, health_state="online")
    stale.endpoint = "tcp://127.1:20027"
    stale.reach_ok = None
    session.commit()
    with db.session() as writer:
        current = writer.get(WireLogPortBinding, bid)
        if change == "endpoint":
            current.endpoint = "tcp://127.0.0.2:20027"
        elif change == "tcp_port":
            current.tcp_port = 20028
        current.reach_ok, current.reach_checked_at = True, utcnow()
        writer.commit()
        version = current.ownership_version or 0
    # 直接进入批量路径，刻意绕过 heartbeat 的锁内刷新，检验 ON CONFLICT 条件。
    assert stale.reach_ok is None
    _, probes = comres._bulk_upsert_comres_bindings(session, node, [report], None)
    assert not probes  # 计划阶段只看到等价别名
    session.commit()
    with db.session() as reader:
        b = reader.get(WireLogPortBinding, bid)
        assert (b.ownership_version or 0) == version + (change == "endpoint")
        if change == "probe":
            assert b.reach_ok is True and b.reach_checked_at == current.reach_checked_at
        else:
            assert b.reach_ok is None and b.reach_checked_at is None
