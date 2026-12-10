"""1.2.4：电源状态陈旧（3×heartbeat）→ stale / stale_since。"""
from __future__ import annotations

from datetime import timedelta

import pytest

from app.domain import powerres, wirelog
from app.migrations import migrate
from app.models import PowerResInventory
from app.utils import utcnow


@pytest.fixture
def session(db):
    s = db.session()
    migrate(s)
    yield s
    s.close()


def test_inventory_stale_when_updated_beyond_ttl(session):
    p = wirelog.provision_host(session, display_name="pwr-stale", operator="t")
    nid = p["node_id"]
    powerres.sync_inventory(session, nid, [{
        "id": "bull1", "name": "公牛1", "com": "COM30",
        "channels": [
            {"ch": 1, "endpoint": "tcp://127.0.0.1:9301", "state": "on"},
            {"ch": 2, "endpoint": "tcp://127.0.0.1:9301", "state": "on"},
        ],
    }])
    ttl = powerres.power_state_stale_ttl_s()
    assert ttl == 90  # 默认 30s × 3

    rows = (
        session.query(PowerResInventory)
        .filter_by(node_id=nid, power_dev="bull1")
        .all()
    )
    assert len(rows) == 2
    old = utcnow() - timedelta(seconds=ttl + 10)
    for r in rows:
        r.updated_at = old
    session.commit()

    items = powerres.list_inventory(session, nid)
    assert all(i["stale"] is True for i in items)
    assert all(i["stale_since"] for i in items)

    fresh = (
        session.query(PowerResInventory)
        .filter_by(node_id=nid, power_dev="bull1", channel=1)
        .one()
    )
    fresh.updated_at = utcnow()
    session.commit()

    items2 = powerres.list_inventory(session, nid)
    by_ch = {i["channel"]: i for i in items2}
    assert by_ch[1]["stale"] is False
    assert by_ch[1]["stale_since"] is None
    assert by_ch[2]["stale"] is True


def test_fresh_inventory_not_stale(session):
    p = wirelog.provision_host(session, display_name="pwr-fresh", operator="t")
    nid = p["node_id"]
    powerres.sync_inventory(session, nid, [{
        "id": "relay1", "com": "COM1",
        "channels": [
            {"ch": 1, "endpoint": "tcp://127.0.0.1:9311", "state": "off"},
        ],
    }])
    items = powerres.list_inventory(session, nid)
    assert len(items) == 1
    assert items[0]["stale"] is False
    assert items[0]["stale_since"] is None
