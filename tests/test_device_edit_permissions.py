"""v0.54.45：设备编辑权限放开给被授权使用者（restricted 名单命中者）。

覆盖：
1. admin 全字段可改；
2. 注册者改 ip/adb_port/display_name 成功；
3. restricted 名单用户改 ip/adb_port 成功，改 share_scope 返回 403；
4. 名单外用户改 ip 返回 403；
5. shared 池非注册者返回 403；
6. 改 ip 命中其它设备 ADB 地址 → 409 DEVICE_ADB_CONFLICT；
7. 有活跃租约时改 ip/port 后 lease.adb_address 同步 + 审计 device_adb_repoint。
"""
from __future__ import annotations

import json
from datetime import timedelta

import pytest

from app.domain import catalog
from app.domain.catalog import DomainError
from app.models import AuditEvent, Device, Lease, Principal
from app.utils import new_device_id, utcnow


def _mk_device(
    db, device_id: str, ip: str, *,
    mac: str | None = None,
    registered_by: str = "owner@corp.com",
    share_scope: str = "shared",
    allowed_emails: list[str] | None = None,
    adb_port: int = 5555,
) -> Device:
    s = db.session()
    d = Device(
        device_id=device_id,
        display_name=device_id,
        owner="user01@corp.com",
        registered_by=registered_by,
        share_scope=share_scope,
        allowed_emails=json.dumps(allowed_emails) if allowed_emails else None,
        status="available",
        health_level="L3",
        ip=ip,
        adb_port=adb_port,
        mac=mac,
        position_code="302-R1-01",
        source="real",
        created_at=utcnow(),
    )
    s.add(d)
    s.commit()
    s.refresh(d)
    s.close()
    return d


def _mk_lease(db, device_id: str, email: str, adb_address: str | None) -> Lease:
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
        adb_address=adb_address,
    )
    s.add(lease)
    s.commit()
    s.refresh(lease)
    s.close()
    return lease


# ---- 1. admin 全改 ----

def test_admin_can_change_everything(db):
    _mk_device(db, "dev_adm", "10.1.0.1", mac="aa:bb:cc:00:00:01")
    s = db.session()
    out = catalog.device_update(
        s, "dev_adm", actor_email="admin@corp.com", is_admin=True,
        changes={"ip": "10.1.0.2", "adb_port": 6666, "display_name": "改名",
                 "owner": "张三", "position_code": "302-R1-02",
                 "mac": "aa:bb:cc:00:00:02", "model_class": "QM102V",
                 "locked": True, "locked_reason": "送修"},
    )
    assert out["ip"] == "10.1.0.2" and out["adb_port"] == 6666
    assert out["display_name"] == "改名" and out["mac"] == "aa:bb:cc:00:00:02"
    assert out["locked"] is True
    s.close()


# ---- 2. 注册者改 ip/adb_port/display_name 成功 ----

def test_registrant_can_change_connection_and_basic(db):
    _mk_device(db, "dev_reg", "10.1.1.1", registered_by="owner@corp.com")
    s = db.session()
    out = catalog.device_update(
        s, "dev_reg", actor_email="owner@corp.com", is_admin=False,
        changes={"ip": "10.1.1.2", "adb_port": 6667, "display_name": "现场改名"},
    )
    assert out["ip"] == "10.1.1.2" and out["adb_port"] == 6667
    assert out["display_name"] == "现场改名"
    s.close()


# ---- 3. restricted 名单用户 ----

def test_restricted_user_can_change_ip_and_port(db):
    _mk_device(db, "dev_rst", "10.1.2.1", registered_by="owner@corp.com",
               share_scope="restricted", allowed_emails=["user01@corp.com"])
    s = db.session()
    out = catalog.device_update(
        s, "dev_rst", actor_email="user01@corp.com", is_admin=False,
        changes={"ip": "10.1.2.2", "adb_port": 6668},
    )
    assert out["ip"] == "10.1.2.2" and out["adb_port"] == 6668
    s.close()


