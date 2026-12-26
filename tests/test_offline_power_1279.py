from datetime import timedelta

import pytest

from app.domain import leasing, catalog
from app.domain.catalog import DomainError
from app.mcp.server import res_apply, res_list_devices, res_release
from app.models import WireLogNode, PowerResInventory, Lease, SerialAction
from app.utils import utcnow
from test_powerres_binding_note import _bind, _add_node, _add_device, session

USER = "user01@corp.com"


def setup_device(s):
    n = _add_node(s)["node_id"]
    d = _add_device(s)
    s.commit()
    _bind(s, n, d)
    node = s.get(WireLogNode, n)
    node.status, node.last_heartbeat_at = "online", utcnow()
    d.status, d.health_level = "offline", "L0"
    s.commit()
    return d


@pytest.mark.parametrize("options", [{}, {"force_offline": True}])
def test_discovery_and_reclaim(db, session, options):
    d = setup_device(session)
    args = dict(device_id=d.device_id, **options)
    row, = db.call(USER, res_list_devices, limit=1)
    assert row["force_claimable"] and row["power_controlled"] and not row["claimable"]
    assert not db.call(USER, res_list_devices, include_force_claimable=False)
    result = db.call(USER, res_apply, **args)
    assert "res_serial_action" in result["power_hint"] and result["power_channels"]
    lid = result["lease"]["lease_id"]
    assert db.call(USER, res_apply, **args)["lease"]["lease_id"] == lid
    assert db.call(USER, res_release, lease_id=lid)["ok"]
    session.refresh(d)
    assert d.status == "offline"
    result = leasing.web_apply(session, db.auth(USER), **args)
    assert result["lease"]["ttl_minutes"] == 5
    lease = session.get(Lease, result["lease"]["lease_id"])
    lease.expires_at = utcnow() - timedelta(hours=1)
    session.commit()
    leasing.expire_scan(session)
    assert lease.state == "EXPIRING"
    leasing.expire_scan(session)
    session.refresh(d)
    assert d.status == "offline"


def test_power_gates(db, session):
    d = setup_device(session)
    auth = db.auth(USER)

    def apply(**kw):
        return leasing.apply(session, auth, device_id=d.device_id, force_offline=True, agent_info="tests", **kw)

    for status in ("ignored", "retired", "maintenance", "pending", "pending_removal", "occupied"):
        d.status = status
        session.commit()
        with pytest.raises(DomainError):
            apply()
    d.status = "offline"
    session.commit()
    inv = session.query(PowerResInventory).one()
    act = session.query(SerialAction).filter_by(action_key="power_on").one()
    node = session.get(WireLogNode, inv.node_id)
    for obj, field, value in [(d, "locked", True), (d, "share_scope", "private"),
                              (inv, "registered", False), (inv, "detached_by_node", True),
                              (node, "status", "offline"), (inv, "state", "offline"),
                              (inv, "state", "hub_offline"), (inv, "state", "hub_absent"),
                              (act, "steps", []), (act, "steps", [{"hex": "A"}]),
                              (inv, "device_state", "absent"), (act, "enabled", False)]:
        original = getattr(obj, field)
        setattr(obj, field, value)
        session.commit()
        assert not catalog.list_devices(session, auth=auth)[0]["force_claimable"]
        with pytest.raises(DomainError):
            apply()
        with pytest.raises(DomainError):
            leasing.apply(session, auth, device_id=d.device_id, agent_info="tests")
        assert not session.query(Lease).count()
        setattr(obj, field, original)
        session.commit()
    for bad in [dict(target=d.device_id), dict(product_type="QM102V")]:
        with pytest.raises(DomainError):
            apply(**bad)
    result = apply()
    d.last_seen_at, d.health_level = utcnow(), "L3"
    from app.domain import serial_link
    serial_link.record_adb_probe(d, utcnow())
    session.commit()
    leasing.release(session, auth, result["lease"]["lease_id"])
    assert d.status == "available"


@pytest.mark.parametrize("force", [True, False])
def test_force_requires_physical_target_and_firmware(db, session, monkeypatch, force):
    from app.domain import flash
    from app.models import QueueEntry
    d = setup_device(session)
    for selector in ({"device_id":"DBG-X"}, {"product_type":"QM102V"}, {"target":d.device_id}):
        assert db.call(USER, res_apply, force_offline=True, **selector)["error"] == "BAD_PARAM"
    d.model_class = "QM102V"
    session.commit()
    args = dict(device_id=d.device_id, force_offline=force)
    assert db.call(USER, res_apply, **args, require={"screen":False})["error"] == "NO_MATCHING_DEVICE"
    monkeypatch.setattr(flash, "evaluate_version", lambda *a: {"state":"INCOMPATIBLE"})
    assert db.call(USER, res_apply, **args)["error"] == "NO_COMPATIBLE_DEVICE"
    assert not session.query(QueueEntry).count() and not session.query(Lease).count()


