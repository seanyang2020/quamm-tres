"""PowerRes 独立资源域：inventory sync / bind / unbind / capabilities 接线。"""
from __future__ import annotations

import time
from datetime import timedelta

import pytest

from app.constants import DeviceStatus, HealthLevel
from app.domain import capabilities as cap_svc
from app.domain import powerres, powerres_lease
from app.domain import serial as serial_svc
from app.domain import wirelog
from app.domain.catalog import DomainError
from app.migrations import migrate, migrate_serial_action_hex_steps
from app import serial_tcp
from app import web_auth
from app.models import (
    AuditEvent,
    Credential,
    Device,
    DeviceSerialPort,
    PowerResBinding,
    PowerResInventory,
    Principal,
    SerialAction,
)
from app.utils import utcnow


@pytest.fixture
def session(db):
    s = db.session()
    migrate(s)
    yield s
    s.close()


def _add_device(session, device_id: str = "dev_pwr") -> Device:
    now = utcnow()
    d = Device(
        device_id=device_id,
        display_name=device_id,
        model_class=None,
        status=DeviceStatus.AVAILABLE,
        health_level=HealthLevel.L3,
        owner="t",
        source="mock",
        ip="10.0.0.50",
        adb_port=5555,
        created_at=now,
        last_seen_at=now,
    )
    session.add(d)
    session.flush()
    return d


def _add_node(session, name: str = "pwr-n"):
    return wirelog.provision_host(session, display_name=name, operator="t")


def _fill_slots(session, device_id: str, n: int = 16, role: str = "log") -> None:
    now = utcnow()
    for slot in range(1, n + 1):
        session.add(DeviceSerialPort(
            device_id=device_id,
            slot=slot,
            role=role,
            transport="tcp",
            endpoint=f"tcp://127.0.0.1:{9000 + slot}",
            enabled=True,
            created_at=now,
        ))
    session.flush()




def _seed(session, nid, ch=2, endpoint="tcp://127.0.0.1:9262", power_dev="relay1"):
    """0.54.42b：绑定前置校验要求「已注册且在线」的 inventory 行；先 sync 一条。"""
    powerres.sync_inventory(session, nid, [{
        "id": power_dev,
        "name": "BULL",
        "com": "COM24",
        "channels": [
            {"ch": ch, "endpoint": endpoint, "state": "on", "register": True},
        ],
    }])
    session.commit()


# ---- 1) sync_inventory 幂等 + 设备消失清理 --------------------------------

def test_sync_inventory_idempotent_and_prune(session):
    node = _add_node(session)
    nid = node["node_id"]

    devices = [{
        "id": "relay1",
        "name": "BULL-GN315",
        "com": "COM24",
        "channels": [
            {"ch": 2, "endpoint": "tcp://127.0.0.1:9262", "state": "on"},
            {"ch": 3, "endpoint": "tcp://127.0.0.1:9263", "state": "off"},
        ],
    }]
    r1 = powerres.sync_inventory(session, nid, devices)
    assert r1["upserted"] == 2
    assert r1["removed"] == 0
    assert len(r1["inventory"]) == 2

    # 幂等再 sync 同样 payload
    r2 = powerres.sync_inventory(session, nid, devices)
    assert r2["upserted"] == 2
    assert r2["removed"] == 0
    rows = session.query(PowerResInventory).filter_by(node_id=nid).all()
    assert len(rows) == 2

    # 设备/通道消失 → 清理
    slim = [{
        "id": "relay1",
        "name": "BULL-GN315",
        "com": "COM24",
        "channels": [
            {"ch": 2, "endpoint": "tcp://127.0.0.1:9262", "state": "on"},
        ],
    }]
    r3 = powerres.sync_inventory(session, nid, slim)
    assert r3["removed"] == 1
    assert len(r3["inventory"]) == 1
    assert r3["inventory"][0]["channel"] == 2

    # 整设备消失
    r4 = powerres.sync_inventory(session, nid, [])
    assert r4["removed"] == 1
    assert r4["inventory"] == []


# ---- 2) bind 成功建立 power 端口 ------------------------------------------

def test_bind_creates_power_port(session):
    node = _add_node(session)
    dev = _add_device(session, "dev_bind")
    session.commit()

    ep = "tcp://127.0.0.1:9262"
    _seed(session, node["node_id"], ch=2, endpoint=ep)
    result = powerres.bind(
        session,
        node["node_id"],
        "relay1",
        2,
        ep,
        device_id=dev.device_id,
        label="relay1 CH2",
    )
    port_info = result["port"]
    assert port_info["role"] == "power"
    assert port_info["enabled"] is True
    assert port_info["endpoint"] == ep
    assert 1 <= port_info["slot"] <= 16

    port = (
        session.query(DeviceSerialPort)
        .filter_by(device_id=dev.device_id, slot=port_info["slot"])
        .one()
    )
    assert port.role == "power"
    assert port.transport == "tcp"
    assert port.channel == "ch2"
    assert bool(port.enabled) is True

    # 不与既有非 power 端口冲突：先占 slot1
    session2_node = _add_node(session, "pwr-n2")
    dev2 = _add_device(session, "dev_bind2")
    session.add(DeviceSerialPort(
        device_id=dev2.device_id,
        slot=1,
        role="log",
        transport="tcp",
        endpoint="tcp://127.0.0.1:9101",
        enabled=True,
        created_at=utcnow(),
    ))
    session.commit()
    _seed(session, session2_node["node_id"], ch=3, endpoint="tcp://127.0.0.1:9263")
    r2 = powerres.bind(
        session,
        session2_node["node_id"],
        "relay1",
        3,
        "tcp://127.0.0.1:9263",
        device_id=dev2.device_id,
        slot=1,  # 已被 log 占用 → 应跳过改用其他 slot
    )
    assert r2["port"]["slot"] != 1
    log_port = (
        session.query(DeviceSerialPort)
        .filter_by(device_id=dev2.device_id, slot=1)
        .one()
    )
    assert log_port.role == "log"


# ---- 3) 重复 bind 复用 slot、不产生重复行 ---------------------------------

def test_rebind_reuses_slot(session):
    node = _add_node(session)
    dev = _add_device(session, "dev_re")
    session.commit()
    nid = node["node_id"]

    _seed(session, nid, ch=2, endpoint="tcp://127.0.0.1:9262")
    r1 = powerres.bind(
        session, nid, "relay1", 2, "tcp://127.0.0.1:9262",
        device_id=dev.device_id,
    )
    slot1 = r1["port"]["slot"]
    binding_id = r1["binding"]["id"]

    r2 = powerres.bind(
        session, nid, "relay1", 2, "tcp://127.0.0.1:9262",
        device_id=dev.device_id,
        label="updated",
    )
    assert r2["port"]["slot"] == slot1
    assert r2["binding"]["id"] == binding_id
    assert r2["binding"]["label"] == "updated"

    cnt = (
        session.query(PowerResBinding)
        .filter_by(node_id=nid, power_dev="relay1", channel=2)
        .count()
    )
    assert cnt == 1
    ports = (
        session.query(DeviceSerialPort)
        .filter_by(device_id=dev.device_id, role="power")
        .all()
    )
    assert len(ports) == 1


# ---- 4) unbind：端口 enabled=0、binding 删除 -------------------------------

def test_unbind_disables_port_deletes_binding(session):
    node = _add_node(session)
    dev = _add_device(session, "dev_ub")
    session.commit()
    nid = node["node_id"]

    _seed(session, nid, ch=2, endpoint="tcp://127.0.0.1:9262")
    r = powerres.bind(
        session, nid, "relay1", 2, "tcp://127.0.0.1:9262",
        device_id=dev.device_id,
    )
    slot = r["port"]["slot"]

    out = powerres.unbind(session, nid, "relay1", 2)
    assert out["port"]["enabled"] is False

    assert (
        session.query(PowerResBinding)
        .filter_by(node_id=nid, power_dev="relay1", channel=2)
        .count()
    ) == 0
    port = (
        session.query(DeviceSerialPort)
        .filter_by(device_id=dev.device_id, slot=slot)
        .one()
    )
    assert bool(port.enabled) is False
    assert port.role == "power"  # 行保留


# ---- 5) slot 用尽：报错且不覆盖既有 role ----------------------------------

