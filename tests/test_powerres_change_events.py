"""0.54.46：租约/绑定事件入 change_log + 增量消费后端契约。

覆盖：
- 最小载荷（P1-1）：payload 只含 {op,node_id,power_dev,channel[,event]}
- 事件写入点全量（P1-6）：acquire/renew/release/forced/expire、bind/unbind、
  注册翻转 disable/restore、设备删除级联解绑、手工登记/删除
- expire_lazy 显式 commit（P0-2）：读路径到期可见
- 1s 合并：同通道窗口内收敛为一行（最后一次 op 生效）
- /changes 读路径不裁剪（P1-5）；max_rev < since → truncated（P2-1）
"""
from __future__ import annotations

import json
from datetime import timedelta

import pytest

from app.domain import powerres
from app.domain import powerres_lease
from app.domain import wirelog
from app.models import (
    Device,
    DeviceStatus,
    HealthLevel,
    PowerResChangeLog,
    PowerResLease,
)
from app.utils import utcnow


@pytest.fixture
def advance_events(monkeypatch):
    """仅控制电源事件合并的时钟，避免并发回归和系统校时影响 1 秒边界。"""
    now = utcnow()
    monkeypatch.setattr(powerres, "utcnow", lambda: now)

    def advance(seconds=2):
        nonlocal now
        now += timedelta(seconds=seconds)

    return advance


@pytest.fixture
def session(db):
    s = db.session()
    yield s
    s.close()


def _add_node(session, name: str):
    return wirelog.provision_host(session, display_name=name, operator="t")


def _add_device(session, device_id: str) -> Device:
    now = utcnow()
    d = Device(
        device_id=device_id,
        display_name=device_id,
        model_class=None,
        status=DeviceStatus.AVAILABLE,
        health_level=HealthLevel.L3,
        owner="t",
        source="mock",
        ip="10.0.0.60",
        adb_port=5555,
        created_at=now,
        last_seen_at=now,
    )
    session.add(d)
    session.flush()
    return d


def _sync_node(session, nid, state="on", ch=1):
    return powerres.sync_inventory(session, nid, [{
        "id": "relay1", "driver": "relay4",
        "channels": [{"ch": ch, "endpoint": "tcp://127.0.0.1:9901", "state": state}],
    }])


def _events(session, nid, **kw):
    q = session.query(PowerResChangeLog).filter_by(node_id=nid, **kw)
    return q.order_by(PowerResChangeLog.id.asc()).all()


MIN_KEYS = {"op", "node_id", "power_dev", "channel"}


def _payload(row):
    return json.loads(row.payload_json or "{}")


# ---- P1-1：最小载荷 ---------------------------------------------------------

def test_upsert_payload_minimal_keys(session):
    node = _add_node(session, "pwr-ev-min")
    nid = node["node_id"]
    _sync_node(session, nid, state="on")
    rows = _events(session, nid, op="upsert")
    assert rows
    p = _payload(rows[-1])
    assert set(p.keys()) == MIN_KEYS
    assert p["node_id"] == nid and p["power_dev"] == "relay1" and p["channel"] == 1


# ---- P1-6：lease 事件写入点 -------------------------------------------------

def test_lease_events_acquire_renew_release(session, advance_events):
    node = _add_node(session, "pwr-ev-lease")
    nid = node["node_id"]
    _sync_node(session, nid)
    session.commit()
    powerres_lease.acquire(session, nid, "relay1", 1, "web:a@x")
    advance_events()
    powerres_lease.renew(session, nid, "relay1", 1, "web:a@x")
    advance_events()
    powerres_lease.release(session, nid, "relay1", 1, "web:a@x")
    evs = _events(session, nid, op="lease")
    assert [json.loads(r.payload_json)["event"] for r in evs] == [
        "acquire", "renew", "release",
    ]
    for r in evs:
        assert set(_payload(r).keys()) == MIN_KEYS | {"event"}


