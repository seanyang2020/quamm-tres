"""TRES virtual-device wiring edits: idle owner/admin, confirm, binding swap."""
from datetime import timedelta
from app.models import DebugResourceBinding

import pytest
from starlette.testclient import TestClient
from test_node_res import _prov, _register_com
from test_powerres import _cookie, _seed_multi

from app.domain import debug, lease_serial
from app.domain.catalog import DomainError
from app.migrations import migrate
from app.models import Credential, DebugDevice, DebugLease, Principal, WireLogNode
from app.security import AuthContext
from app.utils import utcnow


@pytest.fixture
def session(db):
    with db.session() as current:
        migrate(current)
        yield current


@pytest.fixture
def client():
    from app.main import app

    return TestClient(app)


@pytest.fixture
def setup_debug(session, monkeypatch):
    node = _prov(session)
    _register_com(session, node)
    session.get(WireLogNode, node["node_id"]).caps_json = {"debug_guard": 1}
    monkeypatch.setattr(
        lease_serial, "_control", lambda *a: ("adapter", {"protocols": ["ymodem"]})
    )
    monkeypatch.setattr(lease_serial, "_post", lambda *a, **k: {"protected": True})
    _seed_multi(session, node["node_id"])
    cred = session.query(Credential).filter_by(role="admin").first()
    auth = AuthContext(
        principal=session.get(Principal, cred.principal_id),
        credential=cred,
        email="user@test.com",
        is_admin=True,
    )
    return node, auth


def _owner(session, email="owner@lab.test"):
    principal = Principal(email=email, created_at=utcnow(), quota=2, is_admin=False)
    session.add(principal)
    session.flush()
    cred = Credential(
        principal_id=principal.id,
        token_hash=email,
        token_prefix=email[:8],
        created_at=utcnow(),
        expires_at=utcnow() + timedelta(days=1),
    )
    session.add(cred)
    session.commit()
    return AuthContext(
        principal=principal, credential=cred, email=principal.email, is_admin=False
    )


def _idle(session, auth, ids, **opts):
    grant = debug.apply(session, auth, ids, **opts)["lease"]
    debug.release(session, auth, grant["lease_id"])
    session.expire_all()
    return grant


def _ids(session, auth):
    return debug._ids(debug.catalog(session, auth)["resources"])


def test_idle_owner_rewires_and_keeps_role_note_owner_history(session, setup_debug):
    from app.domain import debug_device

    _, admin = setup_debug
    owner = _owner(session)
    ids = _ids(session, owner)
    serial, power = ids[0], ids[1]
    grant = _idle(
        session,
        owner,
        [serial, power],
        purpose="keep",
        labels={serial: "console", power: "rail"},
        roles={power: "main_power"},
    )
    did = grant["device_id"]
    profile = session.get(DebugDevice, did)
    original_owner = profile.principal_id
    old_lease = session.get(DebugLease, grant["lease_id"])
    old_resources = [dict(row) for row in old_lease.resources]
    new_power = ids[2]
    debug_device.manage(
        session,
        owner,
        did,
        "edit",
        resource_ids=[serial, new_power],
        confirm=True,
        name=profile.resources[0]["device_name"],
        labels={serial: "console"},
    )
    session.expire_all()
    profile = session.get(DebugDevice, did)
    assert profile.principal_id == original_owner
    assert profile.purpose == "keep"
    rows = {row["resource_id"]: row for row in profile.resources}
    assert set(rows) == {serial, new_power}
    assert rows[serial]["note"] == "console" and rows[serial]["role"] == "uart_console"
    assert rows[new_power]["role"] == "custom" and rows[new_power]["note"] == ""
    assert session.get(DebugLease, grant["lease_id"]).resources == old_resources
    bound = session.query(DebugResourceBinding).filter_by(device_id=did).all()
    assert {b.resource_identity["resource_id"] for b in bound} == {serial, new_power}
    reused = debug.apply(session, owner, device_id=did)["lease"]
    assert {row["resource_id"] for row in reused["serial_channels"] + reused["power_channels"]} == {
        serial,
        new_power,
    }
    debug.release(session, owner, reused["lease_id"])


