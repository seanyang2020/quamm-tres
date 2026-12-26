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

_real_post = lease_serial._post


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
    assert len(debug.catalog(session, auth)["available_resources"]) == 1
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
    assert server.res_debug_device_edit(group["device_id"], name="Lab A")["ok"]
    assert server.res_debug_device_renew(group["device_id"], 10080)["ok"]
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
    saved, = server.res_debug_resources()["devices"]
    assert saved["name"] == "Lab A"
    reused = server.res_apply("tester", device_id=saved["device_id"])
    assert reused["device_retention"]["max_extra_minutes"] == 10080
    assert reused["device_retention"]["expires_at"] == saved["device_expires_at"]
    assert reused["lease"]["lease_id"] != lid
    assert server.res_release(reused["lease"]["lease_id"])["ok"]


def test_private_reservation(session, setup_debug):
    from dataclasses import replace

    node, auth = setup_debug
    token = node["node_token"]
    ids = debug._ids(debug.catalog(session, auth)["resources"][:2])
    body = dict(
        name="bench",
        claim_timeout=15,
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
    recipient = replace(auth, is_admin=False)
    web_code = debug.copy_invitation(session, recipient, did)["claim_code"]
    with pytest.raises(DomainError):
        debug.claim(session, replace(auth, principal=Principal(id=-1, email="other@corp")), did, web_code, "test")
    rotated = manage("rotate")
    with pytest.raises(DomainError):
        debug.claim(session, auth, did, web_code, "test")
    debug.copy_invitation(session, recipient, did)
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
    web_code = debug.copy_invitation(session, auth, invite["device_id"])["claim_code"]
    lease.expires_at = utcnow() - timedelta(seconds=1)
    session.commit()
    with pytest.raises(DomainError):
        debug.copy_invitation(session, auth, invite["device_id"])
    with pytest.raises(DomainError):
        debug.claim(session, auth, invite["device_id"], web_code, "test")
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


def test_zero_input_node_and_web_cards(session, setup_debug, db, client):
    from dataclasses import replace

    node, auth = setup_debug
    ids = debug._ids(debug.catalog(session, auth)["resources"])
    group = debug.node_catalog(
        session,
        node["node_token"],
        dict(resource_ids=ids[1:3], request_id="create-test-01"),
    )
    assert group["name"] and 1790 <= group["remaining_seconds"] <= 1800
    assert all(
        r["access"] == "confirm_required" and r["note"] == ""
        for r in group["resources"]
    )
    (public,) = debug.catalog(session, replace(auth, is_admin=False), management=True)[
        "cards"
    ]
    assert public["masked"] and not public["power_channels"]
    assert group["device_id"] not in str(public) and group["name"] not in str(public)
    (card,) = debug.catalog(session, auth, management=True)["cards"]
    reserved = debug.active(session).one()
    assert (
        not card["owned"]
        and card["lease_id"] == reserved.lease_id
        and card["can_release_reservation"]
        and group["claim_code"] not in str(card)
    )
    client.cookies.update(_cookie(db, True))
    resp = client.post(
        "/api/debug/apply",
        json=dict(
            resource_ids=[ids[0], ids[3]],
            labels={ids[3]: "板号"},
            request_id="web-test-01",
        ),
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["power_channels"][0]["access"] == "read_only"
    assert data["serial_channels"][0]["note"] == ""
    lid = data["lease"]["lease_id"]
    card = next(
        c for c in client.get("/api/debug/resources").json()["cards"] if c["owned"]
    )
    assert card["device_expires_at"]
    body = dict(device_id=card["device_id"], minutes=10080)
    assert client.post("/api/debug/device_extend", json=body).is_success
    assert client.post("/api/debug/device_extend", json=dict(body, minutes=10081)).is_error
    assert client.post("/api/debug/device_edit", json=dict(
        device_id=card["device_id"], changes=dict(name="Web Lab"))).is_success
    assert card["request_id"] == "web-test-01" and card["lease_id"] == lid
    assert client.post(
        "/api/debug/rename", json=dict(lease_id=lid, name="test")
    ).is_success
    lease = session.get(DebugLease, lid)
    previous = lease.expires_at
    assert client.post("/api/debug/heartbeat", json=dict(lease_id=lid)).is_success
    session.refresh(lease)
    assert lease.expires_at == previous and debug.view(lease)["name"] == "test"
    token = debug.handoff(session, auth, lid)
    debug.handoff(session, auth, lid, token["code"])
    assert (
        client.post("/api/debug/heartbeat", json=dict(lease_id=lid)).status_code == 403
    )


def test_cross_node_limit_and_compensation(session, setup_debug, monkeypatch):
    from app.models import WireLogNode

    node, auth = setup_debug
    for i in (2, 3):
        other = _prov(session, f"node{i}")
        _register_com(session, other, ip=f"10.9.50.{i}", port=20000 + i)
        session.get(WireLogNode, other["node_id"]).caps_json = {"debug_guard": 1}
        session.commit()
    rows = [
        r
        for r in debug.catalog(session, auth)["resources"]
        if r["kind"] == debug.SERIAL
    ]
    assert len(rows) == 3
    with pytest.raises(DomainError, match="最多选择两个节点"):
        debug.apply(session, auth, debug._ids(rows))
    calls = []

    def post(n, payload, **kw):
        calls.append((n.node_id, payload["op"]))
        if n.node_id == rows[1]["node_id"] and payload["op"] == "debug_guard":
            raise DomainError("PORT_BUSY", "COM3 busy")
        return {"protected": True}

    monkeypatch.setattr(lease_serial, "_post", post)
    with pytest.raises(DomainError, match="COM3 busy"):
        debug.apply(session, auth, debug._ids(rows[:2]))
    assert [op for _, op in calls] == [
        "debug_guard",
        "debug_guard",
        "release",
        "release",
    ]
    assert not debug.active(session).count()
    assert (
        not session.query(WireLogPortBinding)
        .filter(WireLogPortBinding.allocated_by.isnot(None))
        .count()
    )
    monkeypatch.setattr(lease_serial, "_post", lambda *a, **k: {"protected": True})
    lid = debug.apply(session, auth, debug._ids(rows[:2]))["lease"]["lease_id"]

    def offline(*a, **k):
        raise DomainError("SERIAL_UNREACHABLE", "offline")

    monkeypatch.setattr(lease_serial, "_post", offline)
    assert debug.release(session, auth, lid)["state"] == "RELEASING"
    with pytest.raises(DomainError):
        debug.apply(session, auth, debug._ids(rows[:1]))
    monkeypatch.setattr(lease_serial, "_post", lambda *a, **k: {"ok": True})
    debug.sweep(session)
    assert session.get(DebugLease, lid).state == "RELEASED"
    assert len(debug.catalog(session, auth)["available_resources"]) == 5


def test_debug_busy_reason_only_for_requested_port(monkeypatch):
    import httpx
    from types import SimpleNamespace

    node = SimpleNamespace(
        node_id="n1",
        display_name="desk",
        ip="10.0.0.1",
        config_json={},
        caps_json={"local_token": "fake"},
    )
    data = dict(code="PORT_BUSY", reason="tcp", key="COM3", extra="private")
    monkeypatch.setattr(
        httpx, "post", lambda *a, **k: httpx.Response(409, json={"detail": data})
    )
    body = dict(
        op="debug_guard",
        items=[dict(kind="tcp-com", key="COM3"), dict(kind="tcp-com", key="COM4")],
    )
    with pytest.raises(DomainError, match="desk · COM3.*TCP") as exc:
        lease_serial._post(node, body)
    assert exc.value.detail["node_id"] == "n1" and exc.value.detail["key"] == "COM3"
    assert exc.value.detail["busy_reason"] == "tcp" and exc.value.detail["force_allowed"] is False
    assert exc.value.detail.get("retryable") is True
    data.update(reason="tcp_idle")
    with pytest.raises(DomainError) as exc:
        lease_serial._post(node, body)
    assert exc.value.detail["force_allowed"] and exc.value.detail["busy_reason"] == "tcp_idle"
    data.update(key="COM99", reason="untrusted")
    with pytest.raises(DomainError) as exc:
        lease_serial._post(node, body)
    assert exc.value.detail["key"] == "" and "COM99" not in str(exc.value)


def test_desktop_and_web_race_one_group(session, db, setup_debug):
    """Two independent initiators must never partially share the same group."""
    from threading import Barrier
    from concurrent.futures import ThreadPoolExecutor

    node, auth = setup_debug
    resource_ids = debug._ids(debug.catalog(session, auth)["resources"][:3])
    session.commit()
    ready = Barrier(2, timeout=10)

    def create(desktop):
        with db.session() as worker:
            ready.wait()
            try:
                if desktop:
                    return debug.node_catalog(
                        worker, node["node_token"], {"resource_ids": resource_ids}
                    )["state"]
                return debug.apply(worker, auth, resource_ids, web=True)["state"]
            except DomainError as exc:
                return exc.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        states = list(pool.map(create, [True, False]))
    assert "RESOURCE_ALREADY_BOUND" in states
    lease = debug.active(session).one()
    assert lease.state in states and set(debug._ids(lease.resources)) == set(
        resource_ids
    )
    assert session.query(WireLogPortBinding).one().allocated_by == debug._owner(lease)
    assert (
        session.query(PowerResLease)
        .filter_by(holder=debug._owner(lease), state="active")
        .count()
        == 2
    )


def test_web_copy_node_invitation(session, client, db, setup_debug):
    from dataclasses import replace

    node, auth = setup_debug
    ids = debug._ids(debug.catalog(session, auth)["resources"])
    group = debug.node_catalog(session, node["node_token"], dict(resource_ids=ids[:1]))
    did = group["device_id"]
    user = replace(auth, is_admin=False)
    with pytest.raises(DomainError):
        debug.copy_invitation(session, user, did)
    session.rollback()
    client.cookies.update(_cookie(db, True))
    url = "/api/debug/copy_invitation"
    response = client.post(url, json={"device_id": did})
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    code = response.json()["claim_code"]
    assert code != group["claim_code"]
    assert client.post(url, json={"device_id": did}).json()["claim_code"] == code
    catalog = debug.catalog(session, auth, management=True)
    assert catalog["cards"][0]["can_copy_invitation"]
    assert code not in str(catalog)
    user.principal.quota = 5
    debug.claim(session, user, did, code, "tester")
    assert not debug.catalog(session, auth, management=True)["cards"][0]["can_copy_invitation"]
    with pytest.raises(DomainError):
        debug.claim(session, auth, did, group["claim_code"], "tester")
    session.rollback()
    assert client.post(url, json={"device_id": did}).status_code == 403


def test_force_tcp_only_on_explicit_selected_serial(session, setup_debug, monkeypatch):
    from app.mcp import server

    _, auth = setup_debug
    monkeypatch.setattr(server, "_guard", lambda fn, *a, **kw: fn(session, auth, *a, **kw))
    resources = server.res_debug_resources()["resources"]
    serial = next(r for r in resources if r["kind"] == debug.SERIAL)
    power = next(r for r in resources if r["kind"] == debug.POWER)
    rid = serial["resource_id"]
    ids = debug._ids([serial, power])
    sent = []
    status = {"open": True, "holders": 1}

    def post(node, body, timeout=12):
        sent.append(body)
        if body["op"] == "status":
            return status
        return {"protected": True, "ok": True}

    monkeypatch.setattr(lease_serial, "_post", post)
    for target, confirm in ((rid, False), ("other", True), (power["resource_id"], True)):
        with pytest.raises(DomainError):
            server.res_debug_apply(ids, force_tcp_resource_id=target, confirm=confirm)
    assert not sent
    grant = server.res_debug_apply(ids, force_tcp_resource_id=rid, confirm=True)
    assert sent[0]["force_tcp_com"] == serial["key"]
    lid = grant["lease"]["lease_id"]
    debug.extend(session, auth, lid, 5)
    assert all("force_tcp_com" not in body for body in sent[1:])
    for reason in (None, "tcp_active", "stream", "modem", "holder", "writing"):
        if reason:
            status.update(busy_reason=reason, force_allowed=False)
        with pytest.raises(DomainError, match="空闲 TCP"):
            server.res_serial_close(lid, 1, force=True)
        assert sent[-1]["op"] == "status" and not sent[-1]["force"]
    status.update(busy_reason="tcp_idle", force_allowed=True)
    assert server.res_serial_reopen(lid, 1, force=True)["ok"]
    assert sent[-1]["op"] == "reopen" and sent[-1]["force"]
    debug.release(session, auth, lid)


def test_idle_retry_returns_selected_resource_id(session, setup_debug, monkeypatch):
    node, auth = setup_debug
    rows = debug.catalog(session, auth)["resources"]
    serial = next(r for r in rows if r["kind"] == debug.SERIAL)

    def post(target, payload, **kwargs):
        if payload["op"] == "debug_guard":
            lease_serial._guard_error(target, payload, {
                "key": serial["key"], "reason": "tcp_idle", "resource_id": "not-trusted"
            }, "PORT_BUSY")
        return {"released": True}

    monkeypatch.setattr(lease_serial, "_post", post)
    with pytest.raises(DomainError) as exc:
        debug.apply(session, auth, [serial["resource_id"]])
    assert exc.value.detail["resource_id"] == serial["resource_id"]
    assert exc.value.detail["force_allowed"] and not debug.mine(session, auth)


def test_device_lifetime_and_reuse(session, setup_debug, client, db):
    from app.models import DebugDevice
    from app.domain import debug_device
    from dataclasses import replace
    node, auth = setup_debug
    ids = debug._ids(debug.catalog(session, auth)["resources"])[:2]
    inv = debug.node_catalog(session, node["node_token"], dict(resource_ids=ids))
    did = inv["device_id"]
    assert not session.get(DebugDevice, did)
    assert 1790 <= inv["remaining_seconds"] <= 1800
    with pytest.raises(DomainError):
        debug.node_catalog(session, node["node_token"], dict(operation="extend", device_id=did))
    grant = debug.claim(session, auth, did, inv["claim_code"], "tester")
    lid = grant["lease"]["lease_id"]
    profile = session.get(DebugDevice, did)
    assert timedelta(hours=71) < profile.expires_at - utcnow() <= timedelta(hours=72)
    use_until = session.get(DebugLease, lid).expires_at
    assert use_until - utcnow() <= timedelta(hours=24)
    before = profile.expires_at
    with pytest.raises(DomainError):
        debug_device.manage(session, auth, did, "extend", 10081)
    other = replace(auth, principal=Principal(id=-1, email="other@corp"))
    with pytest.raises(DomainError):
        debug_device.manage(session, other, did, "extend", 5)
    session.rollback()
    client.cookies.update(_cookie(db, True))
    res = client.post("/api/debug/device_extend", json=dict(device_id=did, minutes=10080))
    assert res.is_success, res.text
    session.expire_all()
    assert profile.expires_at == before + timedelta(days=7)
    assert session.get(DebugLease, lid).expires_at == use_until
    debug.release(session, auth, lid)
    card, = debug.catalog(session, auth)["devices"]
    assert card["device_id"] == did and card["state"] == "IDLE"
    debug_device.manage(session, auth, did, "edit", share_scope="private")
    other = replace(other, is_admin=False)
    assert not debug.catalog(session, other)["devices"]
    assert set(ids) <= set(debug._ids(debug.catalog(session, auth)["bound_resources"]))
    with pytest.raises(DomainError):
        debug.apply(session, other, device_id=did)
    debug_device.manage(session, auth, did, "edit", name="bench", product="dev", purpose="check",
                        labels={ids[0]: "console"}, instructions="COM")
    reused = debug.apply(session, auth, device_id=did)["lease"]
    assert reused["device_id"] == did and reused["lease_id"] != lid
    assert reused["name"] == "bench" and reused["instructions"] == "COM"
    assert reused["purpose"] == "check" and reused["product"] == "dev"
    assert profile.expires_at == before + timedelta(days=7)
    with pytest.raises(DomainError):
        debug.apply(session, auth, device_id=did)
    profile.expires_at = utcnow() - timedelta(seconds=1)
    session.commit()
    debug.sweep(session)
    assert debug.active(session).one().lease_id == reused["lease_id"]
    debug.release(session, auth, reused["lease_id"])
    debug.sweep(session)
    assert not session.query(DebugDevice).count()


def test_idle_configuration_does_not_preempt_busy_port(session, setup_debug):
    node, auth = setup_debug
    ids = debug._ids(debug.catalog(session, auth)["resources"])[:1]
    old = debug.apply(session, auth, ids)["lease"]
    debug.release(session, auth, old["lease_id"])
    new = debug.apply(session, auth, ids)["lease"]
    with pytest.raises(DomainError):
        debug.apply(session, auth, device_id=old["device_id"])
    assert debug.active(session).one().lease_id == new["lease_id"]

def test_upgrade_preserves_claimed_device_on_timeout(session, setup_debug):
    from app.models import DebugDevice

    _, auth = setup_debug
    rid = debug.catalog(session, auth)["resources"][0]["resource_id"]
    grant = debug.apply(session, auth, [rid])["lease"]
    session.delete(session.get(DebugDevice, grant["device_id"]))
    lease = session.get(DebugLease, grant["lease_id"])
    lease.expires_at = utcnow() - timedelta(seconds=1)
    session.commit()
    debug.sweep(session)
    card, = debug.catalog(session, auth)["devices"]
    assert card["device_id"] == grant["device_id"]
    assert card["state"] == "IDLE"


def test_virtual_scheduling_visibility_and_release(session, setup_debug, client, db):
    from app import web_auth
    from app.api.router import leases

    node, auth = setup_debug
    ids = debug._ids(debug.catalog(session, auth)["resources"])[:3]
    pending = debug.node_catalog(session, node["node_token"], dict(resource_ids=ids))
    did = pending["device_id"]
    owner = web_auth.WebIdentity(auth.email, None, "user", auth.principal.id, auth.credential.id)
    stranger = web_auth.WebIdentity("other@test.com", None, "user", -1, -1)

    def visible(identity):
        return [r for r in leases(identity, session) if r.get("virtual")]

    client.cookies.update(_cookie(db, True))
    reserved, = [r for r in client.get("/api/leases").json() if r.get("virtual")]
    assert reserved["device_id"] == did and reserved["state"] == "RESERVED" and reserved["origin"] == "node"
    assert reserved["lease_id"] and reserved["coms"] and reserved["coms"][0].get("node_name")
    assert client.get("/api/debug/releasing").json() == []
    assert not visible(owner)
    grant = debug.claim(session, auth, did, pending["claim_code"], "TestAgent/1")
    row, = visible(owner)
    assert row["device_id"] == did and row["lease_id"] == grant["lease"]["lease_id"]
    assert row["state"] == "GRANTED" and row["agent_label"] == "TestAgent/1"
    assert row["expires_at"] == grant["lease"]["expires_at"] + "Z"
    assert len(row["coms"]) == 1 and len(row["powercom"]) == 2
    assert "endpoint" not in str(row) and "resource_id" not in str(row)
    assert not visible(stranger) and not visible(None)
    debug.release(session, auth, row["lease_id"])
    assert not visible(owner)
    assert debug.catalog(session, auth)["devices"][0]["device_id"] == did


@pytest.fixture
def guest(session):
    owner = Principal(email="guest@lab.test", created_at=utcnow(), quota=1)
    session.add(owner)
    session.flush()
    cred = Credential(principal_id=owner.id, token_hash="guest", token_prefix="guest",
                      created_at=utcnow(), expires_at=utcnow() + timedelta(days=1))
    session.add(cred)
    session.commit()
    return AuthContext(principal=owner, credential=cred, email=owner.email, is_admin=False)


def _idle_device(session, owner):
    rid = debug.catalog(session, owner)["resources"][0]["resource_id"]
    first = debug.apply(session, owner, [rid])["lease"]
    debug.release(session, owner, first["lease_id"])
    return first["device_id"], rid


def test_share_cross_account(session, setup_debug, guest, client, db):
    from app.domain import debug_device, leasing
    from app.models import DebugDevice
    from dataclasses import replace

    _, owner = setup_debug
    did, rid = _idle_device(session, owner)
    until = session.get(DebugDevice, did).expires_at
    client.cookies.update(_cookie(db, True))
    response = client.post("/api/debug/invite", json=dict(device_id=did))
    assert response.is_success and response.headers["cache-control"] == "no-store"
    data = response.json()
    assert data["shared"] and data["device_id"] == did
    card, = client.get("/api/debug/resources").json()["cards"]
    assert card["can_cancel_invitation"] and card["can_copy_invitation"]
    assert card["state"] == "RESERVED" and 1790 <= card["remaining_seconds"] <= 1800
    assert not debug.catalog(session, guest, management=True)["cards"]
    assert not leasing.count_active_leases(session, owner.principal.id)
    with pytest.raises(DomainError):
        debug.copy_invitation(session, replace(guest, is_admin=True), did)
    with pytest.raises(DomainError):
        debug.apply(session, guest, [rid])
    with pytest.raises(DomainError):
        debug.claim(session, guest, did, "wrong", "tester")
    guest.principal.quota = 0
    session.commit()
    with pytest.raises(DomainError, match="配额"):
        debug.claim(session, guest, did, data["claim_code"], "tester")
    guest.principal.quota = 1
    session.commit()
    grant = debug.claim(session, guest, did, data["claim_code"], "tester")
    lid = grant["lease"]["lease_id"]
    assert not grant["lease"]["owns_device"] and grant["device_retention"]["renew_tool"] is None
    assert leasing.count_active_leases(session, guest.principal.id) == 1
    assert not leasing.count_active_leases(session, owner.principal.id)
    with pytest.raises(DomainError):
        debug.claim(session, guest, did, data["claim_code"], "tester")
    with pytest.raises(DomainError):
        debug_device.manage(session, guest, did, "extend", 60)
    with pytest.raises(DomainError):
        debug.rename(session, guest, lid, {"name": "stolen"})
    session.rollback()
    with pytest.raises(DomainError):
        debug.cancel_invitation(session, owner, did, lid)
    with pytest.raises(DomainError):
        debug.release(session, owner, lid, web=True)
    card, = debug.catalog(session, replace(owner, is_admin=False), management=True)["cards"]
    assert card["shared"] and not card["owned"] and card["owns_device"] and "lease_id" not in card
    debug.extend(session, guest, lid, 5)
    debug.release(session, guest, lid)
    guest_saved, = debug.catalog(session, guest)["devices"]
    assert guest_saved["device_id"] == did and guest_saved["owned"] is False and guest_saved["owns_device"] is False
    saved, = debug.catalog(session, owner)["devices"]
    assert saved["device_id"] == did and session.get(DebugDevice, did).expires_at == until
    assert debug.apply(session, owner, device_id=did)["lease"]["device_id"] == did


def test_cancel_expire_and_rotate_shared_invite(session, setup_debug, guest):
    _, owner = setup_debug
    did, rid = _idle_device(session, owner)
    def invite():
        return debug.apply(session, owner, device_id=did, web=True, share=True)
    a = invite()
    assert debug.copy_invitation(session, owner, did)["claim_code"] == a["claim_code"]
    old = debug.active(session).one().lease_id
    debug.cancel_invitation(session, owner, did, old)
    b = invite()
    assert a["claim_code"] != b["claim_code"]
    with pytest.raises(DomainError):
        debug.cancel_invitation(session, owner, did, old)
    with pytest.raises(DomainError):
        debug.claim(session, guest, did, a["claim_code"], "test")
    debug.active(session).one().expires_at = utcnow() - timedelta(seconds=1)
    session.commit()
    debug.sweep(session)
    assert debug.catalog(session, owner)["devices"][0]["device_id"] == did
    with pytest.raises(DomainError):
        debug.claim(session, guest, did, b["claim_code"], "test")


def test_idle_share_confirm_specific_tcp(session, setup_debug, monkeypatch):
    _, owner = setup_debug
    did, rid = _idle_device(session, owner)
    calls = []

    def rpc(node, payload, **kw):
        if payload["op"] == "debug_guard":
            calls.append(payload)
            if len(calls) == 1:
                raise DomainError("PORT_BUSY", "busy", dict(node_id=node.node_id,
                    key=payload["items"][0]["key"], busy_reason="tcp_idle", force_allowed=True))
        return dict(protected=True)

    monkeypatch.setattr(lease_serial, "_post", rpc)
    opts = dict(web=True, device_id=did, share=True)
    with pytest.raises(DomainError) as err:
        debug.apply(session, owner, **opts)
    assert err.value.detail["resource_id"] == rid
    for params in (dict(force_tcp_resource_id=rid), dict(force_tcp_resource_id="wrong", confirm=True)):
        with pytest.raises(DomainError):
            debug.apply(session, owner, **opts, **params)
    assert len(calls) == 1
    share = debug.apply(session, owner, **opts, force_tcp_resource_id=rid, confirm=True)
    assert share["shared"] and calls[-1]["active"] is False
    assert "force_tcp_com" not in calls[-1]
    assert calls[-2]["active"] is True
    assert calls[-2]["force_tcp_com"] == calls[-2]["items"][0]["key"]
    assert debug.active(session).one().principal_id == 0


@pytest.mark.parametrize("reason", ["holder", "closing", "tcp_active", "modem", "terminal"])
def test_reuse_retry_does_not_force(session, setup_debug, monkeypatch, reason):
    _, owner = setup_debug
    did, _ = _idle_device(session, owner)
    calls = []
    def rpc(node, payload, **kw):
        if payload["op"] == "debug_guard":
            calls.append(payload)
            if len(calls) == 1:
                raise DomainError("PORT_BUSY", "busy", dict(node_id=node.node_id,
                    key=payload["items"][0]["key"], busy_reason=reason, force_allowed=False))
        return dict(protected=True)
    monkeypatch.setattr(lease_serial, "_post", rpc)
    if reason in ("holder", "closing"):
        assert debug.apply(session, owner, device_id=did)["lease"]["device_id"] == did
        assert len(calls) == 2
    else:
        with pytest.raises(DomainError):
            debug.apply(session, owner, device_id=did)
        assert len(calls) == 1
    assert all("force_tcp_com" not in body for body in calls)


def test_shared_forced_return_preserves_owner(session, setup_debug, guest):
    _, owner = setup_debug
    did, _ = _idle_device(session, owner)
    share = debug.apply(session, owner, web=True, device_id=did, share=True)
    debug.claim(session, guest, did, share["claim_code"], "guest")
    debug.force_release(session, owner, did, "interrupt loan", True)
    saved, = debug.catalog(session, owner)["devices"]
    assert saved["device_id"] == did
    assert debug.apply(session, owner, device_id=did)["lease"]["owns_device"]


def test_disconnect_then_reserve_failure_rolls_back(session, setup_debug, monkeypatch):
    _, owner = setup_debug
    did, rid = _idle_device(session, owner)
    calls = []

    def rpc(node, payload, **kw):
        calls.append(payload)
        if payload.get("active") is False:
            raise DomainError("DEBUG_BUSY", "reservation failed")
        return dict(protected=True)

    monkeypatch.setattr(lease_serial, "_post", rpc)
    with pytest.raises(DomainError, match="reservation failed"):
        debug.apply(session, owner, device_id=did, share=True, web=True,
                    force_tcp_resource_id=rid, confirm=True)
    assert [r["op"] for r in calls] == ["debug_guard", "debug_guard", "release"]
    assert not debug.active(session).count()
    with pytest.raises(DomainError):
        debug.copy_invitation(session, owner, did)
    assert debug.catalog(session, owner)["devices"][0]["device_id"] == did


def test_device_survives_only_same_adapter_republication(session, setup_debug, monkeypatch):
    from app.domain import debug_device
    _, owner = setup_debug
    did, rid = _idle_device(session, owner)
    debug_device.manage(session, owner, did, "edit", labels={rid: "console"})
    binding = session.query(WireLogPortBinding).one()
    binding.id += 1000
    session.commit()
    with pytest.raises(DomainError):
        debug.apply(session, owner, [rid])
    with monkeypatch.context() as patch:
        patch.setattr(lease_serial, "_control", lambda *a: ("other-adapter", {}))
        with pytest.raises(DomainError):
            debug.apply(session, owner, device_id=did, web=True, share=True)
    grant = debug.apply(session, owner, device_id=did)
    row, = grant["serial_channels"]
    assert row["note"] == "console" and row["resource_id"] != rid
    assert grant["lease"]["device_id"] == did


def test_own_debug_port_unavailable_reasons(session, setup_debug):
    from types import SimpleNamespace
    node, auth = setup_debug
    serial = next(i for i in debug.catalog(session, auth)["resources"] if i["kind"] == debug.SERIAL)
    data = debug.apply(session, auth, [serial["resource_id"]])
    lease = session.get(DebugLease, data["lease"]["lease_id"])

    def reason(as_user):
        info = lease_serial.targets(session, as_user, include_catalog=True)
        assert not any(p["com"] == serial["com"] for p in info["ports"])
        return next(p["reason"] for n in info["stations"] if n["node_id"] == serial["node_id"]
                    for p in n["blocked"] if p["com"] == serial["com"])

    other_key = AuthContext(auth.principal, SimpleNamespace(id=-1), auth.email, False)
    assert "其他凭据" in reason(other_key)
    lease.state = "RELEASING"
    session.flush()
    assert "释放中" in reason(auth)


@pytest.mark.parametrize("status,code", [(401, "NODE_REQUIRED"), (403, "NOT_SHARING")])
def test_denied_guard_never_creates_releasing_card(session, setup_debug, monkeypatch, status, code):
    import httpx
    from app.models import DebugDevice

    _, auth = setup_debug
    ids = debug._ids(debug.catalog(session, auth)["resources"][:1])
    calls = []
    def post(*a, **kw):
        calls.append(kw["json"]["op"])
        return httpx.Response(status, json={"detail": {"code": code}})

    monkeypatch.setattr(lease_serial.serial_link, "_hub_token", lambda n: "test")
    monkeypatch.setattr(lease_serial.serial_link, "_hub_base", lambda n: "http://example.test")
    monkeypatch.setattr(httpx, "post", post)
    monkeypatch.setattr(lease_serial, "_post", _real_post)
    with pytest.raises(lease_serial.GuardRejected):
        debug.apply(session, auth, ids)
    assert calls == ["debug_guard"]
    assert not session.query(DebugLease).count() and not session.query(DebugDevice).count()
    assert ids[0] in debug._ids(debug.catalog(session, auth)["resources"])


def test_schedule_retry_keeps_guard_and_cannot_release_new_lease(session, setup_debug, db, client, monkeypatch):
    _, auth = setup_debug
    ids = debug._ids(debug.catalog(session, auth)["resources"][:1])
    lease = debug.apply(session, auth, ids, purpose="qmflash")["lease"]
    lid = lease["lease_id"]
    url = f"/api/leases/{lid}/force-release?reason=test"
    client.cookies.update(_cookie(db, True))
    def offline(*args, **kw):
        raise DomainError("SERIAL_UNREACHABLE", "timeout")

    monkeypatch.setattr(lease_serial, "_post", offline)
    releasing = client.post(url).json()
    assert releasing["ok"] is False and releasing["state"] == "RELEASING"
    assert all(r["lease_id"] != lid for r in client.get("/api/leases").json())
    row, = client.get("/api/debug/releasing").json()
    assert row["lease_id"] == lid and row["release_since"] and "endpoint" not in str(row)
    session.expire_all()
    assert ids[0] not in debug._ids(debug.catalog(session, auth)["resources"])
    monkeypatch.setattr(lease_serial, "_post", lambda *a, **kw: {"released": True, "protected": True})
    forced = client.post(url).json()
    assert forced["ok"] is True and forced["state"] == "FORCED"
    assert client.get("/api/debug/releasing").json() == []
    session.expire_all()
    later = debug.apply(session, auth, ids, purpose="qmflash")["lease"]
    assert later["device_id"] == lease["device_id"] and later["lease_id"] != lid
    assert client.post(url).json()["state"] == "FORCED"
    session.expire_all()
    assert debug.active(session).one().lease_id == later["lease_id"]


def test_same_resources_reuse_preserves_name_history_and_owner(session, setup_debug, guest):
    from app.models import DebugDevice
    from app.domain import debug_device

    _, auth = setup_debug
    ids = debug._ids(debug.catalog(session, auth)["resources"][:2])
    def cycle(actor=auth, purpose="test", **opts):
        row = debug.apply(session, actor, ids, purpose=purpose, **opts)["lease"]
        debug.release(session, actor, row["lease_id"])
        return row["device_id"]

    did = cycle()
    debug_device.manage(session, auth, did, "edit", name="我的工位", share_scope="private")
    ids.reverse()
    assert cycle() == did
    assert session.get(DebugDevice, did).resources[0]["device_name"] == "我的工位"
    assert session.query(DebugLease).filter_by(device_id=did, state="RELEASED").count() == 2
    assert cycle(purpose="different") == did
    assert cycle(labels={ids[0]: "不同接线"}) == did
    with pytest.raises(DomainError) as exc:
        cycle(actor=guest)
    assert exc.value.code == "RESOURCE_ALREADY_BOUND"
    assert did not in str(exc.value) and "device_id" not in exc.value.detail


def test_partial_guard_rejection_compensates_only_touched_node(session, setup_debug, monkeypatch):
    from app.models import WireLogNode
    _, auth = setup_debug
    other = _prov(session, "second")
    _register_com(session, other, ip="10.9.50.2", port=20002)
    session.get(WireLogNode, other["node_id"]).caps_json = {"debug_guard": 1}
    session.commit()
    rows = [r for r in debug.catalog(session, auth)["resources"] if r["kind"] == debug.SERIAL]
    calls = []
    def post(node, payload, **kw):
        calls.append((node.node_id, payload["op"]))
        if len(calls) == 2:
            raise lease_serial.GuardRejected("NODE_REQUIRED", "denied")
        if len(calls) == 3:
            raise DomainError("SERIAL_UNREACHABLE", "lost")
        return {"protected": True, "released": True}
    monkeypatch.setattr(lease_serial, "_post", post)
    with pytest.raises(lease_serial.GuardRejected):
        debug.apply(session, auth, debug._ids(rows))
    assert session.query(DebugLease).one().state == "RELEASING"
    debug.sweep(session)
    assert calls[2:] == [(calls[0][0], "release")] * 2
    assert session.query(DebugLease).one().state == "RELEASED"


def test_releasing_requires_ack_or_expiry(session, setup_debug, client, db, monkeypatch):
    import httpx
    from app.models import DebugDevice
    _, auth = setup_debug
    ids = debug._ids(debug.catalog(session, auth)["resources"][:1])
    grant = debug.apply(session, auth, ids)["lease"]
    lid, did = grant["lease_id"], grant["device_id"]
    client.cookies.update(_cookie(db, True))
    with pytest.raises(DomainError, match="租约已变化"):
        debug.force_release(session, auth, did, "old action", True, expected_lease_id="DL-stale")
    monkeypatch.setattr(lease_serial.serial_link, "_hub_token", lambda n: "test")
    monkeypatch.setattr(lease_serial.serial_link, "_hub_base", lambda n: "http://example.test")
    monkeypatch.setattr(lease_serial, "_post", _real_post)
    monkeypatch.setattr(httpx, "post", lambda *a, **kw: httpx.Response(200, json={}))
    assert debug.release(session, auth, lid)["state"] == "RELEASING"
    debug.sweep(session)
    lease = session.get(DebugLease, lid)
    assert lease.state == "RELEASING"
    lease.expires_at = utcnow() - timedelta(seconds=1)
    session.commit()
    debug.sweep(session)
    assert lease.state == "RELEASED"
    assert session.get(DebugDevice, did) is not None
    assert ids[0] in debug._ids(debug.catalog(session, auth)["bound_resources"])


def test_persistent_global_binding_and_privacy(session, setup_debug, guest):
    from app.domain import debug_device
    node, owner = setup_debug
    ids = debug._ids(debug.catalog(session, owner)["available_resources"])
    did = debug.apply(session, owner, ids[:2])["lease"]["device_id"]
    lid = debug.active(session).one().lease_id
    debug.release(session, owner, lid)
    debug_device.manage(session, owner, did, "edit", name="private bench", labels={ids[0]: "secret"},
                        share_scope="private")
    for attempt in [ids[:1], ids[1:3], ids[:3]]:
        with pytest.raises(DomainError) as denied:
            debug.apply(session, owner, attempt)
        assert denied.value.code == "RESOURCE_ALREADY_BOUND"
        assert denied.value.detail["device_id"] == did
    pool = debug.catalog(session, guest)
    assert len(pool["bound_resources"]) == 2
    assert all("device_id" not in r and not r["can_apply"] for r in pool["bound_resources"])
    assert "private bench" not in str(pool) and "secret" not in str(pool)
    assert ids[2] in debug._ids(pool["available_resources"])
    with pytest.raises(DomainError) as denied:
        debug.node_catalog(session, node["node_token"], {"resource_ids": ids[1:3]})
    assert denied.value.code == "RESOURCE_ALREADY_BOUND"
    debug_device.manage(session, owner, did, "delete")
    assert set(debug._ids(debug.catalog(session, guest)["available_resources"])) == set(ids)
    assert session.get(DebugLease, lid).state == "RELEASED"


def test_legacy_overlap_backfill_fails_closed(session, setup_debug, guest):
    from app.domain import debug_binding, debug_device
    from app.models import DebugResourceBinding, DebugDevice
    _, owner = setup_debug
    did, rid = _idle_device(session, owner)
    profile = session.get(DebugDevice, did)
    previous = session.get(DebugLease, profile.lease_id)
    other = "DBG-legacy"
    session.add(DebugLease(lease_id="DL-legacy", device_id=other, principal_id=guest.principal.id,
        credential_id=guest.credential.id, origin="agent", purpose="legacy", state="RELEASED",
        resources=previous.resources, created_at=utcnow(), last_heartbeat_at=utcnow(), expires_at=utcnow()))
    session.add(DebugDevice(device_id=other, lease_id="DL-legacy", principal_id=guest.principal.id,
        resources=profile.resources, expires_at=profile.expires_at, purpose="legacy"))
    session.query(DebugResourceBinding).delete()
    session.commit()
    for _ in range(2):
        debug_binding.backfill(session)
        session.commit()
    assert set(debug_binding.ids(session.query(DebugResourceBinding).one())) == {did, other}
    assert debug.catalog(session, owner)["bound_resources"][0]["state"] == "CONFLICT"
    with pytest.raises(DomainError, match="已绑定"):
        debug.apply(session, owner, device_id=did)
    session.rollback()
    debug_device.manage(session, guest, other, "delete")
    assert debug.apply(session, owner, [rid])["lease"]["device_id"] == did
    assert session.get(DebugLease, "DL-legacy").state == "RELEASED"


def test_concurrent_create_one_winner(db, session, setup_debug, guest):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from app.models import DebugDevice, DebugResourceBinding
    node, owner = setup_debug
    rid = debug.catalog(session, owner)["available_resources"][0]["resource_id"]
    barrier = Barrier(2)
    session.commit()

    def create():
        with db.session() as current:
            barrier.wait(timeout=5)
            try:
                debug.node_catalog(current, node["node_token"], dict(resource_ids=[rid]))
                return "ok"
            except DomainError as exc:
                return exc.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(lambda _: create(), range(2)))
    assert outcomes.count("ok") == 1
    assert session.query(DebugResourceBinding).count() == 1
    assert session.query(DebugDevice).count() == 0
    assert debug.active(session).one().state == "RESERVED"


def test_renumbered_adapter_requires_explicit_rewire(session, setup_debug, monkeypatch):
    from app.domain import debug_device
    node, auth = setup_debug
    monkeypatch.setattr(lease_serial, "_control",
                        lambda n, com, ep: ("same", {"ports": {com: {"port_sn": "same"}}}))
    did, rid = _idle_device(session, auth)
    port = session.query(WireLogPortBinding).one()
    port.com_name = "COM22"
    session.commit()
    pool = debug.catalog(session, auth)
    assert not any(r["kind"] == debug.SERIAL for r in pool["available_resources"])
    changed = next(r for r in pool["bound_resources"] if r["state"] == "IDENTITY_CHANGED")
    assert changed["resource_id"] != rid
    with pytest.raises(DomainError):
        debug.apply(session, auth, [changed["resource_id"]])
    session.rollback()
    debug_device.manage(session, auth, did, "edit", resource_ids=[changed["resource_id"]], confirm=True)
    assert debug.apply(session, auth, device_id=did)["serial_channels"][0]["key"] == "COM22"


def test_serial_targets_multi_resource_reuse(session, setup_debug, guest, monkeypatch):
    from dataclasses import replace
    from app.domain import comres, debug_device
    from app.models import DebugDevice

    node, owner = setup_debug
    monkeypatch.setattr(
        lease_serial, "_control",
        lambda *a: ("adapter", {"protocols": ["ymodem"], "stream": "qms2"}),
    )
    monkeypatch.setattr(lease_serial, "_post", lambda *a, **k: {"ok": True, "protected": True, "protocol": "qms2"})
    comres.register(session, node["node_token"], {
        "node_id": node["node_id"], "local_ip": "10.9.50.1",
        "ports": [
            {"com": "COM3", "endpoint": "tcp://10.9.50.1:20001", "health_state": "online"},
            {"com": "COM4", "endpoint": "tcp://10.9.50.1:20002", "health_state": "online"},
        ],
    })
    catalog = debug.catalog(session, owner)["available_resources"]
    serial = next(r for r in catalog if r["kind"] == debug.SERIAL and r["com"] == "COM3")
    independent = next(r for r in catalog if r["kind"] == debug.SERIAL and r["com"] == "COM4")
    power = next(r for r in catalog if r["kind"] == debug.POWER)
    grant = debug.apply(
        session, owner, [serial["resource_id"], power["resource_id"]],
        labels={power["resource_id"]: "主板供电"},
        roles={power["resource_id"]: "main_power"},
    )
    did = grant["lease"]["device_id"]
    debug.release(session, owner, grant["lease"]["lease_id"])
    debug_device.manage(session, owner, did, "edit", share_scope="private")
    session.expire_all()
    saved = session.get(DebugDevice, did)
    saved_power = next(r for r in saved.resources if r["kind"] == debug.POWER)

    ports = lease_serial.targets(session, owner)["ports"]
    listed, = [p for p in ports if p["com"] == "COM3"]
    assert listed["state"] == "available"
    assert listed["device_id"] == did
    assert listed["recommended_action"] == {"tool": "res_apply", "device_id": did}
    assert listed["power_channels"] == [{
        "resource_id": saved_power["resource_id"],
        "node_id": saved_power["node_id"],
        "power_dev": saved_power["power_dev"],
        "channel": saved_power["channel"],
        "role": "main_power",
        "label": "主板供电",
        "note": saved_power.get("note"),
    }]
    free, = [p for p in ports if p["com"] == "COM4"]
    assert free["state"] == "available" and free["resource_id"] == independent["resource_id"]
    assert set(free) == {"node_id", "node_name", "com", "endpoint", "resource_id", "baud", "state"}
    catalog_ports = lease_serial.targets(session, owner, include_catalog=True)
    assert catalog_ports["ports"] == ports
    assert not any(p["com"] == "COM3" for s in catalog_ports["stations"] for p in s["blocked"])

    guest_view = lease_serial.targets(session, guest, include_catalog=True)
    assert not any(p["com"] == "COM3" for p in guest_view["ports"])
    blocked = next(p for s in guest_view["stations"] for p in s["blocked"] if p["com"] == "COM3")
    assert blocked == {"com": "COM3", "reason": "已绑定，请先申请对应设备"}
    assert did not in str(guest_view) and serial["endpoint"] not in str(guest_view)
    assert "主板供电" not in str(guest_view)

    scoped = replace(owner, qmflash_scope=True)
    scoped_view = lease_serial.targets(session, scoped, include_catalog=True)
    assert not any(p.get("device_id") == did or p["com"] == "COM3" for p in scoped_view["ports"])
    assert any(p["com"] == "COM4" and p["state"] == "available" for p in scoped_view["ports"])
    scoped_blocked = next(p for s in scoped_view["stations"] for p in s["blocked"] if p["com"] == "COM3")
    assert scoped_blocked["reason"] == "多资源设备需完整凭据整组申请"
    with pytest.raises(DomainError) as denied:
        debug.apply(session, owner, [serial["resource_id"]])
    assert denied.value.code == "RESOURCE_ALREADY_BOUND"

    reused = debug.apply(session, owner, device_id=did)
    assert reused["state"] == "GRANTED" and reused["lease"]["device_id"] == did
    owned, = [p for p in lease_serial.targets(session, owner)["ports"] if p["com"] == "COM3"]
    assert owned["state"] == "owned"
    assert "device_id" not in owned and "recommended_action" not in owned
    assert lease_serial.stream(session, owner, owned["endpoint"], owned["resource_id"])["ok"]
    debug.release(session, owner, reused["lease"]["lease_id"])

    debug_device.manage(session, owner, did, "delete")
    uart_only = debug.apply(session, owner, [serial["resource_id"]])
    debug.release(session, owner, uart_only["lease"]["lease_id"])
    only, = [p for p in lease_serial.targets(session, owner)["ports"] if p["com"] == "COM3"]
    assert only["state"] == "available"
    assert set(only) == {"node_id", "node_name", "com", "endpoint", "resource_id", "baud", "state"}
    scoped_single = lease_serial.targets(session, scoped)["ports"]
    assert any(p["com"] == "COM3" and p["state"] == "available" and "device_id" not in p
               for p in scoped_single)


def test_unified_mcp_virtual_queries(session, setup_debug, db, client, monkeypatch):
    from tests.test_mcp_http import _call_tool
    _, owner = setup_debug
    token = db.token(owner.principal.email)
    other = db.token("user03@corp.com")
    ids = debug._ids(debug.catalog(session, owner)["resources"])[:2]
    grant = debug.apply(session, owner, ids, minutes=30)["lease"]
    did, lid = grant["device_id"], grant["lease_id"]
    before = session.get(DebugLease, lid).expires_at
    monkeypatch.setattr(lease_serial, "_post", lambda *a, **k: pytest.fail("query wrote to endpoint"))
    with client:
        def call(name, **args):
            return _call_tool(client, token, name, args)
        mine, = call("res_my_leases")
        info = call("res_device_info", device_id=did)
        listed, = call("res_list_devices", device_type="virtual", claimable_only=False, status="occupied")
        assert call("res_list_devices", device_type="virtual") == []
        assert call("res_list_devices", device_type="physical", claimable_only=False) == []
        assert call("res_debug_resources")["leases"][0]["lease_id"] == lid
        for row in (mine, info, listed):
            assert row["device_type"] == "virtual" and row["device_id"] == did
            assert row["lease_id"] == lid and row["granted_at"] and row["ttl_minutes"] == 45
            assert row["name"] == row["display_name"] == grant["name"]
            assert row["adb_address"] is None and row["channel_counts"] == dict(adb=0, serial=1, power=1)
            assert 0 < row["remaining_seconds"] <= 2700
            assert row["serial_channels"][0]["source"]["slot"] == row["serial_channels"][0]["slot"]
            assert row["power_channels"][0]["source"]["node_id"]
            assert row["device_expires_at"] and not row["claimable"]
        assert _call_tool(client, other, "res_my_leases") == []
        assert _call_tool(client, other, "res_device_info", dict(device_id=did))["error"] == "NOT_FOUND"
        assert _call_tool(client, other, "res_list_devices", dict(claimable_only=False)) == []
        session.expire_all()
        assert session.get(DebugLease, lid).expires_at == before
        monkeypatch.setattr(lease_serial, "_post", lambda *a, **k: {"protected": True})
        debug.release(session, owner, lid)
        idle, = call("res_list_devices", model_class="debug", limit=1)
        assert idle["claimable"] and idle["lease_id"] is None and idle["device_id"] == did
        assert idle["share_scope"] == "shared"
        assert call("res_device_info", device_id=did)["status"] == "available"
        other_idle = _call_tool(client, other, "res_device_info", dict(device_id=did))
        assert other_idle["device_id"] == did and other_idle["share_scope"] == "shared"
        from app.domain import debug_device
        debug_device.manage(session, owner, did, "edit", share_scope="private")
        session.expire_all()
        assert _call_tool(client, other, "res_device_info", dict(device_id=did))["error"] == "NOT_FOUND"


def test_mcp_mixed_device_field_parity(session, setup_debug, db, client, monkeypatch):
    from app.domain import comres
    from app.mcp.server import res_list_devices
    from tests.conftest import register_device
    from tests.mock_device import MockDevice
    from tests.test_mcp_http import _call_tool

    _, owner = setup_debug
    token = db.token(owner.principal.email)
    dev = MockDevice(model="QM102V").start()
    try:
        physical = register_device(db, "user01@corp.com", dev, "302-R7-01", "owner@corp.com")
        rid = debug.catalog(session, owner)["resources"][0]["resource_id"]
        virtual = debug.apply(session, owner, [rid])["lease"]
        with client:
            def call(tool, **args):
                return _call_tool(client, token, tool, args)

            grant = call("res_apply", device_id=physical["device_id"], purpose="parity", agent_info="test")
            assert grant["state"] == "GRANTED", grant
            monkeypatch.setattr(comres, "expire_allocations", lambda *a: pytest.fail("query ran cleanup"))
            for rows in (
                call("res_my_leases"),
                call("res_list_devices", claimable_only=False),
                [call("res_device_info", device_id=row["device_id"]) for row in (physical, virtual)],
            ):
                ordinary, temporary = rows
                assert ordinary["device_type"] == "physical" and temporary["device_type"] == "virtual"
                share_keys = {"share_scope", "allowed_emails", "allowed_agent_labels"}
                assert ordinary.keys() - share_keys == temporary.keys() - share_keys, ordinary.keys() ^ temporary.keys()
                assert ordinary["lease_id"] == grant["lease"]["lease_id"]
                assert temporary["lease_id"] == virtual["lease_id"]
                assert ordinary["lease_is_mine"] and temporary["lease_is_mine"]
            assert len(call("res_list_devices", claimable_only=False, limit=1)) == 1
            assert db.call(owner.principal.email, res_list_devices, device_type="invalid")["error"] == "BAD_PARAM"
    finally:
        dev.stop()


def test_node_debug_single_power_without_serial(session, client, monkeypatch):
    from app.domain import comres
    from app.models import WireLogNode

    node = _prov(session)
    nid = node["node_id"]
    comres.register(session, node["node_token"], {
        "node_id": nid, "local_ip": "10.9.50.1", "ports": [],
    })
    session.get(WireLogNode, nid).caps_json = {"debug_guard": 1}
    _seed_multi(session, nid, "power_com12", [
        dict(ch=1, endpoint="tcp://10.9.50.1:9261", state="on", register=True),
    ])
    monkeypatch.setattr(lease_serial, "_control", lambda *a: ("adapter", {}))
    monkeypatch.setattr(lease_serial, "_post", lambda *a, **kw: {"protected": True})
    path = "/api/node-res/debug"
    assert client.get(path, headers={"Authorization": "Bearer expired"}).status_code == 401
    headers = {"Authorization": "Bearer " + node["node_token"]}
    row, = client.get(path, headers=headers).json()["available_resources"]
    assert row["key"] == "power_com12:CH1"
    response = client.post(path, headers=headers, json={"resource_ids": [row["resource_id"]]})
    assert response.status_code == 200
    assert response.json()["claim_code"]
    assert not client.get(path, headers=headers).json()["available_resources"]


def test_device_power_idle_admin_and_owner(session, setup_debug, monkeypatch):
    """未占用虚拟设备按 device_id 查询/操作电源：管理员与他人空闲设备走 PowerRes 短租约，写操作需确认。"""
    from dataclasses import replace

    _, admin = setup_debug
    rows = debug.catalog(session, admin)["resources"]
    power = next(r for r in rows if r["kind"] == debug.POWER)
    rid = power["resource_id"]
    grant = debug.apply(session, admin, [rid])
    did, lid = grant["lease"]["device_id"], grant["lease"]["lease_id"]
    debug.release(session, admin, lid)

    calls = {"acquire": [], "release": [], "action": []}

    def fake_acquire(session, node_id, power_dev, channel, holder, **kw):
        calls["acquire"].append((node_id, power_dev, channel, holder, kw))
        return {"lease_id": "pr-test"}

    def fake_release(session, node_id, power_dev, channel, holder, **kw):
        calls["release"].append((node_id, power_dev, channel, holder, kw))
        return {"lease_id": "pr-test"}

    def fake_action(session, node_id, power_dev, channel, action, *, by, **kw):
        calls["action"].append((node_id, power_dev, channel, action, by))
        return {"result": "ok", "state": "off" if action == "power_query" else "on"}

    monkeypatch.setattr(debug.powerres_lease, "acquire", fake_acquire)
    monkeypatch.setattr(debug.powerres_lease, "release", fake_release)
    monkeypatch.setattr(debug.powerres, "channel_action", fake_action)

    q = debug.device_power(session, admin, did, rid, "power_query")
    assert q["ok"] is True and q["state"] == "off"
    assert calls["action"][-1][3:] == ("power_query", "web:user@test.com")

    with pytest.raises(DomainError, match="confirm=true"):
        debug.device_power(session, admin, did, rid, "power_on")
    out = debug.device_power(session, admin, did, rid, "power_on", True)
    assert out["ok"] is True and out["state"] == "on"
    assert len(calls["acquire"]) == 1 and calls["acquire"][0][3] == "web:user@test.com"
    assert len(calls["release"]) == 1 and calls["release"][0][3] == "web:user@test.com"

    # 其他管理员在设备被有效租约占用时不可越过持有人操作
    active = debug.apply(session, admin, device_id=did)
    other_admin = replace(admin, principal=Principal(id=-1, email="other-admin@test.com"), is_admin=True)
    with pytest.raises(DomainError) as busy:
        debug.device_power(session, other_admin, did, rid, "power_off", True)
    assert busy.value.code == "POWER_BUSY"
    # 普通用户不能操作他人设备
    with pytest.raises(DomainError) as denied:
        debug.device_power(session, replace(admin, is_admin=False, principal=Principal(id=-2, email="x@test.com")), did, rid, "power_query")
    assert denied.value.code == "FORBIDDEN"
    debug.release(session, admin, active["lease"]["lease_id"])

def test_virtual_ids_short_and_direct_apply(session, setup_debug):
    """虚拟设备/租约编号直接按普通编号总长度生成，可用短 DBG 编号直接再次申请。"""
    _, owner = setup_debug
    rows = debug.catalog(session, owner)["resources"]
    rid = next(r["resource_id"] for r in rows if r["kind"] == debug.POWER)
    first = debug.apply(session, owner, [rid])["lease"]
    did, lid = first["device_id"], first["lease_id"]
    assert did.startswith("DBG-") and len(did) == 14
    assert lid.startswith("DL-") and len(lid) == 12
    debug.release(session, owner, lid)
    # 不使用全量长编号，直接用生成的短 DBG 编号申请
    again = debug.apply(session, owner, device_id=did)["lease"]
    assert again["device_id"] == did
    assert again["lease_id"].startswith("DL-") and len(again["lease_id"]) == 12
    assert again["lease_id"] != lid
    debug.release(session, owner, again["lease_id"])


def test_force_release_node_reserved_sends_guard_release(session, setup_debug, client, db, monkeypatch):
    from app.models import AuditEvent

    node, auth = setup_debug
    ids = debug._ids(debug.catalog(session, auth)["resources"][:2])
    calls = []

    def post(_node, payload, **_kw):
        calls.append(dict(payload))
        return {"protected": True, "released": True}

    monkeypatch.setattr(lease_serial, "_post", post)
    pending = debug.node_catalog(session, node["node_token"], dict(resource_ids=ids))
    lease = debug.active(session).one()
    assert lease.state == "RESERVED" and lease.origin == "node"
    card, = debug.catalog(session, auth, management=True)["cards"]
    assert card["lease_id"] == lease.lease_id and card["can_release_reservation"]
    client.cookies.update(_cookie(db, True))
    listed, = [r for r in client.get("/api/leases").json() if r.get("virtual")]
    assert listed["lease_id"] == lease.lease_id and listed["state"] == "RESERVED"
    result = client.post(f"/api/leases/{lease.lease_id}/force-release?reason=release-reserved")
    assert result.status_code == 200, result.text
    assert result.json()["ok"] is True and result.json()["state"] == "FORCED"
    assert any(p.get("op") == "release" and p.get("lease_id") == lease.lease_id for p in calls)
    session.expire_all()
    assert session.get(DebugLease, lease.lease_id).state == "FORCED"
    event = session.query(AuditEvent).filter_by(action="debug_emergency", lease_id=lease.lease_id).one()
    assert event.device_id == pending["device_id"]
    assert event.detail["origin"] == "node" and event.detail["nodes"]
    assert event.detail["resources"]
    forced = session.query(AuditEvent).filter_by(action="debug_forced", lease_id=lease.lease_id).one()
    assert forced.device_id == pending["device_id"]


def test_force_release_reserved_failure_retries(session, setup_debug, monkeypatch):
    from app.models import AuditEvent

    node, auth = setup_debug
    ids = debug._ids(debug.catalog(session, auth)["resources"][:1])
    debug.node_catalog(session, node["node_token"], dict(resource_ids=ids))
    lease = debug.active(session).one()
    lid = lease.lease_id

    def offline(_node, payload, **_kw):
        if payload.get("op") == "release":
            raise DomainError("SERIAL_UNREACHABLE", "timeout")
        return {"protected": True}

    monkeypatch.setattr(lease_serial, "_post", offline)
    first = debug.force_release(session, auth, lease.device_id, "hold", True, expected_lease_id=lid)
    assert first["ok"] is False and first["state"] == "RELEASING"
    session.expire_all()
    row = session.get(DebugLease, lid)
    assert row.state == "RELEASING" and any(r.get("release_pending") for r in row.resources)
    event = session.query(AuditEvent).filter_by(action="debug_emergency", lease_id=lid).one()
    assert event.detail["error"] == "endpoint_unconfirmed" and event.detail["ok"] is False
    monkeypatch.setattr(lease_serial, "_post", lambda *a, **k: {"protected": True, "released": True})
    retry = debug.force_lease(session, auth, lid, "retry")
    assert retry["ok"] is True and retry["state"] == "FORCED"
    session.expire_all()
    assert session.get(DebugLease, lid).state == "FORCED"
    retry_event = session.query(AuditEvent).filter_by(action="debug_release_retry", lease_id=lid).one()
    assert retry_event.detail["ok"] is True


def test_force_release_idle_and_missing_are_explicit(session, setup_debug, client, db):
    node, auth = setup_debug
    ids = debug._ids(debug.catalog(session, auth)["resources"][:1])
    debug.node_catalog(session, node["node_token"], dict(resource_ids=ids))
    lease = debug.active(session).one()
    lid = lease.lease_id
    assert debug.force_lease(session, auth, lid, "first")["state"] == "FORCED"
    again = debug.force_lease(session, auth, lid, "again")
    assert again == dict(ok=True, state="FORCED", idempotent=True, lease_id=lid)
    lease.expires_at = utcnow() - timedelta(seconds=1)
    session.commit()
    debug.sweep(session)
    # sweep does not rewrite an already forced lease; simulate an expired reservation separately.
    other = debug.node_catalog(session, node["node_token"], dict(resource_ids=ids))
    expired = debug.active(session).one()
    expired.expires_at = utcnow() - timedelta(seconds=1)
    session.commit()
    debug.sweep(session)
    session.expire_all()
    done = debug.force_lease(session, auth, expired.lease_id, "late")
    assert done["ok"] is True and done["state"] == "EXPIRED" and done["idempotent"] is True
    client.cookies.update(_cookie(db, True))
    missing = client.post("/api/leases/DL-missing01/force-release?reason=gone")
    assert missing.status_code == 404
    released = client.post(f"/api/leases/{lid}/force-release?reason=again")
    assert released.status_code == 200 and released.json()["state"] == "FORCED"
    revoke = client.post("/api/debug/revoke", json=dict(
        device_id=other["device_id"], lease_id=expired.lease_id, reason="late", confirm=True,
    ))
    assert revoke.status_code == 200 and revoke.json()["state"] == "EXPIRED"


def _second_token(session, principal, label="other-token"):
    cred = Credential(
        principal_id=principal.id, token_hash=label, token_prefix=label[:8],
        created_at=utcnow(), expires_at=utcnow() + timedelta(days=1),
    )
    session.add(cred)
    session.commit()
    return AuthContext(principal=principal, credential=cred, email=principal.email,
                       is_admin=principal.is_admin)


def test_debug_share_default_and_acl(session, setup_debug, guest, client, db):
    from dataclasses import replace
    from sqlalchemy import inspect, text
    from app.domain import debug_device
    from app.mcp import device_queries
    from app.migrations import migrate
    from app.models import DebugDevice

    setup_debug
    owner_principal = Principal(email="owner-share@lab.test", created_at=utcnow(), quota=3, is_admin=False)
    session.add(owner_principal)
    session.flush()
    owner_cred = Credential(
        principal_id=owner_principal.id, token_hash="owner-share", token_prefix="ownersha",
        created_at=utcnow(), expires_at=utcnow() + timedelta(days=1),
    )
    session.add(owner_cred)
    session.commit()
    owner = AuthContext(principal=owner_principal, credential=owner_cred,
                        email=owner_principal.email, is_admin=False)
    did, rid = _idle_device(session, owner)
    profile = session.get(DebugDevice, did)
    assert (profile.share_scope or "shared") == "shared"
    described = debug_device.describe(profile)
    assert described["share_scope"] == "shared"
    assert described["allowed_emails"] == [] and described["allowed_agent_labels"] == []

    same = _second_token(session, owner.principal, "owner-b")
    same = replace(same, is_admin=False)
    listed, = debug.catalog(session, same)["devices"]
    assert listed["device_id"] == did and listed["owned"] is True and listed["owns_device"] is True
    grant = debug.apply(session, same, device_id=did, agent_info="SameAccount/1")
    assert grant["lease"]["device_id"] == did and grant["lease"]["owns_device"] is True
    debug.release(session, same, grant["lease"]["lease_id"])
    session.expire_all()
    assert session.get(DebugDevice, did).principal_id == owner.principal.id
    again = debug.apply(session, owner, device_id=did)["lease"]
    debug.release(session, owner, again["lease_id"])

    guest_view, = debug.catalog(session, guest)["devices"]
    assert guest_view["device_id"] == did and guest_view["can_apply"] is True
    assert guest_view["recommended_action"] == {"tool": "res_apply", "device_id": did}
    bound = next(r for r in debug.catalog(session, guest)["bound_resources"] if r.get("device_id") == did)
    assert bound["can_apply"] is True and bound["name"]
    borrowed = debug.apply(session, guest, device_id=did, agent_info="Guest/1")["lease"]
    with pytest.raises(DomainError) as busy:
        debug.apply(session, owner, device_id=did)
    assert "使用或释放中" in str(busy.value)
    session.rollback()
    debug.release(session, guest, borrowed["lease_id"])
    session.expire_all()
    assert session.get(DebugDevice, did).principal_id == owner.principal.id
    with pytest.raises(DomainError) as manage:
        debug_device.manage(session, guest, did, "edit", name="stolen")
    assert manage.value.code == "FORBIDDEN"
    session.rollback()
    with pytest.raises(DomainError) as delete:
        debug_device.manage(session, guest, did, "delete")
    assert delete.value.code == "FORBIDDEN"
    session.rollback()
    with pytest.raises(DomainError) as invite:
        debug.apply(session, guest, device_id=did, web=True, share=True)
    assert invite.value.code == "FORBIDDEN"
    session.rollback()

    debug_device.manage(session, owner, did, "edit", share_scope="private")
    session.expire_all()
    assert not debug.catalog(session, guest)["devices"]
    hidden = debug.catalog(session, guest)["bound_resources"]
    assert hidden and all("device_id" not in r and "name" not in r for r in hidden)
    with pytest.raises(DomainError) as denied:
        debug.apply(session, guest, device_id=did)
    assert denied.value.code == "FORBIDDEN" and did not in str(denied.value)
    session.rollback()
    with pytest.raises(DomainError) as reuse:
        debug.apply(session, guest, [rid])
    assert reuse.value.code == "RESOURCE_ALREADY_BOUND" and "device_id" not in reuse.value.detail
    session.rollback()
    admin = setup_debug[1]
    assert any(row["device_id"] == did for row in debug.catalog(session, admin)["devices"])

    debug_device.manage(session, owner, did, "edit", share_scope="restricted",
                        allowed_emails=[guest.email.upper()], allowed_agent_labels=["NeedAgent"])
    session.expire_all()
    assert debug.catalog(session, guest)["devices"][0]["device_id"] == did
    email_grant = debug.apply(session, guest, device_id=did, web=True)["lease"]
    debug.release(session, guest, email_grant["lease_id"], web=True)

    stranger = Principal(email="stranger@lab.test", created_at=utcnow(), quota=1)
    session.add(stranger)
    session.flush()
    stranger_cred = Credential(principal_id=stranger.id, token_hash="stranger", token_prefix="strange",
                               created_at=utcnow(), expires_at=utcnow() + timedelta(days=1),
                               agent_label="NeedAgent")
    session.add(stranger_cred)
    session.commit()
    agent_auth = AuthContext(principal=stranger, credential=stranger_cred, email=stranger.email, is_admin=False)
    assert debug.catalog(session, agent_auth)["devices"][0]["device_id"] == did
    agent_grant = debug.apply(session, agent_auth, device_id=did, agent_info="NeedAgent")["lease"]
    debug.release(session, agent_auth, agent_grant["lease_id"])

    miss = Credential(principal_id=stranger.id, token_hash="miss", token_prefix="miss",
                      created_at=utcnow(), expires_at=utcnow() + timedelta(days=1),
                      agent_label="OtherAgent")
    session.add(miss)
    session.commit()
    miss_auth = AuthContext(principal=stranger, credential=miss, email="nobody@lab.test", is_admin=False)
    miss_auth = replace(miss_auth, email="nobody@lab.test")
    with pytest.raises(DomainError) as missed:
        debug.apply(session, miss_auth, device_id=did, agent_info="OtherAgent")
    assert missed.value.code == "FORBIDDEN"
    session.rollback()

    web_guest = replace(guest, is_admin=False)
    web_guest.credential.agent_label = None
    session.commit()
    debug_device.manage(session, owner, did, "edit", share_scope="restricted",
                        allowed_emails=[], allowed_agent_labels=[f"WebUI/{guest.email}"])
    session.expire_all()
    web_grant = debug.apply(session, web_guest, device_id=did, web=True)["lease"]
    debug.release(session, web_guest, web_grant["lease_id"], web=True)

    with pytest.raises(DomainError, match="邮箱"):
        debug_device.manage(session, owner, did, "edit", share_scope="restricted",
                            allowed_emails=["bad-email"], allowed_agent_labels=[])
    session.rollback()
    debug_device.manage(session, owner, did, "edit", share_scope="shared",
                        allowed_emails=["keep@lab.test"], allowed_agent_labels=["keep"])
    session.expire_all()
    profile = session.get(DebugDevice, did)
    assert profile.share_scope == "shared" and not profile.allowed_emails and not profile.allowed_agent_labels

    info = device_queries.device_info(
        session, guest, lambda *a, **k: {}, did)
    assert info["share_scope"] == "shared"
    resources = debug.catalog(session, guest)
    assert resources["devices"][0]["share_scope"] == "shared"

    session.execute(text("ALTER TABLE debug_device DROP COLUMN share_scope"))
    session.execute(text("ALTER TABLE debug_device DROP COLUMN allowed_emails"))
    session.execute(text("ALTER TABLE debug_device DROP COLUMN allowed_agent_labels"))
    session.commit()
    cols = {c["name"] for c in inspect(session.get_bind()).get_columns("debug_device")}
    assert "share_scope" not in cols
    migrate(session)
    cols = {c["name"] for c in inspect(session.get_bind()).get_columns("debug_device")}
    assert {"share_scope", "allowed_emails", "allowed_agent_labels"} <= cols
    session.expire_all()
    restored = session.get(DebugDevice, did)
    assert (restored.share_scope or "shared") == "shared"
    assert debug.catalog(session, guest)["devices"][0]["device_id"] == did

    until = restored.expires_at
    share = debug.apply(session, owner, device_id=did, web=True, share=True)
    claimed = debug.claim(session, guest, did, share["claim_code"], "guest")
    debug.release(session, guest, claimed["lease"]["lease_id"])
    session.expire_all()
    assert session.get(DebugDevice, did).principal_id == owner.principal.id
    assert session.get(DebugDevice, did).expires_at == until


def test_http_debug_share_roundtrip(session, setup_debug, guest, client, db):
    from test_powerres import _cookie
    _, owner = setup_debug
    did, _ = _idle_device(session, owner)
    client.cookies.update(_cookie(db, True))
    cards = client.get("/api/debug/resources").json()["cards"]
    card = next(c for c in cards if c["device_id"] == did)
    assert card["share_scope"] == "shared"
    edited = client.post("/api/debug/device_edit", json=dict(
        device_id=did, changes=dict(share_scope="restricted",
                                    allowed_emails=[guest.email],
                                    allowed_agent_labels=["WebAgent"])))
    assert edited.is_success, edited.text
    session.expire_all()
    card = next(c for c in client.get("/api/debug/resources").json()["cards"] if c["device_id"] == did)
    assert card["share_scope"] == "restricted" and guest.email in card["allowed_emails"]


@pytest.mark.parametrize("role, visible", [("power", True), ("PoWeR", True), ("", False), ("log", False)])
def test_power_inventory_manual_port_filter(session, setup_debug, role, visible):
    from test_powerres import _add_device
    from app.models import DeviceSerialPort

    node, _ = setup_debug
    device = _add_device(session)
    endpoint = "tcp://127.0.0.1:9261"
    session.add(DeviceSerialPort(
        device_id=device.device_id, slot=1, role=role, endpoint=endpoint,
        enabled=True, created_at=utcnow(),
    ))
    session.flush()
    resources = debug._inventory(session, [node["node_id"]])
    assert any(item.get("power_dev") == "relay1" and item["channel"] == 1
               for item, _ in resources.values()) is visible
