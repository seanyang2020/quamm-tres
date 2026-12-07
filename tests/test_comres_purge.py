"""0.54.41 / 1.0.1：comres 占位设备「彻底移除」（硬删 + 设备/端口规则）。

- purge 物理删除 device 行与仅属于它的子表数据（device_serial_port / serial_action /
  serial_state / serial_log_cursor / lease 等），审计留档 comres_device_purged；
- 1.0.1 默认同时写设备级 + 端口级 tombstone；换口也不再建档；
- ``keep_device_rule=False`` 回退旧语义（仅端口、清设备级）；
- 真实设备 / 有 active lease → 409；非 admin → 403。
"""
from __future__ import annotations

import json

import pytest

from app.constants import DeviceStatus
from app.domain import catalog, comres, wirelog
from app.models import (
    AuditEvent,
    ComresDeviceTombstone,
    Device,
    DeviceSerialPort,
    Lease,
    Principal,
    SerialAction,
    SerialState,
    WireLogPortBinding,
)
from app.domain.identity import comres_port_tombstone_key, mac_match_key
from app.utils import new_device_id, utcnow

MAC = "fe:93:1a:fd:90:e0"
SN = "ADAPTER-SN-PURGE-1"
USB = "1a86:7523:1-9.9"


@pytest.fixture
def session(db):
    s = db.session()
    migrate = None
    from app.migrations import migrate as _m
    _m(s)
    yield s
    s.close()


def _fp(mac="", sn="", ip=""):
    return {
        "schema": "fp.v1", "verdict": "ok",
        "identity": {"mac": mac, "sn": sn, "ip": ip},
        "net": [], "system": {}, "raw": {}, "errors": [],
    }


def _hb(session, p, *, com="COM4", mac="", sn="", ip="", usb=USB,
        local_ip="172.16.1.20"):
    return comres.heartbeat(session, p["node_token"], {
        "node_id": p["node_id"], "local_ip": local_ip,
        "ports": [{
            "com": com, "endpoint": f"tcp://{local_ip}:9204",
            "health_state": "online", "usb_serial": usb,
            "fingerprint": _fp(mac=mac, sn=sn, ip=ip),
        }],
    })


def _seed_placeholder(session, *, mac=MAC, sn=SN, name=None) -> Device:
    now = utcnow()
    d = Device(
        device_id=new_device_id(),
        display_name=name or f"comres-{sn}",
        sn=sn, mac=mac, ip=None, owner="system",
        status=DeviceStatus.PENDING, health_level="L0",
        source="serial", register_channel="comres_tcp",
        created_at=now, last_seen_at=now,
    )
    session.add(d)
    session.commit()
    return d


def _seed_children(session, device_id: str) -> None:
    """给占位设备挂子表数据，验证 purge 一并硬删。"""
    port = DeviceSerialPort(device_id=device_id, slot=1, role="log",
                            transport="tcp", endpoint="tcp://172.16.1.20:9204",
                            port_name="COM4", created_at=utcnow())
    session.add(port)
    session.flush()
    session.add(SerialAction(port_id=port.id, action_key="reboot",
                             steps=[{"cmd": "reboot"}]))
    session.add(SerialState(device_id=device_id))
    session.commit()


def _port_key(p, *, com="COM4", usb=USB):
    return comres_port_tombstone_key(p["node_id"], usb_serial=usb, com_name=com)


