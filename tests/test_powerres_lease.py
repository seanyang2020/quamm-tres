"""0.54.42：PowerRes 通道注册状态 + 通道租约（评审 T1~T8；T9 见既有用例）。"""
from __future__ import annotations

from datetime import timedelta

import pytest

from app.constants import DeviceStatus, HealthLevel
from app.domain import powerres
from app.domain import powerres_lease
from app.domain import wirelog
from app.domain.catalog import DomainError
from app.migrations import migrate
from app.models import (
    AuditEvent,
    Device,
    DeviceSerialPort,
    PowerResBinding,
    PowerResInventory,
    PowerResLease,
    SerialAction,
)
from app import serial_tcp
from app.utils import utcnow


@pytest.fixture
def session(db):
    s = db.session()
    migrate(s)
    yield s
    s.close()


def _add_device(session, device_id: str = "dev_ls") -> Device:
    now = utcnow()
    d = Device(
        device_id=device_id,
        display_name=device_id,
        model_class=None,
        status=DeviceStatus.AVAILABLE,
        health_level=HealthLevel.L3,
        owner="t",
        source="mock",
        ip="10.0.0.70",
        adb_port=5555,
        created_at=now,
        last_seen_at=now,
    )
    session.add(d)
    session.flush()
    return d


def _add_node(session, name: str = "pwr-lease"):
    return wirelog.provision_host(session, display_name=name, operator="t")


def _sync(session, nid, ch=2, endpoint="tcp://127.0.0.1:9902", register=True):
    return powerres.sync_inventory(session, nid, [{
        "id": "relay1",
        "name": "BULL-GN315",
        "com": "COM24",
        "channels": [{
            "ch": ch, "endpoint": endpoint, "state": "on", "register": register,
        }],
    }])


def _bind(session, nid, device_id, ch=2, endpoint="tcp://127.0.0.1:9902"):
    return powerres.bind(
        session, nid, "relay1", ch, endpoint, device_id=device_id,
    )


def _ok_result():
    return serial_tcp.ActionResult(
        ok=True, transport="tcp", target="tcp://x",
        steps=[], response_tail="", duration_ms=1,
    )


@pytest.fixture
def fast_exec(monkeypatch):
    """绕过真 TCP：execute_steps 恒成功。"""
    monkeypatch.setattr(serial_tcp, "execute_steps", lambda *a, **k: _ok_result())


def _audit_actions(session, action: str) -> list[AuditEvent]:
    return (
        session.query(AuditEvent)
        .filter(AuditEvent.action == action)
        .all()
    )


# ---- T1: register:false → 禁用 ----------------------------------------------

def test_t1_register_false_disables_binding(session):
    node = _add_node(session)
    nid = node["node_id"]
    _add_device(session)
    _sync(session, nid, register=True)
    inv0 = session.query(PowerResInventory).filter_by(
        node_id=nid, power_dev="relay1", channel=2).one()
    _bind(session, nid, "dev_ls")

    r = _sync(session, nid, register=False)
    assert r["upserted"] == 1 and r["removed"] == 0
    assert r["disabled_bindings"], "返回体应带 disabled_bindings"

    inv = session.query(PowerResInventory).filter_by(
        node_id=nid, power_dev="relay1", channel=2).one()
    assert inv.registered is False
    b = session.query(PowerResBinding).filter_by(
        node_id=nid, power_dev="relay1", channel=2).one()
    assert b.enabled is False

    port = session.query(DeviceSerialPort).filter_by(
        device_id="dev_ls", slot=b.slot).one()
    assert port.enabled is False

    with pytest.raises(DomainError) as ei:
        powerres.channel_action(
            session, nid, "relay1", 2, "power_on", by="web:a@x")
    assert ei.value.code == "POWERRES_UNREGISTERED"

    rows = [
        i for i in r["inventory"]
        if i["power_dev"] == "relay1" and i["channel"] == 2
    ]
    assert rows and rows[0]["registered"] is False
    assert inv0.id == inv.id, "行不应删除"


