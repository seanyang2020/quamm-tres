"""交叉续租 / origin / agent_label 不覆写 / TTL 夹逼 / 迁移默认 origin。"""
from __future__ import annotations

from datetime import timedelta

import pytest
from starlette.testclient import TestClient

from app import web_auth
from app.constants import DeviceStatus, HealthLevel, LeaseState
from app.mcp.server import res_apply, res_renew
from app.migrations import migrate
from app.models import Credential, Device, Lease, Principal
from app.runtime_config import set_runtime_value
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


def _cookie(db, email: str) -> dict:
    s = db.session()
    try:
        p = s.query(Principal).filter(Principal.email == email).one()
        cred = s.query(Credential).filter(Credential.principal_id == p.id).first()
        assert cred is not None
        return {web_auth.SESSION_COOKIE: web_auth.make_session(cred.id)}
    finally:
        s.close()


def _add_device(session, device_id: str, *, ip: str = "10.0.12.1") -> Device:
    now = utcnow()
    d = Device(
        device_id=device_id,
        display_name=device_id,
        model_class=None,
        status=DeviceStatus.AVAILABLE,
        health_level=HealthLevel.L3,
        owner="owner@corp.com",
        source="mock",
        ip=ip,
        adb_port=5555,
        created_at=now,
        last_seen_at=now,
    )
    session.add(d)
    session.commit()
    return d


def test_web_apply_then_same_token_res_renew(client, session, db):
    _add_device(session, "dev_xrenew_web", ip="10.0.12.2")
    cookies = _cookie(db, "user01@corp.com")
    r = client.post(
        "/api/leases/apply",
        cookies=cookies,
        json={"device_id": "dev_xrenew_web", "ttl_minutes": 5},
    )
    assert r.status_code == 200, r.text
    lease = r.json()["lease"]
    lease_id = lease["lease_id"]
    before = lease["expires_at"]

    out = db.call("user01@corp.com", res_renew, lease_id=lease_id, extra_minutes=30)
    assert not out.get("error"), out
    assert out.get("lease_id") == lease_id or out.get("expires_at")
    assert (out.get("expires_at") or "") >= before


def test_agent_apply_then_web_renew(client, session, db):
    _add_device(session, "dev_xrenew_agent", ip="10.0.12.3")
    agent_r = db.call(
        "user01@corp.com",
        res_apply,
        device_id="dev_xrenew_agent",
        purpose="agent cross",
        agent_info="hub:desk-cross/1.0",
    )
    assert agent_r["state"] == "GRANTED", agent_r
    lease_id = agent_r["lease"]["lease_id"]
    before = agent_r["lease"]["expires_at"]

    cookies = _cookie(db, "user01@corp.com")
    renew = client.post(
        f"/api/leases/{lease_id}/renew",
        cookies=cookies,
        json={"extra_minutes": 30},
    )
    assert renew.status_code == 200, renew.text
    body = renew.json()
    assert body["expires_at"] >= before

    session.expire_all()
    lease = session.get(Lease, lease_id)
    assert lease is not None
    assert lease.origin == "agent"


def test_other_principal_renew_forbidden(client, session, db):
    _add_device(session, "dev_xrenew_forbid", ip="10.0.12.4")
    cookies_a = _cookie(db, "user01@corp.com")
    cookies_b = _cookie(db, "user02@corp.com")
    r = client.post(
        "/api/leases/apply",
        cookies=cookies_a,
        json={"device_id": "dev_xrenew_forbid", "ttl_minutes": 5},
    )
    assert r.status_code == 200, r.text
    lease_id = r.json()["lease"]["lease_id"]

    forbidden = client.post(
        f"/api/leases/{lease_id}/renew",
        cookies=cookies_b,
        json={"extra_minutes": 30},
    )
    assert forbidden.status_code == 403, forbidden.text


def test_web_apply_preserves_preset_agent_label(client, session, db):
    _add_device(session, "dev_xrenew_label", ip="10.0.12.5")
    s = db.session()
    try:
        p = s.query(Principal).filter(Principal.email == "user01@corp.com").one()
        cred = s.query(Credential).filter(Credential.principal_id == p.id).first()
        cred.agent_label = "hub:desk-1"
        s.commit()
    finally:
        s.close()

    cookies = _cookie(db, "user01@corp.com")
    r = client.post(
        "/api/leases/apply",
        cookies=cookies,
        json={"device_id": "dev_xrenew_label", "ttl_minutes": 5},
    )
    assert r.status_code == 200, r.text

    session.expire_all()
    p = session.query(Principal).filter(Principal.email == "user01@corp.com").one()
    cred = session.query(Credential).filter(Credential.principal_id == p.id).first()
    assert cred.agent_label == "hub:desk-1"