def test_bind_no_free_slot_does_not_overwrite(session):
    node = _add_node(session)
    dev = _add_device(session, "dev_full")
    _fill_slots(session, dev.device_id, n=16, role="log")
    session.commit()

    _seed(session, node["node_id"], ch=2, endpoint="tcp://127.0.0.1:9262")
    before = {
        (p.slot, p.role, p.endpoint)
        for p in session.query(DeviceSerialPort).filter_by(device_id=dev.device_id).all()
    }
    with pytest.raises(DomainError) as ei:
        powerres.bind(
            session,
            node["node_id"],
            "relay1",
            2,
            "tcp://127.0.0.1:9262",
            device_id=dev.device_id,
        )
    assert ei.value.code == "POWERRES_NO_SLOT"
    assert "32 通道" in ei.value.message and "16" in ei.value.message

    after = {
        (p.slot, p.role, p.endpoint)
        for p in session.query(DeviceSerialPort).filter_by(device_id=dev.device_id).all()
    }
    assert before == after
    assert session.query(PowerResBinding).count() == 0


# ---- 6) bind 后 capabilities power 不再 NO_BINDING ------------------------

def test_bind_clears_capabilities_no_binding(session):
    node = _add_node(session)
    dev = _add_device(session, "dev_cap")
    session.commit()

    ep = "tcp://127.0.0.1:9262"
    _seed(session, node["node_id"], ch=2, endpoint=ep)
    powerres.bind(
        session,
        node["node_id"],
        "relay1",
        2,
        ep,
        device_id=dev.device_id,
    )

    snap = cap_svc.build_snapshot(session, dev.device_id)
    power_items = [i for i in snap["items"] if i["kind"] == "power"]
    assert len(power_items) == 1
    power = power_items[0]
    assert "NO_BINDING" not in power["status_reasons"]
    assert power["binding"] is not None
    assert power["binding"].get("source") == "powerres"
    # 仅 provision 尚无节点心跳，绑定本身不足以确认可控。
    assert power["status"] == snap["summary"]["power"] == "unavailable"
    from app.models import WireLogNode
    hub = session.get(WireLogNode, node["node_id"])
    hub.status, hub.last_heartbeat_at = "online", utcnow()
    session.commit()
    assert cap_svc.build_snapshot(session, dev.device_id)["summary"]["power"] == "available"
    # 0.54.48：顶层透出 channel/power_dev，label = "{power_dev} CH{n}"
    assert power["channel"] == 2
    assert power["power_dev"] == "relay1"
    assert power["label"] == "relay1 CH2"
    assert power["binding"].get("channel") == 2
    assert power["binding"].get("power_dev") == "relay1"
    pub = cap_svc._public_item(power)
    assert pub.get("channel") == 2 and pub.get("power_dev") == "relay1"


def test_bind_rejects_empty_endpoint(session):
    node = _add_node(session)
    dev = _add_device(session, "dev_bad_ep")
    session.commit()
    _seed(session, node["node_id"], ch=2, endpoint="tcp://127.0.0.1:9262")
    with pytest.raises(DomainError) as ei:
        powerres.bind(
            session,
            node["node_id"],
            "relay1",
            2,
            "",
            device_id=dev.device_id,
        )
    assert ei.value.code == "POWERRES_BAD_ENDPOINT"


# ---- 7) overview：只含有 inventory 或绑定的节点 ----------------------------

def test_overview_only_nodes_with_power(session):
    n1 = _add_node(session, "pwr-has")
    n2 = _add_node(session, "pwr-empty")
    n3 = _add_node(session, "pwr-bound-only")
    session.commit()

    powerres.sync_inventory(session, n1["node_id"], [{
        "id": "relay1",
        "name": "BULL",
        "com": "COM24",
        "channels": [
            {"ch": 1, "endpoint": "tcp://127.0.0.1:9201"},
            {"ch": 2, "endpoint": "tcp://127.0.0.1:9202"},
        ],
    }])

    # n3：绑定 +（0.54.42b 起 bind 需先 sync）inventory，也应出现在 overview
    dev = _add_device(session, "dev_ov")
    session.commit()
    _seed(session, n3["node_id"], ch=1, endpoint="tcp://127.0.0.1:9301", power_dev="relayX")
    powerres.bind(
        session, n3["node_id"], "relayX", 1, "tcp://127.0.0.1:9301",
        device_id=dev.device_id,
    )

    ov = powerres.overview(session)
    assert ov["ok"] is True
    ids = {n["node_id"] for n in ov["nodes"]}
    assert n1["node_id"] in ids
    assert n3["node_id"] in ids
    assert n2["node_id"] not in ids  # 无 power 资源、无绑定

    row1 = next(n for n in ov["nodes"] if n["node_id"] == n1["node_id"])
    assert row1["devices"] == 1
    assert row1["channels"] == 2
    assert row1["bound"] == 0
    assert row1["display_name"]

    row3 = next(n for n in ov["nodes"] if n["node_id"] == n3["node_id"])
    assert row3["bound"] == 1
    # 0.54.42b：bind 需先 sync，n3 也带 1 条 inventory（仅绑定无 inventory 已不可能）


# ---- 8) 手工 upsert：幂等 + 返回完整 inventory -----------------------------

def test_manual_upsert_inventory_idempotent(session):
    node = _add_node(session, "pwr-man")
    session.commit()
    nid = node["node_id"]

    r1 = powerres.upsert_inventory_item(
        session, nid, "relayM", 3,
        name="手工继电器",
        com="COM99",
        endpoint="tcp://10.0.0.1:9403",
        state="off",
    )
    assert len(r1) == 1
    assert r1[0]["power_dev"] == "relayM"
    assert r1[0]["channel"] == 3
    assert r1[0]["endpoint"] == "tcp://10.0.0.1:9403"
    assert r1[0]["name"] == "手工继电器"
    assert r1[0]["bound"] is False

    r2 = powerres.upsert_inventory_item(
        session, nid, "relayM", 3,
        name="改名",
        com="COM99",
        endpoint="tcp://10.0.0.1:9403",
        state="on",
    )
    assert len(r2) == 1
    assert r2[0]["name"] == "改名"
    assert r2[0]["state"] == "on"
    cnt = (
        session.query(PowerResInventory)
        .filter_by(node_id=nid, power_dev="relayM", channel=3)
        .count()
    )
    assert cnt == 1

    # overview 能看到该节点
    ov = powerres.overview(session)
    assert any(n["node_id"] == nid for n in ov["nodes"])


# ---- 9) 手工 upsert 校验 + DELETE ----------------------------------------

def test_manual_upsert_validation_and_delete(session):
    node = _add_node(session, "pwr-del")
    session.commit()
    nid = node["node_id"]

    with pytest.raises(DomainError) as ei:
        powerres.upsert_inventory_item(session, nid, "", 1, endpoint="tcp://127.0.0.1:1")
    assert ei.value.code == "POWERRES_BAD_PAYLOAD"

    with pytest.raises(DomainError) as ei2:
        powerres.upsert_inventory_item(
            session, nid, "relayBad", "x",
            endpoint="tcp://127.0.0.1:1",
        )
    assert ei2.value.code == "POWERRES_BAD_PAYLOAD"

    with pytest.raises(DomainError) as ei3:
        powerres.upsert_inventory_item(
            session, nid, "relayBad", 1,
            endpoint="not-an-endpoint",
        )
    assert ei3.value.code == "POWERRES_BAD_ENDPOINT"

    powerres.upsert_inventory_item(
        session, nid, "relayD", 5,
        endpoint="tcp://127.0.0.1:9505",
    )
    out = powerres.delete_inventory_item(session, nid, "relayD", 5)
    assert out["ok"] is True
    assert out["inventory"] == []
    assert (
        session.query(PowerResInventory)
        .filter_by(node_id=nid, power_dev="relayD", channel=5)
        .count()
    ) == 0

    with pytest.raises(DomainError) as ei4:
        powerres.delete_inventory_item(session, nid, "relayD", 5)
    assert ei4.value.code == "NOT_FOUND"


# ---- PT3a: steps data/encoding + hex 兼容 + power_cycle + 迁移 ---------------

def test_bind_default_actions_use_data_encoding(session):
    """bind 后默认 power_on/off steps 为 data+encoding；power_cycle 空 steps。"""
    node = _add_node(session, "pwr-steps")
    dev = _add_device(session, "dev_steps")
    session.commit()

    _seed(session, node["node_id"], ch=1, endpoint="tcp://127.0.0.1:9261")
    r = powerres.bind(
        session, node["node_id"], "relay1", 1, "tcp://127.0.0.1:9261",
        device_id=dev.device_id,
    )
    port = (
        session.query(DeviceSerialPort)
        .filter_by(device_id=dev.device_id, slot=r["port"]["slot"])
        .one()
    )
    acts = {
        a.action_key: a
        for a in session.query(SerialAction).filter_by(port_id=port.id).all()
    }
    assert "power_on" in acts and "power_off" in acts and "power_cycle" in acts
    for key in ("power_on", "power_off"):
        steps = acts[key].steps
        assert isinstance(steps, list) and len(steps) == 1
        assert "data" in steps[0]
        assert steps[0].get("encoding") == "hex"
        assert "hex" not in steps[0]
        # 继电器帧：A0 | ch | op | checksum
        assert str(steps[0]["data"]).upper().startswith("A001")
    assert acts["power_cycle"].steps == [] or acts["power_cycle"].steps is None