# ---- T2: 重新 register:true → 恢复 ------------------------------------------

def test_t2_register_true_restores_binding(session):
    node = _add_node(session)
    nid = node["node_id"]
    _add_device(session)
    _sync(session, nid, register=True)
    bind_out = _bind(session, nid, "dev_ls")
    slot = bind_out["binding"]["slot"]
    actions_before = session.query(SerialAction).count()

    _sync(session, nid, register=False)
    _sync(session, nid, register=True, endpoint="tcp://127.0.0.1:9977")

    b = session.query(PowerResBinding).filter_by(
        node_id=nid, power_dev="relay1", channel=2).one()
    assert b.enabled is True
    assert b.slot == slot, "slot 不漂移"
    assert b.endpoint == "tcp://127.0.0.1:9977", "endpoint 刷新"

    port = session.query(DeviceSerialPort).filter_by(
        device_id="dev_ls", slot=slot).one()
    assert port.enabled is True
    assert port.endpoint == "tcp://127.0.0.1:9977"

    actions_after = session.query(SerialAction).count()
    assert actions_after == actions_before, "SerialAction 不重复"
    inv = session.query(PowerResInventory).filter_by(
        node_id=nid, power_dev="relay1", channel=2).one()
    assert inv.registered is True


# ---- T3: 解/重 10 次 slot 不漂移 --------------------------------------------

def test_t3_toggle_10_times_slot_stable(session):
    node = _add_node(session)
    nid = node["node_id"]
    _add_device(session)
    _sync(session, nid, register=True)
    _bind(session, nid, "dev_ls")
    b0 = session.query(PowerResBinding).filter_by(
        node_id=nid, power_dev="relay1", channel=2).one()
    n0 = session.query(PowerResBinding).count()

    for i in range(10):
        _sync(session, nid, register=(i % 2 == 1))

    assert session.query(PowerResBinding).count() == n0
    b = session.query(PowerResBinding).filter_by(
        node_id=nid, power_dev="relay1", channel=2).one()
    assert b.id == b0.id
    assert b.slot == b0.slot


# ---- T4: 未绑定通道不要 lease -----------------------------------------------

def test_t4_unbound_action_no_lease(session, fast_exec):
    node = _add_node(session)
    nid = node["node_id"]
    _sync(session, nid, ch=3, endpoint="tcp://127.0.0.1:9903")
    out = powerres.channel_action(
        session, nid, "relay1", 3, "power_on", by="web:a@x")
    assert out["result"] == "ok"
    assert session.query(PowerResLease).count() == 0
    assert _audit_actions(session, "powerres_channel_action")


# ---- T5: 已绑定通道租约语义 --------------------------------------------------

