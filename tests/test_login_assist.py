from datetime import timedelta
from types import SimpleNamespace

from http.cookies import SimpleCookie

import pytest
from fastapi.testclient import TestClient

from app import web_auth
from app.api.wirelog_router import _ws_identity
from app.domain import comres_apply
from app.main import app
from app.models import LoginAssist, Credential
from app.utils import utcnow

BASE = "/api/auth/assist/"
PHONE = "Mozilla/5.0 (iPhone) Mobile"
PC = "Mozilla/5.0 (Windows NT 10.0) Chrome/140"


@pytest.fixture
def pair(db, monkeypatch):
    from collections import OrderedDict
    monkeypatch.setattr(comres_apply, "_rate_buckets", OrderedDict())
    pc, mobile = TestClient(app), TestClient(app)
    for client, ua in [(pc, PC), (mobile, PHONE)]:
        client.headers.update({"X-TRES-Assist": "1", "User-Agent": ua})
    res = mobile.post("/api/auth/login", json={"token": db.token("admin@corp.com"), "remember": True})
    assert res.status_code == 200 and "Max-Age=2592000" in res.headers["set-cookie"]
    return pc, mobile


def request_login(pair, method="scan"):
    pc, mobile = pair
    data = pc.post(BASE + "create").json()
    assert len(data["code"]) == 6 and data["ttl"] == 120
    proof = {"secret": data["secret"]}
    assert pc.post(BASE+"exchange", json=proof).status_code == 409
    scanned = mobile.post(BASE+"scan", json={"value": data[method]}).json()
    assert scanned["check"] == data["check"] and "Windows" in scanned["client"]
    assert pc.post(BASE+"status", json=proof).json()["state"] == "scanned"
    assert mobile.post(BASE+"scan", json={"value": data["scan"]}).status_code == 404
    return proof, scanned["id"]


@pytest.mark.parametrize("method,hours", [("code", 1), ("scan", 8)])
def test_login_and_revoke(db, pair, method, hours):
    pc, mobile = pair
    proof, key = request_login(pair, method)
    approval = {"id": key, "approve": True, "hours": hours}
    assert mobile.post(BASE+"confirm", json=approval).is_success
    assert mobile.post(BASE+"confirm", json=approval).status_code == 409
    assert pc.post(BASE+"exchange", json={"secret": "x"*43}).status_code == 409
    login = pc.post(BASE+"exchange", json=proof)
    assert login.is_success and f"Max-Age={hours*3600}" in login.headers["set-cookie"]
    assert pc.post(BASE+"exchange", json=proof).status_code == 409
    ident = pc.get("/api/auth/me").json()
    assert ident["temporary"] and ident["role"] == "admin"
    assert pc.get("/api/contacts").is_success
    assert pc.get("/api/credentials").status_code == 403
    assert pc.get(BASE+"sessions", headers={"User-Agent": PHONE}).status_code == 403
    assert mobile.get(BASE+"sessions").json()[0]["id"] == key
    cookie = SimpleCookie(login.headers["set-cookie"])[web_auth.SESSION_COOKIE].value
    ws = SimpleNamespace(cookies={web_auth.SESSION_COOKIE: cookie})
    with db.session() as session:
        assert _ws_identity(session, ws)["role"] == "admin"
    assert mobile.post(BASE+"sessions/"+key+"/revoke").is_success
    assert pc.get("/api/auth/me").status_code == 401
    with db.session() as session:
        assert _ws_identity(session, ws) is None
    assert mobile.get("/api/auth/me").is_success


def test_denial_expiry_cancel_and_rate_limit(db, pair):
    pc, mobile = pair
    proof, key = request_login(pair)
    assert mobile.post(BASE+"confirm", json={"id":key,"approve":False}).is_success
    assert pc.post(BASE+"status", json=proof).json()["state"] == "denied"
    assert pc.post(BASE+"exchange", json=proof).status_code == 409
    data = pc.post(BASE+"create").json()
    assert pc.post(BASE+"cancel", json={"secret":data["secret"]}).is_success
    assert mobile.post(BASE+"scan", json={"value":data["scan"]}).status_code == 404
    data = pc.post(BASE+"create").json()
    with db.session() as session:
        session.query(LoginAssist).update({"expires_at":utcnow()-timedelta(seconds=1)})
        session.commit()
    assert pc.post(BASE+"status", json={"secret":data["secret"]}).json()["state"] == "expired"
    for _ in range(6):
        response = mobile.post(BASE+"scan", json={"value":data["code"]})
    assert response.status_code == 429