def test_lease_force_steal_and_forced_by_node_events(session, advance_events):
    node = _add_node(session, "pwr-ev-steal")
    nid = node["node_id"]
    _sync_node(session, nid)
    session.commit()
    powerres_lease.acquire(session, nid, "relay1", 1, "web:a@x")
    advance_events()
    # admin 抢租：旧 holder forced_release + 新 acquire（同事务、1s 窗口内
    # 合并为一行，最终态 = acquire，前端反正整行替换）
    powerres_lease.force_steal(session, nid, "relay1", 1, "web:b@x", "urgent")
    evs = _events(session, nid, op="lease")
    assert [json.loads(r.payload_json)["event"] for r in evs] == ["acquire", "acquire"]
    advance_events()
    # 节点强制释放
    powerres_lease.release_forced_by_node(session, nid, "relay1", 1)
    session.commit()
    evs = _events(session, nid, op="lease")
    assert json.loads(evs[-1].payload_json)["event"] == "forced_release"


def test_expire_lazy_writes_event_and_commits(db, session, advance_events):
    """P0-2：GET 读路径到期 → 独立短事务落库 + lease 事件（跨会话可见）。"""
    node = _add_node(session, "pwr-ev-expire")
    nid = node["node_id"]
    _sync_node(session, nid)
    session.commit()
    advance_events()  # 与 sync 的 upsert 事件错开合并窗口
    powerres_lease.acquire(session, nid, "relay1", 1, "web:a@x", ttl_sec=1)
    advance_events()  # expire 事件与 acquire 错开窗口
    # 人为把 expire_at 拨到过去（另一个会话里写，模拟已提交的旧状态）
    s2 = db.session()
    try:
        lease = s2.query(PowerResLease).filter_by(
            node_id=nid, power_dev="relay1", channel=1).one()
        lease.expire_at = utcnow() - timedelta(seconds=5)
        s2.commit()
    finally:
        s2.close()

    # 只读调用方（list_leases → expire_lazy）：到期必须落库 + 写事件
    leases = powerres_lease.list_leases(session, nid)
    assert leases == []  # active 已清空
    s3 = db.session()
    try:
        # 状态真正持久化（原实现只 flush 不 commit，GET 路径随会话丢弃）
        row = s3.query(PowerResLease).filter_by(
            node_id=nid, power_dev="relay1", channel=1).one()
        assert row.state == "expired"
        ev = s3.query(PowerResChangeLog).filter_by(
            node_id=nid, op="lease").order_by(PowerResChangeLog.id.desc()).first()
        assert ev is not None
        assert json.loads(ev.payload_json)["event"] == "expire"
        # /changes 能看到该事件（租约列将随之刷新）
        ch = powerres.changes(s3, nid, ev.id - 1)
        assert any(c["channel"] == 1 and c["lease"] is None for c in ch["channels"])
    finally:
        s3.close()


# ---- P1-6：binding 事件写入点 ----------------------------------------------

def test_binding_events_bind_unbind_disable_restore(session, advance_events):
    node = _add_node(session, "pwr-ev-bind")
    nid = node["node_id"]
    _add_device(session, "dev_ev")
    session.commit()
    _sync_node(session, nid)
    advance_events()
    powerres.bind(session, nid, "relay1", 1, "tcp://127.0.0.1:9901", device_id="dev_ev")
    advance_events()
    # 注册 true→false：binding disable + lease forced_release
    powerres.sync_inventory(session, nid, [{
        "id": "relay1",
        "channels": [{"ch": 1, "endpoint": "tcp://127.0.0.1:9901",
                      "state": "on", "register": False}],
    }], mode="delta")
    advance_events()
    # 注册 false→true：restore
    powerres.sync_inventory(session, nid, [{
        "id": "relay1",
        "channels": [{"ch": 1, "endpoint": "tcp://127.0.0.1:9901",
                      "state": "on", "register": True}],
    }], mode="delta")
    advance_events()
    powerres.unbind(session, nid, "relay1", 1)
    evs = _events(session, nid, op="binding")
    assert [json.loads(r.payload_json)["event"] for r in evs] == [
        "create", "disable", "restore", "delete",
    ]
    for r in evs:
        assert set(_payload(r).keys()) == MIN_KEYS | {"event"}


