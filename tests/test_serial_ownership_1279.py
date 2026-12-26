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
    assert {p.slot for p in s.query(DeviceSerialPort).filter_by(device_id=a.device_id)} == {1, 14}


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


@pytest.mark.parametrize("binding,manual", [
    ("tcp://127.0.0.1:9211", "127.0.0.1:9211"),
    ("tcp://127.0.0.1:9211", "127.0.0.1:09211"),
    ("tcp://127.0.0.1:9211", "127.1:09211"),
    ("tcp://[2001:DB8::1]:9211", "2001:0db8:0:0:0:0:0:1:09211"),
    ("tcp://[FE80::1%02]:9211", "fe80:0:0:0:0:0:0:1%2:09211"),
    (" TELNET:// Host.Example :009211 ", "tcp://host.example:9211"),
])
def test_migrated_serial_access(session, binding, manual):
    from app.domain import serial
    from app.models import DeviceSerialPort, SerialAction
    from app import serial_tcp
    serial_tcp.acquire(binding, "owner")
    try:
        assert serial_tcp.holder_of(manual)["holder"] == "owner"
        with pytest.raises(serial_tcp.SerialBusy):
            serial_tcp.acquire(manual, "other")
    finally:
        serial_tcp.force_release(manual)
    s = session
    n = _prov(s)["node_id"]
    a, d = _seed_device(s), _seed_device(s)
    p = _make_binding(s, n)
    p.endpoint = binding
    s.commit()
    wirelog.bind_port(s, n, 1, a.device_id)
    derived = s.query(DeviceSerialPort).one()
    assert derived.wirelog_binding_id == p.id
    for slot, role, source in [(2, "mode", None), (3, "log", p.id), (4, "power", None)]:
        port = DeviceSerialPort(device_id=a.device_id, slot=slot, role=role, wirelog_binding_id=source,
                                endpoint=manual, created_at=utcnow())
        s.add(port)
        s.flush()
        s.add(SerialAction(port_id=port.id, action_key="test", steps=[{"data":"01","encoding":"hex"}]))
    s.commit()
    assert serial.run_action(s, a.device_id, "test", by="a", slot=2, dry_run=True)["steps"]
    assert association.options(s, d.device_id)["items"][0]["configuration_conflict"]
    wirelog.force_bind(s, n, request(s, p, d), "admin")
    old = s.query(DeviceSerialPort).filter_by(device_id=a.device_id).all()
    assert {p.slot for p in old} == {2, 3, 4}
    assert s.query(SerialAction).count() == 3
    for port in old:
        assert not port.enabled and port.health_state == "conflict"
        # A stale client re-enabling the row cannot override live ownership.
        port.enabled, port.health_state = True, "unknown"
        s.flush()
        with pytest.raises(DomainError, match="归属"):
            serial.release_device_ports(s, a.device_id, actor="old", slot=port.slot)
        for fn, args, kw in [(serial.run_action, ["test"], dict(dry_run=True)),
                             (serial.read_serial, [], {}), (serial.probe_port, [], {})]:
            with pytest.raises(DomainError, match="归属"):
                fn(s, a.device_id, *args, by="old", slot=port.slot, **kw)


def test_equivalent_holders():
    from app import serial_tcp
    from app.domain import serial
    key = serial._dict_hold_key({"endpoint": " TeLnEt:// LoCALhost :009211 "})
    assert key == "tcp:localhost:9211"
    serial_tcp.acquire(key, "a")
    try:
        assert serial_tcp.holder_of(" localhost :009211 ")["holder"] == "a"
        assert serial_tcp.holder_of("tcp://LOCALHOST:09211")["holder"] == "a"
        with pytest.raises(serial_tcp.SerialBusy):
            serial_tcp.acquire("tcp:localhost:09211", "b")
    finally:
        serial_tcp.release("tcp:LOCALHOST:9211", "a")


