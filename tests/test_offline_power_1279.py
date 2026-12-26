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


def test_discovery_and_reclaim(db, session):
    d = setup_device(session)
    args = dict(device_id=d.device_id, force_offline=True)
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
    for obj, field, value in [(d, "locked", True), (d, "share_scope", "private"),
                              (inv, "registered", False), (inv, "detached_by_node", True),
                              (inv, "device_state", "absent"), (act, "enabled", False)]:
        original = getattr(obj, field)
        setattr(obj, field, value)
        session.commit()
        assert not catalog.list_devices(session, auth=auth)[0]["force_claimable"]
        with pytest.raises(DomainError):
            apply()
        setattr(obj, field, original)
        session.commit()
    for bad in [dict(target=d.device_id), dict(product_type="QM102V")]:
        with pytest.raises(DomainError):
            apply(**bad)
    result = apply()
    d.last_seen_at, d.health_level = utcnow(), "L3"
    session.commit()
    leasing.release(session, auth, result["lease"]["lease_id"])
    assert d.status == "available"


def test_force_requires_physical_target_and_firmware(db, session, monkeypatch):
    from app.domain import flash
    from app.models import QueueEntry
    d = setup_device(session)
    for selector in ({"device_id":"DBG-X"}, {"product_type":"QM102V"}, {"target":d.device_id}):
        assert db.call(USER, res_apply, force_offline=True, **selector)["error"] == "BAD_PARAM"
    d.model_class = "QM102V"
    session.commit()
    args = dict(device_id=d.device_id, force_offline=True)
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