def test_concurrent_users_never_queue(db, session):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from app.models import QueueEntry
    did = setup_device(session).device_id
    barrier = Barrier(2, timeout=5)

    def claim(email):
        barrier.wait()
        return db.call(email, res_apply, device_id=did, force_offline=True)

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(claim, [USER, "user02@corp.com"]))
    assert sum(r.get("state") == "GRANTED" for r in results) == 1
    assert session.query(Lease).count() == 1
    assert not session.query(QueueEntry).count()


@pytest.mark.parametrize("end", ["heartbeat", "credential", "admin", "orphan"])
def test_no_false_recovery(session, db, end):
    from app.runtime_config import set_runtime_value
    from app.domain import serial
    auth = db.auth(USER)
    d = setup_device(session)
    result = leasing.web_apply(session, auth, d.device_id, force_offline=True)
    lid = result["lease"]["lease_id"]
    plan = serial.run_action(session, d.device_id, "power_on", by=USER, lease_id=lid,
                             slot=result["power_channels"][0]["slot"], dry_run=True)
    assert plan["steps"]
    lease = session.get(Lease, lid)
    if end == "heartbeat":
        set_runtime_value(session, "heartbeat_required", True)
        lease.last_heartbeat_at = utcnow() - timedelta(days=2)
        session.commit()
        assert leasing.heartbeat_scan(session) == 1
    elif end == "credential":
        assert lid in leasing.force_release_credential_leases(session, auth.credential.id, "test")
        session.commit()
    elif end == "admin":
        auth.is_admin = True
        leasing.force_release(session, auth, lid, "test")
    else:
        lease.state = "EXPIRED"
        session.commit()
        leasing.orphan_scan(session)
    session.refresh(d)
    assert d.status == "offline"


@pytest.mark.parametrize("state,ch,frame", [("on", 4, "A00401A5"), ("degraded", 3, "A00301A4")])
def test_offline_power_on(db, session, monkeypatch, state, ch, frame):
    from unittest.mock import Mock
    from app import serial_tcp
    from app.domain import capabilities, powerres
    from app.mcp.server import res_serial_action
    from test_powerres import _seed

    nid = _add_node(session)["node_id"]
    d = _add_device(session)
    session.commit()
    endpoint = f"tcp://127.0.0.1:926{ch}"
    _seed(session, nid, ch=ch, endpoint=endpoint, power_dev="bull1")
    powerres.bind(session, nid, "bull1", ch, endpoint, device_id=d.device_id)
    node = session.get(WireLogNode, nid)
    node.status, node.last_heartbeat_at = "online", utcnow()
    d.status, d.health_level = "offline", "L0"
    inv = session.query(PowerResInventory).one()
    inv.state = state
    session.commit()
    card, = [i for i in capabilities.build_snapshot(session, d.device_id)["items"] if i["kind"] == "power"]
    expected = "available" if state == "on" else "degraded"
    assert card["status"] == expected
    from app.mcp.server import res_device_info
    detail = db.call(USER, res_device_info, device_id=d.device_id)["capabilities"]
    assert detail["summary"]["power"] == expected
    assert detail["summary"]["adb"] in ("degraded", "unavailable")
    row, = db.call(USER, res_list_devices)
    assert row["force_claimable"] and row["capabilities_summary"]["power"] == expected
    conn = Mock()
    conn.recv.return_value = b""
    monkeypatch.setattr(serial_tcp, "_open", lambda *a, **kw: (conn, "tcp"))
    args = dict(device_id=d.device_id)
    grant = db.call(USER, res_apply, **args)
    assert grant["state"] == "GRANTED" and "power_on" in grant["power_hint"]
    channel, = grant["power_channels"]
    assert (channel["power_dev"], channel["channel"]) == ("bull1", ch)
    assert db.call(USER, res_apply, **args)["power_channels"] == [channel]
    result = db.call(USER, res_serial_action, device_id=d.device_id, lease_id=channel["lease_id"],
                     action_key="power_on", slot=channel["slot"])
    assert result["result"] == "ok"
    conn.sendall.assert_called_once_with(bytes.fromhex(frame))
    inv.detached_by_node = True
    session.commit()
    assert db.call(USER, res_apply, **args)["power_channels"] == []