def test_t5_lease_lifecycle(session, fast_exec):
    node = _add_node(session)
    nid = node["node_id"]
    _add_device(session)
    _sync(session, nid)
    _bind(session, nid, "dev_ls")

    # 无 lease → 409 HELD
    with pytest.raises(DomainError) as ei:
        powerres.channel_action(
            session, nid, "relay1", 2, "power_on", by="web:a@x")
    assert ei.value.code == "POWERRES_LEASE_HELD"

    # acquire：第一人成功
    lease = powerres_lease.acquire(
        session, nid, "relay1", 2, "web:a@x")
    assert lease["state"] == "active"
    assert lease["ttl_sec"] == powerres_lease.default_ttl_sec()

    # 第二人 acquire → 409
    with pytest.raises(DomainError) as ei:
        powerres_lease.acquire(session, nid, "relay1", 2, "web:b@x")
    assert ei.value.code == "POWERRES_LEASE_HELD"
    assert ei.value.detail["holder"] == "web:a@x"

    # 第二人 action → 409
    with pytest.raises(DomainError) as ei:
        powerres.channel_action(
            session, nid, "relay1", 2, "power_on", by="web:b@x")
    assert ei.value.code == "POWERRES_LEASE_HELD"

    # 同 holder acquire = 幂等续约（仍一行）
    powerres_lease.acquire(session, nid, "relay1", 2, "web:a@x")
    active = session.query(PowerResLease).filter_by(state="active").all()
    assert len(active) == 1

    # renew
    renewed = powerres_lease.renew(session, nid, "relay1", 2, "web:a@x")
    assert renewed["holder"] == "web:a@x"

    # a 的 action 成功
    out = powerres.channel_action(
        session, nid, "relay1", 2, "power_on", by="web:a@x")
    assert out["result"] == "ok"

    # release 后他人可 acquire 并执行
    powerres_lease.release(session, nid, "relay1", 2, "web:a@x")
    powerres_lease.acquire(session, nid, "relay1", 2, "web:b@x")
    out = powerres.channel_action(
        session, nid, "relay1", 2, "power_on", by="web:b@x")
    assert out["result"] == "ok"
    powerres_lease.release(session, nid, "relay1", 2, "web:b@x")

    # TTL 到期惰性失效
    powerres_lease.acquire(session, nid, "relay1", 2, "web:b@x")
    row = session.query(PowerResLease).filter_by(state="active").one()
    row.expire_at = utcnow() - timedelta(seconds=1)
    session.commit()
    got = powerres_lease.active_lease_dict(session, nid, "relay1", 2)
    assert got is None
    assert session.query(PowerResLease).filter_by(state="active").count() == 0
    expired = session.query(PowerResLease).filter_by(state="expired").count()
    assert expired >= 1


# ---- T6: force 抢租 ---------------------------------------------------------

def test_t6_force_action(session, fast_exec):
    node = _add_node(session)
    nid = node["node_id"]
    _add_device(session)
    _sync(session, nid)
    _bind(session, nid, "dev_ls")
    powerres_lease.acquire(session, nid, "relay1", 2, "web:a@x")

    # 缺 reason → 400 BAD_PARAM
    with pytest.raises(DomainError) as ei:
        powerres.channel_action(
            session, nid, "relay1", 2, "power_on",
            by="web:b@x", force=True, reason="  ",
        )
    assert ei.value.code == "BAD_PARAM"

    # force + reason → 成功 + 审计
    out = powerres.channel_action(
        session, nid, "relay1", 2, "power_on",
        by="web:b@x", force=True, reason="紧急断电",
    )
    assert out["result"] == "ok"
    forced = _audit_actions(session, "powerres_force_action")
    assert forced and forced[-1].detail["reason"] == "紧急断电"
    lease = powerres_lease.active_lease_dict(session, nid, "relay1", 2)
    assert lease["holder"] == "web:b@x"


# ---- T7: 解注册释放 active lease --------------------------------------------

def test_t7_unregister_forces_lease_release(session):
    node = _add_node(session)
    nid = node["node_id"]
    _add_device(session)
    _sync(session, nid, register=True)
    _bind(session, nid, "dev_ls")
    powerres_lease.acquire(session, nid, "relay1", 2, "web:a@x")

    _sync(session, nid, register=False)

    actives = session.query(PowerResLease).filter_by(state="active").count()
    assert actives == 0
    released = session.query(PowerResLease).filter_by(
        state="released", reason="forced_by_node").all()
    assert len(released) == 1
    events = _audit_actions(session, "powerres_forced_release_by_node")
    assert events and events[-1].detail["holder"] == "web:a@x"


# ---- T8: reboot-test 全程持租 / stop 释放 -----------------------------------

