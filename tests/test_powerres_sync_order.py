"""PowerRes inventory ordering, restarts and rejection of broken snapshots."""
import pytest
from starlette.testclient import TestClient

from app.domain import powerres, wirelog
from app.main import app
from app.models import PowerResInventory


ROWS = [{"id": "rack", "channels": [{"ch": 1, "state": "on", "endpoint": "tcp://127.0.0.1:9999"}]}]


@pytest.fixture
def node(db):
    with db.session() as session:
        return wirelog.provision_host(session, display_name="order", operator="test")


def post(node, **payload):
    return TestClient(app).post("/api/powerres/sync", json=payload, headers={
        "Authorization": "Bearer " + node["node_token"],
    })


def test_legacy_order_and_explicit_clear(db, node):
    with db.session() as s:
        nid = node["node_id"]
        powerres.sync_inventory(s, nid, ROWS, revision=200)
        for revision in (1, 199, 200):
            assert powerres.sync_inventory(s, nid, [], revision=revision)["removed"] == 0
        assert s.query(PowerResInventory).count() == 1
        assert powerres.sync_inventory(s, nid, [], revision=201)["removed"] == 1
        powerres.sync_inventory(s, nid, ROWS, revision=202)
        assert powerres.sync_inventory(s, nid, [], revision=0)["removed"] == 1
        powerres.sync_inventory(s, nid, ROWS)
        assert powerres.sync_inventory(s, nid, [])["removed"] == 1


def test_session_restart_replay_and_delta(db, node):
    def send(epoch, rev, rows, **extra):
        r = post(node, sync_epoch=epoch, revision=rev, devices=rows, **extra)
        assert r.status_code == 200, r.text
        return r.json()

    send(100, 900, [])
    send(101, 1, ROWS)
    for epoch, rev in [(100, 901), (101, 1)]:
        assert send(epoch, rev, [])["ignored"]
    send(101, 3, ROWS)
    assert send(101, 2, [], mode="delta", removed=[{"power_dev": "rack", "channel": 1}])["ignored"]
    with db.session() as s:
        assert s.query(PowerResInventory).one().state == "on"
    assert send(101, 4, [])["removed"] == 1


def test_invalid_batch_cannot_clear_or_advance_cursor(db, node):
    assert post(node, devices=ROWS, revision=2).status_code == 200
    for broken in ({}, {"devices": None}, {"devices": {}}, {"devices": [None]},
                   {"devices": [*ROWS, None]}, {"devices": ROWS * 2},
                   {"devices": [{"id": "rack", "channels": [{"ch": True}]}]}, {"devices": [{"id": "rack"}]},
                   {"devices": [{"id": "rack", "channels": [None]}]},
                   {"devices": [{"id": "rack", "channels": None}]},
                   {"devices": [], "revision": -1}, {"devices": [], "sync_epoch": True}):
        result = post(node, **{"revision": 9, **broken})
        assert result.status_code == 400, broken
    with db.session() as s:
        assert s.query(PowerResInventory).count() == 1
    assert post(node, devices=[], revision=3).json()["removed"] == 1


def test_concurrent_writers_keep_highest_revision(db, node):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    start = Barrier(4)

    def send(rev):
        with db.session() as s:
            start.wait(timeout=10)
            powerres.sync_inventory(s, node["node_id"], ROWS if rev == 4 else [],
                                    sync_epoch=100, revision=rev)

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(send, [4, 2, 3, 1]))
    with db.session() as s:
        assert s.query(PowerResInventory).one().power_dev == "rack"


def test_migration_preserves_existing_node_cap(db, node):
    from sqlalchemy import text
    from app.migrations import migrate
    from app.models import PowerResNodeCap

    with db.session() as s:
        powerres.sync_inventory(s, node["node_id"], ROWS, incremental_declared=True)
        s.execute(text("ALTER TABLE power_res_node_cap DROP COLUMN sync_epoch"))
        s.execute(text("ALTER TABLE power_res_node_cap DROP COLUMN sync_revision"))
        s.commit()
        migrate(s)
        migrate(s)
        cap = s.get(PowerResNodeCap, node["node_id"], populate_existing=True)
        assert cap.incremental_declared and cap.sync_epoch is None and cap.sync_revision is None
        assert s.query(PowerResInventory).count() == 1


def test_hub_timestamp_and_legacy_delta_compatibility(db, node):
    # Old Hub full sync uses a millisecond revision and declares cadence.
    stamp = 1_800_000_000_000
    result = post(node, devices=ROWS, mode="full", revision=stamp,
                  full_reconcile_sec=600, sync_heartbeat_s=30)
    assert result.status_code == 200 and result.json()["upserted"] == 1
    assert post(node, devices=[], revision=stamp - 1).json()["ignored"]
    result = post(node, mode="delta", revision=stamp + 1,
                  removed=[{"power_dev": "rack", "channel": 1}])
    assert result.json()["removed"] == 1
    # Upgrade to an epoch-aware reporter, then receive a late legacy full.
    assert post(node, devices=ROWS, sync_epoch=stamp * 10**6, revision=1).json()["upserted"] == 1
    assert post(node, devices=[], revision=stamp + 2).json()["ignored"]
    with db.session() as s:
        assert s.query(PowerResInventory).count() == 1
