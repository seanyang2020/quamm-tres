"""管理员调整凭据 role：POST /api/credentials/{id}/role。"""
from __future__ import annotations

import pytest
from starlette.testclient import TestClient

from app import web_auth
from app.migrations import migrate
from app.models import Credential, Principal
from datetime import timedelta

from app.utils import utcnow


@pytest.fixture
def client(db):
    s = db.session()
    try:
        migrate(s)
    finally:
        s.close()
    from app.main import app

    return TestClient(app)


def _cookie_for(db, *, admin: bool):
    s = db.session()
    try:
        if admin:
            cred = s.query(Credential).filter_by(role="admin").first()
            if cred is None:
                cred = s.query(Credential).first()
                assert cred is not None
                p = s.get(Principal, cred.principal_id)
                p.is_admin = True
                cred.role = "admin"
                s.commit()
        else:
            cred = s.query(Credential).filter_by(role="user").first()
            if cred is None:
                cred = s.query(Credential).first()
                assert cred is not None
                p = s.get(Principal, cred.principal_id)
                p.is_admin = False
                cred.role = "user"
                s.commit()
        return {web_auth.SESSION_COOKIE: web_auth.make_session(cred.id)}, cred.id
    finally:
        s.close()


def _user_cred_id(db) -> int:
    s = db.session()
    try:
        cred = s.query(Credential).filter_by(role="user").first()
        assert cred is not None
        return cred.id
    finally:
        s.close()


def test_admin_promotes_user_then_idempotent(client, db):
    cookies, _ = _cookie_for(db, admin=True)
    uid = _user_cred_id(db)
    r = client.post(f"/api/credentials/{uid}/role", cookies=cookies, json={"role": "admin"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["role"] == "admin"
    assert body.get("updated") is True
    assert body.get("from") == "user"
    assert body.get("to") == "admin"

    r2 = client.post(f"/api/credentials/{uid}/role", cookies=cookies, json={"role": "admin"})
    assert r2.status_code == 200, r2.text
    body2 = r2.json()
    assert body2["role"] == "admin"
    assert body2.get("idempotent") is True


def test_non_admin_forbidden(client, db):
    cookies, _ = _cookie_for(db, admin=False)
    uid = _user_cred_id(db)
    r = client.post(f"/api/credentials/{uid}/role", cookies=cookies, json={"role": "admin"})
    assert r.status_code == 403, r.text


def test_bad_role_400(client, db):
    cookies, _ = _cookie_for(db, admin=True)
    uid = _user_cred_id(db)
    r = client.post(f"/api/credentials/{uid}/role", cookies=cookies, json={"role": "super"})
    assert r.status_code == 400, r.text
    detail = r.json().get("detail") or {}
    assert isinstance(detail, dict)
    assert detail.get("code") == "BAD_ROLE"


def test_revoked_credential_409(client, db):
    cookies, _ = _cookie_for(db, admin=True)
    s = db.session()
    try:
        cred = s.query(Credential).filter_by(role="user").first()
        assert cred is not None
        cred.revoked_at = utcnow()
        s.commit()
        cid = cred.id
    finally:
        s.close()
    r = client.post(f"/api/credentials/{cid}/role", cookies=cookies, json={"role": "admin"})
    assert r.status_code == 409, r.text
    detail = r.json().get("detail") or {}
    assert isinstance(detail, dict)
    assert detail.get("code") == "CREDENTIAL_REVOKED"


def test_self_demote_forbidden_other_ok(client, db):
    cookies, self_id = _cookie_for(db, admin=True)
    r = client.post(
        f"/api/credentials/{self_id}/role",
        cookies=cookies,
        json={"role": "user"},
    )
    assert r.status_code == 403, r.text
    detail = r.json().get("detail") or {}
    assert isinstance(detail, dict)
    assert detail.get("code") == "SELF_DEMOTE_FORBIDDEN"

    # 另建一枚 admin 凭据（非当前会话），可被降级
    s = db.session()
    try:
        self_cred = s.get(Credential, self_id)
        assert self_cred is not None
        other = Credential(
            principal_id=self_cred.principal_id,
            token_hash="deadbeef" * 8,
            token_prefix="rr_other_",
            role="admin",
            note="other-admin",
            created_at=utcnow(),
            expires_at=utcnow() + timedelta(days=90),
        )
        s.add(other)
        s.commit()
        other_id = other.id
    finally:
        s.close()

    r2 = client.post(
        f"/api/credentials/{other_id}/role",
        cookies=cookies,
        json={"role": "user"},
    )
    assert r2.status_code == 200, r2.text
    assert r2.json()["role"] == "user"
    assert r2.json().get("updated") is True


def test_edit_account_name_preserves_token_and_active_lease(client, db):
    from app.models import Contact
    from app.security import resolve_token, set_auth
    from app.mcp.server import res_apply, res_release, res_renew
    from test_lease_cross_renew import _add_device

    email = "user01@corp.com"
    token = db.token(email)
    admin_cookie, _ = _cookie_for(db, admin=True)
    client.cookies.update(admin_cookie)
    with db.session() as s:
        auth = resolve_token(s, token)
        cid = auth.credential.id
        pid = auth.principal.id
        auth.principal.name = email
        contact = s.get(Contact, email)
        if not contact:
            contact = Contact(email=email, created_at=utcnow())
            s.add(contact)
        contact.name = email
        contact.note = "preserve"
        s.add(Credential(principal_id=pid, token_hash="extra-hash", token_prefix="extra",
                         created_at=utcnow(), expires_at=utcnow() + timedelta(days=1)))
        _add_device(s, "dev_test_name")
    def invoke(fn, **kw):
        with db.session() as s:
            identity = resolve_token(s, token)
            assert (identity.credential.id, identity.principal.id) == (cid, pid)
            with set_auth(identity):
                return fn(**kw)
    first = invoke(res_apply, device_id="dev_test_name", agent_info="test/1")
    lid = first["lease"]["lease_id"]
    r = client.patch(f"/api/credentials/{cid}/name", json={"name": "  李明  "})
    assert r.json() == {"name": "李明", "email": email}
    rows = [c for c in client.get("/api/credentials").json() if c["email"] == email]
    assert len(rows) >= 2 and all(c["name"] == "李明" for c in rows)
    assert next(r for r in client.get("/api/leases").json() if r["lease_id"] == lid)["name"] == "李明"
    with db.session() as s:
        assert s.get(Principal, pid).name == "李明"
        assert s.get(Contact, email).note == "preserve"
    assert not invoke(res_renew, lease_id=lid, extra_minutes=5).get("error")
    assert not invoke(res_release, lease_id=lid).get("error")
    second = invoke(res_apply, device_id="dev_test_name", agent_info="test/1")
    assert second["state"] == "GRANTED"
    assert not invoke(res_release, lease_id=second["lease"]["lease_id"]).get("error")


def test_edit_name_user_scope_and_validation(client, db):
    user_cookie, uid = _cookie_for(db, admin=False)
    _, admin_id = _cookie_for(db, admin=True)
    client.cookies.update(user_cookie)
    path = f"/api/credentials/{uid}/name"
    assert client.patch(f"/api/credentials/{admin_id}/name", json={"name": "Other"}).status_code == 403
    for invalid in ({"name": "  "}, {"name": "a" * 129}, {"name": "A", "role": "admin"},
                    {"email": "edit@example.com"}, {"name": None}):
        assert client.patch(path, json=invalid).status_code == 400
    assert client.patch(path, json={"name": "李明"}).is_success
    assert client.get("/api/auth/me").json()["name"] == "李明"