def test_legacy_hex_steps_still_execute(session, monkeypatch):
    """旧 {"hex":...} 动作经 normalize 兼容后仍可执行；发出的字节与 hex 一致。"""
    node = _add_node(session, "pwr-legacy")
    dev = _add_device(session, "dev_legacy")
    session.commit()
    _seed(session, node["node_id"], ch=2, endpoint="tcp://127.0.0.1:9262")
    r = powerres.bind(
        session, node["node_id"], "relay1", 2, "tcp://127.0.0.1:9262",
        device_id=dev.device_id,
    )
    port = (
        session.query(DeviceSerialPort)
        .filter_by(device_id=dev.device_id, slot=r["port"]["slot"])
        .one()
    )
    on_act = (
        session.query(SerialAction)
        .filter_by(port_id=port.id, action_key="power_on")
        .one()
    )
    legacy_hex = "A00201A3"
    on_act.steps = [{"hex": legacy_hex}]
    session.commit()

    # 直接校验 normalize 兼容
    norm = serial_tcp.normalize_steps([{"hex": legacy_hex}])
    assert norm[0]["data"] == legacy_hex
    assert norm[0]["encoding"] == "hex"
    expected_bytes = serial_tcp.encode_data(legacy_hex, "hex")

    captured: list[bytes] = []

    def fake_execute(target, steps, **kwargs):
        normed = serial_tcp.normalize_steps(steps)
        for st in normed:
            enc = st["encoding"] or kwargs.get("default_encoding") or "hex"
            captured.append(serial_tcp.encode_data(st["data"], enc))
        return serial_tcp.ActionResult(
            ok=True,
            transport="tcp",
            target=str(target),
            steps=[],
            response_tail="",
            duration_ms=1,
        )

    monkeypatch.setattr(serial_tcp, "execute_steps", fake_execute)
    monkeypatch.setattr(serial_tcp, "acquire_wait", lambda *a, **k: None)
    monkeypatch.setattr(serial_tcp, "release", lambda *a, **k: None)

    out = serial_svc.run_action(
        session, dev.device_id, "power_on", by="test:legacy",
    )
    assert out["result"] == "ok"
    assert captured == [expected_bytes]


def test_power_cycle_hold_ms_trail(session, monkeypatch):
    """power_cycle：off → hold(hold_ms) → on；on 失败带 phase=power_on。"""
    node = _add_node(session, "pwr-cycle")
    dev = _add_device(session, "dev_cycle")
    session.commit()
    _seed(session, node["node_id"], ch=1, endpoint="tcp://127.0.0.1:9271")
    powerres.bind(
        session, node["node_id"], "relay1", 1, "tcp://127.0.0.1:9271",
        device_id=dev.device_id,
    )

    trail: list[str] = []
    sleep_ms: list[int] = []
    call_n = {"n": 0}

    def fake_execute(target, steps, **kwargs):
        call_n["n"] += 1
        phase = "power_off" if call_n["n"] == 1 else "power_on"
        trail.append(phase)
        # 第二次（on）失败
        ok = call_n["n"] == 1
        return serial_tcp.ActionResult(
            ok=ok,
            transport="tcp",
            target=str(target),
            steps=[],
            response_tail="",
            duration_ms=1,
            error=None if ok else "on boom",
            error_code=None if ok else "SERIAL_IO",
        )

    def fake_sleep(sec):
        sleep_ms.append(int(round(sec * 1000)))
        trail.append(f"hold:{sleep_ms[-1]}")

    monkeypatch.setattr(serial_tcp, "execute_steps", fake_execute)
    monkeypatch.setattr(serial_tcp, "acquire_wait", lambda *a, **k: None)
    monkeypatch.setattr(serial_tcp, "release", lambda *a, **k: None)
    monkeypatch.setattr(serial_svc.time, "sleep", fake_sleep)

    out = serial_svc.run_action(
        session, dev.device_id, "power_cycle", by="test:cycle",
        hold_ms=1500, confirm=True,
    )
    assert out["result"] == "fail"
    assert out["phase"] == "power_on"
    assert out.get("hold_ms") == 1500
    assert trail == ["power_off", "hold:1500", "power_on"]

    # 成功轨迹：再跑一次全成功
    trail.clear()
    sleep_ms.clear()
    call_n["n"] = 0

    def fake_ok(target, steps, **kwargs):
        call_n["n"] += 1
        trail.append("power_off" if call_n["n"] == 1 else "power_on")
        return serial_tcp.ActionResult(
            ok=True, transport="tcp", target=str(target),
            steps=[], response_tail="", duration_ms=1,
        )

    monkeypatch.setattr(serial_tcp, "execute_steps", fake_ok)
    out2 = serial_svc.run_action(
        session, dev.device_id, "power_cycle", by="test:cycle",
        hold_ms=500, confirm=True,
    )
    assert out2["result"] == "ok"
    assert out2.get("hold_ms") == 500
    assert trail == ["power_off", "hold:500", "power_on"]


def test_migrate_serial_action_hex_steps_idempotent(session):
    """轻量迁移：hex→data 幂等；不在 migrate() 自动跑。"""
    node = _add_node(session, "pwr-mig")
    dev = _add_device(session, "dev_mig")
    session.commit()
    _seed(session, node["node_id"], ch=3, endpoint="tcp://127.0.0.1:9283")
    r = powerres.bind(
        session, node["node_id"], "relay1", 3, "tcp://127.0.0.1:9283",
        device_id=dev.device_id,
    )
    port = (
        session.query(DeviceSerialPort)
        .filter_by(device_id=dev.device_id, slot=r["port"]["slot"])
        .one()
    )
    off = (
        session.query(SerialAction)
        .filter_by(port_id=port.id, action_key="power_off")
        .one()
    )
    off.steps = [{"hex": "A00300A3", "delay_ms": 10}]
    # 并存：以 data 为准
    on = (
        session.query(SerialAction)
        .filter_by(port_id=port.id, action_key="power_on")
        .one()
    )
    on.steps = [{"data": "A00301A4", "hex": "DEAD", "encoding": "hex"}]
    session.commit()

    r1 = migrate_serial_action_hex_steps(session)
    assert r1["ok"] is True
    assert r1["rewritten"] >= 2

    session.refresh(off)
    session.refresh(on)
    assert off.steps[0]["data"] == "A00300A3"
    assert off.steps[0]["encoding"] == "hex"
    assert "hex" not in off.steps[0]
    assert off.steps[0].get("delay_ms") == 10
    assert on.steps[0]["data"] == "A00301A4"
    assert "hex" not in on.steps[0]

    r2 = migrate_serial_action_hex_steps(session)
    assert r2["rewritten"] == 0
    assert r2["unchanged"] == r2["scanned"]


def test_normalize_steps_hex_compat_both_fields(session):
    """hex 与 data 并存时以 data 为准。"""
    out = serial_tcp.normalize_steps([
        {"data": "AABB", "hex": "FFFF", "encoding": "hex"},
    ])
    assert out[0]["data"] == "AABB"
    assert out[0]["encoding"] == "hex"


# ---- PT5a: location/driver 补全 + 权限收紧 -----------------------------------

def _api_client(db):
    s = db.session()
    try:
        migrate(s)
    finally:
        s.close()
    from starlette.testclient import TestClient
    from app.main import app
    return TestClient(app)


def _cookie(db, admin: bool):
    s = db.session()
    try:
        if admin:
            cred = s.query(Credential).filter_by(role="admin").first()
            if cred is None:
                cred = s.query(Credential).first()
                assert cred is not None
                p = s.get(Principal, cred.principal_id)
                p.is_admin = True
                cred.role = "admin"
                s.commit()
        else:
            cred = s.query(Credential).filter_by(role="user").first()
            if cred is None:
                cred = s.query(Credential).first()
                assert cred is not None
                p = s.get(Principal, cred.principal_id)
                p.is_admin = False
                cred.role = "user"
                s.commit()
        return {web_auth.SESSION_COOKIE: web_auth.make_session(cred.id)}
    finally:
        s.close()


