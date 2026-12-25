"""PowerRes 绑定备注：设置/清空/校验，以及 MCP / 能力 / 租约透出。"""
from __future__ import annotations

import json

import pytest
from sqlalchemy import inspect, text

from app.domain import capabilities as cap_svc
from app.domain import leasing, powerres
from app.domain.catalog import DomainError
from app.mcp import device_queries
from app.migrations import migrate
from app.models import Lease, PowerResBinding, PowerResChangeLog
from app.constants import LeaseState
from app.utils import utcnow
from test_powerres import _add_device, _add_node, _api_client, _cookie, _seed


@pytest.fixture
def session(db):
    s = db.session()
    migrate(s)
    yield s
    s.close()


def _bind(session, nid, dev, ch=2, endpoint="tcp://127.0.0.1:9262", **kw):
    _seed(session, nid, ch=ch, endpoint=endpoint)
    return powerres.bind(
        session, nid, "relay1", ch, endpoint, device_id=dev.device_id, **kw
    )


def test_migrate_adds_binding_note_column(session):
    cols = {c["name"] for c in inspect(session.get_bind()).get_columns("power_res_binding")}
    assert "note" in cols
    migrate(session)
    cols2 = {c["name"] for c in inspect(session.get_bind()).get_columns("power_res_binding")}
    assert "note" in cols2


def test_migrate_adds_note_to_legacy_table_without_losing_rows(db):
    s = db.session()
    try:
        migrate(s)
        node = _add_node(s, "legacy-note")
        nid = node["node_id"]
        dev = _add_device(s, "dev_legacy_note")
        s.commit()
        _bind(s, nid, dev)
        s.execute(text("ALTER TABLE power_res_binding DROP COLUMN note"))
        s.commit()
        cols = {c["name"] for c in inspect(s.get_bind()).get_columns("power_res_binding")}
        assert "note" not in cols
        migrate(s)
        cols = {c["name"] for c in inspect(s.get_bind()).get_columns("power_res_binding")}
        assert "note" in cols
        row = s.query(PowerResBinding).filter_by(device_id=dev.device_id).one()
        assert row.power_dev == "relay1"
        assert row.note is None
    finally:
        s.close()


def test_set_update_clear_note(session):
    node = _add_node(session, "note-n")
    nid = node["node_id"]
    dev = _add_device(session, "dev_note")
    session.commit()
    bound = _bind(session, nid, dev)
    assert bound["binding"]["note"] is None

    out = powerres.update_binding_note(
        session, "  上电后拉低 strap  ",
        node_id=nid, power_dev="relay1", channel=2,
    )
    assert out["binding"]["note"] == "上电后拉低 strap"
    listed = powerres.list_bindings(session, nid)
    assert listed[0]["note"] == "上电后拉低 strap"

    out = powerres.update_binding_note(
        session, "有效电平低",
        binding_id=out["binding"]["id"],
    )
    assert out["binding"]["note"] == "有效电平低"

    out = powerres.update_binding_note(
        session, "   ",
        node_id=nid, power_dev="relay1", channel=2,
    )
    assert out["binding"]["note"] is None
    row = session.query(PowerResBinding).filter_by(node_id=nid).one()
    assert row.note is None

    powerres.update_binding_note(session, "keep", node_id=nid, power_dev="relay1", channel=2)
    out = powerres.update_binding_note(
        session, None, node_id=nid, power_dev="relay1", channel=2,
    )
    assert out["binding"]["note"] is None


def test_note_trim_and_too_long(session):
    node = _add_node(session, "note-len")
    nid = node["node_id"]
    dev = _add_device(session, "dev_note_len")
    session.commit()
    _bind(session, nid, dev)

    out = powerres.update_binding_note(
        session, "  abc  ", node_id=nid, power_dev="relay1", channel=2,
    )
    assert out["binding"]["note"] == "abc"

    with pytest.raises(DomainError) as ei:
        powerres.update_binding_note(
            session, "x" * 256, node_id=nid, power_dev="relay1", channel=2,
        )
    assert ei.value.code == "POWERRES_BAD_PAYLOAD"
    assert "255" in ei.value.message
    row = session.query(PowerResBinding).filter_by(node_id=nid).one()
    assert row.note == "abc"


