from datetime import timedelta
import pytest
from test_node_res import _prov, _register_com
from app.migrations import migrate
from starlette.testclient import TestClient
from test_powerres import _cookie, _seed_multi
from app.domain import debug, lease_serial
from app.domain.catalog import DomainError
from app.models import (
    Credential,
    Principal,
    DebugLease,
    PowerResLease,
    WireLogPortBinding,
)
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
    from app.models import WireLogNode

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


def test_publish_apply_handoff(session, client, db, setup_debug):
    node, auth = setup_debug
    path = "/api/node-res/debug"
    headers = {"Authorization": "Bearer " + node["node_token"]}
    inv = client.get(path, headers=headers).json()["resources"]
    assert len(inv) == 5
    ids = debug._ids(inv)
    assert (
        client.post(
            path,
            headers=headers,
            json=dict(name="kit", purpose="test", resource_ids=ids),
        ).status_code
        == 400
    )
    group = client.post(
        path,
        headers=headers,
        json=dict(
            name="kit",
            purpose="test",
            resource_ids=ids[:4],
            labels={ids[1]: "下载模式", ids[2]: "主电源", ids[3]: "Board ID"},
        ),
    ).json()
    client.cookies.update(_cookie(db, True))
    result = client.post(
        "/api/debug/claim",
        json=dict(
            device_id=group["device_id"], claim_code=group["claim_code"], minutes=20
        ),
    )
    assert result.status_code == 200, result.text
    data = result.json()
    lid = data["lease"]["lease_id"]
    assert len(data["power_channels"]) == 3
    assert data["power_channels"][0]["label"] == "下载模式"
    assert (
        client.post("/api/debug/apply", json=dict(resource_ids=ids[:1])).status_code
        == 409
    )
    code = client.post("/api/debug/handoff", json=dict(lease_id=lid)).json()["code"]
    session.expire_all()
    debug.handoff(session, auth, lid, code)
    with pytest.raises(DomainError):
        debug.handoff(session, auth, lid, code)
    lease, port, _ = debug.serial_target(
        session, auth, lid, data["serial_channels"][0]["slot"], None
    )
    debug.extend(session, auth, lid, 5)
    assert all(
        row.expire_at == port.allocated_expire == lease.expires_at
        for row in session.query(PowerResLease)
    )
    debug.release(session, auth, lid)
    assert len(debug.catalog(session, auth)["resources"]) == 5
    assert not debug.node_catalog(session, node["node_token"])["devices"]


def test_expire_and_stale(session, setup_debug):
    node, auth = setup_debug
    rows = debug.catalog(session, auth)["resources"]
    serial = next(r for r in rows if r["kind"] == debug.SERIAL)
    power = next(r for r in rows if r["kind"] == debug.POWER)
    for row in (serial, power):
        data = debug.apply(session, auth, [row["resource_id"]])
        lease = session.get(DebugLease, data["lease"]["lease_id"])
        lease.expires_at = utcnow() - timedelta(seconds=1)
        session.commit()
        debug.sweep(session)
        assert not debug.mine(session, auth)
    session.query(WireLogPortBinding).one().endpoint = "tcp://10.9.50.1:29999"
    session.commit()
    with pytest.raises(DomainError):
        debug.apply(session, auth, debug._ids([power, serial]))
    assert not session.query(PowerResLease).filter_by(state="active").count()


def test_control_and_access(session, setup_debug, monkeypatch):
    from dataclasses import replace
    from app.domain import node_res
    from app.mcp import server

    node, auth = setup_debug
    monkeypatch.setattr(
        lease_serial, "_control", lambda *args: ("adapter", {"protocols": ["ymodem"]})
    )
    sent = []
    monkeypatch.setattr(
        lease_serial,
        "_post",
        lambda node, body, timeout: sent.append(body)
        or {"ok": True, "protected": True},
    )
    monkeypatch.setattr(
        server, "_guard", lambda fn, *args, **kw: fn(session, auth, *args, **kw)
    )
    resources = server.res_debug_resources()["resources"]
    group = debug.node_catalog(
        session,
        node["node_token"],
        {
            "name": "bench",
            "purpose": "test",
            "resource_ids": debug._ids(resources[:2]),
            "labels": {resources[1]["resource_id"]: "电源"},
        },
    )
    with pytest.raises(DomainError):
        server.res_apply("tester", device_id=group["device_id"])
    grant = server.res_debug_claim(group["device_id"], group["claim_code"], "tester")
    lid = grant["lease"]["lease_id"]
    com = grant["serial_channels"][0]
    power = grant["power_channels"][0]
    assert com["capabilities"]["modem"]["protocols"] == ["ymodem"]
    occupied = [
        r
        for r in node_res.resource_status(session, node["node_token"])["resources"]
        if r["occupied"]
    ]
    assert [r["lease_id"] for r in occupied] == [lid, lid]
    with pytest.raises(DomainError):
        debug.release(session, replace(auth, principal=Principal(id=-1)), lid)
    with pytest.raises(DomainError):
        server.res_debug_power(lid, power["resource_id"], "power_on")
    assert server.res_debug_power(lid, power["resource_id"], "power_on", True)["ok"]
    assert sent[-1]["key"] == power["key"] and sent[-1]["op"] == "debug_power"
    assert server.res_serial_open(lid, com["slot"])["ok"]
    assert sent[-1]["op"] == "open"
    assert server.res_heartbeat(lid)["next_heartbeat_by"]
    assert sent[-1]["op"] == "debug_guard"
    assert server.res_renew(lid, 10)["lease_id"] == lid
    assert server.res_release(lid)["ok"]
    assert sent[-1]["op"] == "release"
    with pytest.raises(DomainError):
        server.res_serial_open(lid, com["slot"])