def test_pt5a_sync_with_location_driver(session):
    """sync 带/不带 location+driver 均落库；旧 hub 不传不影响。"""
    node = _add_node(session, "pwr-loc")
    nid = node["node_id"]
    r1 = powerres.sync_inventory(session, nid, [{
        "id": "relayL",
        "name": "BULL-GN315",
        "com": "COM29",
        "location": "三楼实验室 A 台",
        "driver": "bull-gn315",
        "channels": [{"ch": 1, "endpoint": "tcp://127.0.0.1:9601"}],
    }])
    assert r1["upserted"] == 1
    row = r1["inventory"][0]
    assert row["location"] == "三楼实验室 A 台"
    assert row["driver"] == "bull-gn315"

    # 幂等：同 payload 再 sync
    r2 = powerres.sync_inventory(session, nid, [{
        "id": "relayL",
        "location": "三楼实验室 A 台",
        "driver": "bull-gn315",
        "channels": [{"ch": 1, "endpoint": "tcp://127.0.0.1:9601"}],
    }])
    assert r2["upserted"] == 1 and r2["removed"] == 0

    # 不带 location/driver 的旧 hub → None
    r3 = powerres.sync_inventory(session, nid, [{
        "id": "relayL",
        "channels": [{"ch": 2, "endpoint": "tcp://127.0.0.1:9602"}],
    }])
    assert r3["inventory"][0]["location"] is None
    assert r3["inventory"][0]["driver"] is None


def test_pt5a_sync_overlong_payload_rejected(session):
    """location/driver 超长 → POWERRES_BAD_PAYLOAD（不静默截断）。"""
    node = _add_node(session, "pwr-long")
    nid = node["node_id"]
    with pytest.raises(DomainError) as ei:
        powerres.sync_inventory(session, nid, [{
            "id": "relayLong",
            "location": "x" * 65,
            "channels": [{"ch": 1, "endpoint": "tcp://127.0.0.1:9601"}],
        }])
    assert ei.value.code == "POWERRES_BAD_PAYLOAD"
    with pytest.raises(DomainError) as ei2:
        powerres.sync_inventory(session, nid, [{
            "id": "relayLong",
            "driver": "y" * 33,
            "channels": [{"ch": 1, "endpoint": "tcp://127.0.0.1:9601"}],
        }])
    assert ei2.value.code == "POWERRES_BAD_PAYLOAD"
    with pytest.raises(DomainError) as ei3:
        powerres.upsert_inventory_item(
            session, nid, "relayLong", 1,
            endpoint="tcp://127.0.0.1:9601",
            location="z" * 65,
        )
    assert ei3.value.code == "POWERRES_BAD_PAYLOAD"


def test_pt5a_bind_and_bindings_carry_location_driver(session):
    """bind 返回与 bindings 行带 location/driver（从 inventory 取）。"""
    node = _add_node(session, "pwr-bmeta")
    nid = node["node_id"]
    dev = _add_device(session, "dev_meta")
    session.commit()
    powerres.sync_inventory(session, nid, [{
        "id": "relayB",
        "location": "二楼机柜",
        "driver": "bull-gn315",
        "channels": [{"ch": 3, "endpoint": "tcp://127.0.0.1:9603"}],
    }])
    r = powerres.bind(
        session, nid, "relayB", 3, "tcp://127.0.0.1:9603",
        device_id=dev.device_id,
    )
    assert r["binding"]["location"] == "二楼机柜"
    assert r["binding"]["driver"] == "bull-gn315"
    bl = powerres.list_bindings(session, nid)
    assert bl[0]["location"] == "二楼机柜"
    assert bl[0]["driver"] == "bull-gn315"


def test_pt5a_api_write_requires_admin(session, db):
    """bind/unbind/inventory 写：非 admin 403，admin 正常；GET 类非 admin 200。"""
    from app import web_auth
    from app.models import Credential, Principal

    node = _add_node(session, "pwr-api")
    nid = node["node_id"]
    dev = _add_device(session, "dev_api")
    session.commit()

    user_cookie = _cookie(db, admin=False)
    admin_cookie = _cookie(db, admin=True)
    client = _api_client(db)

    # 非 admin → 403
    for method, url, kw in (
        ("post", "/api/powerres/bind", {"json": {
            "node_id": nid, "power_dev": "relayA", "channel": 1,
            "endpoint": "tcp://127.0.0.1:9701", "device_id": dev.device_id,
        }}),
        ("post", "/api/powerres/unbind", {"json": {
            "node_id": nid, "power_dev": "relayA", "channel": 1,
        }}),
        ("post", "/api/powerres/inventory", {"json": {
            "node_id": nid, "power_dev": "relayA", "channel": 1,
            "endpoint": "tcp://127.0.0.1:9701",
        }}),
        ("delete", "/api/powerres/inventory", {"params": {
            "node_id": nid, "power_dev": "relayA", "channel": 1,
        }}),
    ):
        r = getattr(client, method)(url, cookies=user_cookie, **kw)
        assert r.status_code == 403, (method, url, r.status_code, r.text)

    # 读接口非 admin 200
    r = client.get("/api/powerres/overview", cookies=user_cookie)
    assert r.status_code == 200
    r = client.get("/api/powerres/inventory", params={"node_id": nid},
                   cookies=user_cookie)
    assert r.status_code == 200

    # admin 正常 bind（带 location/driver）
    r = client.post("/api/powerres/inventory", cookies=admin_cookie, json={
        "node_id": nid, "power_dev": "relayA", "channel": 1,
        "endpoint": "tcp://127.0.0.1:9701",
        "location": "A 台", "driver": "bull-gn315",
    })
    assert r.status_code == 200, r.text
    assert r.json()[0]["location"] == "A 台"
    r = client.post("/api/powerres/bind", cookies=admin_cookie, json={
        "node_id": nid, "power_dev": "relayA", "channel": 1,
        "endpoint": "tcp://127.0.0.1:9701", "device_id": dev.device_id,
    })
    assert r.status_code == 200, r.text
    assert r.json()["binding"]["location"] == "A 台"
    # admin unbind 清理
    r = client.post("/api/powerres/unbind", cookies=admin_cookie, json={
        "node_id": nid, "power_dev": "relayA", "channel": 1,
    })
    assert r.status_code == 200, r.text


# ---- PT8-tres: restart_hold_ms sync / 读接口 --------------------------------

def test_pt8_sync_restart_hold_ms(session):
    """sync 写入 restart_hold_ms；非法值置空；读接口带出该字段。"""
    node = _add_node(session, "pwr-hold-sync")
    nid = node["node_id"]

    r1 = powerres.sync_inventory(session, nid, [{
        "id": "relayH",
        "name": "BULL-GN315",
        "com": "COM30",
        "channels": [
            {"ch": 1, "endpoint": "tcp://127.0.0.1:9611", "state": "on",
             "restart_hold_ms": 1200},
            {"ch": 2, "endpoint": "tcp://127.0.0.1:9612", "state": "off",
             "restart_hold_ms": 0},
        ],
    }])
    assert r1["upserted"] == 2
    by_ch = {row["channel"]: row for row in r1["inventory"]}
    assert by_ch[1]["restart_hold_ms"] == 1200
    assert by_ch[2]["restart_hold_ms"] == 0

    # 非法值 → NULL
    r2 = powerres.sync_inventory(session, nid, [{
        "id": "relayH",
        "channels": [
            {"ch": 1, "endpoint": "tcp://127.0.0.1:9611",
             "restart_hold_ms": -1},
            {"ch": 2, "endpoint": "tcp://127.0.0.1:9612",
             "restart_hold_ms": "bad"},
            {"ch": 3, "endpoint": "tcp://127.0.0.1:9613"},
        ],
    }])
    by_ch = {row["channel"]: row for row in r2["inventory"]}
    assert by_ch[1]["restart_hold_ms"] is None
    assert by_ch[2]["restart_hold_ms"] is None
    assert by_ch[3]["restart_hold_ms"] is None

    # list_inventory 读接口同样带字段
    listed = powerres.list_inventory(session, nid)
    assert all("restart_hold_ms" in row for row in listed)

    # 手工登记不带该字段 → NULL（非注册通道）
    powerres.upsert_inventory_item(
        session, nid, "relayManual", 1,
        endpoint="tcp://127.0.0.1:9619", state="on",
    )
    manual = [
        r for r in powerres.list_inventory(session, nid)
        if r["power_dev"] == "relayManual"
    ][0]
    assert manual["restart_hold_ms"] is None


# ---- 0.54.44：增量协议 / change_log / changes / 能力位 / 状态来源 -------------

def _ok_action_result(response_tail: str = ""):
    return serial_tcp.ActionResult(
        ok=True, transport="tcp", target="tcp://x",
        steps=[], response_tail=response_tail, duration_ms=1,
    )


