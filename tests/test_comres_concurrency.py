"""1.2.5：心跳写路径批量化（每节点 wl_port_binding 写语句 ≤2）。"""
from __future__ import annotations

import pytest
from sqlalchemy import event

from app.domain import comres, wirelog
from app.migrations import migrate
from app.models import WireLogPortBinding


@pytest.fixture
def session(db):
    s = db.session()
    migrate(s)
    yield s
    s.close()


def _prov_online(session, name="conc"):
    from app.models import WireLogNode

    p = wirelog.provision_host(session, display_name=name, operator="t")
    n = session.get(WireLogNode, p["node_id"])
    n.status = "online"
    n.ip = "127.0.0.1"
    session.commit()
    return p


def test_heartbeat_port_writes_at_most_two(session):
    """稳定心跳（已存在绑定）对 wl_port_binding 的写语句 ≤2（upsert+offline）。"""
    p = _prov_online(session, "hb-writes")
    ports = [
        {"slot": i, "com": f"COM{i}", "endpoint": f"tcp://127.0.0.1:{19100 + i}",
         "health_state": "online"}
        for i in range(1, 5)
    ]
    comres.register(session, p["node_token"], {
        "node_id": p["node_id"], "local_ip": "127.0.0.1",
        "ports": ports,
    })
    assert session.query(WireLogPortBinding).filter_by(
        node_id=p["node_id"],
    ).count() == 4

    writes: list[str] = []

    def _on_after(conn, cursor, statement, parameters, context, executemany):
        sql = (statement or "").strip().lower()
        if "wl_port_binding" not in sql:
            return
        if sql.startswith(("insert", "update", "delete")):
            writes.append(sql.split()[0])

    eng = session.get_bind()
    event.listen(eng, "after_cursor_execute", _on_after)
    try:
        comres.heartbeat(session, p["node_token"], {
            "node_id": p["node_id"],
            "ports": ports,
        })
    finally:
        event.remove(eng, "after_cursor_execute", _on_after)

    assert len(writes) <= 2, f"expected <=2 binding writes, got {len(writes)}: {writes}"