def test_purge_placeholder_hard_deletes(session):
    """占位彻底移除：device 行不存在、子表清空、审计留档；
    1.0.1 默认同时写设备级 + 端口级 tombstone。"""
    p = wirelog.provision_host(session, display_name="purge-1", operator="t")
    hb = _hb(session, p, mac=MAC, sn=SN)
    device_id = hb["ports"][0]["bound_device_id"]
    assert device_id
    _seed_children(session, device_id)
    session.expire_all()
    r = catalog.device_purge(session, device_id, actor_email="a@x", is_admin=True)
    assert r["purged"] is True
    assert r["port_keys"] == [_port_key(p)]
    assert f"mac:{mac_match_key(MAC)}" in r["device_keys"]
    assert r["keep_device_rule"] is True
    session.expire_all()

    assert session.get(Device, device_id) is None
    assert session.query(DeviceSerialPort).filter_by(device_id=device_id).count() == 0
    assert session.query(SerialState).filter_by(device_id=device_id).count() == 0
    assert session.query(SerialAction).join(
        DeviceSerialPort, SerialAction.port_id == DeviceSerialPort.id
    ).filter(DeviceSerialPort.device_id == device_id).count() == 0
    b = (session.query(WireLogPortBinding)
         .filter_by(node_id=p["node_id"], com_name="COM4").one())
    assert b.bound_device_id is None

    evs = session.query(AuditEvent).filter_by(action="comres_device_purged").all()
    assert evs
    detail = evs[-1].detail if isinstance(evs[-1].detail, dict) else json.loads(evs[-1].detail or "{}")
    assert detail["display_name"].startswith("comres-")
    assert detail["mac"] == MAC
    assert detail["node"] == p["node_id"]
    assert detail["operator"] == "a@x"
    assert _port_key(p) in detail["port_keys"]
    assert detail["keep_device_rule"] is True

    rows = session.query(ComresDeviceTombstone).all()
    kinds = {t.match_key: t.kind for t in rows}
    assert kinds.get(_port_key(p)) == "port"
    assert kinds.get(f"mac:{mac_match_key(MAC)}") == "device"
    assert kinds.get(f"sn:{SN}") == "device"
    port_row = session.query(ComresDeviceTombstone).filter_by(kind="port").one()
    assert port_row.node_id == p["node_id"]
    assert port_row.com_name == "COM4"
    assert port_row.usb_serial == USB
    assert port_row.created_by == "a@x"
    # 端口行不挂已删设备信息
    assert port_row.device_id is None
    assert port_row.display_name is None


def test_purge_then_heartbeat_no_recreate(session):
    """彻底移除后心跳（含同口换 MAC）不建档。"""
    p = wirelog.provision_host(session, display_name="purge-2", operator="t")
    hb = _hb(session, p, mac=MAC, sn=SN)
    device_id = hb["ports"][0]["bound_device_id"]
    catalog.device_purge(session, device_id, actor_email="a@x", is_admin=True)
    session.expire_all()
    n_before = session.query(Device).count()

    r = _hb(session, p, mac=MAC, sn=SN)
    session.expire_all()
    assert r["ports"][0].get("device_id") is None
    assert session.query(Device).count() == n_before

    # 同口换板（新 MAC）也不建档
    r = _hb(session, p, mac="aa:bb:cc:99:99:77", sn="NEW-BOARD-SN")
    session.expire_all()
    assert r["ports"][0].get("device_id") is None
    assert session.query(Device).count() == n_before


def test_restore_port_tombstone_then_heartbeat_creates(session):
    """恢复端口 + 设备级规则后 → 下一轮心跳可正常自动建档。"""
    p = wirelog.provision_host(session, display_name="purge-3", operator="t")
    hb = _hb(session, p, mac=MAC, sn=SN)
    device_id = hb["ports"][0]["bound_device_id"]
    r = catalog.device_purge(session, device_id, actor_email="a@x", is_admin=True)
    session.expire_all()
    assert session.query(ComresDeviceTombstone).filter_by(kind="port").count() == 1
    n_before = session.query(Device).count()
    _hb(session, p, mac="aa:bb:cc:aa:aa:01")
    session.expire_all()
    assert session.query(Device).count() == n_before

    res = catalog.comres_tombstone_remove(session, r["port_keys"][0], actor_email="a@x")
    assert res["kind"] == "port" and res["removed"] is True
    # 换新 MAC/SN：旧设备级规则不挡新板；端口规则已清 → 可建档
    hb2 = _hb(session, p, mac="aa:bb:cc:aa:aa:02", sn="NEW-SN-2")
    session.expire_all()
    assert hb2["ports"][0]["bound_device_id"]
    assert session.query(Device).count() == n_before + 1


