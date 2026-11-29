"""0.54.26：Web admin 自动短租（串口 shell / 串口动作 / ADB / 抓屏）。"""
from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

from app import web_auth
from app.api import router as api_router
from app.api.wirelog_router import _shell_lease_write_access, _ws_identity
from app.constants import DeviceStatus, HealthLevel, LeaseState
from app.domain import adb_exec as adb_exec_svc
from app.domain import leasing
from app.domain.catalog import DomainError
from app.migrations import migrate
from app.models import Credential, Device, Lease, Principal
from app.security import AuthContext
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


def _add_device(session, device_id: str, *, ip: str = "10.0.9.201") -> Device:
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


def _auth_for(session, email: str) -> AuthContext:
    p = session.query(Principal).filter(Principal.email == email).one()
    c = session.query(Credential).filter(Credential.principal_id == p.id).first()
    assert c is not None
    return AuthContext(
        principal=p, credential=c, email=p.email, is_admin=bool(p.is_admin)
    )


def _web_identity(session, email: str) -> web_auth.WebIdentity:
    p = session.query(Principal).filter(Principal.email == email).one()
    c = session.query(Credential).filter(Credential.principal_id == p.id).first()
    assert c is not None
    role = "admin" if (c.role == "admin" or p.is_admin) else "user"
    return web_auth.WebIdentity(
        email=p.email,
        name=p.name,
        role=role,
        principal_id=p.id,
        credential_id=c.id,
    )


def _ident_dict(session, email: str) -> dict:
    ident = _web_identity(session, email)
    return {
        "email": ident.email,
        "role": ident.role,
        "principal_id": ident.principal_id,
        "credential_id": ident.credential_id,
    }


def _cookie(db, email: str) -> dict:
    s = db.session()
    try:
        p = s.query(Principal).filter(Principal.email == email).one()
        cred = s.query(Credential).filter(Credential.principal_id == p.id).first()
        assert cred is not None
        return {web_auth.SESSION_COOKIE: web_auth.make_session(cred.id)}
    finally:
        s.close()


def _active_lease_count(session, device_id: str) -> int:
    return (
        session.query(Lease)
        .filter(Lease.device_id == device_id, Lease.state.in_(LeaseState.ACTIVE))
        .count()
    )


def test_ensure_admin_grants_with_purpose(session):
    _add_device(session, "dev_auto_a", ip="10.0.9.211")
    auth = _auth_for(session, "admin@corp.com")
    out = leasing.ensure_web_admin_lease(session, auth, "dev_auto_a")
    assert out is not None
    assert out["state"] == "GRANTED"
    assert out["lease"]["lease_id"]
    assert out["lease"]["purpose"] == "web-admin-auto"
    assert _active_lease_count(session, "dev_auto_a") == 1


def test_ensure_admin_idempotent(session):
    _add_device(session, "dev_auto_b", ip="10.0.9.212")
    auth = _auth_for(session, "admin@corp.com")
    r1 = leasing.ensure_web_admin_lease(session, auth, "dev_auto_b")
    lid = r1["lease"]["lease_id"]
    r2 = leasing.ensure_web_admin_lease(session, auth, "dev_auto_b")
    assert r2["state"] == "GRANTED"
    assert r2["lease"]["lease_id"] == lid
    assert _active_lease_count(session, "dev_auto_b") == 1


def test_ensure_non_admin_returns_none(session):
    _add_device(session, "dev_auto_c", ip="10.0.9.213")
    auth = _auth_for(session, "user01@corp.com")
    assert auth.is_admin is False
    out = leasing.ensure_web_admin_lease(session, auth, "dev_auto_c")
    assert out is None
    assert _active_lease_count(session, "dev_auto_c") == 0


def test_ensure_admin_busy_no_steal(session):
    _add_device(session, "dev_auto_d", ip="10.0.9.214")
    user = _auth_for(session, "user01@corp.com")
    leasing.web_apply(session, user, "dev_auto_d", ttl_minutes=5, purpose="manual")
    admin = _auth_for(session, "admin@corp.com")
    with pytest.raises(DomainError) as ei:
        leasing.ensure_web_admin_lease(session, admin, "dev_auto_d")
    assert ei.value.code == "DEVICE_BUSY"
    assert _active_lease_count(session, "dev_auto_d") == 1
    holder = (
        session.query(Lease)
        .filter(Lease.device_id == "dev_auto_d", Lease.state.in_(LeaseState.ACTIVE))
        .one()
    )
    assert holder.principal.email == "user01@corp.com"


def test_shell_write_admin_auto_lease_rw(session):
    _add_device(session, "dev_shell_a", ip="10.0.9.215")
    binding = SimpleNamespace(bound_device_id="dev_shell_a")
    ident = _ident_dict(session, "admin@corp.com")
    ok, mode, reason = _shell_lease_write_access(session, binding, ident)
    assert ok is True
    assert mode == "rw"
    assert "admin 自动租约" in reason
    assert _active_lease_count(session, "dev_shell_a") == 1


def test_shell_write_admin_busy_ro_with_holder(session):
    _add_device(session, "dev_shell_b", ip="10.0.9.216")
    user = _auth_for(session, "user01@corp.com")
    leasing.web_apply(session, user, "dev_shell_b", ttl_minutes=5)
    binding = SimpleNamespace(bound_device_id="dev_shell_b")
    ident = _ident_dict(session, "admin@corp.com")
    ok, mode, reason = _shell_lease_write_access(session, binding, ident)
    assert ok is False
    assert mode == "ro"
    assert "user01@corp.com" in reason


