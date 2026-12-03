"""v0.54.36：手动移除的 comres 自动占位设备不再被心跳复活（忽略名单/tombstone）。"""
from __future__ import annotations

import json

import pytest

from app.constants import DeviceStatus
from app.domain import catalog, comres, wirelog
from app.migrations import migrate
from app.models import (
    AuditEvent,
    ComresDeviceTombstone,
    Device,
    WireLogPortBinding,
    WireLogAudit,
)
from app.domain.identity import mac_match_key
from app.utils import new_device_id, utcnow

MAC = "fe:93:1a:fd:80:e0"
SN = "ADAPTER-SN-0001"
SN2 = "ADAPTER-SN-0002"
MAC_KEY = f"mac:{mac_match_key(MAC)}"


@pytest.fixture
def session(db):
    s = db.session()
    migrate(s)
    yield s
    s.close()


def _fp(mac="", sn="", ip=""):
    return {
        "schema": "fp.v1", "verdict": "ok",
        "identity": {"mac": mac, "sn": sn, "ip": ip},
        "net": [], "system": {}, "raw": {}, "errors": [],
    }


def _hb(session, p, *, com="COM4", mac="", sn="", ip="", local_ip="172.16.1.10"):
    return comres.heartbeat(session, p["node_token"], {
        "node_id": p["node_id"], "local_ip": local_ip,
        "ports": [{
            "com": com, "endpoint": f"tcp://{local_ip}:9204",
            "health_state": "online",
            "fingerprint": _fp(mac=mac, sn=sn, ip=ip),
        }],
    })


def _seed_placeholder(session, *, mac=MAC, sn=SN, name=None) -> Device:
    now = utcnow()
    d = Device(
        device_id=new_device_id(),
        display_name=name or f"comres-{sn}",
        sn=sn,
        mac=mac,
        ip=None,
        owner="system",
        status=DeviceStatus.PENDING,
        health_level="L0",
        source="serial",
        register_channel="comres_tcp",
        created_at=now,
        last_seen_at=now,
    )
    session.add(d)
    session.commit()
    return d


def _unregister(session, device_id):
    return catalog.device_unregister(session, device_id, actor_email="a@x", is_admin=True)


def test_tombstone_blocks_revive_on_heartbeat(session):
    """创建占位 → remove（admin）→ 心跳同 mac/sn：不复活/不新建，端口无绑定。"""
    p = wirelog.provision_host(session, display_name="tomb-1", operator="t")
    hb = _hb(session, p, mac=MAC, sn=SN)
    device_id = hb["ports"][0]["bound_device_id"]
    session.expire_all()
    assert session.get(Device, device_id).display_name.startswith("comres-")

    r = _unregister(session, device_id)
    assert r["tombstoned"] is True
    assert r["status"] == DeviceStatus.IGNORED
    session.expire_all()
    d = session.get(Device, device_id)
    assert d.status == DeviceStatus.IGNORED
    assert d.retired_at is None
    assert d.owner  # owner / registered_by 保留以便追溯
    keys = {t.match_key for t in session.query(ComresDeviceTombstone).all()}
    assert MAC_KEY in keys and f"sn:{SN}" in keys

    n_before = session.query(Device).count()
    r = _hb(session, p, mac=MAC, sn=SN)
    session.expire_all()
    assert r["ports"][0].get("device_id") is None
    assert session.get(Device, device_id).status == DeviceStatus.IGNORED
    assert session.query(Device).count() == n_before
    b = (session.query(WireLogPortBinding)
         .filter_by(node_id=p["node_id"], com_name="COM4").one())
    assert b.bound_device_id is None
    audit = (session.query(WireLogAudit)
             .filter_by(action="comres_auto_skip_tombstoned")
             .order_by(WireLogAudit.id.desc()).first())
    assert audit is not None
    assert MAC_KEY in json.loads(audit.detail or "{}")["match_key"]


def test_remove_tombstone_then_heartbeat_recreates(session):
    """删除 tombstone → 下一轮心跳重新建档/复活成功。"""
    p = wirelog.provision_host(session, display_name="tomb-2", operator="t")
    # 直接造占位 + 手动移除，拿到 tombstone
    dev = _seed_placeholder(session)
    _unregister(session, dev.device_id)
    for t in session.query(ComresDeviceTombstone).all():
        catalog.comres_tombstone_remove(session, t.match_key, actor_email="a@x")
    assert session.query(ComresDeviceTombstone).count() == 0

    r = _hb(session, p, mac=MAC, sn=SN)
    session.expire_all()
    assert r["ports"][0]["bound_device_id"] == dev.device_id
    d = session.get(Device, dev.device_id)
    assert d.status == DeviceStatus.PENDING
    assert d.retired_at is None


def test_normal_device_removal_writes_no_tombstone(session):
    """普通真实设备（非 comres- 前缀 / 非 comres_tcp）移除后行为不变。"""
    now = utcnow()
    d = Device(
        device_id=new_device_id(),
        display_name="QUAMING-53",
        sn="REAL-SN-1", mac="aa:bb:cc:dd:ee:ff",
        owner="t", status=DeviceStatus.AVAILABLE, health_level="L0",
        source="real", register_channel="manual",
        created_at=now, last_seen_at=now,
    )
    session.add(d)
    session.commit()
    r = _unregister(session, d.device_id)
    assert r["tombstoned"] is False
    assert session.query(ComresDeviceTombstone).count() == 0
    session.expire_all()
    assert session.get(Device, d.device_id).status == DeviceStatus.RETIRED