def test_t8_reboot_test_holds_lease(session, monkeypatch):
    from app.domain import powerreboot

    node = _add_node(session)
    nid = node["node_id"]
    _add_device(session)
    _sync(session, nid, register=True)
    _bind(session, nid, "dev_ls")

    powerreboot._reset_for_tests()

    # 每轮动作直接成功（不真发帧）
    monkeypatch.setattr(
        powerres, "channel_action",
        lambda s, *a, **k: {"result": "ok", "state": "on"},
    )

    # 基于同一 engine 的独立 session 工厂
    from app.db import get_session_factory
    factory = get_session_factory()
    monkeypatch.setattr(powerreboot, "_new_session", lambda: factory())

    st = powerreboot.start(
        nid, "relay1", 2, interval_s=1, repeat=3, by="web:a@x")
    assert st["accepted"] is True
    assert st["lease_required"] is True
    assert st["lease"] and st["lease"]["holder"] == "web:a@x"

    # 运行中持有 active 租约
    s2 = factory()
    try:
        lease = powerres_lease.active_lease_dict(s2, nid, "relay1", 2)
        assert lease is not None and lease["holder"] == "web:a@x"
    finally:
        s2.close()

    powerreboot.stop()
    # 等线程退出并释放
    import time as _t
    for _ in range(40):
        if not powerreboot.status()["running"]:
            break
        _t.sleep(0.1)
    _t.sleep(0.2)

    s3 = factory()
    try:
        actives = s3.query(PowerResLease).filter_by(state="active").count()
        released = s3.query(PowerResLease).filter_by(
            state="released").count()
        assert actives == 0
        assert released >= 1
    finally:
        s3.close()

    powerreboot._reset_for_tests()


# ---- T10: 未注册通道 → UNREGISTERED ------------------------------------------

def test_t10_unregistered_reasons(session, fast_exec):
    node = _add_node(session)
    nid = node["node_id"]
    _add_device(session)
    _sync(session, nid)
    _bind(session, nid, "dev_ls")

    r = _sync(session, nid, register=False)
    row = [i for i in r["inventory"] if i["channel"] == 2][0]
    assert row["registered"] is False
    assert row["disabled_reason"] == "unregistered"
    assert row["enabled"] is False

    # /action → POWERRES_UNREGISTERED
    with pytest.raises(DomainError) as ei:
        powerres.channel_action(
            session, nid, "relay1", 2, "power_on", by="web:a@x")
    assert ei.value.code == "POWERRES_UNREGISTERED"
    assert ei.value.detail["disabled_reason"] == "unregistered"

    # /bind → POWERRES_BIND_UNREGISTERED（binding 保留，不动 DeviceSerialPort）
    ports_before = session.query(DeviceSerialPort).filter_by(
        device_id="dev_ls").count()
    with pytest.raises(DomainError) as ei:
        powerres.bind(
            session, nid, "relay1", 2, "tcp://127.0.0.1:9902",
            device_id="dev_ls")
    assert ei.value.code == "POWERRES_BIND_UNREGISTERED"
    assert session.query(PowerResBinding).filter_by(
        node_id=nid, power_dev="relay1", channel=2).count() == 1
    assert session.query(DeviceSerialPort).filter_by(
        device_id="dev_ls").count() == ports_before


# ---- T11: hub 明确离线 → CHANNEL_OFFLINE；停更 ≠ 离线 -------------------------

def test_t11_offline_channel(session, fast_exec):
    node = _add_node(session)
    nid = node["node_id"]
    _add_device(session)
    _sync(session, nid, ch=3, endpoint="tcp://127.0.0.1:9903")

    # state=offline（hub 上报离线）
    _sync(session, nid, ch=3, endpoint="tcp://127.0.0.1:9903", register=True)
    inv = session.query(PowerResInventory).filter_by(
        node_id=nid, power_dev="relay1", channel=3).one()
    inv.state = "offline"
    inv.updated_at = utcnow()
    session.commit()

    listing = powerres.list_inventory(session, nid)
    row3 = [i for i in listing if i["channel"] == 3][0]
    assert row3["online"] is False
    assert row3["disabled_reason"] == "offline"
    assert row3["channel_health"] == "hub_offline"

    with pytest.raises(DomainError) as ei:
        powerres.bind(
            session, nid, "relay1", 3, "tcp://127.0.0.1:9903",
            device_id="dev_ls")
    assert ei.value.code == "POWERRES_BIND_CHANNEL_OFFLINE"
    assert "hub 报离线" in ei.value.message
    assert ei.value.detail["last_reported_at"] is not None

    with pytest.raises(DomainError) as ei:
        powerres.channel_action(
            session, nid, "relay1", 3, "power_on", by="web:a@x")
    assert ei.value.code == "POWERRES_CHANNEL_OFFLINE"

    # sync 停更超过软阈值 → stale_unknown，不再等于离线；动作走 status 探测
    inv2 = session.query(PowerResInventory).filter_by(
        node_id=nid, power_dev="relay1", channel=3).one()
    inv2.state = "on"
    inv2.updated_at = utcnow() - timedelta(
        seconds=powerres.power_state_stale_ttl_s() + 5)
    session.commit()
    listing = powerres.list_inventory(session, nid)
    row3 = [i for i in listing if i["channel"] == 3][0]
    assert row3["online"] is True
    assert row3["disabled_reason"] is None
    assert row3["channel_health"] == "stale_unknown"
    # fast_exec：探测有回包 → 动作放行
    powerres_lease.acquire(session, nid, "relay1", 3, "web:a@x")
    out = powerres.channel_action(
        session, nid, "relay1", 3, "power_on", by="web:a@x")
    assert out["result"] == "ok"


