"""v0.54.32：同 ADB 地址（ip+adb_port）防重复登记与存量合并。

覆盖：
1. 同 ip:port、无可用 MAC 的二次注册 → 更新已有设备，不新建；
2. 同 ip:port、MAC 冲突 → DEVICE_ADB_CONFLICT，不新建；
3. device_update 改 ip/port 撞已有设备 → 拒绝；
4. 存量重复（一条带活跃租约）→ 展示 claimable=false + leasing 候选池跳过；
5. merge 正常路径与有活跃租约时的拒绝；
6. 单设备正常注册/更新不回归。
"""
from __future__ import annotations

from datetime import timedelta

import pytest

from app.domain import catalog
from app.domain.catalog import DomainError
from app.domain.consistency import find_adb_duplicate_ids
from app.models import Device, Lease, Principal
from app.utils import new_device_id, utcnow


def _put_form(db, probe: dict) -> str:
    now = utcnow()
    form = catalog._RegistrationForm(
        form_id=catalog.new_form_id(),
        ip=probe.get("ip"),
        port=probe.get("adb_port", 5555),
        probe=probe,
        created_at=now,
        expires_at=now + timedelta(minutes=30),
        agent_info="pytest-agent/1.0",
    )
    catalog.form_store.put(form)
    return form.form_id


def _register(db, probe: dict, position_code: str = "302-R2-05") -> dict:
    form_id = _put_form(db, probe)
    return catalog.device_register(
        db.session(), form_id, position_code, "user01@corp.com",
        actor_email="user01@corp.com", agent_info="pytest-agent/1.0",
    )


def _count(db) -> int:
    s = db.session()
    n = s.query(Device).filter(Device.status != "retired").count()
    s.close()
    return n


def _mk_device(db, device_id, ip, mac=None, sn=None, status="available", position_code=None) -> Device:
    s = db.session()
    d = Device(
        device_id=device_id,
        display_name=device_id,
        owner="user01@corp.com",
        status=status,
        health_level="L3",
        ip=ip,
        adb_port=5555,
        mac=mac,
        sn=sn,
        position_code=position_code,
        source="real",
        created_at=utcnow(),
    )
    s.add(d)
    s.commit()
    s.refresh(d)
    s.close()
    return d


# ---- 1. 同 ip:port、无可用 MAC 的二次注册 → 更新分支 ----

def test_register_same_adb_addr_no_mac_updates_existing(db):
    r1 = _register(db, {"ip": "10.0.0.5", "adb_port": 5555, "source": "real", "level": "L3"})
    assert r1["matched_as"] == "new"
    r2 = _register(db, {"ip": "10.0.0.5", "adb_port": 5555, "source": "real", "level": "L3"})
    assert r2["matched_as"] == "adb_existing"
    assert r2["device_id"] == r1["device_id"]
    assert _count(db) == 1
    assert any("matched_by=adb" in w for w in r2["warnings"])


# ---- 2. 同 ip:port、MAC 冲突 → 409 拒绝 ----

def test_register_same_adb_addr_mac_conflict_rejected(db):
    r1 = _register(db, {
        "ip": "10.0.0.6", "adb_port": 5555, "source": "real", "level": "L3",
        "mac": "aa:bb:cc:dd:ee:01",
    })
    assert r1["matched_as"] == "new"
    with pytest.raises(DomainError) as ei:
        _register(db, {
            "ip": "10.0.0.6", "adb_port": 5555, "source": "real", "level": "L3",
            "mac": "aa:bb:cc:dd:ee:02",
        })
    assert ei.value.code == "DEVICE_ADB_CONFLICT"
    assert ei.value.detail["conflict_device_id"] == r1["device_id"]
    assert _count(db) == 1


# ---- 3. device_update 改 ip/port 撞已有设备 → 拒绝 ----

def test_device_update_ip_conflict_rejected(db):
    a = _mk_device(db, "dev_a", "10.0.0.10", mac="aa:bb:cc:dd:ee:0a")
    b = _mk_device(db, "dev_b", "10.0.0.11", mac="aa:bb:cc:dd:ee:0b")
    s = db.session()
    with pytest.raises(DomainError) as ei:
        catalog.device_update(
            s, b.device_id, actor_email="admin@corp.com", is_admin=True,
            changes={"ip": "10.0.0.10"},
        )
    assert ei.value.code == "DEVICE_ADB_CONFLICT"
    assert ei.value.detail["conflict_device_id"] == a.device_id
    s.close()


# ---- 4. 存量重复 → claimable=false + leasing 跳过 ----

def _mk_lease(db, device_id: str, email: str) -> Lease:
    s = db.session()
    p = s.query(Principal).filter(Principal.email == email).first()
    lease = Lease(
        lease_id="lease_" + device_id,
        device_id=device_id,
        principal_id=p.id,
        credential_id=None,
        purpose="test",
        ttl_minutes=30,
        state="GRANTED",
        granted_at=utcnow(),
        expires_at=utcnow() + timedelta(minutes=30),
        created_at=utcnow(),
    )
    s.add(lease)
    s.commit()
    s.close()
    return lease


