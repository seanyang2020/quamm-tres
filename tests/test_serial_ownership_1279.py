from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier

import pytest

from app.domain import association, comres, debug_binding, node_res, wirelog
from app.domain.catalog import DomainError
from app.models import DebugDevice, DebugResourceBinding, WireLogPortBinding, WireLogAudit
from app.utils import utcnow
from test_wirelog_bind_mac import _make_binding, _prov, _seed_device, session


def request(s, b, d):
    info = next(r for r in association.options(s, d.device_id)["items"]
                if r["slot"] == b.slot and r["node_id"] == b.node_id)
    return dict(slot=b.slot, device_id=d.device_id, confirm=True, force=True, reason="现场核对",
                expected_owner_type=info["owner_type"], expected_owner_device_id=info["owner_device_id"],
                expected_revision=info["revision"])


def resource(n, key):
    return dict(kind="tcp-com", key=key, node_id=n, resource_id=key, device_name="fixture")


def test_capacity_detach_replace_aba(session):
    s = session
    n = _prov(s)["node_id"]
    d, other = _seed_device(s), _seed_device(s)
    ports = [_make_binding(s, n, i) for i in (3, 5, 9, 11)]
    for p in ports[:3]:
        wirelog.bind_port(s, n, p.slot, d.device_id)
    wirelog.bind_port(s, n, 3, d.device_id)
    with pytest.raises(DomainError):
        wirelog.bind_port(s, n, 11, d.device_id)
    body = request(s, ports[3], d)
    body["replace"] = dict(node_id=n, slot=5, expected_revision=request(s, ports[1], d)["expected_revision"])
    wirelog.force_bind(s, n, body, "admin")
    assert ports[1].manual_state == "manual_detach"
    assert sum(bool(b.bound_device_id) for b in ports) == 3
    ports[0].detached_by_node = True
    s.commit()
    wirelog.bind_port(s, n, 5, d.device_id)
    assert not node_res.clear_tcp_com_detached(ports[0])
    stale = request(s, ports[1], other)
    wirelog.force_bind(s, n, stale, "admin")
    wirelog.force_bind(s, n, request(s, ports[1], d), "admin")
    with pytest.raises(DomainError):
        wirelog.force_bind(s, n, stale, "admin")
    assert s.query(WireLogAudit).filter_by(action="force_bind").count() == 3


def test_virtual_migration_and_rollback(session, monkeypatch):
    s = session
    n = _prov(s)["node_id"]
    d = _seed_device(s)
    p = _make_binding(s, n)
    rows = [resource(n, "slot1"), resource(n, "COM8")]
    profile = DebugDevice(device_id="DBG-A", principal_id=1, lease_id="ended", purpose="test",
                          resources=rows, expires_at=utcnow() + timedelta(days=1))
    s.add(profile)
    debug_binding.replace(s, "DBG-A", rows)
    p.com_name = "COM7"
    s.commit()
    with pytest.raises(DomainError):
        debug_binding.replace(s, "DBG-B", [resource(n, " com 7 ")])
    with pytest.raises(DomainError):
        wirelog.bind_port(s, n, 1, d.device_id)
    body = request(s, p, d)
    assert body["expected_owner_type"] == "virtual"
    with monkeypatch.context() as patch:
        patch.setattr(wirelog, "_audit", lambda *a, **kw: 1 / 0)
        with pytest.raises(ZeroDivisionError):
            wirelog.force_bind(s, n, body, "admin")
        s.rollback()
    assert not p.bound_device_id and len(profile.resources) == 2
    wirelog.force_bind(s, n, body, "admin")
    debug_binding.backfill(s)
    assert p.bound_device_id == d.device_id and profile.resources == rows[1:]
    assert not debug_binding.serial_bound(s, p)
    b = _make_binding(s, n, 2)
    b.com_name = "COM8"
    s.commit()
    with pytest.raises(DomainError, match="最后"):
        wirelog.force_bind(s, n, request(s, b, d), "admin")


def test_serial_race(db, session):
    n = _prov(session)["node_id"]
    did = _seed_device(session).device_id
    _make_binding(session, n)
    barrier = Barrier(2)

    def claim(virtual):
        with db.session() as s:
            barrier.wait(timeout=5)
            try:
                if virtual:
                    debug_binding.replace(s, "DBG-B", [resource(n, "slot1")])
                else:
                    wirelog.bind_port(s, n, 1, did)
                s.commit()
                return True
            except DomainError:
                s.rollback()
                return False

    with ThreadPoolExecutor(2) as pool:
        assert sum(pool.map(claim, [False, True])) == 1
    session.expire_all()
    assert bool(session.query(WireLogPortBinding).one().bound_device_id) != bool(session.query(DebugResourceBinding).count())


def test_manual_protection(session):
    n = _prov(session)["node_id"]
    d = _seed_device(session)
    b = _make_binding(session, n)
    wirelog.bind_port(session, n, 1, d.device_id)
    for report in [{}, {"identity_state": "unknown"}, {"identity_state": "fresh", "sn": "different"}]:
        wirelog.reconcile_identity(session, n, 1, report)
        comres._apply_auto_match(session, b, report, None)
        assert b.bound_device_id == d.device_id
    wirelog.detach_binding(session, n, 1)
    assert not comres._apply_auto_match(session, b, {"mac": "aa:bb:cc:dd:ee:ff"}, None)["bound"]


