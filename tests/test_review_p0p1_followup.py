"""Follow-up：独立核实后的 P0/P1 回归（饥饿、attempts、extend、exc_class、token_state）。"""
from __future__ import annotations

import os
from datetime import timedelta
from pathlib import Path

import httpx
import pytest

from app.constants import LeaseState
from app.domain import comres, lease_serial, leasing, serial_token, wirelog
from app.domain.catalog import DomainError
from app.migrations import migrate
from app.models import Device, Lease, Principal, WireLogPortBinding
from app.utils import utcnow
from tests.conftest import register_device
from tests.mock_device import MockDevice


@pytest.fixture
def session(db):
    s = db.session()
    migrate(s)
    yield s
    s.close()


def _node_with_control(session, *, name="ctl", ip="10.9.8.11", com="COM3"):
    p = wirelog.provision_host(session, display_name=name, operator="t")
    comres.register(session, p["node_token"], {
        "node_id": p["node_id"],
        "local_ip": ip,
        "caps": {
            "local_token": "node-local",
            "serial_control": {
                "version": 1,
                "ports": {com: {"port_sn": "sn-1", "endpoint": f"tcp://{ip}:20001"}},
            },
        },
        "config": {"http_port": 8787},
        "ports": [{"com": com, "endpoint": f"tcp://{ip}:20001", "health_state": "online"}],
    })
    return p


def _add_lease(session, lease_id, device_id, *, pending=None, state=LeaseState.GRANTED, node_id=None):
    session.add(Device(device_id=device_id, display_name="fu", sn="SN" + lease_id[-8:], owner="t",
                       source="serial", status="available", health_level="L3",
                       created_at=utcnow()))
    if node_id:
        b = session.query(WireLogPortBinding).filter_by(node_id=node_id).one()
        b.bound_device_id = device_id
    principal = session.query(Principal).first()
    now = utcnow()
    lease = Lease(
        lease_id=lease_id, device_id=device_id, principal_id=principal.id,
        ttl_minutes=30, state=state, origin="agent",
        created_at=now, granted_at=now, expires_at=now + timedelta(minutes=30),
        serial_lifecycle_pending=pending,
        serial_touched_nodes=[node_id] if node_id else None,
    )
    session.add(lease)
    session.commit()
    return lease


def _due_pending(node_id, op="release", attempts=1, exhausted=False):
    return {
        "op": op,
        "nodes": [node_id],
        "attempts": attempts,
        "next_at": (utcnow() - timedelta(seconds=1)).isoformat(),
        "last_error": "SERIAL_UNREACHABLE",
        "exhausted": exhausted,
    }


def test_retry_not_starved_by_exhausted_pending(session, monkeypatch):
    p = _node_with_control(session, name="starve-exh")
    for i in range(80):
        _add_lease(
            session, f"L-exh{i:04d}", f"dev_exh_{i:04d}",
            pending=_due_pending(p["node_id"], exhausted=True, attempts=8),
            state=LeaseState.RELEASED,
        )
    _add_lease(
        session, "L-live0001", "dev_live_0001",
        pending=_due_pending(p["node_id"]),
        node_id=p["node_id"],
    )
    called = []

    def post(node, payload, **kw):
        called.append(payload.get("lease_id"))
        return {"released": True}

    monkeypatch.setattr(lease_serial, "_post", post)
    done = lease_serial.retry_pending_lifecycle(session, limit=20)
    assert done == 1
    assert called == ["L-live0001"]
    assert session.get(Lease, "L-live0001").serial_lifecycle_pending is None
    assert session.get(Lease, "L-exh0000").serial_lifecycle_pending["exhausted"] is True


def test_retry_not_starved_by_cleared_json_null_pending(session, monkeypatch):
    p = _node_with_control(session, name="starve-null")
    for i in range(80):
        lease = _add_lease(session, f"L-nul{i:04d}", f"dev_nul_{i:04d}", pending={"op": "release"})
        lease.serial_lifecycle_pending = None
    session.commit()
    _add_lease(
        session, "L-live0002", "dev_live_0002",
        pending=_due_pending(p["node_id"]),
        node_id=p["node_id"],
    )
    called = []

    def post(node, payload, **kw):
        called.append(payload.get("lease_id"))
        return {"released": True}

    monkeypatch.setattr(lease_serial, "_post", post)
    done = lease_serial.retry_pending_lifecycle(session, limit=20)
    assert done == 1
    assert called == ["L-live0002"]
    assert session.get(Lease, "L-live0002").serial_lifecycle_pending is None