def test_restricted_user_cannot_change_share_or_lock(db):
    _mk_device(db, "dev_rst2", "10.1.3.1", registered_by="owner@corp.com",
               share_scope="restricted", allowed_emails=["user01@corp.com"])
    s = db.session()
    for changes in (
        {"share_scope": "shared"},
        {"allowed_emails": ["hacker@corp.com"]},
        {"locked": True},
        {"locked_reason": "x"},
        {"model_class": "QM102V"},
        {"mac": "aa:bb:cc:00:00:03"},
    ):
        with pytest.raises(DomainError) as ei:
            catalog.device_update(
                s, "dev_rst2", actor_email="user01@corp.com", is_admin=False,
                changes=changes,
            )
        assert ei.value.code == "FORBIDDEN", changes
    s.close()


# ---- 4. 名单外用户 403 ----

def test_restricted_user_not_in_list_forbidden(db):
    _mk_device(db, "dev_out", "10.1.4.1", registered_by="owner@corp.com",
               share_scope="restricted", allowed_emails=["other@corp.com"])
    s = db.session()
    with pytest.raises(DomainError) as ei:
        catalog.device_update(
            s, "dev_out", actor_email="user01@corp.com", is_admin=False,
            changes={"ip": "10.1.4.2"},
        )
    assert ei.value.code == "FORBIDDEN"
    assert "只有注册人或被授权的使用者可以编辑该设备" in ei.value.message
    s.close()


# ---- 5. shared 池非注册者 403 ----

def test_shared_pool_non_registrant_forbidden(db):
    _mk_device(db, "dev_shr", "10.1.5.1", registered_by="owner@corp.com")
    s = db.session()
    with pytest.raises(DomainError) as ei:
        catalog.device_update(
            s, "dev_shr", actor_email="user02@corp.com", is_admin=False,
            changes={"ip": "10.1.5.2"},
        )
    assert ei.value.code == "FORBIDDEN"
    s.close()


# ---- 6. ADB 地址冲突 409 ----

def test_adb_conflict_rejected_for_registrant(db):
    _mk_device(db, "dev_c1", "10.1.6.1", mac="aa:bb:cc:00:00:11")
    _mk_device(db, "dev_c2", "10.1.6.2", mac="aa:bb:cc:00:00:12",
               registered_by="owner@corp.com")
    s = db.session()
    with pytest.raises(DomainError) as ei:
        catalog.device_update(
            s, "dev_c2", actor_email="owner@corp.com", is_admin=False,
            changes={"ip": "10.1.6.1"},
        )
    assert ei.value.code == "DEVICE_ADB_CONFLICT"
    assert ei.value.detail["conflict_device_id"] == "dev_c1"
    s.close()


# ---- 7. 活跃租约 adb_address 跟随 ----

def test_active_lease_adb_address_follows_repoint(db):
    _mk_device(db, "dev_ls", "10.1.7.1", adb_port=5555,
               registered_by="owner@corp.com")
    _mk_lease(db, "dev_ls", "user01@corp.com", "10.1.7.1:5555")
    s = db.session()
    catalog.device_update(
        s, "dev_ls", actor_email="owner@corp.com", is_admin=False,
        changes={"ip": "10.1.7.2", "adb_port": 6669},
    )
    lease = s.query(Lease).filter(Lease.device_id == "dev_ls").one()
    assert lease.adb_address == "10.1.7.2:6669"
    row = (
        s.query(AuditEvent)
        .filter(AuditEvent.action == "device_adb_repoint")
        .filter(AuditEvent.device_id == "dev_ls")
        .order_by(AuditEvent.event_id.desc())
        .first()
    )
    assert row is not None
    detail = row.detail or {}
    assert detail.get("old") == "10.1.7.1:5555"
    assert detail.get("new") == "10.1.7.2:6669"
    s.close()


def test_lease_adb_address_cleared_when_ip_cleared(db):
    _mk_device(db, "dev_ls2", "10.1.8.1", adb_port=5555,
               registered_by="owner@corp.com")
    _mk_lease(db, "dev_ls2", "user01@corp.com", "10.1.8.1:5555")
    s = db.session()
    out = catalog.device_update(
        s, "dev_ls2", actor_email="owner@corp.com", is_admin=False,
        changes={"ip": ""},
    )
    assert out["ip"] is None
    lease = s.query(Lease).filter(Lease.device_id == "dev_ls2").one()
    assert lease.adb_address is None
    s.close()