def test_shell_write_non_admin_no_lease_message(session):
    _add_device(session, "dev_shell_c", ip="10.0.9.217")
    binding = SimpleNamespace(bound_device_id="dev_shell_c")
    ident = _ident_dict(session, "user01@corp.com")
    ok, mode, reason = _shell_lease_write_access(session, binding, ident)
    assert ok is False
    assert mode == "ro"
    assert "无活跃租约" in reason
    assert "请先在 Web 申请短租" in reason
    assert _active_lease_count(session, "dev_shell_c") == 0


def test_ws_identity_includes_principal_id(session, db):
    cookies = _cookie(db, "admin@corp.com")
    ws = SimpleNamespace(cookies=cookies)

    class _CookieMap(dict):
        def get(self, key, default=None):
            return super().get(key, default)

    ws.cookies = _CookieMap(cookies)
    ident = _ws_identity(session, ws)
    assert ident is not None
    assert "principal_id" in ident
    p = session.query(Principal).filter(Principal.email == "admin@corp.com").one()
    assert ident["principal_id"] == p.id
    assert ident["email"] == "admin@corp.com"
    assert ident["role"] == "admin"
    assert ident["credential_id"]


def test_require_device_lease_admin_auto_then_ok(session):
    _add_device(session, "dev_req_a", ip="10.0.9.218")
    identity = _web_identity(session, "admin@corp.com")
    api_router._require_device_lease(
        session, identity, "dev_req_a", allow_admin_bypass=False
    )
    assert _active_lease_count(session, "dev_req_a") == 1


def test_require_device_lease_admin_busy_raises(session):
    _add_device(session, "dev_req_b", ip="10.0.9.219")
    user = _auth_for(session, "user01@corp.com")
    leasing.web_apply(session, user, "dev_req_b", ttl_minutes=5)
    identity = _web_identity(session, "admin@corp.com")
    with pytest.raises(DomainError) as ei:
        api_router._require_device_lease(
            session, identity, "dev_req_b", allow_admin_bypass=False
        )
    assert ei.value.code == "DEVICE_BUSY"


def test_require_device_lease_non_admin_unchanged(session, client, db):
    """非 admin 无租约仍 NO_LEASE；不自动租约。"""
    _add_device(session, "dev_req_c", ip="10.0.9.220")
    identity = _web_identity(session, "user01@corp.com")
    with pytest.raises(DomainError) as ei:
        api_router._require_device_lease(
            session, identity, "dev_req_c", allow_admin_bypass=False
        )
    assert ei.value.code == "NO_LEASE"
    assert _active_lease_count(session, "dev_req_c") == 0

    # HTTP 路径：BUSY → 409
    _add_device(session, "dev_req_busy", ip="10.0.9.221")
    cookies_user = _cookie(db, "user01@corp.com")
    cookies_admin = _cookie(db, "admin@corp.com")
    r = client.post(
        "/api/leases/apply",
        cookies=cookies_user,
        json={"device_id": "dev_req_busy", "ttl_minutes": 5},
    )
    assert r.status_code == 200, r.text
    busy = client.post(
        "/api/devices/dev_req_busy/serial/action",
        cookies=cookies_admin,
        json={"action_key": "power_on"},
    )
    assert busy.status_code == 409, busy.text
    detail = busy.json().get("detail") or {}
    assert detail.get("code") == "DEVICE_BUSY"


def test_post_adb_exec_admin_auto_lease(client, session, db, monkeypatch):
    _add_device(session, "dev_adb_auto", ip="10.0.9.222")
    cookies = _cookie(db, "admin@corp.com")

    def fake_run(args, timeout_s):
        if args[:1] == ["connect"]:
            return 0, "connected", ""
        return 0, "uid=0(root)", ""

    monkeypatch.setattr(adb_exec_svc, "_run_adb", fake_run)
    r = client.post(
        "/api/devices/dev_adb_auto/adb/exec",
        cookies=cookies,
        json={"command": "id"},
    )
    assert r.status_code == 200, r.text
    assert r.json().get("result") == "ok"
    session.expire_all()
    assert _active_lease_count(session, "dev_adb_auto") == 1
    lease = (
        session.query(Lease)
        .filter(Lease.device_id == "dev_adb_auto", Lease.state.in_(LeaseState.ACTIVE))
        .one()
    )
    assert lease.purpose == "web-admin-auto"


def test_ensure_ttl_from_config(session, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "web_admin_auto_lease_ttl_minutes", 12)
    _add_device(session, "dev_ttl", ip="10.0.9.223")
    auth = _auth_for(session, "admin@corp.com")
    before = utcnow()
    out = leasing.ensure_web_admin_lease(session, auth, "dev_ttl")
    assert out["lease"]["ttl_minutes"] == 12
    expires = out["lease"]["expires_at"]
    # isoformat → compare roughly now+12m
    from datetime import datetime

    exp_dt = datetime.fromisoformat(expires)
    if exp_dt.tzinfo is not None:
        exp_dt = exp_dt.replace(tzinfo=None)
    delta = exp_dt - before.replace(tzinfo=None) if before.tzinfo else exp_dt - before
    assert timedelta(minutes=11) <= delta <= timedelta(minutes=13)