def test_05444_delta_does_not_prune_and_removed_explicit(session):
    from app.models import PowerResChangeLog

    node = _add_node(session, "pwr-delta")
    nid = node["node_id"]
    powerres.sync_inventory(session, nid, [{
        "id": "relay1", "driver": "relay4",
        "channels": [
            {"ch": 1, "endpoint": "tcp://127.0.0.1:9901", "state": "on"},
            {"ch": 2, "endpoint": "tcp://127.0.0.1:9902", "state": "off"},
        ],
    }])

    # delta 只带 ch1 变更：不删 ch2（P0-2）
    r = powerres.sync_inventory(session, nid, [{
        "id": "relay1",
        "channels": [{"ch": 1, "endpoint": "tcp://127.0.0.1:9901", "state": "off"}],
    }], mode="delta")
    assert r["removed"] == 0
    assert sorted(x["channel"] for x in powerres.list_inventory(session, nid)) == [1, 2]

    # 显式 removed[] 删 ch2；重复删幂等（不产生额外删除）
    r2 = powerres.sync_inventory(session, nid, [], mode="delta",
                                 removed=[{"node_id": nid, "power_dev": "relay1", "channel": 2}])
    assert r2["removed"] == 1
    assert sorted(x["channel"] for x in powerres.list_inventory(session, nid)) == [1]
    assert session.query(PowerResChangeLog).filter_by(
        node_id=nid, power_dev="relay1", channel=2, op="remove").count() == 1
    r3 = powerres.sync_inventory(session, nid, [], mode="delta",
                                 removed=[{"node_id": nid, "power_dev": "relay1", "channel": 2}])
    assert r3["removed"] == 0


def test_05444_sync_capability_and_node_cap(session):
    node = _add_node(session, "pwr-cap")
    nid = node["node_id"]
    r = powerres.sync_inventory(session, nid, [], incremental_declared=True)
    assert r["incremental"] is True
    assert r["incremental_declared"] is True
    assert powerres._get_node_cap(session, nid) is True

    # 老 hub（不传声明）不动历史记录
    r2 = powerres.sync_inventory(session, nid, [])
    assert r2["incremental"] is True
    assert r2["incremental_declared"] is True


def test_05444_inventory_returns_rev_and_state_fields(session):
    node = _add_node(session, "pwr-inv-rev")
    nid = node["node_id"]
    powerres.sync_inventory(session, nid, [{
        "id": "relay1", "driver": "relay4",
        "channels": [{
            "ch": 1, "endpoint": "tcp://127.0.0.1:9901", "state": "on",
            "state_src": "confirmed", "state_at": 1700000000,
        }],
    }])
    inv = powerres.get_inventory(session, nid)
    assert isinstance(inv["rev"], int) and inv["rev"] >= 1
    row = inv["channels"][0]
    assert row["state_src"] == "confirmed"
    assert row["state_at"] == 1700000000


def test_05444_changes_full_row_and_truncated(session):
    from app.domain import powerres_lease
    from app.models import PowerResChangeLog

    node = _add_node(session, "pwr-changes")
    nid = node["node_id"]
    _add_device(session, "dev_chg")
    session.commit()

    powerres.sync_inventory(session, nid, [{
        "id": "relay1", "driver": "relay4",
        "channels": [{"ch": 2, "endpoint": "tcp://127.0.0.1:9902", "state": "on"}],
    }])
    time.sleep(1.05)  # 0.54.46：1s 合并窗口错峰，保证各事件独立成行
    powerres.bind(session, nid, "relay1", 2, "tcp://127.0.0.1:9902", device_id="dev_chg")
    time.sleep(1.05)
    powerres_lease.acquire(session, nid, "relay1", 2, "web:a@x")

    # 再触发一次变更（on→off）
    time.sleep(1.05)
    powerres.sync_inventory(session, nid, [{
        "id": "relay1",
        "channels": [{"ch": 2, "endpoint": "tcp://127.0.0.1:9902", "state": "off"}],
    }], mode="delta")

    # since=0 < 最小保留 id → truncated
    ch0 = powerres.changes(session, nid, 0)
    assert ch0["truncated"] is True

    min_id = session.query(PowerResChangeLog.id).filter_by(node_id=nid).order_by(
        PowerResChangeLog.id).first()[0]
    ch = powerres.changes(session, nid, min_id)
    assert ch["truncated"] is False
    rows = [c for c in ch["channels"] if c["channel"] == 2]
    assert rows
    r = rows[-1]
    # P0-4：/changes 行与 /inventory 同构，含 lease/binding 快照
    assert r["bound"] is True
    assert r["bound_device_id"] == "dev_chg"
    assert r["lease"] is not None and r["lease"]["holder"] == "web:a@x"
    assert "state_src" in r and "state_at" in r
    assert r["state"] == "off"


def test_05444_change_log_prune(session):
    """0.54.46（P1-5）：裁剪加门控——≤ keep+100 跳过；超出才裁回 keep。"""
    from app.models import PowerResChangeLog

    node = _add_node(session, "pwr-prune")
    nid = node["node_id"]
    now = utcnow()

    def _seed(n):
        for _ in range(n):
            session.add(PowerResChangeLog(
                node_id=nid, power_dev="relay1", channel=1, op="upsert",
                payload_json="{}", created_at=now,
            ))
        session.commit()

    # 门控内（1005 ≤ 1000+100）→ 不裁剪
    _seed(1005)
    assert powerres.prune_change_log(session, nid, keep=1000) == 0
    assert session.query(PowerResChangeLog).filter_by(node_id=nid).count() == 1005

    # 超出门控（1105）→ 裁回 keep
    _seed(100)
    powerres.prune_change_log(session, nid, keep=1000)
    cnt = session.query(PowerResChangeLog).filter_by(node_id=nid).count()
    assert cnt == 1000


def test_05444_migration_idempotent(session):
    from sqlalchemy import inspect

    # session fixture 已跑过 migrate；重复执行不报错（幂等）
    migrate(session)
    cols = {c["name"] for c in inspect(session.get_bind()).get_columns("power_res_inventory")}
    assert {"state_src", "state_at"} <= cols
    tables = set(inspect(session.get_bind()).get_table_names())
    assert {"power_res_change_log", "power_res_node_cap"} <= tables


def test_05444_power_query_lease_exempt_and_refresh_audit(session, monkeypatch):
    from app.domain import powerres_lease
    from app.models import AuditEvent

    node = _add_node(session, "pwr-refresh")
    nid = node["node_id"]
    _add_device(session, "dev_ref")
    session.commit()

    powerres.sync_inventory(session, nid, [{
        "id": "relay1", "driver": "relay4",
        "channels": [{"ch": 2, "endpoint": "tcp://127.0.0.1:9902", "state": "on"}],
    }])
    powerres.bind(session, nid, "relay1", 2, "tcp://127.0.0.1:9902", device_id="dev_ref")

    monkeypatch.setattr(serial_tcp, "execute_steps", lambda *a, **k: _ok_action_result())
    monkeypatch.setattr(serial_tcp, "acquire_wait", lambda *a, **k: None)
    monkeypatch.setattr(serial_tcp, "release", lambda *a, **k: None)

    # 无租约也能 query（P1-6：power_query 豁免租约）
    out = powerres.channel_action(session, nid, "relay1", 2, "power_query",
                                  by="web:a@x", refresh=True)
    assert out["result"] == "ok"

    # 审计事件独立化为 powerres_state_refresh
    ev = session.query(AuditEvent).filter_by(action="powerres_state_refresh").order_by(
        AuditEvent.created_at.desc()).first()
    assert ev is not None
    assert ev.actor == "web:a@x"
    assert ev.detail["node_id"] == nid
    assert ev.detail["channel"] == 2

    # 刷新成功后 inventory 来源更新为 observed + state_at
    row = session.query(PowerResInventory).filter_by(
        node_id=nid, power_dev="relay1", channel=2).one()
    assert row.state_src == "observed"
    assert row.state_at is not None


# ---- 0.54.48：绑定唯一化 + 迁移收敛 + 409 OCCUPIED -----------------------

def _seed_multi(session, nid, power_dev="relay1", channels=None):
    channels = channels or [
        {"ch": i, "endpoint": f"tcp://127.0.0.1:926{i}", "state": "on", "register": True}
        for i in range(1, 5)
    ]
    powerres.sync_inventory(session, nid, [{
        "id": power_dev,
        "name": "BULL",
        "com": "COM24",
        "channels": channels,
    }])
    session.commit()


def test_three_power_slots(session):
    nid = _add_node(session, "pwr-uniq")["node_id"]
    dev = _add_device(session, "dev_uniq")
    _seed_multi(session, nid)

    def bind(ch):
        return powerres.bind(session, nid, "relay1", ch, f"tcp://127.0.0.1:926{ch}",
                             device_id=dev.device_id, label=f"line{ch}")["binding"]

    slots = [bind(ch)["slot"] for ch in range(1, 4)]
    assert len(set(slots)) == 3
    with pytest.raises(DomainError) as error:
        serial_svc._find_action(session, dev.device_id, "power_on")
    assert error.value.code == "POWER_SLOT_REQUIRED"
    port, _ = serial_svc._find_action(session, dev.device_id, "power_on", slots[1])
    assert port.endpoint.endswith(":9262")
    with pytest.raises(DomainError) as error:
        bind(4)
    assert error.value.code == "POWERRES_BIND_OCCUPIED"
    powerres.unbind(session, nid, "relay1", 1)
    replacement = bind(4)
    assert replacement["channel"] == 4
    _, action = serial_svc._find_action(session, dev.device_id, "power_on", replacement["slot"])
    assert action.steps[0]["data"] == powerres._relay_frame_hex(4, 1)


