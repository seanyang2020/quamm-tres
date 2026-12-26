"""TRES 1.2.0：节点资源占用视图 / detach / resource_detached（评审清单 15–21）。"""
from __future__ import annotations

from datetime import timedelta

import pytest
from starlette.testclient import TestClient

from app import web_auth
from app.constants import DeviceStatus, HealthLevel
from app.domain import comres, node_res, powerres, powerres_lease, wirelog
from app.domain.catalog import DomainError
from app.mcp import server as mcp_server
from app.migrations import migrate
from app.models import (
    AuditEvent,
    Credential,
    Device,
    Principal,
    WireLogPortBinding,
)
from app.utils import utcnow


@pytest.fixture
def session(db):
    s = db.session()
    migrate(s)
    yield s
    s.close()


@pytest.fixture
def client(db):
    s = db.session()
    try:
        migrate(s)
    finally:
        s.close()
    from app.main import app
    return TestClient(app)


def _prov(session, name="nr-node"):
    return wirelog.provision_host(session, display_name=name, operator="t")


def _register_com(session, prov, *, com="COM3", port=20001, ip="10.9.50.1"):
    return comres.register(session, prov["node_token"], {
        "node_id": prov["node_id"],
        "local_ip": ip,
        "ports": [{
            "com": com,
            "endpoint": f"tcp://{ip}:{port}",
            "health_state": "online",
        }],
    })


def _mark_alloc(session, node_id, com="COM3", by="agent:tester@corp.com"):
    b = (
        session.query(WireLogPortBinding)
        .filter_by(node_id=node_id, com_name=com)
        .one()
    )
    now = utcnow()
    b.allocated_by = by
    b.allocated_at = now
    b.allocated_expire = now + timedelta(hours=1)
    session.commit()
    return b


def _add_device(session, device_id="dev_nr1", name="样机A") -> Device:
    now = utcnow()
    d = Device(
        device_id=device_id,
        display_name=name,
        model_class=None,
        status=DeviceStatus.AVAILABLE,
        health_level=HealthLevel.L3,
        owner="t",
        source="mock",
        ip="10.0.50.1",
        adb_port=5555,
        created_at=now,
        last_seen_at=now,
    )
    session.add(d)
    session.flush()
    return d


def _sync_power(session, nid, *, ch=1, register=True, power_dev="relay1"):
    return powerres.sync_inventory(session, nid, [{
        "id": power_dev,
        "channels": [{
            "ch": ch,
            "endpoint": f"tcp://127.0.0.1:99{ch:02d}",
            "state": "on",
            "register": register,
        }],
    }])


def _cookie(db, email="admin@corp.com"):
    s = db.session()
    try:
        p = s.query(Principal).filter(Principal.email == email).one()
        cred = s.query(Credential).filter(Credential.principal_id == p.id).first()
        assert cred is not None
        return {web_auth.SESSION_COOKIE: web_auth.make_session(cred.id)}
    finally:
        s.close()


# ---- 15：节点 token 鉴权成功 / 失败 / retired ---------------------------------