def test_purge_keep_device_rule_false_only_port(session):
    """keep_device_rule=False：旧语义——只留端口规则，清掉设备级。"""
    p = wirelog.provision_host(session, display_name="purge-old", operator="t")
    hb = _hb(session, p, mac=MAC, sn=SN)
    device_id = hb["ports"][0]["bound_device_id"]
    r = catalog.device_purge(
        session, device_id, actor_email="a@x", is_admin=True,
        keep_device_rule=False,
    )
    session.expire_all()
    assert r["device_keys"] == []
    assert r["keep_device_rule"] is False
    rows = session.query(ComresDeviceTombstone).all()
    assert len(rows) == 1 and rows[0].kind == "port"
    assert f"mac:{mac_match_key(MAC)}" not in {t.match_key for t in rows}


def test_purge_then_other_port_no_recreate(session):
    """1.0.1：purge 后换 USB 口（不同 usb_serial）同 MAC 也不再建档。"""
    p = wirelog.provision_host(session, display_name="purge-xport", operator="t")
    hb = _hb(session, p, mac=MAC, sn=SN, usb=USB, com="COM4")
    device_id = hb["ports"][0]["bound_device_id"]
    catalog.device_purge(session, device_id, actor_email="a@x", is_admin=True)
    session.expire_all()
    n_before = session.query(Device).count()
    # 新口 COM21 / 新适配器序列号
    r = _hb(session, p, mac=MAC, sn=SN, usb="1a86:7523:1-9.9", com="COM21")
    session.expire_all()
    assert r["ports"][0].get("device_id") is None
    assert session.query(Device).count() == n_before


def test_purge_rejects_real_device_and_leased_placeholder(session):
    """真实设备 purge 被拒（PURGE_NOT_PLACEHOLDER）；有 active lease 的占位也被拒。"""
    now = utcnow()
    d = Device(
        device_id=new_device_id(), display_name="QUAMING-53",
        sn="REAL-SN-PURGE", mac="aa:bb:cc:dd:ee:01", owner="t",
        status=DeviceStatus.AVAILABLE, health_level="L0", source="real",
        register_channel="manual", created_at=now, last_seen_at=now,
    )
    session.add(d)
    session.commit()
    with pytest.raises(catalog.DomainError) as ei:
        catalog.device_purge(session, d.device_id, actor_email="a@x", is_admin=True)
    assert ei.value.code == "PURGE_NOT_PLACEHOLDER"
    assert session.get(Device, d.device_id) is not None

    dev = _seed_placeholder(session, mac="fe:93:1a:fd:90:e2", sn="LEASED-SN",
                            name="comres-leased")
    principal = session.query(Principal).first()
    session.add(Lease(lease_id=f"l-{dev.device_id}", device_id=dev.device_id,
                      principal_id=principal.id, ttl_minutes=10,
                      state="GRANTED", created_at=utcnow()))
    session.commit()
    with pytest.raises(catalog.DomainError) as ei2:
        catalog.device_purge(session, dev.device_id, actor_email="a@x", is_admin=True)
    assert ei2.value.code == "HAS_ACTIVE_LEASE"
    assert session.get(Device, dev.device_id) is not None


def test_purge_requires_admin_domain_and_api(db, session):
    """域函数非 admin → FORBIDDEN；API 非 admin → 403、未登录 → 401。"""
    dev = _seed_placeholder(session)
    with pytest.raises(catalog.DomainError) as ei:
        catalog.device_purge(session, dev.device_id, actor_email="u@x", is_admin=False)
    assert ei.value.code == "FORBIDDEN"
    assert session.get(Device, dev.device_id) is not None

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
    r = client.delete(f"/api/devices/{dev.device_id}/purge", cookies=cookie)
    assert r.status_code == 403
    r = client.delete(f"/api/devices/{dev.device_id}/purge")
    assert r.status_code == 401