def test_05448_bind_idempotent_same_channel_ok(session):
    """幂等：同一 (node,power_dev,channel) 再绑同一设备不误报 OCCUPIED。"""
    node = _add_node(session, "pwr-idem")
    nid = node["node_id"]
    dev = _add_device(session, "dev_idem")
    session.commit()
    _seed(session, nid, ch=1, endpoint="tcp://127.0.0.1:9261")

    r1 = powerres.bind(
        session, nid, "relay1", 1, "tcp://127.0.0.1:9261", device_id=dev.device_id,
    )
    r2 = powerres.bind(
        session, nid, "relay1", 1, "tcp://127.0.0.1:9261",
        device_id=dev.device_id, label="again",
    )
    assert r2["binding"]["id"] == r1["binding"]["id"]
    assert r2["binding"]["label"] == "again"


def test_05448_rebind_to_occupied_target_device(session):
    """换绑到另一台已被其它通道占用的设备 → OCCUPIED。"""
    node = _add_node(session, "pwr-swap")
    nid = node["node_id"]
    a = _add_device(session, "dev_swap_a")
    b = _add_device(session, "dev_swap_b")
    session.commit()
    _seed_multi(session, nid)

    powerres.bind(
        session, nid, "relay1", 1, "tcp://127.0.0.1:9261", device_id=a.device_id,
    )
    powerres.bind(
        session, nid, "relay1", 2, "tcp://127.0.0.1:9262", device_id=b.device_id,
    )
    for ch in (3, 4):
        powerres.bind(session, nid, "relay1", ch, f"tcp://127.0.0.1:926{ch}", device_id=b.device_id)
    with pytest.raises(DomainError) as ei:
        powerres.bind(
            session, nid, "relay1", 1, "tcp://127.0.0.1:9261", device_id=b.device_id,
        )
    assert ei.value.code == "POWERRES_BIND_OCCUPIED"
    assert "三路" in ei.value.message


def test_05448_occupied_maps_http_409(session, db):
    """POWERRES_BIND_OCCUPIED → HTTP 409（P0-2）。"""
    node = _add_node(session, "pwr-http")
    nid = node["node_id"]
    dev = _add_device(session, "dev_http")
    session.commit()
    _seed_multi(session, nid)

    admin_cookie = _cookie(db, admin=True)
    client = _api_client(db)
    r1 = client.post("/api/powerres/bind", cookies=admin_cookie, json={
        "node_id": nid, "power_dev": "relay1", "channel": 1,
        "endpoint": "tcp://127.0.0.1:9261", "device_id": dev.device_id,
    })
    assert r1.status_code == 200, r1.text
    for ch in (3, 4):
        powerres.bind(session, nid, "relay1", ch, f"tcp://127.0.0.1:926{ch}", device_id=dev.device_id)
    r2 = client.post("/api/powerres/bind", cookies=admin_cookie, json={
        "node_id": nid, "power_dev": "relay1", "channel": 2,
        "endpoint": "tcp://127.0.0.1:9262", "device_id": dev.device_id,
    })
    assert r2.status_code == 409, r2.text
    assert client.get("/api/powerres/binding-counts", cookies=admin_cookie).json()[dev.device_id] == 3
    body = r2.json()
    detail = body.get("detail") or body
    assert detail.get("code") == "POWERRES_BIND_OCCUPIED"
    assert "请先解绑" in (detail.get("message") or "")


def test_05448_migrate_dedupe_and_label(session):
    """迁移：保留前三个槽位和用途标签；幂等；有 dedupe 事件。"""
    import json
    from sqlalchemy import text

    from app.migrations import (
        _dedupe_powerres_bindings,
        _ensure_powerres_slot_index,
    )
    from app.models import PowerResChangeLog

    node = _add_node(session, "pwr-dedupe")
    nid = node["node_id"]
    # 验收样例 id
    dev = _add_device(session, "dev_997b70adae")
    session.commit()

    # 允许人工插入重复：先去掉部分唯一索引
    session.execute(text("DROP INDEX IF EXISTS uq_power_res_binding_device_enabled"))
    session.commit()

    now = utcnow()

    for ch, slot, ep in (
        (3, 2, "tcp://127.0.0.1:9263"),
        (4, 3, "tcp://127.0.0.1:9264"),
        (1, 4, "tcp://127.0.0.1:9261"),
        (2, 1, "tcp://127.0.0.1:9262"),
    ):
        port = DeviceSerialPort(
            device_id=dev.device_id,
            slot=slot,
            role="power",
            transport="tcp",
            endpoint=ep,
            label=f"old-long-label-ch{ch}",
            channel=f"ch{ch}",
            enabled=True,
            created_at=now,
        )
        session.add(port)
        session.flush()
        session.add(SerialAction(
            port_id=port.id,
            action_key="power_on",
            display_name="power_on",
            kind="power",
            steps=[{"data": "A0", "encoding": "hex"}],
            inter_step_ms=0,
            enabled=True,
        ))
        session.add(PowerResBinding(
            node_id=nid,
            device_id=dev.device_id,
            slot=slot,
            power_dev="relay4",
            channel=ch,
            endpoint=ep,
            label=f"old-long-label-ch{ch}",
            enabled=True,
            created_at=now,
            updated_at=now,
        ))
    session.commit()

    assert session.query(PowerResBinding).filter_by(
        device_id=dev.device_id, enabled=True,
    ).count() == 4

    _dedupe_powerres_bindings(session)

    enabled = (
        session.query(PowerResBinding)
        .filter_by(device_id=dev.device_id, enabled=True)
        .all()
    )
    assert len(enabled) == 3
    keep = min(enabled, key=lambda r: r.slot)
    assert keep.channel == 2 and keep.slot == 1
    assert keep.label == "old-long-label-ch2"

    disabled = (
        session.query(PowerResBinding)
        .filter_by(device_id=dev.device_id, enabled=False)
        .all()
    )
    assert len(disabled) == 1
    assert disabled[0].channel == 1 and disabled[0].slot == 4

    keep_port = session.query(DeviceSerialPort).filter_by(
        device_id=dev.device_id, slot=1,
    ).one()
    assert keep_port.enabled is True
    assert keep_port.label == "old-long-label-ch2"
    lose_port = session.query(DeviceSerialPort).filter_by(
        device_id=dev.device_id, slot=4,
    ).one()
    assert lose_port.enabled is False
    # loser SerialAction 仍在
    assert session.query(SerialAction).filter_by(port_id=lose_port.id).count() >= 1

    # change_log 有 dedupe
    logs = session.query(PowerResChangeLog).filter_by(
        node_id=nid, power_dev="relay4", channel=1, op="binding",
    ).all()
    assert any(
        (json.loads(r.payload_json or "{}").get("event") == "dedupe") for r in logs
    )

    # 幂等：再跑无新增 loser / 不改 keep
    before_ids = {
        (b.id, bool(b.enabled), b.label)
        for b in session.query(PowerResBinding).filter_by(device_id=dev.device_id).all()
    }
    _dedupe_powerres_bindings(session)
    after_ids = {
        (b.id, bool(b.enabled), b.label)
        for b in session.query(PowerResBinding).filter_by(device_id=dev.device_id).all()
    }
    assert before_ids == after_ids

    _ensure_powerres_slot_index(session)
    idxs = {
        i["name"]
        for i in __import__("sqlalchemy").inspect(session.get_bind()).get_indexes(
            "power_res_binding"
        )
    }
    assert "uq_power_res_binding_device_enabled" not in idxs
    assert "uq_power_res_device_slot" in idxs