def test_15_auth_ok_and_fail_and_retired(client, session, db):
    prov = _prov(session, "nr-auth")
    _register_com(session, prov)
    token = prov["node_token"]
    nid = prov["node_id"]

    r = client.get(
        "/api/node-res/resource-status",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["node_id"] == nid

    r2 = client.get("/api/node-res/resource-status")
    assert r2.status_code == 401

    r3 = client.get(
        "/api/node-res/resource-status",
        headers={"Authorization": "Bearer not-a-real-token"},
    )
    assert r3.status_code == 401

    from app.models import WireLogNode
    node = session.get(WireLogNode, nid)
    node.status = "retired"
    session.commit()
    r4 = client.get(
        "/api/node-res/resource-status",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert r4.status_code == 401
    detail = r4.json().get("detail") or {}
    assert "RETIRED" in str(detail.get("code") or detail)


# ---- 16：占用聚合（仅 port / 仅 power / 兼有）--------------------------------

def test_16_status_port_allocated_only(client, session):
    prov = _prov(session, "nr-port")
    _register_com(session, prov, com="COM3", port=20001)
    _mark_alloc(session, prov["node_id"], com="COM3")

    r = client.get(
        "/api/node-res/resource-status",
        headers={"Authorization": f"Bearer {prov['node_token']}"},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert "counts" in body and "truncated" in body
    assert body["truncated"] is False
    tcp = [x for x in body["resources"] if x["kind"] == "tcp-com" and x["key"] == "COM3"]
    assert len(tcp) == 1
    assert tcp[0]["occupied"] is True
    assert tcp[0]["endpoint"] == "20001"
    assert tcp[0]["holder"]["email"]
    assert not any(x["kind"] == "powercom" and x["occupied"] for x in body["resources"])


def test_16_status_power_lease_only(client, session):
    prov = _prov(session, "nr-pwr")
    nid = prov["node_id"]
    _sync_power(session, nid, ch=1, power_dev="laptopaa-relay4-com14")
    powerres_lease.acquire(
        session, nid, "laptopaa-relay4-com14", 1, "web:admin@corp.com",
        reason="上电测试",
    )

    r = client.get(
        "/api/node-res/resource-status",
        headers={"Authorization": f"Bearer {prov['node_token']}"},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    pwr = [
        x for x in body["resources"]
        if x["kind"] == "powercom" and x["key"] == "laptopaa-relay4-com14:CH1"
    ]
    assert len(pwr) == 1
    assert pwr[0]["occupied"] is True
    assert pwr[0]["endpoint"] == "laptopaa-relay4-com14"
    assert pwr[0]["lease_id"]
    assert not any(x["kind"] == "tcp-com" and x["occupied"] for x in body["resources"])


def test_16_status_both(client, session):
    prov = _prov(session, "nr-both")
    nid = prov["node_id"]
    _register_com(session, prov, com="COM5", port=20005)
    _mark_alloc(session, nid, com="COM5", by="pool-user")
    _sync_power(session, nid, ch=2, power_dev="relay1")
    powerres_lease.acquire(session, nid, "relay1", 2, "web:u@corp.com")

    body = node_res.resource_status(session, prov["node_token"])
    assert body["counts"]["occupied"] >= 2
    kinds = {(x["kind"], x["key"]) for x in body["resources"] if x["occupied"]}
    assert ("tcp-com", "COM5") in kinds
    assert ("powercom", "relay1:CH2") in kinds
    rows = {r["key"]: r for r in body["resources"]}
    assert rows["COM5"]["health_state"] == "online"
    assert rows["relay1:CH2"]["device_state"] is None  # 旧端只报通道 on
    powerres.sync_inventory(session, nid, [{
        "id": "relay1", "device_state": "absent", "error_code": "NO_PORT",
        "last_probe_at_ms": 1780000000123,
        "channels": [{"ch": 2, "state": "on", "endpoint": "tcp://127.0.0.1:9902"}],
    }])
    body = node_res.resource_status(session, prov["node_token"])
    power, = [r for r in body["resources"] if r["key"] == "relay1:CH2"]
    assert power["occupied"] and power["device_state"] == "absent"
    assert power["error_code"] == "NO_PORT" and power["last_probe_at_ms"] == 1780000000123


# ---- 17：detach tcp-com 不影响同 device 其它 COM；power CH 互不影响 ----------

def test_17_detach_tcp_com_other_com_ok(session):
    prov = _prov(session, "nr-multi-com")
    nid = prov["node_id"]
    comres.register(session, prov["node_token"], {
        "node_id": nid, "local_ip": "10.9.50.2",
        "ports": [
            {"com": "COM3", "slot": 1, "endpoint": "tcp://10.9.50.2:20003",
             "health_state": "online"},
            {"com": "COM4", "slot": 2, "endpoint": "tcp://10.9.50.2:20004",
             "health_state": "online"},
        ],
    })
    dev = _add_device(session, "dev_multi")
    b3 = session.query(WireLogPortBinding).filter_by(node_id=nid, com_name="COM3").one()
    b4 = session.query(WireLogPortBinding).filter_by(node_id=nid, com_name="COM4").one()
    now = utcnow()
    for b, by in ((b3, "u:a"), (b4, "u:b")):
        b.bound_device_id = dev.device_id
        b.allocated_by = by
        b.allocated_at = now
        b.allocated_expire = now + timedelta(hours=1)
    session.commit()

    out = node_res.detach(
        session, prov["node_token"], kind="tcp-com", key="COM3", reason="现场抢修",
    )
    assert out["ok"] is True

    b3 = session.query(WireLogPortBinding).filter_by(node_id=nid, com_name="COM3").one()
    b4 = session.query(WireLogPortBinding).filter_by(node_id=nid, com_name="COM4").one()
    assert b3.detached_by_node is True
    assert b3.allocated_by is None
    assert b4.detached_by_node is False
    assert b4.allocated_by == "u:b"
    assert b4.bound_device_id == dev.device_id

    # 另一 COM 仍可续约（allocated-heartbeat）
    hb = comres.allocated_heartbeat(session, {
        "node_id": nid, "com": "COM4", "allocated_by": "u:b", "ttl_s": 60,
    })
    assert hb["ok"] is True


def test_17_detach_power_ch_other_ok(session):
    prov = _prov(session, "nr-multi-ch")
    nid = prov["node_id"]
    # Full sync replaces the entire node inventory, so both channels must be present.
    powerres.sync_inventory(session, nid, [{"id": "relay1", "channels": [
        {"ch": ch, "endpoint": f"tcp://127.0.0.1:99{ch:02d}", "state": "on"} for ch in (1, 2)
    ]}])
    powerres_lease.acquire(session, nid, "relay1", 1, "web:a@t")
    powerres_lease.acquire(session, nid, "relay1", 2, "web:b@t")

    node_res.detach(
        session, prov["node_token"],
        kind="powercom", key="relay1:CH1", reason="收回 CH1",
    )
    assert powerres_lease.active_lease_dict(session, nid, "relay1", 1) is None
    assert powerres_lease.active_lease_dict(session, nid, "relay1", 2) is not None


# ---- 18：detach 幂等；审计 origin=node_local ---------------------------------

def test_18_detach_idempotent_and_audit(session):
    prov = _prov(session, "nr-idem")
    nid = prov["node_id"]
    _register_com(session, prov, com="COM7")
    _mark_alloc(session, nid, com="COM7")

    r1 = node_res.detach(
        session, prov["node_token"], kind="tcp-com", key="COM7", reason="一次",
    )
    r2 = node_res.detach(
        session, prov["node_token"], kind="tcp-com", key="COM7", reason="二次",
    )
    assert r1["ok"] and r2["ok"]

    events = (
        session.query(AuditEvent)
        .filter(AuditEvent.action == "node_res_detach_tcp_com")
        .all()
    )
    assert events
    for ev in events:
        assert ev.actor == f"node:{nid}"
        assert (ev.detail or {}).get("origin") == "node_local"


def test_18_power_detach_audit_origin(session):
    prov = _prov(session, "nr-pwr-aud")
    nid = prov["node_id"]
    _sync_power(session, nid, ch=3, power_dev="relay9")
    powerres_lease.acquire(session, nid, "relay9", 3, "web:x@t")
    node_res.detach(
        session, prov["node_token"],
        kind="powercom", key="relay9:CH3", reason="本地收回",
    )
    events = (
        session.query(AuditEvent)
        .filter(AuditEvent.action == "node_res_detach_powercom")
        .all()
    )
    assert events
    assert any((e.detail or {}).get("origin") == "node_local" for e in events)


# ---- 19：访问已 detached → 409 resource_detached；不与旧 409 混码 ------------

def test_19_detached_tcp_com_409(client, session):
    prov = _prov(session, "nr-409-com")
    nid = prov["node_id"]
    _register_com(session, prov, com="COM8")
    _mark_alloc(session, nid, com="COM8")
    node_res.detach(
        session, prov["node_token"], kind="tcp-com", key="COM8", reason="现场抢修",
    )

    with pytest.raises(DomainError) as ei:
        comres.allocated_heartbeat(session, {
            "node_id": nid, "com": "COM8", "allocated_by": "x", "ttl_s": 30,
        })
    assert ei.value.code == "resource_detached"
    assert ei.value.detail.get("kind") == "tcp-com"
    assert ei.value.detail.get("key") == "COM8"


def test_19_detached_powercom_409_api(client, session, db, monkeypatch):
    from app import serial_tcp

    prov = _prov(session, "nr-409-pwr")
    nid = prov["node_id"]
    _sync_power(session, nid, ch=1, power_dev="relay1")
    # 绑定后动作路径要求 lease；先 detach
    node_res.detach(
        session, prov["node_token"],
        kind="powercom", key="relay1:CH1", reason="现场抢修",
    )

    monkeypatch.setattr(
        serial_tcp, "execute_steps",
        lambda *a, **k: serial_tcp.ActionResult(
            ok=True, transport="tcp", target="t", steps=[], response_tail="", duration_ms=1,
        ),
    )
    monkeypatch.setattr(serial_tcp, "acquire_wait", lambda *a, **k: None)
    monkeypatch.setattr(serial_tcp, "release", lambda *a, **k: None)

    r = client.post(
        "/api/powerres/action",
        cookies=_cookie(db),
        json={
            "node_id": nid, "power_dev": "relay1", "channel": 1,
            "action": "power_on",
        },
    )
    assert r.status_code == 409, r.text
    body = r.json()
    assert body.get("error") == "resource_detached"
    assert body.get("kind") == "powercom"
    assert body.get("key") == "relay1:CH1"
    assert "message" in body and "detached_at" in body


def test_19_lease_held_still_old_code(session):
    """无 detach 时他人租约仍是 POWERRES_LEASE_HELD，不混 resource_detached。"""
    prov = _prov(session, "nr-held")
    nid = prov["node_id"]
    _sync_power(session, nid, ch=1, power_dev="relay1")
    powerres_lease.acquire(session, nid, "relay1", 1, "web:holder@t")
    with pytest.raises(DomainError) as ei:
        powerres_lease.acquire(session, nid, "relay1", 1, "web:other@t")
    assert ei.value.code == "POWERRES_LEASE_HELD"
    assert ei.value.code != "resource_detached"


# ---- 20：MCP _err 透传 code=resource_detached --------------------------------

def test_20_mcp_err_passthrough():
    exc = node_res.resource_detached_error(
        kind="powercom", key="relay1:CH1",
        message="节点已本地收回该电源通道",
        detached_at=utcnow(),
    )
    out = mcp_server._err(exc)
    assert out["error"] == "resource_detached"
    assert out["code"] == "resource_detached"
    assert out["kind"] == "powercom"
    assert out["key"] == "relay1:CH1"


# ---- 21：旧 /api/leases 与 /api/powerres/leases 回归不变 ----------------------

def test_21_legacy_leases_unchanged(client, session, db):
    prov = _prov(session, "nr-legacy")
    nid = prov["node_id"]
    _sync_power(session, nid, ch=1, power_dev="relay1")
    powerres_lease.acquire(session, nid, "relay1", 1, "web:admin@corp.com")

    cookies = _cookie(db)
    r1 = client.get("/api/leases", cookies=cookies)
    assert r1.status_code == 200, r1.text
    assert isinstance(r1.json(), list)

    r2 = client.get(f"/api/powerres/leases?node_id={nid}", cookies=cookies)
    assert r2.status_code == 200, r2.text
    rows = r2.json()
    assert isinstance(rows, list)
    assert any(x.get("channel") == 1 for x in rows)


def test_detach_api_ok(client, session):
    prov = _prov(session, "nr-api-detach")
    _register_com(session, prov, com="COM9")
    _mark_alloc(session, prov["node_id"], com="COM9")
    r = client.post(
        "/api/node-res/detach",
        headers={"Authorization": f"Bearer {prov['node_token']}"},
        json={"kind": "tcp-com", "key": "COM9", "reason": "api", "force": True},
    )
    assert r.status_code == 200, r.text
    assert r.json()["ok"] is True


# ---- 1.2.2：未占用也暴露绑定设备 + owner -------------------------------------

def test_resource_status_unoccupied_still_has_bound_device(client, session):
    """绑定未占用：bound_* / device_owner 有值；旧 device_id/display_name 仍为 None。"""
    import json

    prov = _prov(session, "nr-bound-idle")
    nid = prov["node_id"]
    _register_com(session, prov, com="COM3", port=20001)
    dev = _add_device(session, "dev_bound_idle", "样机-未占")
    dev.owner = "owner@corp.com"
    dev.register_agent = "agent-alpha"
    dev.share_scope = "restricted"
    dev.allowed_agent_labels = json.dumps(["lab-a", "lab-b"])
    b = session.query(WireLogPortBinding).filter_by(node_id=nid, com_name="COM3").one()
    b.bound_device_id = dev.device_id
    session.commit()

    r = client.get(
        "/api/node-res/resource-status",
        headers={"Authorization": f"Bearer {prov['node_token']}"},
    )
    assert r.status_code == 200, r.text
    tcp = [x for x in r.json()["resources"] if x["kind"] == "tcp-com" and x["key"] == "COM3"]
    assert len(tcp) == 1
    item = tcp[0]
    assert item["occupied"] is False
    assert item["device_id"] is None
    assert item["display_name"] is None
    assert item["bound_device_id"] == "dev_bound_idle"
    assert item["bound_display_name"] == "样机-未占"
    assert item["device_owner"] == "owner@corp.com"
    assert item["device_register_agent"] == "agent-alpha"
    assert item["device_share_scope"] == "restricted"
    assert item["device_allowed_agent_labels"] == ["lab-a", "lab-b"]


def test_resource_status_power_item_has_bound_device(client, session):
    """powercom 有 PowerResBinding 时暴露 bound_device_id / display_name / owner。"""
    from app.domain import powerres

    prov = _prov(session, "nr-pwr-bound")
    nid = prov["node_id"]
    _sync_power(session, nid, ch=1, power_dev="relay1")
    dev = _add_device(session, "dev_pwr_bound", "电源样机")
    dev.owner = "pwr-owner@corp.com"
    session.commit()
    powerres.bind(
        session, nid, "relay1", 1, "tcp://127.0.0.1:9901",
        device_id=dev.device_id,
    )

    r = client.get(
        "/api/node-res/resource-status",
        headers={"Authorization": f"Bearer {prov['node_token']}"},
    )
    assert r.status_code == 200, r.text
    pwr = [
        x for x in r.json()["resources"]
        if x["kind"] == "powercom" and x["key"] == "relay1:CH1"
    ]
    assert len(pwr) == 1
    item = pwr[0]
    assert item["occupied"] is False
    assert item["bound_device_id"] == "dev_pwr_bound"
    assert item["bound_display_name"] == "电源样机"
    assert item["device_owner"] == "pwr-owner@corp.com"
    assert item["holder"] == {"email": "", "name": ""}
    assert item["expires_at"] is None


def test_resource_status_owner_fields_do_not_break_occupied_payload(client, session):
    """占用时 holder/purpose/expires/lease_id 保持；新 bound_* 与旧 device_id 并存。"""
    from app.models import Lease

    prov = _prov(session, "nr-bound-occ")
    nid = prov["node_id"]
    _register_com(session, prov, com="COM3", port=20003)
    dev = _add_device(session, "dev_bound_occ", "样机-占用")
    dev.owner = "occ-owner@corp.com"
    b = session.query(WireLogPortBinding).filter_by(node_id=nid, com_name="COM3").one()
    b.bound_device_id = dev.device_id
    now = utcnow()
    b.allocated_by = "agent:tester@corp.com"
    b.allocated_at = now
    b.allocated_expire = now + timedelta(hours=1)
    principal = session.query(Principal).filter(Principal.email == "admin@corp.com").one()
    session.add(Lease(
        lease_id="lease_nr_occ_1",
        device_id=dev.device_id,
        principal_id=principal.id,
        ttl_minutes=60,
        state="GRANTED",
        purpose="联调占用",
        origin="agent",
        created_at=now,
        granted_at=now,
        expires_at=now + timedelta(hours=1),
        last_heartbeat_at=now,
    ))
    session.commit()

    r = client.get(
        "/api/node-res/resource-status",
        headers={"Authorization": f"Bearer {prov['node_token']}"},
    )
    assert r.status_code == 200, r.text
    tcp = [x for x in r.json()["resources"] if x["kind"] == "tcp-com" and x["key"] == "COM3"]
    assert len(tcp) == 1
    item = tcp[0]
    assert item["occupied"] is True
    assert item["device_id"] == "dev_bound_occ"
    assert item["display_name"] == "样机-占用"
    assert item["bound_device_id"] == "dev_bound_occ"
    assert item["bound_display_name"] == "样机-占用"
    assert item["device_owner"] == "occ-owner@corp.com"
    assert item["lease_id"] == "lease_nr_occ_1"
    assert item["purpose"] == "联调占用"
    assert item["expires_at"]
    assert item["holder"]["email"] == "admin@corp.com"
