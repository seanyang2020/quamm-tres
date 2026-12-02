"""0.54.32：update manifest / packages download 支持 node_token + 包名兼容 elsb。"""
from __future__ import annotations

import io
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from app import web_auth
from app.domain import packages as pkg_svc
from app.domain import wirelog
from app.migrations import migrate
from app.models import AuditEvent, Credential, Principal, WlPackage
from app.utils import utcnow


@pytest.fixture
def client(db, tmp_path, monkeypatch):
    pkg_root = tmp_path / "pkgdata"
    pkg_root.mkdir()
    monkeypatch.setattr("app.config.settings.data_dir", str(pkg_root))
    monkeypatch.setattr("app.domain.packages.settings.data_dir", str(pkg_root))
    s = db.session()
    try:
        migrate(s)
    finally:
        s.close()
    from app.main import app
    return TestClient(app)


@pytest.fixture
def admin_cookie(db):
    s = db.session()
    try:
        cred = s.query(Credential).filter_by(role="admin").first()
        if cred is None:
            cred = s.query(Credential).first()
            assert cred is not None
            pr = s.get(Principal, cred.principal_id)
            pr.is_admin = True
            cred.role = "admin"
            s.commit()
        return {web_auth.SESSION_COOKIE: web_auth.make_session(cred.id)}
    finally:
        s.close()


def _prov(session, name="upd-node"):
    return wirelog.provision_host(session, display_name=name, operator="t")


def _seed_pkg(session, *, name="elsb", version="0.4.52", channel="prod",
              platform="Windows", sha="a" * 64, size=1024):
    pkg = WlPackage(
        name=name,
        version=version,
        platform=platform,
        filename=f"{name}-{version}.zip",
        size_bytes=size,
        sha256=sha,
        notes="upd-test",
        channel=channel,
        uploaded_by="test",
        uploaded_at=utcnow(),
    )
    session.add(pkg)
    session.commit()
    session.refresh(pkg)
    return pkg


def _write_pkg_file(pkg: WlPackage, content: bytes = b"PK\x03\x04node-token-body"):
    path = pkg_svc.storage_path(pkg)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return content


def test_node_token_manifest_returns_elsb(client, db):
    s = db.session()
    try:
        prov = _prov(s, "mf-elsb")
        _seed_pkg(s, name="elsb", version="0.4.52", channel="prod")
        _seed_pkg(s, name="deskserialhub", version="0.1.0", channel="prod")
        token = prov["node_token"]
    finally:
        s.close()

    r = client.get(
        "/api/update/manifest?channel=prod",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["name"] == "elsb"
    assert body["version"] == "0.4.52"
    assert body["channel"] == "prod"
    assert body["url"].endswith("/download")
    assert "/api/packages/" in body["url"]


def test_manifest_no_credentials_401(client, db):
    s = db.session()
    try:
        _seed_pkg(s, name="elsb", version="0.4.52")
    finally:
        s.close()
    assert client.get("/api/update/manifest?channel=prod").status_code == 401


def test_manifest_bad_token_401(client, db):
    s = db.session()
    try:
        _seed_pkg(s, name="elsb", version="0.4.52")
    finally:
        s.close()
    r = client.get(
        "/api/update/manifest?channel=prod",
        headers={"Authorization": "Bearer rr_not_a_node_token"},
    )
    assert r.status_code == 401


def test_manifest_fallback_deskserialhub(client, db):
    s = db.session()
    try:
        prov = _prov(s, "mf-fallback")
        _seed_pkg(s, name="deskserialhub", version="0.3.9", channel="prod")
        token = prov["node_token"]
    finally:
        s.close()

    r = client.get(
        "/api/update/manifest?channel=prod",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["name"] == "deskserialhub"
    assert body["version"] == "0.3.9"


def test_node_token_download_actor(client, db):
    s = db.session()
    try:
        prov = _prov(s, "dl-node")
        pkg = _seed_pkg(s, name="elsb", version="0.4.52")
        content = _write_pkg_file(pkg)
        node_id = prov["node_id"]
        token = prov["node_token"]
        pkg_id = pkg.id
    finally:
        s.close()

    r = client.get(
        f"/api/packages/{pkg_id}/download",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert r.status_code == 200, r.text
    assert "attachment" in r.headers.get("content-disposition", "").lower()
    assert r.content == content

    s = db.session()
    try:
        row = s.get(WlPackage, pkg_id)
        assert row.download_count == 1
        ev = (
            s.query(AuditEvent)
            .filter_by(action="comres_package_download")
            .order_by(AuditEvent.event_id.desc())
            .first()
        )
        assert ev is not None
        assert ev.actor == f"node:{node_id}"
    finally:
        s.close()


def test_cookie_still_downloads(client, db, admin_cookie):
    """登录 cookie 下载路径保持可用（回归）。"""
    s = db.session()
    try:
        pkg = _seed_pkg(s, name="elsb", version="0.4.60")
        content = _write_pkg_file(pkg, b"PK\x03\x04cookie-body")
        pkg_id = pkg.id
    finally:
        s.close()

    r = client.get(f"/api/packages/{pkg_id}/download", cookies=admin_cookie)
    assert r.status_code == 200
    assert r.content == content
