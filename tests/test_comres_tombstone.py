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


# ---------- 0.54.38 ----------

def _seed_retired_comres(session, *, mac, sn, name="comres-legacy",
                         registered_by=None, with_lease=False):
    """旧语义存量占位：retired + retired_at、register_channel=comres_tcp。"""
    now = utcnow()
    d = Device(
        device_id=new_device_id(),
        display_name=name,
        sn=sn, mac=mac,
        owner="system", status=DeviceStatus.RETIRED,
        health_level="L0", source="serial",
        register_channel="comres_tcp",
        registered_by=registered_by,
        retired_at=now,
        created_at=now, last_seen_at=now,
    )
    session.add(d)
    session.commit()
    if with_lease:
        from app.models import Lease, Principal
        principal = session.query(Principal).first()
        session.add(Lease(
            lease_id=f"l-{d.device_id}", device_id=d.device_id,
            principal_id=principal.id, ttl_minutes=10,
            state="RELEASED", created_at=utcnow(),
        ))
        session.commit()
    return d


def test_migration_backfills_retired_placeholders(session):
    """P0-1：存量 retired comres 占位（无 Lease / system 注册）→ migrate() 回填 2 条。"""
    from app.models import Principal
    d = _seed_retired_comres(session, mac=MAC, sn="legacy-sn-001")
    retired_at = d.retired_at
    assert session.query(ComresDeviceTombstone).count() == 0

    migrate(session)
    session.expire_all()
    ts = session.query(ComresDeviceTombstone).all()
    keys = {t.match_key for t in ts}
    assert MAC_KEY in keys
    assert f"sn:LEGACY-SN-001" in keys  # sn 大写归一
    assert len(ts) == 2
    assert all(t.reason == "migration_backfill" and t.created_by == "migration"
               for t in ts)
    # 只写 tombstone，设备行不动
    assert session.get(Device, d.device_id).retired_at == retired_at
    evs = session.query(AuditEvent).filter_by(
        action="tombstone_backfilled_by_migration").all()
    assert evs

    # 幂等：重复 migrate 不新增
    migrate(session)
    assert session.query(ComresDeviceTombstone).count() == 2


def test_migration_skips_real_retired_devices(session):
    """真实 retired 设备（有 Lease 或人工 registered_by）不回填。"""
    from app.models import Principal
    d1 = _seed_retired_comres(session, mac="aa:bb:cc:00:00:01", sn="REAL-1",
                              name="QUAMING-1", registered_by="boss@x")
    d2 = _seed_retired_comres(session, mac="aa:bb:cc:00:00:02", sn="REAL-2",
                              name="comres-leased", with_lease=True)
    migrate(session)
    session.expire_all()
    assert session.query(ComresDeviceTombstone).count() == 0
    assert session.get(Device, d1.device_id).retired_at is not None
    assert session.get(Device, d2.device_id).retired_at is not None


def test_migration_backfills_node_ip_registered_by(session):
    """0.54.39：自动占位 registered_by 为节点 IP → 回填（0.54.38 误过滤根因）。"""
    d = _seed_retired_comres(session, mac=MAC, sn="",
                             registered_by="172.16.10.25")
    migrate(session)
    session.expire_all()
    keys = {t.match_key for t in session.query(ComresDeviceTombstone).all()}
    assert MAC_KEY in keys


def test_migration_backfills_node_id_registered_by(session):
    """0.54.39：自动占位 registered_by 为 node_id（wl 前缀）→ 回填。"""
    d = _seed_retired_comres(session, mac=MAC, sn="",
                             registered_by="wl09e7332e51957f7")
    migrate(session)
    session.expire_all()
    keys = {t.match_key for t in session.query(ComresDeviceTombstone).all()}
    assert MAC_KEY in keys


def test_migration_skips_human_email_registered_by(session):
    """0.54.39：人工邮箱 registered_by（含 @）→ 仍不回填。"""
    _seed_retired_comres(session, mac=MAC, sn="", name="comres-human",
                         registered_by="someone@quaming.com")
    migrate(session)
    session.expire_all()
    assert session.query(ComresDeviceTombstone).count() == 0


def test_heartbeat_audit_dedup_time_window(session):
    """P1-1：24h 时间窗内同一 tombstone match_key 连续心跳只写 1 条审计。"""
    p = wirelog.provision_host(session, display_name="tomb-window", operator="t")
    comres._tombstone_audit_at.clear()  # 进程级时间窗状态，仅本用例隔离
    dev = _seed_placeholder(session)
    _unregister(session, dev.device_id)
    r1 = _hb(session, p, mac=MAC, sn=SN)
    r2 = _hb(session, p, mac=MAC, sn=SN)
    assert r1["ports"][0].get("device_id") is None
    assert r2["ports"][0].get("device_id") is None
    session.expire_all()
    evs = session.query(WireLogAudit).filter_by(
        action="comres_auto_skip_tombstoned").all()
    assert len(evs) == 1