def test_bind_optional_note_and_rebind_preserves(session):
    node = _add_node(session, "note-bind")
    nid = node["node_id"]
    dev = _add_device(session, "dev_note_bind")
    session.commit()
    _seed(session, nid)
    r = powerres.bind(
        session, nid, "relay1", 2, "tcp://127.0.0.1:9262",
        device_id=dev.device_id, note="  绑定时写入  ",
    )
    assert r["binding"]["note"] == "绑定时写入"

    r = powerres.bind(
        session, nid, "relay1", 2, "tcp://127.0.0.1:9262",
        device_id=dev.device_id, label="relay1 CH2",
    )
    assert r["binding"]["note"] == "绑定时写入"


def test_note_change_log(session):
    node = _add_node(session, "note-log")
    nid = node["node_id"]
    dev = _add_device(session, "dev_note_log")
    session.commit()
    _bind(session, nid, dev)
    powerres.update_binding_note(
        session, "log-me", node_id=nid, power_dev="relay1", channel=2,
    )
    rows = (
        session.query(PowerResChangeLog)
        .filter_by(node_id=nid, power_dev="relay1", channel=2, op="binding")
        .order_by(PowerResChangeLog.id.desc())
        .all()
    )
    assert rows
    payload = json.loads(rows[0].payload_json or "{}")
    assert payload.get("event") == "note"


def test_note_api_admin_and_non_admin(session, db):
    node = _add_node(session, "note-api")
    nid = node["node_id"]
    dev = _add_device(session, "dev_note_api")
    session.commit()
    _bind(session, nid, dev)

    client = _api_client(db)
    user_cookie = _cookie(db, admin=False)
    admin_cookie = _cookie(db, admin=True)
    body = {"node_id": nid, "power_dev": "relay1", "channel": 2, "note": "admin-note"}

    r = client.post("/api/powerres/binding/note", cookies=user_cookie, json=body)
    assert r.status_code == 403, r.text

    r = client.post("/api/powerres/binding/note", cookies=admin_cookie, json=body)
    assert r.status_code == 200, r.text
    assert r.json()["binding"]["note"] == "admin-note"

    r = client.get("/api/powerres/bindings", params={"node_id": nid}, cookies=user_cookie)
    assert r.status_code == 200
    assert r.json()[0]["note"] == "admin-note"

    r = client.post(
        "/api/powerres/binding/note",
        cookies=admin_cookie,
        json={"node_id": nid, "power_dev": "relay1", "channel": 2, "note": "x" * 256},
    )
    assert r.status_code == 400, r.text
    detail = r.json().get("detail") or {}
    msg = detail.get("message") if isinstance(detail, dict) else str(detail)
    assert "255" in str(msg)

    r = client.post(
        "/api/powerres/binding/note",
        cookies=admin_cookie,
        json={"node_id": nid, "power_dev": "relay1", "channel": 2, "note": ""},
    )
    assert r.status_code == 200, r.text
    assert r.json()["binding"]["note"] is None


def test_note_visible_in_queries_capabilities_and_leases(session, db):
    node = _add_node(session, "note-agent")
    nid = node["node_id"]
    dev = _add_device(session, "dev_note_agent")
    session.commit()
    _bind(session, nid, dev)
    powerres.update_binding_note(
        session, "下载模式 strap", node_id=nid, power_dev="relay1", channel=2,
    )

    snap = cap_svc.build_snapshot(session, dev.device_id)
    power = next(i for i in snap["items"] if i["kind"] == "power")
    assert power["binding"]["note"] == "下载模式 strap"

    row = {"device_id": dev.device_id}
    device_queries._physical(session, [row], utcnow())
    assert row["power_channels"][0]["note"] == "下载模式 strap"

    from app.api import router as api_router
    power_map = api_router._batch_lease_powercom(session, [dev.device_id])
    assert power_map[dev.device_id][0]["note"] == "下载模式 strap"

    now = utcnow()
    lease = Lease(
        lease_id="L-note01",
        device_id=dev.device_id,
        principal_id=1,
        state=LeaseState.GRANTED,
        created_at=now,
        granted_at=now,
        expires_at=now,
        ttl_minutes=30,
    )
    channels = leasing._power_channels(session, lease)
    assert channels[0]["note"] == "下载模式 strap"