def test_rewire_requires_confirm_idle_and_permission(session, setup_debug, guest_auth):
    from app.domain import debug_device

    _, admin = setup_debug
    owner = _owner(session)
    ids = _ids(session, owner)
    grant = _idle(session, owner, ids[:1], labels={ids[0]: "keep-me"}, roles={})
    did = grant["device_id"]
    with pytest.raises(DomainError) as missing:
        debug_device.manage(session, owner, did, "edit", resource_ids=ids[:2], confirm=False)
    assert missing.value.code == "CONFIRM_REQUIRED"
    session.rollback()
    with pytest.raises(DomainError) as busy:
        debug.apply(session, owner, device_id=did)
        debug_device.manage(
            session, owner, did, "edit", resource_ids=ids[:2], confirm=True
        )
    session.rollback()
    debug.release(session, owner, session.get(DebugDevice, did).lease_id)
    with pytest.raises(DomainError) as stranger:
        debug_device.manage(
            session, guest_auth, did, "edit", resource_ids=ids[:2], confirm=True
        )
    assert stranger.value.code == "FORBIDDEN"
    session.rollback()
    debug_device.manage(session, admin, did, "edit", resource_ids=ids[:2], confirm=True)
    session.expire_all()
    profile = session.get(DebugDevice, did)
    assert profile.principal_id == owner.principal.id
    assert {row["resource_id"] for row in profile.resources} == set(ids[:2])
    assert profile.resources[0]["note"] == "keep-me" or any(
        row["note"] == "keep-me" for row in profile.resources
    )


@pytest.fixture
def guest_auth(session):
    return _owner(session, "guest@lab.test")


def test_rewire_rejects_limits_conflicts_and_foreign_keys(session, setup_debug):
    from app.domain import debug_device

    node, admin = setup_debug
    owner = _owner(session)
    ids = _ids(session, owner)
    grant = _idle(session, owner, ids[:1])
    did = grant["device_id"]
    other = _idle(session, owner, [ids[1]])
    with pytest.raises(DomainError, match="不重复"):
        debug_device.manage(
            session, owner, did, "edit", resource_ids=[ids[0], ids[0]], confirm=True
        )
    session.rollback()
    with pytest.raises(DomainError, match="最多三路"):
        debug_device.manage(
            session, owner, did, "edit", resource_ids=ids[1:5], confirm=True
        )
    session.rollback()
    with pytest.raises(DomainError, match="无效的通道设置"):
        debug_device.manage(
            session,
            owner,
            did,
            "edit",
            resource_ids=ids[:1],
            confirm=True,
            roles={"missing": "custom"},
        )
    session.rollback()
    with pytest.raises(DomainError) as conflict:
        debug_device.manage(
            session, owner, did, "edit", resource_ids=[ids[0], ids[1]], confirm=True
        )
    assert conflict.value.code == "RESOURCE_ALREADY_BOUND"
    session.rollback()
    session.expire_all()
    assert {row["resource_id"] for row in session.get(DebugDevice, did).resources} == {ids[0]}
    assert session.get(DebugDevice, other["device_id"]).principal_id == owner.principal.id

    extra = []
    for i in (2, 3):
        extra_node = _prov(session, f"rewire{i}")
        _register_com(session, extra_node, ip=f"10.9.51.{i}", port=21000 + i)
        session.get(WireLogNode, extra_node["node_id"]).caps_json = {"debug_guard": 1}
        session.commit()
        extra.append(extra_node)
    serials = [
        row["resource_id"]
        for row in debug.catalog(session, owner)["resources"]
        if row["kind"] == debug.SERIAL
    ]
    with pytest.raises(DomainError, match="最多选择两个节点"):
        debug_device.manage(
            session, owner, did, "edit", resource_ids=[ids[0], *serials], confirm=True
        )
    session.rollback()


def test_node_created_device_stays_on_same_node(session, setup_debug):
    from app.domain import debug_device

    node, admin = setup_debug
    owner = _owner(session)
    local = [
        row["resource_id"]
        for row in debug.catalog(session, owner)["resources"]
        if row["node_id"] == node["node_id"] and row["kind"] == debug.SERIAL
    ]
    other = _prov(session, "other-node")
    _register_com(session, other, ip="10.9.52.2", port=22002)
    session.get(WireLogNode, other["node_id"]).caps_json = {"debug_guard": 1}
    session.commit()
    foreign = next(
        row["resource_id"]
        for row in debug.catalog(session, owner)["resources"]
        if row["node_id"] == other["node_id"]
    )
    invite = debug.node_catalog(
        session,
        node["node_token"],
        {"resource_ids": local, "name": "node-kit", "purpose": "node"},
    )
    grant = debug.claim(session, owner, invite["device_id"], invite["claim_code"], "tester")
    debug.release(session, owner, grant["lease"]["lease_id"])
    did = invite["device_id"]
    assert session.get(DebugDevice, did).node_id == node["node_id"]
    with pytest.raises(DomainError):
        debug_device.manage(
            session, owner, did, "edit", resource_ids=local + [foreign], confirm=True
        )
    session.rollback()
    debug_device.manage(session, owner, did, "edit", resource_ids=local, confirm=True)
    session.expire_all()
    assert session.get(DebugDevice, did).node_id == node["node_id"]
    assert {row["node_id"] for row in session.get(DebugDevice, did).resources} == {
        node["node_id"]
    }


