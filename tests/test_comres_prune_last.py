"""1.2.18：数据维护「上次清理」摘要（settings.comres_prune_last_run）。

后台 comres_prune 默认每 60s 跑一次，摘要单行覆盖写，不写 wl_audit。
"""
from __future__ import annotations

import pytest

from app.domain import comres_prune
from app.migrations import migrate


@pytest.fixture
def session(db):
    s = db.session()
    migrate(s)
    yield s
    s.close()


def _plan(**counts):
    base = {"duplicates": 0, "stale": 0, "orphan_nodes": 0,
            "allocated_zombie": 0, "stale_ports": 0, "orphan_ports": 0}
    base.update(counts)
    return {"counts": base}


def test_get_last_run_empty(session):
    assert comres_prune.get_last_run(session) is None


def test_record_last_run_roundtrip(session):
    comres_prune.record_last_run(
        session, actor="worker", plan=_plan(duplicates=2, stale=1), applied_count=3,
    )
    session.commit()
    last = comres_prune.get_last_run(session)
    assert last is not None
    assert last["trigger"] == "auto"
    assert last["actor"] == "worker"
    assert last["applied_count"] == 3
    assert last["duplicates"] == 2
    assert last["stale"] == 1
    assert last["at"]


def test_record_last_run_manual_overwrites(session):
    comres_prune.record_last_run(session, actor="worker", plan=_plan(), applied_count=0)
    session.commit()
    comres_prune.record_last_run(
        session, actor="admin@example.com", plan=_plan(allocated_zombie=1),
        applied_count=1,
    )
    session.commit()
    last = comres_prune.get_last_run(session)
    assert last["trigger"] == "manual"
    assert last["actor"] == "admin@example.com"
    assert last["applied_count"] == 1
    assert last["allocated_zombie"] == 1


def test_prune_maintenance_records_run(session):
    result = comres_prune.prune_maintenance(session, dry_run=False, actor="worker")
    assert result["dry_run"] is False
    last = comres_prune.get_last_run(session)
    assert last is not None
    assert last["trigger"] == "auto"
    assert last["applied_count"] == result["applied_count"]


def test_prune_maintenance_dry_run_not_recorded(session):
    comres_prune.prune_maintenance(session, dry_run=True, actor="worker")
    assert comres_prune.get_last_run(session) is None