def test_bulk_aba(session):
    from app.models import WireLogNode
    n = _prov(session)["node_id"]
    node = session.get(WireLogNode, n)
    d = _seed_device(session)

    def update(name):
        comres._bulk_upsert_comres_bindings(session, node, [
            dict(com=name, endpoint="tcp://10.0.0.51:9234", slot=1)], "10.0.0.51")
        session.commit()
        return session.query(WireLogPortBinding).one()

    p = update("COM1")
    body = request(session, p, d)
    update("COM2")
    update("COM1")
    assert p.ownership_version >= 2
    with pytest.raises(DomainError, match="刷新"):
        wirelog.force_bind(session, n, body, "admin")


def test_concurrent_force_admins(db, session):
    n = _prov(session)["node_id"]
    p = _make_binding(session, n)
    bodies = [request(session, p, _seed_device(session)) for _ in range(2)]
    barrier = Barrier(2, timeout=5)

    def bind(body):
        with db.session() as s:
            barrier.wait()
            try:
                wirelog.force_bind(s, n, body, "admin")
                return True
            except DomainError as exc:
                assert exc.code == "WL_PORT_CONFLICT"
                return False

    with ThreadPoolExecutor(2) as pool:
        assert sum(pool.map(bind, bodies)) == 1


@pytest.mark.parametrize("other", ["force", "acquire"])
def test_concurrent_idle_power_and_force(db, session, monkeypatch, other):
    from app.domain import debug
    from app.models import DebugLease, PowerResLease
    from test_powerres import _seed_multi
    n = _prov(session)["node_id"]
    _seed_multi(session, n)
    p, d = _make_binding(session, n), _seed_device(session)
    auth = db.auth("user01@corp.com")
    power = dict(resource(n, "relay1:CH1"), kind=debug.POWER, power_dev="relay1", channel=1)
    rows = [resource(n, "slot1"), power]
    now = utcnow()
    did = "DBG-POWER"
    session.add(DebugDevice(device_id=did, principal_id=auth.principal.id, lease_id="idle", purpose="test",
                            resources=rows, expires_at=now + timedelta(days=1)))
    session.add(DebugLease(device_id=did, principal_id=auth.principal.id, credential_id=auth.credential.id,
                           lease_id="idle", state="RELEASED", purpose="test", origin="web", resources=rows,
                           created_at=now, last_heartbeat_at=now, expires_at=now))
    debug_binding.backfill(session)
    session.commit()
    body = request(session, p, d)
    service = debug.powerres_lease
    if other == "acquire":
        service.acquire(session, n, "relay1", 3, "old")
        session.query(PowerResLease).one().expire_at = now - timedelta(seconds=1)
        session.commit()
    barrier = Barrier(2, timeout=5)

    def action(*args, **kwargs):
        with db.session() as check:
            assert check.query(PowerResLease).filter_by(channel=1).one().state == debug.powerres_lease.STATE_ACTIVE
        return {"result": "ok"}

    monkeypatch.setattr(debug.powerres, "channel_action", action)

    def run(write):
        with db.session() as s:
            s.connection()
            barrier.wait()
            if write:
                return debug.device_power(s, auth, did, power["resource_id"], "power_on", True)["ok"]
            if other == "acquire":
                return service.acquire(s, n, "relay1", 2, "ordinary")["holder"] == "ordinary"
            return wirelog.force_bind(s, n, body, "admin")["device_id"] == d.device_id

    with ThreadPoolExecutor(2) as pool:
        assert all(pool.map(run, [True, False]))
    session.expire_all()
    if other == "acquire":
        assert {l.channel: l.state for l in session.query(PowerResLease)} == {
            1: service.STATE_RELEASED, 2: service.STATE_ACTIVE, 3: service.STATE_EXPIRED}
        return
    assert session.get(DebugDevice, did).resources == [power]
    assert p.bound_device_id == d.device_id
    assert session.query(PowerResLease).one().state != debug.powerres_lease.STATE_ACTIVE