@pytest.mark.parametrize("key", ["tcp:127.0.0.1:9262", "powerres:{nid}:relay1:2"])
def test_busy_power(db, session, key):
    from app import serial_tcp
    d = setup_device(session)
    key = key.format(nid=session.query(PowerResInventory).one().node_id)
    serial_tcp.acquire(key, "other")
    try:
        assert not catalog.list_devices(session, auth=db.auth(USER))[0]["force_claimable"]
        from app.domain import capabilities
        assert capabilities.build_snapshot(session, d.device_id)["summary"]["power"] == "unavailable"
        for options in ({}, {"force_offline": True}):
            assert "error" in db.call(USER, res_apply, device_id=d.device_id, **options)
        assert not session.query(Lease).count()
    finally:
        serial_tcp.release(key, "other")


@pytest.mark.parametrize("web", [True, False])
@pytest.mark.parametrize("powered,status", [(True, "available"), (False, "available"), (False, "offline")])
def test_display_offline_direct_never_queues(db, session, web, powered, status):
    from app.models import QueueEntry
    d = setup_device(session) if powered else _add_device(session)
    d.source, d.status, d.health_level = "serial", status, "L3"
    session.commit()
    if powered:
        row, = db.call(USER, res_list_devices)
        assert row["status"] == "offline" and row["force_claimable"]
    if web:
        if powered:
            result = leasing.web_apply(session, db.auth(USER), d.device_id)
        else:
            with pytest.raises(DomainError, match="电源"):
                leasing.web_apply(session, db.auth(USER), d.device_id)
    else:
        result = db.call(USER, res_apply, device_id=d.device_id)
        if not powered:
            assert result["error"] == "OFFLINE_FORCE_UNSUPPORTED"
    if powered:
        assert result["state"] == "GRANTED" and result["lease"]["force_offline"]
    assert not session.query(QueueEntry).count()


@pytest.mark.parametrize("event,end", [
    ("heartbeat", "release"), ("heartbeat", "expire"), ("heartbeat", "timeout"),
    ("failure", "release"), ("tcp", "release"), ("link", "release"),
    ("future", "release"), ("future", "expire"), ("future", "timeout"),
    ("future_tcp", "release"), ("minor_skew", "release"),
])
def test_recovery_evidence(db, session, event, end):
    from app.models import WireLogPortBinding
    from app.runtime_config import set_runtime_value
    d = setup_device(session)
    d.source, d.health_level = "serial", "L3"
    b = WireLogPortBinding(node_id=session.query(WireLogNode).one().node_id, slot=1,
                           bound_device_id=d.device_id, endpoint="tcp://127.0.0.1:9100",
                           health_state="online", reach_ok=True,
                           reach_checked_at=utcnow() - timedelta(days=2))
    session.add(b)
    session.commit()
    skew = event in ("future", "future_tcp", "minor_skew")
    if skew:
        from app.domain import comres
        node = session.get(WireLogNode, b.node_id)
        stamp = utcnow() + timedelta(seconds=3 if event == "minor_skew" else 120)
        report = dict(slot=1, endpoint=b.endpoint, link_state="ok", link_checked_at=stamp.isoformat(),
                      health_state="online")
        comres._upsert_comres_binding(session, node, report.copy(), None)
        session.commit()
        assert b.link_checked_at == stamp
    auth = db.auth(USER)
    lid = leasing.web_apply(session, auth, d.device_id)["lease"]["lease_id"]
    l = session.get(Lease, lid)
    if skew:
        for _ in range(2):
            comres._bulk_upsert_comres_bindings(session, node, [report.copy()], None)
            session.commit()
            assert b.link_checked_at == b.link_rejected_until == stamp
        if event == "future_tcp":
            b.reach_ok, b.reach_checked_at = True, utcnow()
    b.last_checked_at = d.last_seen_at = utcnow()
    if event in ("failure", "tcp"):
        b.reach_ok, b.reach_checked_at = event == "tcp", utcnow()
    if event == "link":
        b.link_state, b.link_checked_at = "ok", utcnow()
    recovered = event in ("tcp", "link", "future_tcp")
    if not recovered:
        other = db.auth("user02@corp.com")
        q = leasing.enqueue(session, other.principal, other.credential.id, "device", d.device_id, None)
    if end == "expire":
        l.expires_at = utcnow() - timedelta(hours=1)
        session.commit()
        leasing.expire_scan(session)
        leasing.expire_scan(session)
    elif end == "timeout":
        set_runtime_value(session, "heartbeat_required", True)
        l.last_heartbeat_at = utcnow() - timedelta(days=1)
        session.commit()
        assert leasing.heartbeat_scan(session) == 1
    else:
        session.commit()
        leasing.release(session, auth, lid)
    session.refresh(d)
    assert d.status == ("available" if recovered else "offline")
    if not recovered:
        from app.domain import serial_link
        serial_link.reconcile_devices(session, [d.device_id])
        assert d.status == "offline"
        session.refresh(q)
        assert q.state == "QUEUED" and session.query(Lease).count() == 1