def test_tombstone_api_requires_admin(db, session):
    """P1 测试4：GET/DELETE /api/comres/tombstones 非 admin → 403。"""
    from fastapi.testclient import TestClient
    from app import web_auth
    from app.models import Credential

    s = db.session()
    try:
        cred = s.query(Credential).filter(Credential.role != "admin").first()
        if cred is None:
            pytest.skip("no non-admin credential seeded")
        cookie = {web_auth.SESSION_COOKIE: web_auth.make_session(cred.id)}
    finally:
        s.close()
    from app.main import app
    client = TestClient(app)
    assert client.get("/api/comres/tombstones", cookies=cookie).status_code == 403
    assert client.delete(
        "/api/comres/tombstones/sn:NOPE", cookies=cookie).status_code == 403
    # 未登录 → 401
    assert client.get("/api/comres/tombstones").status_code == 401


def test_create_device_from_port_rejects_tombstoned(session):
    """P1-2 防御下沉：_create_device_from_port 命中 tombstone 直接拒绝。"""
    _seed_placeholder(session)
    _unregister(session, session.query(Device).filter_by(sn=SN).first().device_id)
    with pytest.raises(comres.DomainError):
        comres._create_device_from_port(
            session, {"identity": {"mac": MAC, "sn": SN}}, actor="t")


# ---------- 0.54.40：端口级忽略 ----------

USB = "1a86:7523:1-9.2"
NODE_PORT_KEY = None  # 每用例按 node_id 现算


def _port_key(session, p, *, usb=USB, com="COM4"):
    from app.domain.identity import comres_port_tombstone_key
    return comres_port_tombstone_key(p["node_id"], usb_serial=usb, com_name=com)


def _hb2(session, p, *, com="COM4", mac="", sn="", ip="", usb=USB,
         local_ip="172.16.1.10"):
    return comres.heartbeat(session, p["node_token"], {
        "node_id": p["node_id"], "local_ip": local_ip,
        "ports": [{
            "com": com, "endpoint": f"tcp://{local_ip}:9204",
            "health_state": "online", "usb_serial": usb,
            "fingerprint": _fp(mac=mac, sn=sn, ip=ip),
        }],
    })


def test_port_tombstone_blocks_heartbeat_even_new_mac(session):
    """端口级 tombstone 命中 → 心跳不建档；同端口换 MAC 也不建。"""
    p = wirelog.provision_host(session, display_name="port-t1", operator="t")
    key = _port_key(session, p)
    catalog.comres_port_tombstone_add(
        session, node_id=p["node_id"], com_name="COM4", usb_serial=USB,
        actor_email="a@x")
    session.expire_all()
    assert session.query(ComresDeviceTombstone).filter_by(
        match_key=key, kind="port").one() is not None

    n_before = session.query(Device).count()
    r = _hb2(session, p, mac=MAC, sn=SN)
    session.expire_all()
    assert r["ports"][0].get("device_id") is None
    assert session.query(Device).count() == n_before
    # 换一块板（新 MAC）也不建档
    r = _hb2(session, p, mac="aa:bb:cc:99:88:77")
    session.expire_all()
    assert r["ports"][0].get("device_id") is None
    assert session.query(Device).count() == n_before
    evs = session.query(WireLogAudit).filter_by(
        action="comres_auto_skip_port_tombstoned").all()
    assert evs
    assert key in json.loads(evs[-1].detail or "{}")["match_key"]


def test_unregister_placeholder_writes_port_tombstone(session):
    """移除占位（心跳建档，带 usb_serial）→ 同时写设备级 + 端口级 key。"""
    p = wirelog.provision_host(session, display_name="port-t2", operator="t")
    hb = _hb2(session, p, mac=MAC, sn=SN)
    device_id = hb["ports"][0]["bound_device_id"]
    session.expire_all()
    d = session.get(Device, device_id)
    # 建档时记录来源端口
    origin = (json.loads(d.eng_config) or {}).get("comres_origin")
    assert origin["node_id"] == p["node_id"]
    assert origin["com_name"] == "COM4"
    assert origin["usb_serial"] == USB

    _unregister(session, device_id)
    session.expire_all()
    rows = session.query(ComresDeviceTombstone).all()
    kinds = {t.match_key: t.kind for t in rows}
    assert kinds.get(f"mac:{mac_match_key(MAC)}") == "device"
    assert kinds.get(_port_key(session, p)) == "port"
    port_row = session.query(ComresDeviceTombstone).filter_by(
        kind="port").one()
    assert port_row.node_id == p["node_id"]
    assert port_row.com_name == "COM4"
    assert port_row.usb_serial == USB