# ---- T12: 绑定设备已删 → device_missing，可重绑 ------------------------------

def test_t12_device_missing_rebind(session, fast_exec):
    node = _add_node(session)
    nid = node["node_id"]
    _add_device(session, "dev_gone")
    _sync(session, nid)
    _bind(session, nid, "dev_gone")
    old_slot = session.query(PowerResBinding).filter_by(node_id=nid).one().slot

    # 模拟 Device 被外部硬删（绕过 binding 的 FK，制造 device_missing 状态）
    from sqlalchemy import text
    session.execute(text("PRAGMA foreign_keys=OFF"))
    session.execute(text("DELETE FROM device WHERE device_id='dev_gone'"))
    session.commit()
    session.execute(text("PRAGMA foreign_keys=ON"))

    listing = powerres.list_inventory(session, nid)
    row = listing[0]
    assert row["disabled_reason"] == "device_missing"

    with pytest.raises(DomainError) as ei:
        powerres.channel_action(
            session, nid, "relay1", 2, "power_on", by="web:a@x")
    assert ei.value.code == "POWERRES_BINDING_DEVICE_MISSING"

    # 重绑到有效设备（通道仍注册且在线）→ 允许，slot 正常分配
    _add_device(session, "dev_new")
    out = powerres.bind(
        session, nid, "relay1", 2, "tcp://127.0.0.1:9902",
        device_id="dev_new")
    assert out["binding"]["device_id"] == "dev_new"
    assert out["binding"]["slot"] == old_slot


# ---- T13: 停更不等于解注册：binding 保留；探测可达则动作可用 -------------------

def test_t13_offline_keeps_binding_recover(session, fast_exec):
    node = _add_node(session)
    nid = node["node_id"]
    _add_device(session)
    _sync(session, nid)
    _bind(session, nid, "dev_ls")
    powerres_lease.acquire(session, nid, "relay1", 2, "web:a@x")

    # sync 停更：binding 保留、enabled 不变；stale_unknown + 探测有回包 → 动作放行
    inv = session.query(PowerResInventory).filter_by(
        node_id=nid, power_dev="relay1", channel=2).one()
    inv.updated_at = utcnow() - timedelta(
        seconds=powerres.power_state_stale_ttl_s() + 5)
    session.commit()

    b = session.query(PowerResBinding).filter_by(
        node_id=nid, power_dev="relay1", channel=2).one()
    assert b.enabled is True, "停更不等于解注册，enabled 不应翻转"

    out = powerres.channel_action(
        session, nid, "relay1", 2, "power_on", by="web:a@x")
    assert out["result"] == "ok"
    # 探测成功应刷新 updated_at
    session.refresh(inv)
    assert (utcnow() - inv.updated_at).total_seconds() < 5

    # 恢复新鲜后仍可用（仍走租约：holder 本人）
    inv.updated_at = utcnow()
    session.commit()
    out = powerres.channel_action(
        session, nid, "relay1", 2, "power_on", by="web:a@x")
    assert out["result"] == "ok"