def test_duplicate_devices_not_claimable_and_skipped_by_leasing(db):
    _mk_device(db, "dev_dup1", "10.0.0.20", status="occupied")
    _mk_device(db, "dev_dup2", "10.0.0.20")
    _mk_lease(db, "dev_dup1", "user01@corp.com")
    s = db.session()
    d1 = s.get(Device, "dev_dup1")
    d2 = s.get(Device, "dev_dup2")
    pub1 = catalog._public_device(d1, s)
    pub2 = catalog._public_device(d2, s)
    assert pub1["claimable"] is False
    assert pub1["duplicate_of"] == "dev_dup2"
    assert pub2["claimable"] is False
    assert pub2["duplicate_of"] == "dev_dup1"
    assert pub2["claimable_reason"] == "duplicate_adb"
    # leasing 候选池跳过重复设备
    from app.domain import leasing
    device, had, _ = leasing._find_available(s, "device", "dev_dup2")
    assert device is None
    # 无重复的正常设备仍可被挑中
    _mk_device(db, "dev_ok", "10.0.0.21")
    device, had, _ = leasing._find_available(s, "device", "dev_ok")
    assert device is not None and device.device_id == "dev_ok"
    # 指定重复设备直接申请 → 拒绝
    from app.security import set_auth
    with set_auth(db.auth("user01@corp.com")):
        with pytest.raises(DomainError) as ei:
            leasing.apply(
                s, db.auth("user01@corp.com"), device_id="dev_dup2",
                agent_info="pytest-agent/1.0",
            )
    assert ei.value.code == "DEVICE_ADB_CONFLICT"
    s.close()


def test_list_devices_claimable_only_excludes_duplicates(db):
    """1.1.1：claimable_only 预过滤与 _public_device 同口径，不含 duplicate。"""
    _mk_device(db, "dev_dup_a", "10.0.0.30", status="available")
    _mk_device(db, "dev_dup_b", "10.0.0.30", status="available")
    _mk_device(db, "dev_solo", "10.0.0.31", status="available")
    s = db.session()
    rows = catalog.list_devices(s, claimable_only=True, limit=999)
    ids = {r["device_id"] for r in rows}
    assert "dev_solo" in ids
    assert "dev_dup_a" not in ids
    assert "dev_dup_b" not in ids
    assert all(r.get("claimable") is True for r in rows)
    assert all(not (r.get("config") or {}).get("duplicate_ids") for r in rows)
    s.close()


def test_find_adb_duplicate_ids_shared_with_check_device(db):
    _mk_device(db, "dev_x", "10.0.0.30", mac="aa:bb:cc:dd:ee:10")
    _mk_device(db, "dev_y", "10.0.0.30", mac="aa:bb:cc:dd:ee:11")
    s = db.session()
    assert find_adb_duplicate_ids(s, s.get(Device, "dev_x")) == ["dev_y"]
    from app.domain import consistency
    assert consistency.check_device(s, s.get(Device, "dev_x"))["duplicate_ids"] == ["dev_y"]
    s.close()


# ---- 5. merge ----

def test_merge_ok_retires_source_and_fills_target(db):
    src = _mk_device(db, "dev_src", "10.0.0.40", mac="aa:bb:cc:dd:ee:20",
                     sn="SN-SRC", position_code="302-R9-99")
    tgt = _mk_device(db, "dev_tgt", "10.0.0.40", sn=None, position_code=None)
    s = db.session()
    src = s.get(Device, "dev_src")
    tgt = s.get(Device, "dev_tgt")
    out = catalog.device_duplicate_merge(
        s, src.device_id, tgt.device_id,
        actor_email="admin@corp.com", is_admin=True,
    )
    assert out["status"] == "retired"
    s.refresh(src)
    s.refresh(tgt)
    assert src.status == "retired" and src.retired_at is not None
    assert tgt.sn == "SN-SRC"
    assert tgt.position_code == "302-R9-99"
    # 审计一条 device_duplicate_merge
    from app.models import AuditEvent
    row = (
        s.query(AuditEvent)
        .filter(AuditEvent.action == "device_duplicate_merge")
        .order_by(AuditEvent.event_id.desc())
        .first()
    )
    assert row is not None
    assert row.device_id == "dev_src"
    assert (row.detail or {}).get("target_id") == "dev_tgt"
    s.close()


def test_merge_source_has_active_lease_rejected(db):
    src = _mk_device(db, "dev_src2", "10.0.0.41", status="occupied")
    tgt = _mk_device(db, "dev_tgt2", "10.0.0.41")
    _mk_lease(db, "dev_src2", "user01@corp.com")
    s = db.session()
    with pytest.raises(DomainError) as ei:
        catalog.device_duplicate_merge(
            s, src.device_id, tgt.device_id,
            actor_email="admin@corp.com", is_admin=True,
        )
    assert ei.value.code == "DEVICE_HAS_ACTIVE_LEASE"
    s.close()


def test_merge_adb_mismatch_rejected(db):
    src = _mk_device(db, "dev_src3", "10.0.0.42", mac="aa:bb:cc:dd:ee:30")
    tgt = _mk_device(db, "dev_tgt3", "10.0.0.43", mac="aa:bb:cc:dd:ee:31")
    s = db.session()
    with pytest.raises(DomainError) as ei:
        catalog.device_duplicate_merge(
            s, src.device_id, tgt.device_id,
            actor_email="admin@corp.com", is_admin=True,
        )
    assert ei.value.code == "DEVICE_ADB_MISMATCH"
    s.close()


# ---- 6. 单设备正常路径不回归 ----

def test_single_device_register_and_update_regression(db):
    r = _register(db, {"ip": "10.0.0.50", "adb_port": 5555, "source": "real", "level": "L3"})
    assert r["matched_as"] == "new"
    s = db.session()
    pub = catalog._public_device(s.get(Device, r["device_id"]), s)
    assert pub["claimable"] is True
    assert pub["duplicate_of"] is None
    out = catalog.device_update(
        s, r["device_id"], actor_email="admin@corp.com", is_admin=True,
        changes={"ip": "10.0.0.51"},
    )
    assert out["ip"] == "10.0.0.51"
    s.close()