def test_record_pending_resets_attempts_when_op_changes(session):
    p = _node_with_control(session, name="attempts")
    lease = _add_lease(session, "L-carry001", "dev_carry_001", node_id=p["node_id"])
    lease.serial_lifecycle_pending = _due_pending(p["node_id"], op="extend", attempts=7)
    session.commit()
    lease_serial._record_pending(lease, "release", [p["node_id"]], "SERIAL_UNREACHABLE")
    pending = lease.serial_lifecycle_pending
    assert pending["op"] == "release"
    assert pending["attempts"] == 1
    assert pending["exhausted"] is False


def test_lifecycle_release_does_not_inherit_extend_attempts(session, monkeypatch):
    p = _node_with_control(session, name="rel-reset")
    lease = _add_lease(session, "L-carry002", "dev_carry_002", node_id=p["node_id"])
    lease.serial_lifecycle_pending = _due_pending(p["node_id"], op="extend", attempts=7)
    session.commit()

    def post(node, payload, **kw):
        raise DomainError("SERIAL_UNREACHABLE", "down")

    monkeypatch.setattr(lease_serial, "_post", post)
    lease_serial.lifecycle(session, lease, "release")
    session.commit()
    pending = session.get(Lease, "L-carry002").serial_lifecycle_pending
    assert pending["op"] == "release"
    assert pending["attempts"] == 1
    assert pending["exhausted"] is False


def test_retry_clears_extend_when_lease_not_active(session, monkeypatch):
    p = _node_with_control(session, name="ext-rel")
    _add_lease(
        session, "L-extrel02", "dev_extrel_02",
        pending=_due_pending(p["node_id"], op="extend"),
        state=LeaseState.RELEASED,
        node_id=p["node_id"],
    )
    seen = []

    def post(node, payload, **kw):
        seen.append(payload.get("op"))
        return {"ok": True, "released": True}

    monkeypatch.setattr(lease_serial, "_post", post)
    lease_serial.retry_pending_lifecycle(session, limit=20)
    assert seen == []
    assert session.get(Lease, "L-extrel02").serial_lifecycle_pending is None


def test_exc_class_dns_and_tls_before_connect():
    assert lease_serial._exc_class(
        httpx.ConnectError("[Errno -2] Name or service not known")
    ) == "dns"
    assert lease_serial._exc_class(
        httpx.ConnectError("[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed")
    ) == "tls"
    assert lease_serial._exc_class(
        httpx.ConnectError("[Errno 111] Connection refused")
    ) == "connect"
    assert lease_serial._exc_class(httpx.TimeoutException("timed out")) == "timeout"


def test_apply_lease_serial_token_state_matches_top_level(db, monkeypatch):
    from app.mcp.server import res_apply

    dev = MockDevice(model="QM102V").start()
    try:
        reg = register_device(db, "user01@corp.com", dev, "302-P0-F4", "owner@corp.com")

        def boom(*a, **k):
            raise RuntimeError("mcp down")

        monkeypatch.setattr(serial_token, "provision", boom)
        r = db.call("user01@corp.com", res_apply, target=reg["device_id"],
                    purpose="p1-token-nested", expected_minutes=20)
        assert r["state"] == "GRANTED", r
        assert r["serial_token_state"] == "failed"
        assert r["lease"]["serial_token_state"] == r["serial_token_state"]
        assert "rt_" not in str(r)
        s = db.session()
        try:
            mine = leasing.my_leases(s, db.auth("user01@corp.com"))
            hit = next(x for x in mine if x["lease_id"] == r["lease"]["lease_id"])
            assert hit["serial_token_state"] == "failed"
        finally:
            s.close()
    finally:
        dev.stop()


def test_dsh_lease_serial_codes_are_subset_of_tres():
    override = os.getenv("DESKSERIALHUB_ROOT")
    default_root = Path(__file__).resolve().parents[1] / "vendor" / "deskserialhub"
    root = Path(override).expanduser().resolve() if override else default_root
    codes_path = root / "elsb" / "core" / "lease_serial_codes.py"
    if not codes_path.is_file():
        pytest.skip(f"no DSH lease_serial_codes.py under {root}")
    ns = {}
    exec(codes_path.read_text(encoding="utf-8"), ns)
    dsh = set(ns["LEASE_SERIAL_CODES"])
    tres = set(lease_serial.LEASE_SERIAL_CODES)
    missing = sorted(dsh - tres)
    assert not missing, missing