def test_ordinary_login_and_mobile_restrictions(db, pair):
    pc, mobile = pair
    result = pc.post("/api/auth/login",json={"token":db.token("user02@corp.com"), "remember":True})
    assert "Max-Age=28800" in result.headers["set-cookie"]
    assert pc.get(BASE+"sessions").status_code == 403
    assert mobile.post(BASE+"create").status_code == 403
    assert TestClient(app).post(BASE+"create").status_code == 403
    proof, key = request_login(pair)
    assert pc.post(BASE+"confirm",headers={"User-Agent": PHONE},json={"id":key,"approve":True}).status_code == 403
    assert mobile.post(BASE+"confirm",json={"id":key,"approve":True}).is_success
    with db.session() as session:
        session.get(Credential, session.get(LoginAssist,key).credential_id).revoked_at = utcnow()
        session.commit()
    assert pc.post(BASE+"exchange",json=proof).status_code == 403


def test_wechat_login_continues_fresh_scan(db, pair):
    pc, _ = pair
    mobile = TestClient(app, headers={"User-Agent": "Android 14 MicroMessenger/8.0", "X-TRES-Assist": "1"})
    data = pc.post(BASE + "create").json()
    scan = {"value": data["scan"]}
    assert mobile.post(BASE + "scan", json=scan).status_code == 401
    assert mobile.post("/api/auth/login", json={"token": db.token("user02@corp.com")}).is_success
    request = mobile.post(BASE + "scan", json=scan).json()
    assert request["check"] == data["check"]
    proof = {"secret": data["secret"]}
    assert pc.post(BASE + "exchange", json=proof).status_code == 409
    assert mobile.post(BASE + "confirm", json={"id": request["id"], "approve": True}).is_success
    assert pc.post(BASE + "exchange", json=proof).is_success
    assert pc.get("/api/auth/me").json()["email"] == "user02@corp.com"


@pytest.mark.parametrize("method", ["code", "scan"])
def test_user_role_and_grant_expiry(db, pair, method):
    pc, mobile = pair
    assert mobile.post("/api/auth/login", json={"token": db.token("user02@corp.com")}).is_success
    proof, key = request_login(pair, method)
    assert mobile.post(BASE+"confirm", json={"id": key, "approve": True}).is_success
    assert pc.post(BASE+"exchange", json=proof).is_success
    assert pc.get("/api/auth/me").json()["role"] == "user"
    assert pc.get("/api/contacts").status_code == 403
    with db.session() as session:
        grant = session.get(LoginAssist, key)
        grant.expires_at = utcnow() - timedelta(seconds=1)
        session.commit()
    assert pc.get("/api/auth/me").status_code == 401


def test_temporary_admin_cannot_issue_or_copy_tokens_or_delegate(db, pair):
    from app.models import WireLogNode

    pc, mobile = pair
    proof, key = request_login(pair)
    approval = {"id": key, "approve": True}
    assert mobile.post(BASE+"confirm", json=approval).is_success
    assert pc.post(BASE+"exchange", json=proof).is_success
    pc.headers["User-Agent"] = PHONE
    assert pc.post(BASE+"scan", json={"value": "123456"}).status_code == 403
    assert pc.post(BASE+"confirm", json=approval).status_code == 403
    assert pc.post(BASE+"sessions/"+key+"/revoke").status_code == 403
    for path in ("credentials/batch-generate", "credentials/send", "credentials/batch-send",
                 "credentials/renew", "wirelog/nodes/provision", "wirelog/enroll",
                 "comres/applications/1/approve", "comres/apply", "auth/setup"):
        assert pc.post("/api/"+path, json={}).status_code == 403, path
    assert pc.get("/api/comres/apply/example").status_code == 403
    assert pc.put("/api/comres/apply-settings", json={"auto_approve": True}).status_code == 403
    assert mobile.get("/api/credentials").is_success
    node = mobile.post("/api/wirelog/nodes/provision", json={}).json()
    with db.session() as session:
        session.get(WireLogNode, node["node_id"]).ip = "127.0.0.1"
        session.commit()
    detail = "/api/wirelog/nodes/" + node["node_id"]
    console = "/api/comres/console-url?node_id=" + node["node_id"]
    assert mobile.get(detail).json()["node_token"] == node["node_token"]
    assert mobile.get(console).json()["has_token"]
    assert pc.get(detail).json()["node_token"] is None
    link = pc.get(console).json()
    assert not link["has_token"] and "#" not in link["url"]


def test_temporary_session_tracks_role_changes(db, pair):
    pc, mobile = pair
    assert mobile.post("/api/auth/login", json={"token": db.token("user02@corp.com")}).is_success
    proof, key = request_login(pair)
    assert mobile.post(BASE+"confirm", json={"id": key, "approve": True}).is_success
    assert pc.post(BASE+"exchange", json=proof).is_success
    for role in ("admin", "user"):
        with db.session() as session:
            credential_id = session.get(LoginAssist, key).credential_id
            session.get(Credential, credential_id).role = role
            session.commit()
        assert pc.get("/api/auth/me").json()["role"] == role
        assert pc.get("/api/contacts").status_code == (200 if role == "admin" else 403)
        assert pc.get("/api/credentials").status_code == 403
