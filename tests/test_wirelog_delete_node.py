"""DELETE /api/wirelog/nodes/{id}：级联清 apply FK，禁止非 retired，不出现 500。"""
from __future__ import annotations

import pytest
from starlette.testclient import TestClient

from app import web_auth
from app.migrations import migrate
from app.models import (
    Credential,
    Device,
    PowerResBinding,
    PowerResInventory,
    Principal,
    WireLogAudit,
    WireLogClientApply,
    WireLogEnrollment,
    WireLogNode,
    WireLogPortBinding,
)
from app.secret_crypto import encrypt_secret
from app.utils import hash_token, utcnow


@pytest.fixture
def client(db):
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
            p = s.get(Principal, cred.principal_id)
            p.is_admin = True
            cred.role = "admin"
            s.commit()
        return {web_auth.SESSION_COOKIE: web_auth.make_session(cred.id)}
    finally:
        s.close()


def _seed_retired_graph(session, *, node_id="wldeadnode0001", client_id="cid-del-1"):
    now = utcnow()
    plain = "rr_test_delete_token_xxxx"
    node = WireLogNode(
        node_id=node_id,
        display_name="to-delete",
        model_class="pc",
        node_token_hash=hash_token(plain),
        token_prefix=plain[:8],
        token_cipher=encrypt_secret(plain),
        status="retired",
        created_at=now,
        provisioned_at=now,
    )
    session.add(node)
    session.flush()
    session.add(WireLogPortBinding(node_id=node_id, slot=1, baud=115200))
    session.add(WireLogAudit(
        node_id=node_id, action="retire", actor="tester",
        result="ok", created_at=now,
    ))
    session.add(WireLogEnrollment(
        node_id=node_id, operator="tester", result="ok", created_at=now,
    ))
    apply = WireLogClientApply(
        client_id=client_id,
        display_name="desk-del",
        status="approved",
        request_count=1,
        first_seen_at=now,
        last_seen_at=now,
        approved_at=now,
        approved_by="system",
        issued_node_id=node_id,
        token_cipher=encrypt_secret(plain),
        token_prefix=plain[:8],
    )
    session.add(apply)
    session.commit()
    return node_id, client_id, apply.id


def test_delete_retired_cascades_apply_and_refs(client, db, admin_cookie):
    s = db.session()
    try:
        node_id, client_id, apply_id = _seed_retired_graph(s)
    finally:
        s.close()

    r = client.delete(f"/api/wirelog/nodes/{node_id}", cookies=admin_cookie)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["deleted"] is True
    assert body["node_id"] == node_id
    cascade = body["cascade"]
    assert cascade["bindings"] >= 1
    assert cascade["audits"] >= 1
    assert cascade["enrollments"] >= 1
    assert cascade["applies"] >= 1

    s = db.session()
    try:
        assert s.get(WireLogNode, node_id) is None
        assert s.query(WireLogPortBinding).filter_by(node_id=node_id).count() == 0
        assert s.query(WireLogAudit).filter_by(node_id=node_id).count() == 0
        assert s.query(WireLogEnrollment).filter_by(node_id=node_id).count() == 0
        row = s.get(WireLogClientApply, apply_id)
        assert row is not None
        assert row.client_id == client_id
        assert row.issued_node_id is None
        assert row.token_cipher is None
        assert row.token_prefix  # 追溯字段保留
        assert row.first_seen_at is not None
    finally:
        s.close()


def test_delete_non_retired_rejected(client, db, admin_cookie):
    s = db.session()
    try:
        now = utcnow()
        node_id = "wlonlinenode001"
        s.add(WireLogNode(
            node_id=node_id,
            display_name="alive",
            node_token_hash=hash_token("rr_alive"),
            status="online",
            created_at=now,
        ))
        s.commit()
    finally:
        s.close()

    r = client.delete(f"/api/wirelog/nodes/{node_id}", cookies=admin_cookie)
    assert r.status_code in (400, 409), r.text
    assert r.status_code != 500
    detail = r.json().get("detail") or {}
    msg = detail if isinstance(detail, str) else (
        detail.get("message") or detail.get("code") or str(detail))
    assert "退役" in str(msg) or "WL_NOT_RETIRED" in str(detail)
    assert "IntegrityError" not in r.text


def test_delete_requires_admin(client, db):
    s = db.session()
    try:
        node_id, _, _ = _seed_retired_graph(s, node_id="wlneedadmin001",
                                            client_id="cid-admin-gate")
        user = s.query(Principal).filter_by(is_admin=False).first()
        assert user is not None
        cred = s.query(Credential).filter_by(principal_id=user.id).first()
        user_cookie = {web_auth.SESSION_COOKIE: web_auth.make_session(cred.id)}
    finally:
        s.close()

    r = client.delete(f"/api/wirelog/nodes/{node_id}", cookies=user_cookie)
    assert r.status_code == 403
    assert r.status_code != 500
    assert "管理员" in str(r.json().get("detail"))