def test_api_confirmation_holder_and_config(session, db):
    from app import serial_tcp
    from app.models import DeviceSerialPort
    from test_powerres import _api_client, _cookie
    s = session
    n = _prov(s)["node_id"]
    a, d = _seed_device(s), _seed_device(s)
    p = _make_binding(s, n)
    p.endpoint, p.bound_device_id = "tcp://127.0.0.1:9279", a.device_id
    for slot, source, role in [(1, None, "log"), (7, p.id, "log"), (14, None, "power")]:
        s.add(DeviceSerialPort(device_id=a.device_id, slot=slot, endpoint=p.endpoint,
                               wirelog_binding_id=source, role=role, created_at=utcnow()))
    s.commit()
    body = request(s, p, d)
    url = f"/api/wirelog/nodes/{n}/force-bind"
    with _api_client(db) as client:
        assert client.post(url, json=body, cookies=_cookie(db, False)).status_code == 403
        admin = _cookie(db, True)
        for field in ("reason", "confirm", "force", "expected_revision", "expected_owner_type", "expected_owner_device_id"):
            invalid = {k: v for k, v in body.items() if k != field}
            assert client.post(url, json=invalid, cookies=admin).status_code in (400, 409)
        key = "tcp:127.0.0.1:9279"
        serial_tcp.acquire(key, "test")
        try:
            assert client.post(url, json=body, cookies=admin).status_code in (400, 409)
        finally:
            serial_tcp.release(key, "test")
        result = client.post(url, json=body, cookies=admin)
        assert result.status_code == 200, result.text
    assert {p.slot for p in s.query(DeviceSerialPort)} == {1, 14}


def test_virtual_limits_and_legacy(session):
    s = session
    n = _prov(s)["node_id"]
    rows = [resource(n, f"COM{i}") for i in range(4)]
    for invalid in (rows, rows * 5, [dict(r, kind="powercom") for r in rows]):
        with pytest.raises(DomainError):
            debug_binding.replace(s, "DBG-test", invalid)
    s.add(DebugDevice(device_id="DBG-test", principal_id=1, lease_id="ended", purpose="test",
                      resources=rows, expires_at=utcnow() + timedelta(days=1)))
    debug_binding.backfill(s)
    debug_binding.replace(s, "DBG-test", rows, reuse=True)
    with pytest.raises(DomainError):
        debug_binding.replace(s, "DBG-test", rows)
    debug_binding.replace(s, "DBG-test", rows[:3])
    assert s.query(DebugResourceBinding).count() == 3


def test_concurrent_capacity(db, session):
    n = _prov(session)["node_id"]
    did = _seed_device(session).device_id
    for slot in range(1, 5):
        _make_binding(session, n, slot)
        if slot < 3:
            wirelog.bind_port(session, n, slot, did)
    barrier = Barrier(2, timeout=5)

    def bind(slot):
        with db.session() as s:
            barrier.wait()
            try:
                wirelog.bind_port(s, n, slot, did)
                return True
            except DomainError:
                return False

    with ThreadPoolExecutor(2) as pool:
        assert sum(pool.map(bind, [3, 4])) == 1
    assert session.query(WireLogPortBinding).filter_by(bound_device_id=did).count() == 3


@pytest.mark.parametrize("state", ["RESERVED", "GRANTED", "EXPIRING", "RELEASING"])
def test_virtual_busy_is_not_static_ownership(session, state):
    from app.models import DebugLease
    s = session
    n = _prov(s)["node_id"]
    d, p = _seed_device(s), _make_binding(s, n)
    rows = [resource(n, "slot1"), resource(n, "COM8")]
    now = utcnow()
    s.add(DebugDevice(device_id="DBG-test", principal_id=1, lease_id="busy", purpose="test",
                      resources=rows, expires_at=now + timedelta(days=1)))
    s.add(DebugLease(device_id="DBG-test", principal_id=1, credential_id=1, lease_id="busy", state=state,
                     purpose="test", origin="web", resources=rows, created_at=now, last_heartbeat_at=now,
                     expires_at=now + timedelta(minutes=10)))
    debug_binding.backfill(s)
    s.commit()
    item, = association.options(s, d.device_id)["items"]
    assert item["owner_type"] == "virtual" and item["runtime_busy"] and not item["can_force_rebind"]
    with pytest.raises(DomainError):
        wirelog.force_bind(s, n, request(s, p, d), "admin")
    assert not p.bound_device_id


def test_association_options_node_and_keyword(session):
    from app.api.wirelog_router import association_options
    from app.models import WireLogNode

    target, owner = _seed_device(session), _seed_device(session)
    first, second = [_prov(session, name)["node_id"] for name in ("desk-a", "desk-b")]
    node = session.get(WireLogNode, first)
    node.ip, node.status = "192.0.2.1", "offline"
    port = _make_binding(session, first, 5)
    port.com_name = "COM19"
    port.bound_device_id = owner.device_id
    _make_binding(session, second, 5)
    args = dict(session=session, device_id=target.device_id)
    full = association_options(**args)
    assert full == association.options(session, target.device_id)
    assert {r["node_id"] for r in full["items"]} == {first, second}
    expected = [r for r in full["items"] if r["node_id"] == first]
    assert expected[0]["node_ip"] == node.ip and expected[0]["node_status"] == "offline"
    assert expected[0]["revision"] and expected[0]["can_force_rebind"]
    for q in (None, " com19 ", owner.device_id.upper(), "5"):
        assert association_options(**args, node_id=first, q=q) == {"items": expected}
    assert association_options(**args, node_id=second, q="COM19") == {"items": []}
    assert association_options(**args, node_id="missing") == {"items": []}