@pytest.mark.parametrize("change", ["detach", "unregister", "reregister", "endpoint", "disabled"])
def test_force_after_node_change(db, session, monkeypatch, change):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from app.domain import node_res

    node = _add_node(session)
    nid = node["node_id"]
    _add_device(session)
    _sync(session, nid)
    _bind(session, nid, "dev_ls")
    powerres_lease.acquire(session, nid, "relay1", 2, "old")
    # Strong references reproduce expire_on_commit=False identity-map reuse.
    cached_inv = session.query(PowerResInventory).one()
    cached_binding = session.query(PowerResBinding).one()
    session.commit()
    new = "tcp://127.0.0.1:9903"
    targets = []
    monkeypatch.setattr(serial_tcp, "execute_steps",
                        lambda target, *a, **kw: targets.append(target) or _ok_result())
    barrier = Barrier(2, timeout=5)
    lock = powerres_lease._lock_node

    waited = False

    def wait_for_writer(s, *args, **kwargs):
        nonlocal waited
        if s is session and not waited:
            waited = True
            # Finish the reader's node lookup before the writer takes SQLite's
            # write lock. Then race admission against the locked transaction.
            barrier.wait()
            barrier.wait()
        return lock(s, *args, **kwargs)

    def update():
        with db.session() as writer:
            barrier.wait()
            # Hold both locks before the reader enters admission. Its cached rows
            # predate this transaction, even if the SELECT has to wait.
            if change == "reregister":
                _sync(writer, nid, register=False)
            lock(writer, nid)
            barrier.wait()
            if change == "detach":
                node_res.detach(writer, node["node_token"], kind="powercom",
                                key="relay1:CH2", reason="local")
            elif change == "disabled":
                writer.query(PowerResBinding).one().enabled = False
            elif change == "unregister":
                _sync(writer, nid, register=False)
            else:
                _sync(writer, nid, endpoint=new)
            writer.commit()

    monkeypatch.setattr(powerres_lease, "_lock_node", wait_for_writer)
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(update)
        try:
            powerres.channel_action(session, nid, "relay1", 2, "power_on",
                                    by="admin", force=True, reason="test")
        except DomainError as exc:
            assert exc.code == {"detach": "resource_detached", "unregister": "POWERRES_UNREGISTERED",
                                "disabled": "POWER_DISABLED"}[change]
            session.rollback()
        future.result(timeout=5)
    assert waited
    assert cached_inv.registered == (change != "unregister")
    assert cached_binding.enabled == (change not in ("disabled", "unregister"))
    active = session.query(PowerResLease).filter_by(state="active").one_or_none()
    if change in ("endpoint", "reregister"):
        assert targets == [("tcp", new)]
        assert active.holder == "admin"
    else:
        assert not targets
        assert (active.holder if active else None) == ("old" if change == "disabled" else None)
        assert not _audit_actions(session, "powerres_force_action")


def test_disabled_stale_channel_skips_probe(session, monkeypatch):
    nid = _add_node(session)["node_id"]
    _add_device(session)
    _sync(session, nid)
    _bind(session, nid, "dev_ls")
    inv = session.query(PowerResInventory).one()
    inv.updated_at = utcnow() - timedelta(days=1)
    session.query(PowerResBinding).one().enabled = False
    session.commit()
    assert powerres.channel_health(inv) == "stale_unknown"

    def unexpected_io(*args, **kwargs):
        pytest.fail("disabled channel received I/O")

    monkeypatch.setattr(powerres, "_probe_channel_status", unexpected_io)
    monkeypatch.setattr(serial_tcp, "execute_steps", unexpected_io)
    with pytest.raises(DomainError) as exc:
        powerres.channel_action(session, nid, "relay1", 2, "power_on",
                                by="admin", force=True, reason="test")
    assert exc.value.code == "POWER_DISABLED"