def test_reapply_after_node_delete_reissues(client, db, admin_cookie):
    """硬删后同 client_id 再申请应重新签发，不返回旧已签发死 token。"""
    s = db.session()
    try:
        node_id, client_id, apply_id = _seed_retired_graph(
            s, node_id="wlreissue0001", client_id="cid-reissue-1")
    finally:
        s.close()

    assert client.delete(
        f"/api/wirelog/nodes/{node_id}", cookies=admin_cookie
    ).status_code == 200

    r = client.post("/api/comres/apply", json={
        "client_id": client_id, "display_name": "desk-re",
    })
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["status"] == "approved"
    assert j["node_id"] and j["node_id"] != node_id
    assert j["node_token"]

    s = db.session()
    try:
        row = s.get(WireLogClientApply, apply_id)
        assert row.issued_node_id == j["node_id"]
        assert row.token_cipher
        assert s.get(WireLogNode, j["node_id"]) is not None
    finally:
        s.close()


# ---------------- 0.54.30 一键「退役并删除」purge_node ----------------

def _seed_live_graph(session, *, node_id="wlpurge00001", client_id="cid-purge-1"):
    """非 retired 节点 + audit + apply + power 两表全套引用。"""
    now = utcnow()
    plain = "rr_purge_token_xxxxxx"
    session.add(WireLogNode(
        node_id=node_id,
        display_name="purge-me",
        model_class="pc",
        node_token_hash=hash_token(plain),
        token_prefix=plain[:8],
        token_cipher=encrypt_secret(plain),
        status="enrolled",
        created_at=now,
        provisioned_at=now,
    ))
    session.flush()
    session.add(WireLogPortBinding(node_id=node_id, slot=1, baud=115200))
    session.add(WireLogAudit(node_id=node_id, action="provision_host",
                             actor="t", result="ok", created_at=now))
    session.add(WireLogEnrollment(node_id=node_id, operator="t",
                                  result="ok", created_at=now))
    apply = WireLogClientApply(
        client_id=client_id,
        display_name="desk-purge",
        status="approved",
        request_count=1,
        first_seen_at=now, last_seen_at=now,
        approved_at=now, approved_by="system",
        issued_node_id=node_id,
        token_cipher=encrypt_secret(plain),
        token_prefix=plain[:8],
    )
    session.add(apply)
    session.add(Device(device_id="dev-purge", owner="tester", status="idle",
                       created_at=now))
    session.flush()
    session.add(PowerResBinding(
        node_id=node_id, device_id="dev-purge", slot=1,
        power_dev="pdu-p", channel=1, endpoint="tcp://10.0.0.9:3",
        created_at=now, updated_at=now,
    ))
    session.add(PowerResInventory(
        node_id=node_id, power_dev="pdu-p", channel=3,
        updated_at=now,
    ))
    session.commit()
    return node_id, client_id, apply.id


def test_purge_non_retired_retires_then_deletes(client, db, admin_cookie):
    from app.domain import wirelog as wl

    s = db.session()
    try:
        node_id, client_id, apply_id = _seed_live_graph(s)
    finally:
        s.close()

    r = client.post(f"/api/wirelog/nodes/{node_id}/purge", cookies=admin_cookie)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["node_id"] == node_id
    assert body["retired"] is True
    assert body["deleted"] is True
    cascade = body["cascade"]
    assert cascade["bindings"] >= 1
    assert cascade["audits"] >= 1
    assert cascade["enrollments"] >= 1
    assert cascade["applies"] >= 1
    assert cascade["power_bindings"] == 1
    assert cascade["power_inventory"] == 1

    s = db.session()
    try:
        assert s.get(wl.WireLogNode, node_id) is None
        assert s.query(PowerResBinding).filter_by(node_id=node_id).count() == 0
        assert s.query(PowerResInventory).filter_by(node_id=node_id).count() == 0
        row = s.get(WireLogClientApply, apply_id)
        assert row is not None
        assert row.client_id == client_id
        assert row.issued_node_id is None
        assert row.token_cipher is None
        assert row.token_prefix  # 追溯字段保留
    finally:
        s.close()