def test_concurrent_quota(db, session):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from app.models import Principal, QueueEntry
    d = setup_device(session)
    other = _add_device(session, "second")
    other.ip, other.status = "10.0.0.51", "offline"
    session.query(Principal).filter_by(email=USER).one().quota = 1
    session.commit()
    node = _add_node(session, "second-node")["node_id"]
    _bind(session, node, other, ch=3, endpoint="tcp://127.0.0.1:9263")
    hub = session.get(WireLogNode, node)
    hub.status, hub.last_heartbeat_at = "online", utcnow()
    session.commit()
    assert len(db.call(USER, res_list_devices)) == 2
    barrier = Barrier(2, timeout=5)

    def claim(did):
        barrier.wait()
        return db.call(USER, res_apply, device_id=did)

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(claim, [d.device_id, other.device_id]))
    assert {r.get("error", r.get("state")) for r in results} == {"GRANTED", "QUOTA_EXCEEDED"}
    assert session.query(Lease).count() == 1 and not session.query(QueueEntry).count()


def test_web_online_require(db, session):
    d = _add_device(session)
    d.model_class = "QM102V"
    session.commit()
    with pytest.raises(DomainError, match="能力"):
        leasing.web_apply(session, db.auth(USER), d.device_id, require={"screen": False})


@pytest.mark.parametrize("event", ["old", "wrong_ip", "heartbeat"])
def test_adb_recovery_requires_verified_target(db, session, event):
    from app.domain import serial_link
    d = setup_device(session)
    auth = db.auth(USER)
    serial_link.record_adb_probe(d, utcnow() - timedelta(seconds=10))
    session.commit()
    lid = leasing.web_apply(session, auth, d.device_id)["lease"]["lease_id"]
    d.last_seen_at, d.health_level = utcnow(), "L3"
    if event == "wrong_ip":
        serial_link.record_adb_probe(d, utcnow())
        d.ip = "10.0.0.52"
    elif event == "heartbeat":
        serial_link.record_adb_probe(d, None)
    session.commit()
    leasing.release(session, auth, lid)
    assert d.status == "offline"


def test_future_replay_after_clock_catches_up(session, monkeypatch):
    from app.domain import comres, serial_link
    d = setup_device(session)
    node = session.query(WireLogNode).one()
    now = utcnow()
    stamp = now + timedelta(minutes=2)
    report = dict(slot=1, com="COM3", endpoint="tcp://localhost:9211", health_state="online",
                  link_state="ok", link_checked_at=stamp.isoformat())

    def receive(port):
        rows, _ = comres._bulk_upsert_comres_bindings(session, node, [port.copy()], None)
        session.commit()
        return rows[0]

    b = receive(report)
    b.bound_device_id = d.device_id
    session.commit()
    receive({k: v for k, v in report.items() if k != "link_checked_at"})
    later = stamp + timedelta(seconds=1)
    monkeypatch.setattr(comres, "utcnow", lambda: later)
    monkeypatch.setattr(serial_link, "utcnow", lambda: later)
    b = receive(report)
    assert b.link_checked_at == b.link_rejected_until == stamp
    assert not serial_link.binding_link_ok(b, node, since=now)
    b = receive(dict(report, link_checked_at=later.isoformat()))
    assert serial_link.binding_link_ok(b, node, since=now)


def test_offline_lease_blocks_stale_cleanup(db, session):
    from app.domain import powerres
    from app.models import PowerResBinding, DeviceSerialPort
    d = setup_device(session)
    nid = session.query(PowerResBinding).one().node_id
    result = db.call(USER, res_apply, device_id=d.device_id, force_offline=True)
    powerres.sync_inventory(session, nid, [])
    assert powerres.reconcile(session, dry_run=False)["skipped"] == 1
    assert session.query(DeviceSerialPort).one().enabled
    assert db.call(USER, res_release, lease_id=result["lease"]["lease_id"])["ok"]
    assert powerres.reconcile(session, dry_run=False)["disabled"] == 1