@pytest.mark.parametrize("mode, enabled", [("full", True), ("delta", True), ("full", False)])
def test_sync_reconcile_renamed_channel(session, monkeypatch, mode, enabled):
    monkeypatch.setattr(powerres, "_CHANGE_MERGE_WINDOW_SEC", 0)
    nid = _add_node(session)["node_id"]
    device = _add_device(session)
    ep = "tcp://172.16.10.82:20004"
    old = "quam45-relay4-com9"
    _seed(session, nid, 2, ep, old)
    powerres.bind(session, nid, old, 2, ep, device_id=device.device_id, note="DT45")
    binding = session.query(PowerResBinding).one()
    port = session.query(DeviceSerialPort).one()
    original = binding.id, binding.device_id, binding.slot, port.id
    binding.enabled = port.enabled = enabled
    session.commit()
    devices = [{"id": "power_com12", "com": "COM12", "channels": [
        {"ch": 1, "endpoint": "172.16.10.82:20004", "state": "on"},
    ]}]
    removed = [{"power_dev": old, "channel": 2}] if mode == "delta" else []
    since = powerres.get_inventory(session, nid)["rev"]
    for _ in range(2):
        out = powerres.sync_inventory(session, nid, devices, mode=mode, removed=removed)
        delta = powerres.changes(session, nid, since)
        assert delta["removed"] == [{"node_id": nid, "power_dev": old, "channel": 2}]
        assert delta["channels"][0]["bound_device_id"] == device.device_id
        assert not out["disabled_bindings"]
        session.expire_all()
        binding = session.query(PowerResBinding).one()
        port = session.query(DeviceSerialPort).one()
        assert (binding.id, binding.device_id, binding.slot, port.id) == original
        assert (binding.power_dev, binding.channel, binding.note) == ("power_com12", 1, "DT45")
        assert binding.enabled is port.enabled is enabled
        assert binding.label == port.label == "power_com12 CH1"
        assert binding.endpoint == port.endpoint == "172.16.10.82:20004"
        assert binding.com == port.port_name == "COM12"
        assert port.channel == "ch1"
        actions = session.query(SerialAction).filter_by(port_id=port.id).all()
        assert len(actions) == 3
        frames = {a.action_key: a.steps[0]["data"] for a in actions if a.steps}
        assert frames == {"power_on": "A00101A2", "power_off": "A00100A1"}
        assert powerres.list_inventory(session, nid)[0]["bound_device_id"] == device.device_id


def test_sync_reconcile_occupied_target(session, caplog):
    nid = _add_node(session)["node_id"]
    ep = "tcp://127.0.0.1:9262"
    devices = [{"id": name, "channels": [{"ch": 2, "endpoint": ep, "state": "on"}]}
               for name in ("old", "new")]
    powerres.sync_inventory(session, nid, devices)
    for name in ("old", "new"):
        _add_device(session, name)
        powerres.bind(session, nid, name, 2, ep, device_id=name)
    powerres.sync_inventory(session, nid, devices[1:])
    new, old = powerres.list_bindings(session, nid)
    assert new["enabled"] and not new["stale"]
    assert not old["enabled"] and old["stale"]
    assert powerres.overview(session)["nodes"][0]["bound"] == 1
    assert "powerres reconcile conflict" in caplog.text


def test_sync_reconcile_existing_orphans_on_empty_delta(session):
    nid = _add_node(session, "DT45")["node_id"]
    old = "quam45-relay4-com9"
    channels = [{"ch": i, "endpoint": f"tcp://172.16.10.82:{20003+i}", "state": "on"}
                for i in range(1, 5)]
    _seed_multi(session, nid, old, channels)
    devices = ["dev_5fe2152aa6", "dev_d9e90f9e2b"]
    for device, ch in zip(devices, channels):
        _add_device(session, device)
        powerres.bind(session, nid, old, ch["ch"], ch["endpoint"], device_id=device)
    # 模拟升级前已存在的新库存与旧绑定，下一次同步不再上报任何变动。
    session.query(PowerResInventory).filter_by(node_id=nid).update({"power_dev": "power_com12"})
    session.commit()
    powerres.sync_inventory(session, nid, [], mode="delta")
    inventory = powerres.list_inventory(session, nid)
    assert [row["bound_device_id"] for row in inventory] == devices + [None, None]
    strip, = powerres.aggregate_devices(inventory)
    assert strip["bound_channels"] == powerres.overview(session)["nodes"][0]["bound"] == 2
    assert [b.label for b in session.query(PowerResBinding).order_by(PowerResBinding.channel)] == [
        "power_com12 CH1", "power_com12 CH2",
    ]


def _bound_channels(session, count=1):
    nid = _add_node(session)["node_id"]
    dev = _add_device(session)
    _seed_multi(session, nid)
    for ch in range(1, count + 1):
        powerres.bind(session, nid, "relay1", ch, f"tcp://127.0.0.1:926{ch}",
                      device_id=dev.device_id)
    return nid


def test_full_disable_and_reappear(session):
    nid = _bound_channels(session)
    out = powerres.sync_inventory(session, nid, [])
    assert len(out["disabled_bindings"]) == 1
    assert powerres.overview(session)["nodes"][0]["bound"] == 0
    assert powerres.list_bindings(session, nid)[0]["stale"]
    assert not session.query(DeviceSerialPort).one().enabled
    assert not powerres.sync_inventory(session, nid, [])["disabled_bindings"]
    assert session.query(AuditEvent).filter_by(action="powerres_disable_stale").count() == 1
    _seed(session, nid, 1, "tcp://localhost:9988")
    port = session.query(DeviceSerialPort).one()
    assert port.enabled and port.endpoint == "tcp://localhost:9988"
    assert powerres.overview(session)["nodes"][0]["bound"] == 1


def test_delta_scope_and_active_lease(session):
    from app.api.powerres_router import binding_counts
    nid = _bound_channels(session, 3)
    powerres_lease.acquire(session, nid, "relay1", 1, "tester")
    session.query(PowerResInventory).filter(PowerResInventory.channel.in_([2, 3])).delete()
    session.commit()
    powerres.sync_inventory(session, nid, [], mode="delta",
                            removed=[{"power_dev": "relay1", "channel": i} for i in (1, 2)])
    assert [b["enabled"] for b in powerres.list_bindings(session, nid)] == [True, False, True]
    assert binding_counts(session) == {}
    assert powerres.overview(session)["nodes"][0]["bound"] == 0
    powerres.sync_inventory(session, nid, [])
    assert powerres_lease.active_lease_dict(session, nid, "relay1", 1)["holder"] == "tester"
    assert session.query(DeviceSerialPort).filter_by(enabled=True).one().channel == "ch1"


def test_disabled_slot_reuse_and_restore_conflict(session):
    nid = _bound_channels(session, 3)
    slot = session.query(PowerResBinding).filter_by(channel=1).one().slot
    powerres.sync_inventory(session, nid, [], mode="delta",
                            removed=[{"power_dev": "relay1", "channel": 1}])
    new = powerres.bind(session, nid, "relay1", 4, "tcp://127.0.0.1:9264",
                        device_id="dev_pwr", slot=slot)
    assert new["binding"]["slot"] == slot
    _seed_multi(session, nid)
    assert not session.query(PowerResBinding).filter_by(channel=1).one().enabled
    powerres.unbind(session, nid, "relay1", 1)
    port = session.query(DeviceSerialPort).filter_by(slot=slot).one()
    assert port.enabled and port.channel == "ch4"


def test_reconcile_admin_preview_and_projection(session, db):
    nid = _bound_channels(session, 2)
    session.query(PowerResInventory).filter_by(channel=1).update({"power_dev": "new"})
    session.query(DeviceSerialPort).filter_by(channel="ch2").update(
        {"enabled": False, "channel": "ch8", "endpoint": "bad", "label": "bad", "port_name": "bad"})
    for slot, role in enumerate(("power", "serial", "log"), 10):
        session.add(DeviceSerialPort(device_id="dev_pwr", slot=slot, role=role,
                                     enabled=True, created_at=utcnow()))
    session.commit()
    client = _api_client(db)
    url = "/api/powerres/reconcile"
    user = _cookie(db, False)
    assert client.post(url, cookies=user).status_code == 403
    assert client.post("/api/powerres/prune-stale", cookies=user).status_code == 403
    admin = _cookie(db, True)
    preview = client.post(url, cookies=admin).json()
    assert preview["dry_run"] and preview["migrated"] == 1 and preview["repaired"] == 2
    session.expire_all()
    assert session.query(PowerResBinding).filter_by(power_dev="relay1").count() == 2
    assert session.query(DeviceSerialPort).filter_by(channel="ch8").count() == 1
    assert not session.query(AuditEvent).filter_by(action="powerres_migrate").count()
    result = client.post(url, cookies=admin, json={"dry_run": False}).json()
    assert result["migrated"] == 1 and result["repaired"] == 2
    session.expire_all()
    ports = session.query(DeviceSerialPort)
    assert not ports.filter_by(slot=10).one().enabled
    assert ports.filter(DeviceSerialPort.slot >= 11).filter_by(enabled=True).count() == 2
    port = ports.filter_by(channel="ch2").one()
    assert port.enabled and port.endpoint.endswith(":9262") and port.port_name == "COM24"
    assert port.label == "relay1 CH2"
    assert powerres.reconcile(session)["repaired"] == 0