def test_purge_already_retired_skips_retire_audit(client, db, admin_cookie):
    """已 retired 节点直接走 delete，不再补 retire 审计。"""
    from app.domain import wirelog as wl

    s = db.session()
    try:
        node_id, _, _ = _seed_retired_graph(
            s, node_id="wlpurgeret001", client_id="cid-purge-ret")
    finally:
        s.close()

    r = client.post(f"/api/wirelog/nodes/{node_id}/purge", cookies=admin_cookie)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["retired"] is False
    assert body["deleted"] is True

    s = db.session()
    try:
        assert s.get(wl.WireLogNode, node_id) is None
        assert s.query(wl.WireLogAudit).filter_by(
            node_id=node_id, action="retire").count() == 0
    finally:
        s.close()


def test_purge_non_retired_writes_retire_audit(client, db, admin_cookie):
    """未 retired 节点 purge 时应写 retire 审计（级联删前落库）。"""
    s = db.session()
    try:
        node_id, _, _ = _seed_live_graph(
            s, node_id="wlpurgeaud01", client_id="cid-purge-aud")
        from app.domain import wirelog as wl
        res = wl.purge_node(s, node_id, actor="tester")
        assert res["retired"] is True and res["deleted"] is True
        s.rollback()
        # purge 内部已 commit；重查确认审计曾在（级联会删 audit 行，此处只验返回）
    finally:
        s.close()


def test_purge_conflict_lists_real_table_names(db, admin_cookie, monkeypatch):
    """purge 遇到级联漏清的外键表应抛 WL_DELETE_CONFLICT 且 tables 为真实表名。"""
    from app.domain import wirelog as wl
    from sqlalchemy.orm import Query as _Query, Session as _Session

    node_id = "wlpurgeconf01"
    s = db.session()
    try:
        plain = "rr_purge_conflict_tok"
        s.add(wl.WireLogNode(
            node_id=node_id, display_name="purge-conflict",
            model_class="pc",
            node_token_hash=wl.hash_token(plain),
            token_prefix=plain[:8],
            status="enrolled", created_at=utcnow(),
        ))
        s.flush()
        s.add(Device(device_id="dev-pc", owner="tester", status="idle",
                     created_at=utcnow()))
        s.flush()
        s.add(PowerResBinding(
            node_id=node_id, device_id="dev-pc", slot=2,
            power_dev="pdu-pc", channel=1, endpoint="tcp://10.0.0.9:4",
            created_at=utcnow(), updated_at=utcnow(),
        ))
        s.commit()
    finally:
        s.close()

    s = db.session()
    try:
        real_query = _Session.query

        class _SkipDelete:
            def __init__(self, q):
                self._q = q

            def delete(self, *a, **k):
                return 0

            def __getattr__(self, name):
                val = getattr(self._q, name)
                if not callable(val):
                    return val

                def _chain(*a, **k):
                    r = val(*a, **k)
                    return _SkipDelete(r) if isinstance(r, _Query) else r
                return _chain

        def fake_query(sess, *ent, **kw):
            q = real_query(sess, *ent, **kw)
            if ent and ent[0] is PowerResBinding:
                return _SkipDelete(q)
            return q

        monkeypatch.setattr(_Session, "query", fake_query)
        with pytest.raises(wl.DomainError) as ei:
            wl.purge_node(s, node_id, actor="tester")
        assert ei.value.code == "WL_DELETE_CONFLICT"
        assert "power_res_binding" in (ei.value.detail or {}).get("tables", [])
        s.rollback()
        assert s.get(wl.WireLogNode, node_id) is not None
    finally:
        s.close()


def test_purge_route_requires_admin(client, db):
    s = db.session()
    try:
        node_id, _, _ = _seed_live_graph(
            s, node_id="wlpurgeadm01", client_id="cid-purge-adm")
        user = s.query(Principal).filter_by(is_admin=False).first()
        assert user is not None
        cred = s.query(Credential).filter_by(principal_id=user.id).first()
        user_cookie = {web_auth.SESSION_COOKIE: web_auth.make_session(cred.id)}
    finally:
        s.close()

    r = client.post(f"/api/wirelog/nodes/{node_id}/purge", cookies=user_cookie)
    assert r.status_code == 403
    assert r.status_code != 500


def test_purge_node_not_found_404(client, db, admin_cookie):
    r = client.post("/api/wirelog/nodes/wlnosuch9999/purge", cookies=admin_cookie)
    assert r.status_code == 404
    detail = r.json().get("detail") or {}
    code = detail.get("code") if isinstance(detail, dict) else None
    assert code == "WL_NODE_NOT_FOUND" or "WL_NODE_NOT_FOUND" in r.text