def test_private_reservation(session, setup_debug):
    from dataclasses import replace

    node, auth = setup_debug
    token = node["node_token"]
    ids = debug._ids(debug.catalog(session, auth)["resources"][:2])
    body = dict(
        name="bench",
        purpose="test",
        recipient=auth.principal.email,
        resource_ids=ids,
        labels={ids[1]: "Board ID"},
    )
    invite = debug.node_catalog(session, token, body)
    did = invite["device_id"]

    def manage(op):
        return debug.node_catalog(session, token, dict(operation=op, device_id=did))

    assert 895 <= invite["remaining_seconds"] <= 900
    assert not debug.catalog(session, auth)["devices"]
    with pytest.raises(DomainError):
        debug.apply(session, auth, ids[:1])
    assert manage("extend")["remaining_seconds"] > 1790
    with pytest.raises(DomainError):
        manage("extend")
    rotated = manage("rotate")
    for user, code in [
        (auth, invite["claim_code"]),
        (
            replace(auth, principal=Principal(id=-1, email="other@corp")),
            rotated["claim_code"],
        ),
    ]:
        with pytest.raises(DomainError):
            debug.claim(session, user, did, code, "test")
    grant = debug.claim(session, auth, did, rotated["claim_code"], "test")
    with pytest.raises(DomainError):
        debug.claim(session, auth, did, rotated["claim_code"], "test")
    with pytest.raises(DomainError):
        debug.power(session, auth, grant["lease"]["lease_id"], ids[1], "power_on", True)
    with pytest.raises(DomainError):
        manage("cancel")
    debug.node_catalog(
        session,
        token,
        dict(operation="revoke", device_id=did, reason="test", confirm=True),
    )
    assert not debug.node_catalog(session, token)["devices"]


def test_pending_cleanup(session, setup_debug, monkeypatch):
    node, auth = setup_debug
    token = node["node_token"]
    ids = debug._ids(debug.catalog(session, auth)["resources"][:1])
    data = dict(name="test", purpose="test", resource_ids=ids)
    monkeypatch.setattr(lease_serial, "_post", lambda *a, **kw: {})
    with pytest.raises(DomainError):
        debug.node_catalog(session, token, data)
    assert len(debug.catalog(session, auth)["resources"]) == 5
    monkeypatch.setattr(lease_serial, "_post", lambda *a, **kw: {"protected": True})
    invite = debug.node_catalog(session, token, data)
    debug.sweep(session)
    lease = debug.active(session).one()
    lease.expires_at = utcnow() - timedelta(seconds=1)
    session.commit()
    with pytest.raises(DomainError):
        debug.claim(session, auth, invite["device_id"], invite["claim_code"], "test")
    debug.sweep(session)
    assert not debug.node_catalog(session, token)["devices"]
    assert len(debug.catalog(session, auth)["resources"]) == 5


def test_management_scope_and_forced_reclaim(session, setup_debug):
    from dataclasses import replace
    from app.domain import node_res, powerres_lease

    node, auth = setup_debug
    other = _prov(session, "other")
    rows = debug.catalog(session, auth)["resources"][:2]
    p = rows[1]
    created = debug.node_catalog(
        session,
        node["node_token"],
        dict(
            name="protected",
            purpose="test",
            resource_ids=debug._ids(rows),
            labels={p["resource_id"]: "reset"},
        ),
    )
    did = created["device_id"]
    assert (
        debug.catalog(session, auth, management=True)["managed"][0]["device_id"] == did
    )
    assert "managed" not in debug.catalog(
        session, replace(auth, is_admin=False), management=True
    )
    with pytest.raises(DomainError):
        debug.node_catalog(
            session, other["node_token"], dict(operation="cancel", device_id=did)
        )
    with pytest.raises(DomainError):
        debug.force_release(session, replace(auth, is_admin=False), did, "test", True)
    with pytest.raises(DomainError):
        debug.force_release(session, auth, did, "test", False)
    for item in rows:
        with pytest.raises(DomainError):
            node_res.detach(
                session,
                node["node_token"],
                kind=item["kind"],
                key=item["key"],
                force=True,
            )
    assert not powerres_lease.release_forced_by_node(
        session, node["node_id"], p["power_dev"], p["channel"]
    )
    assert debug.force_release(session, auth, did, "test", True)["ok"]
    assert len(debug.catalog(session, auth)["resources"]) == 5
