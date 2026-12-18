"""P1（0.54.31）客户端版本上报 + 版本策略：领域判定 + HTTP 接口。

覆盖评审第四节 1-6：
1. 策略为空 → register 响应无 version_policy 键
2. 0.4.50 vs min 0.4.51 → matched=false 且带 package
3. app_version 缺失/垃圾串 → 放行 + WARNING
4. 节点/platform/default 三级优先级
5. manifest 端点字段齐全
6. PUT 非法 SemVer → 400；合法 PUT 写审计
"""
from __future__ import annotations

import logging

import pytest
from starlette.testclient import TestClient

from app import web_auth
from app.domain import comres, wirelog
from app.migrations import migrate
from app.models import AuditEvent, Credential, Principal, Setting, WireLogNode, WlPackage
from app.utils import utcnow


@pytest.fixture
def session(db):
    s = db.session()
    migrate(s)
    yield s
    s.close()


def _prov(session, name="vp"):
    return wirelog.provision_host(session, display_name=name, operator="t")


def _pkg(session, *, version="0.4.51", platform="Windows", channel="prod",
         name="deskserialhub"):
    pkg = WlPackage(
        name=name, version=version, platform=platform,
        filename=f"{name}-{version}.zip", size_bytes=2048, sha256="b" * 64,
        notes="p1-test", channel=channel, uploaded_by="test", uploaded_at=utcnow(),
    )
    session.add(pkg)
    session.commit()
    return pkg


def _reg(session, prov, app_version=None, extra=None):
    payload = {"node_id": prov["node_id"], "ports": []}
    if app_version is not None:
        payload["app_version"] = app_version
    if extra:
        payload.update(extra)
    return comres.register(session, prov["node_token"], payload)


# 1 ----------------------------------------------------------------------
def test_empty_policy_no_version_policy_key(session):
    p = _prov(session, "vp-empty")
    r = _reg(session, p, app_version="0.4.50")
    assert "version_policy" not in r
    node = session.get(WireLogNode, p["node_id"])
    assert node.client_app_version == "0.4.50"
    assert node.version_too_old == 0


# 2 ----------------------------------------------------------------------
def test_version_below_min_returns_policy_with_package(session):
    p = _prov(session, "vp-low")
    _pkg(session, version="0.4.51")
    comres.set_version_policy(session, {
        "default": {"min_version": "0.4.51", "enforce": False, "channel": "prod"},
    }, actor="test")
    r = _reg(session, p, app_version="0.4.50")
    vp = r.get("version_policy")
    assert vp is not None
    assert vp["matched"] == "default"
    assert vp["min_version"] == "0.4.51"
    assert vp["enforce"] is False
    assert vp["reason"] == "0.4.50 < 0.4.51"
    assert vp["package"] is not None
    assert vp["package"]["name"] == "deskserialhub"
    assert vp["package"]["version"] == "0.4.51"
    assert vp["package"]["download_url"].endswith("/api/packages/1/download")
    node = session.get(WireLogNode, p["node_id"])
    assert node.version_too_old == 1


# 3 ----------------------------------------------------------------------
def test_missing_or_garbage_app_version_passes(session, caplog):
    comres.set_version_policy(session, {
        "default": {"min_version": "0.4.50", "enforce": False, "channel": "prod"},
    }, actor="test")
    # 老客户端：未上报 app_version
    p1 = _prov(session, "vp-missing")
    with caplog.at_level(logging.WARNING, logger="app.domain.comres"):
        r1 = _reg(session, p1, app_version=None)
    assert "version_policy" not in r1
    n1 = session.get(WireLogNode, p1["node_id"])
    assert n1.version_too_old == 0

    # 纯垃圾串：不参与策略
    p2 = _prov(session, "vp-garbage")
    with caplog.at_level(logging.WARNING, logger="app.domain.comres"):
        r2 = _reg(session, p2, app_version="abc")
    assert "version_policy" not in r2
    n2 = session.get(WireLogNode, p2["node_id"])
    assert n2.version_too_old == 0
    assert any("app_version" in rec.message for rec in caplog.records)


# 4 ----------------------------------------------------------------------
def test_priority_node_platform_default(session):
    p = _prov(session, "vp-prio")
    node = session.get(WireLogNode, p["node_id"])
    node.config_json = {"platform": "Windows"}
    session.commit()

    # 三级并存：节点级 0.4.50 最优先，app 0.4.51 合规 → 不弹
    comres.set_version_policy(session, {
        "default": {"min_version": "0.4.60", "enforce": False, "channel": "prod"},
        "platforms": {"Windows": {"min_version": "0.4.55", "enforce": False, "channel": "prod"}},
        "nodes": {p["node_id"]: {"min_version": "0.4.50", "enforce": False, "channel": "prod"}},
    }, actor="test")
    r = _reg(session, p, app_version="0.4.51")
    assert "version_policy" not in r

    # 去掉节点覆盖 → platform:Windows 0.4.55 命中
    comres.set_version_policy(session, {
        "default": {"min_version": "0.4.60", "enforce": False, "channel": "prod"},
        "platforms": {"Windows": {"min_version": "0.4.55", "enforce": False, "channel": "prod"}},
    }, actor="test")
    r = _reg(session, p, app_version="0.4.51")
    assert r["version_policy"]["matched"] == "platform:Windows"
    assert r["version_policy"]["min_version"] == "0.4.55"

    # 仅 default 0.4.60 命中
    comres.set_version_policy(session, {
        "default": {"min_version": "0.4.60", "enforce": False, "channel": "prod"},
    }, actor="test")
    r = _reg(session, p, app_version="0.4.51")
    assert r["version_policy"]["matched"] == "default"
    assert r["version_policy"]["min_version"] == "0.4.60"