def _seed_power_refs(session, *, node_id="wlpowerdel0001"):
    """retired 节点 + 全套引用（含 power_res 两表）。"""
    now = utcnow()
    plain = "rr_power_delete_token"
    session.add(WireLogNode(
        node_id=node_id,
        display_name="power-del",
        model_class="pc",
        node_token_hash=hash_token(plain),
        token_prefix=plain[:8],
        token_cipher=encrypt_secret(plain),
        status="retired",
        created_at=now,
        provisioned_at=now,
    ))
    session.flush()
    session.add(WireLogAudit(node_id=node_id, action="retire", actor="t",
                       result="ok", created_at=now))
    apply = WireLogClientApply(
        client_id="cid-power-del",
        display_name="desk-pw",
        status="approved",
        request_count=1,
        first_seen_at=now, last_seen_at=now,
        approved_at=now, approved_by="system",
        issued_node_id=node_id,
        token_cipher=encrypt_secret(plain),
        token_prefix=plain[:8],
    )
    session.add(apply)
    session.add(Device(device_id="dev-pw-del", owner="tester", status="idle",
                       created_at=now))
    session.flush()
    session.add(PowerResBinding(
        node_id=node_id, device_id="dev-pw-del", slot=1,
        power_dev="pdu-a", channel=1, endpoint="tcp://10.0.0.9:1",
        created_at=now, updated_at=now,
    ))
    session.add(PowerResInventory(
        node_id=node_id, power_dev="pdu-a", channel=2,
        updated_at=now,
    ))
    session.commit()
    return node_id, apply.id


def test_delete_retired_cascades_power_res_tables(client, db, admin_cookie):
    s = db.session()
    try:
        node_id, apply_id = _seed_power_refs(s)
    finally:
        s.close()

    r = client.delete(f"/api/wirelog/nodes/{node_id}", cookies=admin_cookie)
    assert r.status_code == 200, r.text
    cascade = r.json()["cascade"]
    assert cascade["power_bindings"] == 1
    assert cascade["power_inventory"] == 1

    s = db.session()
    try:
        assert s.get(WireLogNode, node_id) is None
        assert s.query(PowerResBinding).filter_by(node_id=node_id).count() == 0
        assert s.query(PowerResInventory).filter_by(node_id=node_id).count() == 0
        row = s.get(WireLogClientApply, apply_id)
        assert row is not None
        assert row.issued_node_id is None
        assert row.token_cipher is None
    finally:
        s.close()


def test_delete_conflict_lists_uncleaned_table_names(
        client, db, admin_cookie, monkeypatch):
    """级联"漏掉"某张外键表时，动态发现应在删除前报 409 并列出真实表名。"""
    from app.domain import wirelog as wl
    from app.utils import utcnow as _u

    node_id = "wlconflict00002"
    s = db.session()
    try:
        plain = "rr_conflict_token_x"
        s.add(wl.WireLogNode(
            node_id=node_id, display_name="conflict",
            model_class="pc",
            node_token_hash=wl.hash_token(plain),
            token_prefix=plain[:8],
            status="retired", created_at=_u(),
        ))
        s.flush()
        s.add(Device(device_id="dev-c", owner="tester", status="idle",
                     created_at=_u()))
        s.flush()
        s.add(PowerResBinding(
            node_id=node_id, device_id="dev-c", slot=2,
            power_dev="pdu-c", channel=1, endpoint="tcp://10.0.0.9:2",
            created_at=_u(), updated_at=_u(),
        ))
        s.commit()
    finally:
        s.close()

    s = db.session()
    try:
        # 模拟域代码漏清理 power_res_binding：拦截其 query 的 delete 使其空转
        from sqlalchemy.orm import Query as _Query, Session as _Session
        real_query = _Session.query

        class _SkipDelete:
            """代理 Query：delete() 空转返回 0，其余链式方法保持包裹。"""

            def __init__(self, q):
                self._q = q

            def delete(self, *a, **k):
                return 0

            def __getattr__(self, name):
                val = getattr(self._q, name)
                if not callable(val):
                    return val
                def _chain(*a, **k):
                    r = val(*a, **k)
                    return _SkipDelete(r) if isinstance(r, _Query) else r
                return _chain

        def fake_query(sess, *ent, **kw):
            q = real_query(sess, *ent, **kw)
            if ent and ent[0] is PowerResBinding:
                return _SkipDelete(q)
            return q

        monkeypatch.setattr(_Session, "query", fake_query)
        with pytest.raises(wl.DomainError) as ei:
            wl.delete_node(s, node_id, actor="tester")
        assert ei.value.code == "WL_DELETE_CONFLICT"
        assert "power_res_binding" in (ei.value.detail or {}).get("tables", [])
        s.rollback()
        assert s.get(wl.WireLogNode, node_id) is not None  # 未被误删
    finally:
        s.close()
