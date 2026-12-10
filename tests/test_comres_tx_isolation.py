"""1.2.4：register/heartbeat 写事务与探测隔离 + offline offline 单语句 UPDATE。"""
from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import event

from app.domain import comres, wirelog
from app.migrations import migrate
from app.models import WireLogPortBinding
from app.utils import utcnow

# register_reach：绕过 conftest 对 _probe_bindings_for_register 的默认 stub
pytestmark = [pytest.mark.comres_tx, pytest.mark.register_reach]


@pytest.fixture
def session(db):
    s = db.session()
    migrate(s)
    yield s
    s.close()


def _prov_online(session, name="tx-iso"):
    from app.models import WireLogNode

    p = wirelog.provision_host(session, display_name=name, operator="t")
    n = session.get(WireLogNode, p["node_id"])
    n.status = "online"
    n.ip = "127.0.0.1"
    session.commit()
    return p


def test_register_commits_before_probe(session, monkeypatch):
    """探测阶段不得再有未提交写：commit 必须先于 _tcp_probe。"""
    p = _prov_online(session, "commit-first")
    order: list[str] = []
    real_commit = session.commit

    def tracking_commit(*a, **k):
        order.append("commit")
        return real_commit(*a, **k)

    session.commit = tracking_commit  # type: ignore[method-assign]

    def _probe(ep, timeout):
        order.append("probe")
        # 探测阶段：主会话不得仍有未提交写操作
        assert not session.new and not session.dirty and not session.deleted
        return True, None

    monkeypatch.setattr(comres, "_tcp_probe", _probe)
    resp = comres.register(session, p["node_token"], {
        "node_id": p["node_id"], "local_ip": "127.0.0.1",
        "ports": [{"com": "COM1", "endpoint": "tcp://127.0.0.1:19101",
                   "health_state": "online"}],
    })
    assert resp["ok"] is True
    assert "commit" in order and "probe" in order
    assert order.index("commit") < order.index("probe")
    assert resp["reach"]["checked"] == 1 and resp["reach"]["ok"] == 1


def test_mark_absent_ports_offline_single_update(session):
    """_mark_absent_ports_offline 用单条 UPDATE，不用 Python 逐行 flush。"""
    p = _prov_online(session, "mark-upd")
    comres.register(session, p["node_token"], {
        "node_id": p["node_id"], "local_ip": "127.0.0.1",
        "ports": [
            {"com": "COM1", "slot": 1, "endpoint": "tcp://127.0.0.1:19111",
             "health_state": "online"},
            {"com": "COM2", "slot": 2, "endpoint": "tcp://127.0.0.1:19112",
             "health_state": "online"},
            {"com": "COM3", "slot": 3, "endpoint": "tcp://127.0.0.1:19113",
             "health_state": "online"},
        ],
    })
    rows = (session.query(WireLogPortBinding)
            .filter_by(node_id=p["node_id"]).all())
    assert len(rows) == 3
    # COM3 置为真实占用 → 未上报时也应跳过 offline
    keep = next(b for b in rows if b.slot == 3)
    keep.allocated_by = "user:alice"
    keep.allocated_expire = utcnow() + timedelta(minutes=30)
    session.commit()

    reported = [b for b in rows if b.slot == 1]
    update_sqls: list[str] = []

    def _on_after_cursor(conn, cursor, statement, parameters, context, executemany):
        sql = (statement or "").strip().lower()
        if sql.startswith("update") and "wl_port_binding" in sql:
            update_sqls.append(sql)

    eng = session.get_bind()
    event.listen(eng, "after_cursor_execute", _on_after_cursor)
    try:
        offlined = comres._mark_absent_ports_offline(
            session, p["node_id"], reported,
        )
        session.commit()
    finally:
        event.remove(eng, "after_cursor_execute", _on_after_cursor)

    assert len(update_sqls) == 1
    assert "wl_port_binding" in update_sqls[0]
    # slot 2 → offline；slot 3 allocated 保留
    session.expire_all()
    b2 = (session.query(WireLogPortBinding)
          .filter_by(node_id=p["node_id"], slot=2).one())
    b3 = (session.query(WireLogPortBinding)
          .filter_by(node_id=p["node_id"], slot=3).one())
    assert b2.health_state == "offline"
    assert b3.health_state == "online"
    assert any(d.get("com") == "COM2" for d in offlined)


def test_register_ok_when_reach_writeback_fails(session, monkeypatch):
    """probe 成功但 reach 写回失败时，register 仍返回 ok。"""
    p = _prov_online(session, "wb-fail")
    monkeypatch.setattr(comres, "_tcp_probe", lambda *a, **k: (True, None))

    def _boom(*a, **k):
        raise RuntimeError("writeback boom")

    monkeypatch.setattr(comres, "_write_reach_row", _boom)
    resp = comres.register(session, p["node_token"], {
        "node_id": p["node_id"], "local_ip": "127.0.0.1",
        "ports": [{"com": "COM9", "endpoint": "tcp://127.0.0.1:19199",
                   "health_state": "online"}],
    })
    assert resp["ok"] is True
    assert resp["reach"]["checked"] == 0
    b = (session.query(WireLogPortBinding)
         .filter_by(node_id=p["node_id"], com_name="COM9").one())
    assert b.reach_ok is None