# 5 ----------------------------------------------------------------------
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


def test_manifest_endpoint_fields(client, db, admin_cookie):
    s = db.session()
    try:
        _pkg(s, version="0.4.51", channel="prod")
    finally:
        s.close()

    r = client.get("/api/update/manifest?channel=prod", cookies=admin_cookie)
    assert r.status_code == 200, r.text
    b = r.json()
    for k in ("version", "build", "sha256", "size", "url", "notes", "filename", "channel", "name"):
        assert k in b
    assert b["version"] == "0.4.51"
    assert b["channel"] == "prod"
    assert b["name"] == "deskserialhub"
    assert b["size"] == 2048
    assert b["sha256"] == "b" * 64
    assert b["url"].endswith("/api/packages/1/download")

    # 未登录 401；无包 404
    assert client.get("/api/update/manifest?channel=prod").status_code == 401
    assert client.get("/api/update/manifest?channel=beta", cookies=admin_cookie).status_code == 404


# 6 ----------------------------------------------------------------------
def test_put_invalid_semver_400_and_audit(client, db, admin_cookie):
    # 非法 SemVer → 400 + 明确字段名
    r = client.put(
        "/api/comres/version-policy",
        cookies=admin_cookie,
        json={"default": {"min_version": "abc", "enforce": False, "channel": "prod"}},
    )
    assert r.status_code == 400, r.text
    detail = r.json().get("detail") or {}
    assert "default.min_version" in str(detail)

    # 非法 channel → 400 + 字段名
    r = client.put(
        "/api/comres/version-policy",
        cookies=admin_cookie,
        json={"default": {"min_version": "0.4.51", "enforce": False, "channel": "x"}},
    )
    assert r.status_code == 400
    assert "default.channel" in str(r.json().get("detail") or {})

    # 合法 PUT → 写审计 comres_version_policy_update
    ok = client.put(
        "/api/comres/version-policy",
        cookies=admin_cookie,
        json={"default": {"min_version": "0.4.51", "enforce": False, "channel": "prod"}},
    )
    assert ok.status_code == 200, ok.text
    s = db.session()
    try:
        ev = (
            s.query(AuditEvent)
            .filter_by(action="comres_version_policy_update")
            .order_by(AuditEvent.event_id.desc())
            .first()
        )
        assert ev is not None
        assert (ev.detail or {}).get("after", {}).get("default", {}).get("min_version") == "0.4.51"
        # 清空恢复不限制：GET 无策略且无 default
        client.put("/api/comres/version-policy", cookies=admin_cookie, json={})
        row = s.get(Setting, comres.SETTING_VERSION_POLICY)
        assert row is None
    finally:
        s.close()


def test_desk_upgrade_required_on_writes_but_not_downloads(session, client):
    node = _prov(session, "upgrade")
    nid = node["node_id"]
    headers = {"Authorization": "Bearer " + node["node_token"], "User-Agent": "elsb-registrar/0.2.0"}
    old = {"node_id": nid, "sw_version": "elsb-registrar/0.2.0", "app_version": "1.2.42"}
    for path in ("comres/register", "comres/heartbeat", "comres/unregister", "comres/apply",
                 "wirelog/register", "wirelog/heartbeat", "wirelog/report", "powerres/sync"):
        r = client.post("/api/" + path, headers=headers, json=old)
        assert r.status_code == 426, (path, r.text)
        assert r.json()["detail"]["min_version"] == "1.2.43"
    for version in (None, "invalid", "1.2.43-beta.1"):
        r = client.post("/api/comres/register", headers=headers, json=dict(old, app_version=version))
        assert r.status_code == 426
    session.expire_all()
    assert session.get(WireLogNode, nid).last_heartbeat_at is None
    new = dict(old, app_version="1.2.43")
    assert client.post("/api/comres/register", headers=headers, json=new).status_code == 200
    # Old clients cannot borrow the last registered app_version to wipe inventory.
    auth = {"Authorization": headers["Authorization"]}
    assert client.post("/api/powerres/sync", json={"devices": []}, headers=auth).status_code == 426
    current = {**headers, "X-DeskSerialHub-Version": "1.2.43"}
    assert client.post("/api/powerres/sync", json={"devices": []}, headers=current).status_code == 400
    assert client.post("/api/comres/unregister", json={"com": "COM3"}, headers=current).status_code == 400
    first = {"devices": [], "mode": "delta", "revision": 1, "sync_epoch": 500}
    assert client.post("/api/powerres/sync", json=first, headers=current).status_code == 400
    assert client.post("/api/powerres/sync", json=dict(first, mode="full"), headers=current).status_code == 200
    _pkg(session, version="1.2.43")
    assert client.get("/api/update/manifest", headers=headers).status_code == 200