def test_prune_admin_age_inventory_lease_and_audit(session, db):
    nid = _bound_channels(session, 3)
    powerres_lease.acquire(session, nid, "relay1", 3, "tester")
    powerres.sync_inventory(session, nid, [])
    # Legacy disabled row with a live lease. t1885 rejects admission after removal.
    session.query(PowerResBinding).filter_by(channel=3).update({"enabled": False})
    old = utcnow() - timedelta(days=31)
    session.query(PowerResBinding).filter(PowerResBinding.channel != 2).update({"updated_at": old})
    session.commit()
    client = _api_client(db)
    admin = _cookie(db, True)

    def post(**payload):
        return client.post("/api/powerres/prune-stale", cookies=admin, json=payload)

    assert post(dry_run=False).status_code == 400
    assert post(dry_run=False, confirm="true").status_code == 422
    assert post(older_than_days=-1).status_code == 400
    assert post().json()["pruned"] == 1
    assert session.query(PowerResBinding).count() == 3
    assert session.query(SerialAction).count() == 9
    assert not session.query(AuditEvent).filter_by(action="powerres_prune_stale").count()
    report = post(dry_run=False, confirm=True).json()
    assert report["pruned"] == 1 and report["skipped"] == 1
    assert session.query(AuditEvent).filter_by(action="powerres_prune_stale").one().detail["channel"] == 1
    assert session.query(SerialAction).count() == 6
    assert session.query(DeviceSerialPort).count() == 2
    assert post().json()["pruned"] == 0
    _seed(session, nid, 2)
    b = session.query(PowerResBinding).filter_by(channel=2).one()
    b.enabled, b.updated_at = False, old
    session.commit()
    assert post().json()["pruned"] == 0


def test_reconcile_stale_preview_and_prune_reused_slot(session):
    nid = _bound_channels(session, 1)
    session.query(PowerResInventory).filter_by(channel=1).delete()
    session.commit()
    preview = powerres.reconcile(session)
    assert preview["disabled"] == preview["repaired"] == 1
    assert session.query(PowerResBinding).one().enabled
    assert session.query(DeviceSerialPort).one().enabled
    assert not session.dirty and not session.new and not session.deleted
    powerres.reconcile(session, dry_run=False)
    old = session.query(PowerResBinding).one()
    old.updated_at = utcnow() - timedelta(days=31)
    session.commit()
    powerres.bind(session, nid, "relay1", 2, "tcp://127.0.0.1:9262",
                  device_id="dev_pwr", slot=old.slot)
    result = powerres.prune_stale(session, dry_run=False, confirm=True)
    assert result["pruned"] == 1
    assert result["details"]["pruned"][0]["deleted_port_id"] is None
    port = session.query(DeviceSerialPort).one()
    assert port.enabled and port.channel == "ch2"
    assert session.query(SerialAction).filter_by(port_id=port.id).count() == 3


def test_sync_rebuilds_missing_projection(session):
    nid = _bound_channels(session)
    session.query(SerialAction).delete()
    session.query(DeviceSerialPort).delete()
    session.commit()
    powerres.sync_inventory(session, nid, [], mode="delta")
    port = session.query(DeviceSerialPort).one()
    assert port.enabled and port.role == "power" and port.channel == "ch1"
    assert session.query(SerialAction).filter_by(port_id=port.id).count() == 3


def test_diagnostics_read_only_and_worker(session, db, monkeypatch, caplog):
    from app.workers import main as worker
    nid = _bound_channels(session, 2)
    session.query(PowerResInventory).filter_by(channel=1).delete()
    session.query(DeviceSerialPort).filter_by(channel="ch2").update({"role": "log"})
    session.commit()
    client = _api_client(db)
    url = "/api/powerres/diagnostics"
    assert client.get(url, cookies=_cookie(db, False)).status_code == 403
    data = client.get(url, cookies=_cookie(db, True)).json()
    assert data["counts"] == dict(orphan_bindings=1, orphan_ports=1, count_mismatches=0,
                                  conflicts=2, channels=3)
    row = next(r for r in data["channels"] if r["channel"] == 2)
    assert row["physical_device_id"] == "dev_pwr"
    assert {"manual_serial", "physical_binding"} <= set(row["unavailable_reasons"])
    monkeypatch.setattr(worker, "SessionLocal", db.session)
    worker._powerres_diagnostics_job()
    assert "powerres diagnostics:" in caplog.text
    assert session.query(PowerResBinding).filter_by(enabled=True).count() == 2
    monkeypatch.setattr(powerres, "overview", lambda s: {"nodes": []})
    assert powerres.diagnostics(session)["count_mismatches"][0]["node_id"] == nid


def test_enabled_orphan_does_not_reserve_slot_or_block_actions(session):
    nid = _bound_channels(session, 3)
    old = session.query(PowerResBinding).filter_by(channel=1).one()
    session.query(PowerResInventory).filter_by(channel=1).delete()
    session.commit()
    slot = old.slot
    new = powerres.bind(session, nid, "relay1", 4, "tcp://127.0.0.1:9264",
                        device_id="dev_pwr", slot=slot)
    assert new["binding"]["slot"] == slot and not old.enabled
    port, action = serial_svc._find_action(session, "dev_pwr", "power_on", slot)
    serial_svc._guard_power_action(session, "dev_pwr", "power_on", port,
                                   by="admin", lease_id=None, confirm=False)
    assert action.steps[0]["data"] == powerres._relay_frame_hex(4, 1)


def test_manual_remove_restore_and_action_repair(session):
    nid = _bound_channels(session)
    powerres.delete_inventory_item(session, nid, "relay1", 1)
    assert not session.query(PowerResBinding).one().enabled
    powerres.upsert_inventory_item(session, nid, "relay1", 1, endpoint="localhost:9876")
    assert session.query(PowerResBinding).one().enabled
    session.query(SerialAction).filter_by(action_key="power_on").delete()
    session.commit()
    assert powerres.reconcile(session, dry_run=False)["repaired"] == 1
    assert powerres.reconcile(session)["repaired"] == 0
    assert session.query(SerialAction).count() == 3


def test_shared_endpoint_and_live_key_precedence(session):
    nid = _bound_channels(session)
    ep = "127.0.0.1:9261"
    channels = [{"ch": i, "endpoint": ep, "state": "on"} for i in (1, 2)]
    _seed_multi(session, nid, "new", channels)
    binding = session.query(PowerResBinding).one()
    assert (binding.power_dev, binding.channel) == ("new", 1)
    powerres.sync_inventory(session, nid, [
        {"id": "new", "channels": [{"ch": 1, "endpoint": "localhost:9999"}]},
        {"id": "other", "channels": channels}])
    assert binding.power_dev == "new" and binding.endpoint == "localhost:9999"
    powerres.sync_inventory(session, nid, [
        {"id": name, "channels": [{"ch": 1, "endpoint": "localhost:9999"}]}
        for name in ("left", "right")])
    assert not binding.enabled and binding.power_dev == "new"
    assert powerres.reconcile(session)["details"]["skipped"][0]["reason"] == "ambiguous_endpoint"


@pytest.mark.parametrize("operation", ["reconcile", "prune"])
def test_maintenance_failure_rolls_back(session, monkeypatch, operation):
    nid = _bound_channels(session)
    session.query(PowerResInventory).delete()
    session.commit()
    if operation == "prune":
        powerres.reconcile(session, dry_run=False)
    def fail(*args, **kwargs):
        raise RuntimeError("audit failure")
    monkeypatch.setattr(powerres.audit, "record", fail)
    with pytest.raises(RuntimeError):
        if operation == "prune":
            powerres.prune_stale(session, dry_run=False, confirm=True, older_than_days=0)
        else:
            powerres.reconcile(session, dry_run=False)
    assert not session.in_transaction()
    assert session.query(PowerResBinding).one().enabled == (operation == "reconcile")
    assert session.query(SerialAction).count() == 3


def test_sync_rollback_and_com_hint_only(session, monkeypatch):
    nid = _bound_channels(session)
    b = session.query(PowerResBinding).one()
    b.com = "com24"
    session.commit()
    with monkeypatch.context() as m:
        def fail(*args, **kwargs):
            raise RuntimeError("audit failure")
        m.setattr(powerres.audit, "record", fail)
        with pytest.raises(RuntimeError):
            powerres.sync_inventory(session, nid, [], revision=10)
    assert not session.in_transaction()
    assert session.query(PowerResInventory).count() == 4 and b.enabled
    _seed(session, nid, 1, "tcp://localhost:9911", "replacement")
    assert not b.enabled and b.power_dev == "relay1"
    assert powerres.diagnostics(session)["orphan_bindings"][0]["com_candidates"] == ["replacement"]