def test_delete_drops_bindings(session, setup_debug):
    from app.domain import debug_device

    _, admin = setup_debug
    owner = _owner(session)
    ids = _ids(session, owner)
    grant = _idle(session, owner, ids[:1])
    did = grant["device_id"]
    debug_device.manage(session, owner, did, "delete")
    assert not session.query(DebugResourceBinding).filter_by(device_id=did).count()
    assert session.get(DebugDevice, did) is None


def test_http_and_mcp_pass_full_rewire_payload(session, setup_debug, client, db, monkeypatch):
    from app.mcp import server
    from app.domain import debug_device

    _, admin = setup_debug
    owner = _owner(session)
    ids = _ids(session, owner)
    grant = _idle(session, owner, ids[:1], labels={ids[0]: "uart"})
    did = grant["device_id"]
    client.cookies.update(_cookie(db, True))
    denied = client.post(
        "/api/debug/device_edit",
        json=dict(device_id=did, changes=dict(name="Web Lab", resource_ids=ids[:2])),
    )
    assert denied.status_code == 409
    ok = client.post(
        "/api/debug/device_edit",
        json=dict(
            device_id=did,
            changes=dict(
                name="Web Lab",
                labels={ids[0]: "uart", ids[1]: "pwr"},
                roles={ids[1]: "board_id"},
                resource_ids=ids[:2],
            ),
            confirm=True,
        ),
    )
    assert ok.is_success, ok.text
    session.expire_all()
    profile = session.get(DebugDevice, did)
    assert profile.resources[0]["device_name"] == "Web Lab"
    power = next(row for row in profile.resources if row["resource_id"] == ids[1])
    assert power["role"] == "board_id" and power["access"] == "read_only"
    assert power["note"] == "pwr"

    monkeypatch.setattr(
        server, "_guard", lambda fn, *args, **kw: fn(session, owner, *args, **kw)
    )
    again = server.res_debug_device_edit(
        did, resource_ids=ids[:1], confirm=True, labels={ids[0]: "uart"}
    )
    assert again["ok"]
    session.expire_all()
    assert debug._ids(session.get(DebugDevice, did).resources) == ids[:1]
    meta = server.res_debug_device_edit(did, name="MCP Lab")
    assert meta["ok"]
    session.expire_all()
    assert session.get(DebugDevice, did).resources[0]["device_name"] == "MCP Lab"
    debug_device.manage(session, owner, did, "edit", name="still-ok")


def test_admin_delete_other_idle_keeps_active_overlap_and_history(session, setup_debug, client, db):
    from app.domain import debug_binding
    from app.models import AuditEvent
    _, admin = setup_debug
    owner = _owner(session)
    ids = _ids(session, owner)
    idle = _idle(session, owner, [ids[1]])
    did = idle["device_id"]
    # Reproduce a legacy overlap: CH1 alone and an active UART+CH1 configuration.
    debug_binding.drop(session, did)
    live = debug.apply(session, owner, ids[:2])["lease"]
    debug_binding.backfill(session)
    session.commit()
    path = "/api/debug/device_delete"
    client.cookies.update(_cookie(db, False))
    assert not client.post(path, json=dict(device_id=did, confirm=True)).is_success
    client.cookies.update(_cookie(db, True))
    assert client.post(path, json=dict(device_id=did)).status_code == 409
    assert client.post(path, json=dict(device_id=live["device_id"], confirm=True)).status_code == 409
    result = client.post(path, json=dict(device_id=did, confirm=True))
    assert result.is_success, result.text
    session.expire_all()
    assert session.get(DebugDevice, did) is None
    assert session.get(DebugLease, idle["lease_id"]).state == "RELEASED"
    assert session.get(DebugLease, live["lease_id"]).state == "GRANTED"
    rows = session.query(DebugResourceBinding).all()
    assert len(rows) == 2 and all(debug_binding.ids(r) == [live["device_id"]] for r in rows)
    audit = session.query(AuditEvent).filter_by(device_id=did, action="debug_device_delete").one()
    assert audit.detail["admin_override"] and audit.detail["owner_id"] == owner.principal.id


def test_admin_delete_rechecks_invitation_and_releasing(session, setup_debug):
    from app.domain import debug_device
    owner = _owner(session)
    _, admin = setup_debug
    did = _idle(session, owner, _ids(session, owner)[:1])["device_id"]
    debug.apply(session, owner, device_id=did, web=True, share=True)
    for state in ("RESERVED", "RELEASING", "EXPIRING"):
        row = session.get(DebugDevice, did)
        session.get(DebugLease, row.lease_id).state = state
        session.commit()
        with pytest.raises(DomainError):
            debug_device.manage(session, admin, did, "delete", confirm=True)
        session.rollback()
        assert session.get(DebugDevice, did)