def test_short_lease_expiry_does_not_commit_reservation(session, monkeypatch):
    from app.domain import powerres_lease
    from app.models import PowerResLease
    from test_powerres import _seed_multi
    n = _prov(session)["node_id"]
    _seed_multi(session, n)
    powerres_lease.acquire(session, n, "relay1", 1, "expired")
    session.query(PowerResLease).one().expire_at = utcnow() - timedelta(minutes=1)
    session.commit()
    events = []

    def trace(module, name):
        original = getattr(module, name)

        def call(*args, **kwargs):
            events.append(name)
            return original(*args, **kwargs)
        monkeypatch.setattr(module, name, call)

    trace(powerres_lease.serial_ownership, "lock")
    trace(powerres_lease.endpoint_update, "require_available")
    trace(powerres_lease, "expire_lazy")
    trace(session, "commit")
    powerres_lease.acquire(session, n, "relay1", 1, "new", commit=False)
    assert events == ["lock", "require_available", "expire_lazy"]
    session.rollback()
    original = session.query(PowerResLease).one()
    assert original.holder == "expired" and original.state == powerres_lease.STATE_ACTIVE


def test_independent_powercom_survives_force(session):
    from app.domain import serial
    from app.models import PowerResBinding
    from test_powerres_binding_note import _bind
    n = _prov(session)["node_id"]
    old, new = _seed_device(session), _seed_device(session)
    _bind(session, n, old)
    binding = session.query(PowerResBinding).one()
    p = _make_binding(session, n, 5)
    p.endpoint = "tcp://127.0.0.1:9233"
    session.commit()
    wirelog.bind_port(session, n, 5, old.device_id)
    wirelog.force_bind(session, n, request(session, p, new), "admin")
    session.refresh(binding)
    assert binding.enabled and binding.device_id == old.device_id
    plan = serial.run_action(session, old.device_id, "power_on", slot=binding.slot, by="test", dry_run=True)
    assert plan["steps"] and plan["port"]["endpoint"] == binding.endpoint


def test_canonical_config_and_legacy_binding(session):
    from app.domain import serial
    from app.models import WireLogNode
    n = _prov(session)["node_id"]
    d = _seed_device(session)
    result = serial.upsert_ports(session, d.device_id, [
        dict(slot=2, endpoint=" TELNET:// MiXeD :09211 ")], actor="admin")
    assert result["ports"][0]["endpoint"] == "tcp://mixed:9211"
    b = _make_binding(session, n)
    b.endpoint, b.com_key = "TCP:// MiXeD :009211", "MiXeD:009211"
    session.commit()
    old_id = b.id
    comres._bulk_upsert_comres_bindings(session, session.get(WireLogNode, n), [
        dict(endpoint="mixed:9211", com="COM1")], None)
    session.commit()
    row = session.query(WireLogPortBinding).one()
    assert (row.id, row.endpoint, row.com_key) == (old_id, "tcp://mixed:9211", "mixed:9211")


@pytest.mark.parametrize("host", ["127.08", "4294967296", "127.1 junk", "[::zz]", "127.0.0.1."])
def test_invalid_numeric_host(host):
    from app import serial_tcp
    with pytest.raises(serial_tcp.SerialConfigError):
        serial_tcp.parse_endpoint(f"{host}:9211")
    with pytest.raises(serial_tcp.SerialConfigError):
        serial_tcp.acquire(f"tcp:{host}:9211", "invalid")


def test_scope_name_resolves_to_local_interface_index(monkeypatch):
    from app import serial_tcp
    monkeypatch.setattr(serial_tcp.socket, "if_nametoindex", {"Eth0": 7}.__getitem__)
    assert serial_tcp.parse_endpoint(" [FE80::1%Eth0]:09211 ") == ("fe80::1%7", 9211)
    assert serial_tcp.parse_endpoint("[::ffff:127.0.0.1]:9211") == ("127.0.0.1", 9211)