def test_upsert_inventory_item_manual_path_writes_event(session, advance_events):
    node = _add_node(session, "pwr-ev-manual")
    nid = node["node_id"]
    powerres.upsert_inventory_item(session, nid, "relay9", 3, endpoint="tcp://127.0.0.1:9909")
    evs = _events(session, nid, op="upsert")
    assert len(evs) == 1
    assert _payload(evs[0])["power_dev"] == "relay9" and _payload(evs[0])["channel"] == 3
    # 幂等重复登记：1s 窗口内合并，不新增行
    advance_events(0.5)
    powerres.upsert_inventory_item(session, nid, "relay9", 3, endpoint="tcp://127.0.0.1:9909")
    assert len(_events(session, nid, op="upsert")) == 1


def test_device_purge_cascades_binding_delete_event(session, advance_events):
    """retired/删除自动解绑：设备物理删除时级联写 binding delete 事件。"""
    from app.domain.catalog import device_purge

    node = _add_node(session, "pwr-ev-purge")
    nid = node["node_id"]
    d = Device(
        device_id="dev_purge_ev",
        display_name="comres-test-purge",
        model_class=None,
        status=DeviceStatus.AVAILABLE,
        health_level=HealthLevel.L3,
        owner="t",
        source="mock",
        ip="10.0.0.61",
        adb_port=5556,
        register_channel="comres_tcp",
        created_at=utcnow(),
        last_seen_at=utcnow(),
    )
    session.add(d)
    session.flush()
    _sync_node(session, nid)
    powerres.bind(session, nid, "relay1", 1, "tcp://127.0.0.1:9901", device_id="dev_purge_ev")
    assert len(_events(session, nid, op="binding")) == 1

    advance_events()
    device_purge(session, "dev_purge_ev", "t@x", is_admin=True)
    evs = _events(session, nid, op="binding")
    assert json.loads(evs[-1].payload_json)["event"] == "delete"


# ---- 1s 合并 ---------------------------------------------------------------

def test_change_merge_window_same_channel(session, advance_events):
    node = _add_node(session, "pwr-ev-merge")
    nid = node["node_id"]
    _sync_node(session, nid)
    session.commit()
    powerres.record_change_event(session, nid, "relay1", 1, "lease", "acquire")
    advance_events(0.999)
    powerres.record_change_event(session, nid, "relay1", 1, "lease", "release")
    session.commit()
    rows = _events(session, nid, op="lease")
    assert len(rows) == 1
    assert json.loads(rows[0].payload_json)["event"] == "release"
    # 恰好 1 秒已离开合并窗口。
    advance_events(1)
    powerres.record_change_event(session, nid, "relay1", 1, "lease", "acquire")
    session.commit()
    assert len(_events(session, nid, op="lease")) == 2
    # 不同通道不合并
    powerres.record_change_event(session, nid, "relay1", 2, "lease", "acquire")
    session.commit()
    assert len(_events(session, nid, op="lease")) == 3


def test_sync_merge_within_window(session, advance_events):
    """同通道连续两次 sync（同一秒）→ change_log 收敛为一行，最后一次 op 生效。"""
    node = _add_node(session, "pwr-ev-merge2")
    nid = node["node_id"]
    _sync_node(session, nid, state="on")
    advance_events(0.5)
    _sync_node(session, nid, state="off")
    rows = _events(session, nid, power_dev="relay1", channel=1)
    assert len(rows) == 1


# ---- P1-5 / P2-1：/changes 读路径 ------------------------------------------

def test_changes_read_does_not_prune(session):
    node = _add_node(session, "pwr-ev-noprune")
    nid = node["node_id"]
    _sync_node(session, nid)
    before = len(_events(session, nid))
    assert before >= 1
    powerres.changes(session, nid, 0)
    powerres.changes(session, nid, 0)
    assert len(_events(session, nid)) == before


def test_changes_truncated_when_max_rev_less_than_since(session):
    """P2-1：节点 log 被清空后 max_rev=0 < since → truncated（前端重置游标）。"""
    node = _add_node(session, "pwr-ev-trunc")
    nid = node["node_id"]
    _sync_node(session, nid)
    session.commit()
    # 清空该节点 log（模拟手工清理/换库）
    session.query(PowerResChangeLog).filter_by(node_id=nid).delete()
    session.commit()
    ch = powerres.changes(session, nid, 5)
    assert ch["truncated"] is True
    assert ch["channels"] == [] and ch["removed"] == []
    # 正常路径不受影响：since == max_rev → 非 truncated
    ch0 = powerres.changes(session, nid, 0)
    assert ch0["truncated"] is False