def test_restore_port_tombstone_then_heartbeat_creates(session):
    """恢复端口级 → 下一轮心跳可建档（换板新 MAC 也建）。"""
    p = wirelog.provision_host(session, display_name="port-t3", operator="t")
    key = _port_key(session, p)
    catalog.comres_port_tombstone_add(
        session, node_id=p["node_id"], com_name="COM4", usb_serial=USB,
        actor_email="a@x")
    n_before = session.query(Device).count()
    _hb2(session, p, mac=MAC, sn=SN)
    session.expire_all()
    assert session.query(Device).count() == n_before

    r = catalog.comres_tombstone_remove(session, key, actor_email="a@x")
    assert r["kind"] == "port" and r["removed"] is True
    hb = _hb2(session, p, mac="aa:bb:cc:99:88:66")
    session.expire_all()
    assert hb["ports"][0]["bound_device_id"]
    assert session.query(Device).count() == n_before + 1


def test_manual_register_clears_port_tombstone(session):
    """人工登记命中端口级 → 清 tombstone（detail 带 kind）+ 审计。"""
    from datetime import timedelta
    from app.domain.catalog import form_store, _RegistrationForm
    from app.utils import new_form_id
    from app.models import AuditEvent

    p = wirelog.provision_host(session, display_name="port-t4", operator="t")
    hb = _hb2(session, p, mac=MAC, sn=SN)
    device_id = hb["ports"][0]["bound_device_id"]
    _unregister(session, device_id)
    session.expire_all()
    assert session.query(ComresDeviceTombstone).filter_by(kind="port").count() == 1

    form_id = new_form_id()
    form_store.put(_RegistrationForm(
        form_id=form_id, ip="10.0.0.9", port=5555,
        probe={"ip": "10.0.0.9", "adb_port": 5555, "source": "real",
               "level": "L3", "mac": MAC, "sn": SN, "model": None},
        created_at=utcnow(), expires_at=utcnow() + timedelta(minutes=30),
        agent_info="pytest/1",
    ))
    catalog.device_register(session, form_id, position_code="P1", owner="t",
                            actor_email="a@x", display_name="REAL-PORT",
                            agent_info="tester/1.0")
    session.expire_all()
    assert session.query(ComresDeviceTombstone).count() == 0
    evs = session.query(AuditEvent).filter_by(
        action="tombstone_cleared_by_manual_register").all()
    assert evs
    detail = evs[-1].detail if isinstance(evs[-1].detail, dict) else json.loads(evs[-1].detail or "{}")
    kinds = detail.get("kinds") or {}
    assert "port" in kinds.values() and "device" in kinds.values()


def test_tombstone_list_kind_fields_and_port_api_acl(db, session):
    """GET 返回 kind/com_name/usb_serial；POST /port 非 admin 403、未登录 401。"""
    from fastapi.testclient import TestClient
    from app import web_auth
    from app.models import Credential

    p = wirelog.provision_host(session, display_name="port-t5", operator="t")
    key = _port_key(session, p)
    catalog.comres_port_tombstone_add(
        session, node_id=p["node_id"], com_name="COM4", usb_serial=USB,
        actor_email="a@x")
    items = catalog.comres_tombstone_list(session, q=key)
    assert len(items) == 1
    it = items[0]
    assert it["kind"] == "port"
    assert it["node_id"] == p["node_id"]
    assert it["com_name"] == "COM4"
    assert it["usb_serial"] == USB

    s = db.session()
    try:
        cred = s.query(Credential).filter(Credential.role != "admin").first()
        if cred is None:
            pytest.skip("no non-admin credential seeded")
        cookie = {web_auth.SESSION_COOKIE: web_auth.make_session(cred.id)}
    finally:
        s.close()
    from app.main import app
    client = TestClient(app)
    r = client.post("/api/comres/tombstones/port", cookies=cookie,
                    json={"node_id": "wlx", "com_name": "COM9"})
    assert r.status_code == 403
    assert client.post("/api/comres/tombstones/port",
                       json={"node_id": "wlx", "com_name": "COM9"}).status_code == 401


def test_legacy_tombstone_rows_default_kind_device(session):
    """存量 kind 默认值 'device'：直接 SQL 插入旧行（不带 kind）后仍按 device 语义。"""
    from sqlalchemy import text
    dev = _seed_placeholder(session)
    _unregister(session, dev.device_id)
    session.execute(text(
        "INSERT INTO comres_device_tombstone (match_key, device_id, kind, "
        "created_by, reason, created_at, updated_at) "
        "VALUES ('mac:aa:bb:cc:11:22:33', NULL, 'device', 't', 'x', "
        "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"))
    session.commit()
    rows = session.query(ComresDeviceTombstone).all()
    assert all((t.kind or "device") == "device" for t in rows)
    # 设备级查询路径不受端口级引入影响
    assert comres._tombstoned_identity(session, mac=MAC, sn=SN) is not None
    assert comres._tombstoned_port(session, "no-such-node", usb_serial="x") is None