def test_repeat_removal_updates_not_duplicates(session):
    """重复移除同一占位 → tombstone 按 match_key 唯一，只更新 updated_at。"""
    dev = _seed_placeholder(session)
    _unregister(session, dev.device_id)
    first = session.query(ComresDeviceTombstone).filter_by(
        match_key=f"sn:{SN}").one()
    updated_1 = first.updated_at
    # 再造一个同身份占位再移除（复活场景）
    dev2 = _seed_placeholder(session, mac="fe:93:1a:fd:80:e1", sn=SN2,
                             name="comres-again")
    _unregister(session, dev2.device_id)
    second = session.query(ComresDeviceTombstone).filter_by(
        match_key=f"sn:{SN2}").one()
    assert second.created_by == "a@x"
    # 再次移除同一身份（如先恢复再移除）：upsert 不新增行
    _unregister(session, dev2.device_id)
    assert session.query(ComresDeviceTombstone).filter_by(
        match_key=f"sn:{SN2}").count() == 1


def test_heartbeat_skips_ignored_even_without_tombstone(session):
    """心跳复活/匹配路径对 status=ignored 一律跳过（tombstone 双保险之外）。"""
    p = wirelog.provision_host(session, display_name="tomb-ignored", operator="t")
    dev = _seed_placeholder(session)
    _unregister(session, dev.device_id)
    # 清掉 tombstone，只留 status=ignored
    for t in session.query(ComresDeviceTombstone).all():
        session.delete(t)
    session.commit()
    r = _hb(session, p, mac=MAC, sn=SN)
    session.expire_all()
    assert r["ports"][0].get("device_id") is None
    assert session.get(Device, dev.device_id).status == DeviceStatus.IGNORED
    b = (session.query(WireLogPortBinding)
         .filter_by(node_id=p["node_id"], com_name="COM4").one())
    assert b.bound_device_id is None


def test_manual_register_clears_tombstone_and_revives(session):
    """忽略 → 人工登记同一 MAC：tombstone 清除、设备 pending、可被心跳绑定。"""
    p = wirelog.provision_host(session, display_name="tomb-manual", operator="t")
    dev = _seed_placeholder(session)
    _unregister(session, dev.device_id)
    session.expire_all()
    assert session.get(Device, dev.device_id).status == DeviceStatus.IGNORED

    # 人工登记：放一个带真实 MAC 的注册表单（同 device_probe 产出的 probe 结构），
    # 命中同 mac/sn 的 ignored 记录
    from datetime import timedelta
    from app.domain.catalog import form_store, _RegistrationForm
    from app.utils import new_form_id
    form_id = new_form_id()
    form_store.put(_RegistrationForm(
        form_id=form_id, ip="10.0.0.9", port=5555,
        probe={"ip": "10.0.0.9", "adb_port": 5555,
               "source": "real", "level": "L3",
               "mac": MAC, "sn": SN, "model": None},
        created_at=utcnow(), expires_at=utcnow() + timedelta(minutes=30),
        agent_info="pytest/1",
    ))
    r = catalog.device_register(
        session, form_id, position_code="P1", owner="t",
        actor_email="a@x", display_name="REAL-NAME",
        agent_info="tester/1.0",
    )
    session.expire_all()
    d = session.get(Device, dev.device_id)
    assert d.status == DeviceStatus.PENDING
    assert d.retired_at is None
    assert session.query(ComresDeviceTombstone).count() == 0
    evs = session.query(AuditEvent).filter_by(
        action="tombstone_cleared_by_manual_register").all()
    assert evs and dev.device_id == evs[-1].device_id

    # 心跳可重新绑定
    hb = _hb(session, p, mac=MAC, sn=SN)
    assert hb["ports"][0]["bound_device_id"] == dev.device_id


def test_tombstone_list_and_remove_api(session):
    """忽略名单列表 + 恢复（删 tombstone）域函数行为。"""
    dev = _seed_placeholder(session)
    _unregister(session, dev.device_id)
    items = catalog.comres_tombstone_list(session)
    assert len(items) == 2
    items = catalog.comres_tombstone_list(session, q="comres-")
    assert len(items) == 2
    assert catalog.comres_tombstone_list(session, q="no-such-thing") == []
    items_all = catalog.comres_tombstone_list(session)
    assert items_all[0]["node_id"] is None or isinstance(items_all[0]["node_id"], str)
    key = items_all[0]["match_key"]
    r = catalog.comres_tombstone_remove(session, key, actor_email="a@x")
    assert r["revived"] is True
    session.expire_all()
    assert session.get(Device, dev.device_id).status == DeviceStatus.PENDING
    assert session.query(ComresDeviceTombstone).count() == 1
    with pytest.raises(catalog.DomainError):
        catalog.comres_tombstone_remove(session, key, actor_email="a@x")