def test_origin_persisted_and_listed(client, session, db):
    _add_device(session, "dev_xrenew_origin_web", ip="10.0.12.6")
    _add_device(session, "dev_xrenew_origin_agent", ip="10.0.12.7")
    cookies = _cookie(db, "user01@corp.com")

    r = client.post(
        "/api/leases/apply",
        cookies=cookies,
        json={"device_id": "dev_xrenew_origin_web", "ttl_minutes": 5},
    )
    assert r.status_code == 200, r.text
    assert r.json()["lease"].get("origin") == "web"

    agent_r = db.call(
        "user02@corp.com",
        res_apply,
        device_id="dev_xrenew_origin_agent",
        purpose="origin agent",
        agent_info="pytest-agent/origin",
    )
    assert agent_r["state"] == "GRANTED"
    assert agent_r["lease"].get("origin") == "agent"

    # admin 可见全部
    admin_cookies = _cookie(db, "admin@corp.com")
    listed = client.get("/api/leases", cookies=admin_cookies)
    assert listed.status_code == 200
    by_id = {x["device_id"]: x for x in listed.json()}
    assert by_id["dev_xrenew_origin_web"]["origin"] == "web"
    assert by_id["dev_xrenew_origin_agent"]["origin"] == "agent"

    session.expire_all()
    lw = (
        session.query(Lease)
        .filter(Lease.device_id == "dev_xrenew_origin_web", Lease.state.in_(LeaseState.ACTIVE))
        .one()
    )
    la = (
        session.query(Lease)
        .filter(Lease.device_id == "dev_xrenew_origin_agent", Lease.state.in_(LeaseState.ACTIVE))
        .one()
    )
    assert lw.origin == "web"
    assert la.origin == "agent"


def test_web_admin_auto_lease_origin(session, db):
    from app.domain import leasing
    from app.security import AuthContext

    _add_device(session, "dev_xrenew_web_admin", ip="10.0.12.8")
    p = session.query(Principal).filter(Principal.email == "admin@corp.com").one()
    cred = session.query(Credential).filter(Credential.principal_id == p.id).first()
    auth = AuthContext(principal=p, credential=cred, email=p.email, is_admin=True)
    out = leasing.ensure_web_admin_lease(session, auth, "dev_xrenew_web_admin")
    assert out is not None
    assert out["lease"].get("origin") == "web_admin"
    session.expire_all()
    lease = (
        session.query(Lease)
        .filter(
            Lease.device_id == "dev_xrenew_web_admin",
            Lease.state.in_(LeaseState.ACTIVE),
        )
        .one()
    )
    assert lease.origin == "web_admin"


def test_ttl_clamped_by_lease_max(client, session, db):
    _add_device(session, "dev_xrenew_ttl_clamp", ip="10.0.12.9")
    set_runtime_value(session, "lease_max_minutes", 30)
    session.commit()

    cookies = _cookie(db, "user01@corp.com")
    r = client.post(
        "/api/leases/apply",
        cookies=cookies,
        json={"device_id": "dev_xrenew_ttl_clamp", "ttl_minutes": 60},
    )
    assert r.status_code == 200, r.text
    lease = r.json()["lease"]
    assert lease["ttl_minutes"] == 30


def test_legacy_lease_origin_defaults_agent(session, db):
    """迁移后旧租约 origin 默认为 agent（ADD COLUMN DEFAULT）。"""
    _add_device(session, "dev_xrenew_legacy", ip="10.0.12.10")
    p = session.query(Principal).filter(Principal.email == "user01@corp.com").one()
    cred = session.query(Credential).filter(Credential.principal_id == p.id).first()
    now = utcnow()
    lease = Lease(
        lease_id="lease_legacy_origin01",
        device_id="dev_xrenew_legacy",
        principal_id=p.id,
        credential_id=cred.id,
        purpose="legacy",
        ttl_minutes=5,
        state=LeaseState.GRANTED,
        granted_at=now,
        expires_at=now + timedelta(minutes=5),
        created_at=now,
        last_heartbeat_at=now,
        # 不显式传 origin → 模型/库默认 agent
    )
    d = session.get(Device, "dev_xrenew_legacy")
    d.status = DeviceStatus.OCCUPIED
    session.add(lease)
    session.commit()
    session.expire_all()
    row = session.get(Lease, "lease_legacy_origin01")
    assert row is not None
    assert (row.origin or "agent") == "agent"

    # 再跑一次 migrate 幂等
    migrate(session)
    session.expire_all()
    row2 = session.get(Lease, "lease_legacy_origin01")
    assert row2.origin == "agent"
