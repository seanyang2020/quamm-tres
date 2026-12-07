"""1.0.1：comres 忽略语义（设备身份优先）+ 陈旧自动占位 TTL。"""
from __future__ import annotations

from datetime import timedelta

import pytest

from app.constants import DeviceStatus
from app.domain import catalog, comres, wirelog
from app.domain.identity import comres_port_tombstone_key, mac_match_key
from app.migrations import migrate
from app.models import (
    AuditEvent,
    ComresDeviceTombstone,
    Device,
    Lease,
    Principal,
)
from app.utils import new_device_id, utcnow

MAC = "fe:93:1a:fd:a0:01"
SN = "TTL-SN-0001"
USB_A = "1a86:7523:1-9.2"
USB_B = "1a86:7523:1-8.1"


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


def _hb(session, p, *, com="COM4", mac="", sn="", ip="", usb=USB_A,
        local_ip="172.16.1.30", tcp_port=None):
    # 不同 COM 用不同 tcp_port，避免端点独占冲突
    if tcp_port is None:
        digits = "".join(ch for ch in com if ch.isdigit()) or "4"
        tcp_port = 9200 + int(digits)
    return comres.heartbeat(session, p["node_token"], {
        "node_id": p["node_id"], "local_ip": local_ip,
        "ports": [{
            "com": com, "endpoint": f"tcp://{local_ip}:{tcp_port}",
            "health_state": "online", "usb_serial": usb,
            "fingerprint": _fp(mac=mac, sn=sn, ip=ip),
        }],
    })


def _seed_stale(session, *, days_ago=10, status=DeviceStatus.OFFLINE,
                owner="system", registered_by="system", mac=MAC, sn=SN):
    now = utcnow()
    d = Device(
        device_id=new_device_id(),
        display_name=f"comres-{mac}",
        sn=sn, mac=mac, ip=None, owner=owner,
        registered_by=registered_by,
        status=status, health_level="L0", source="serial",
        register_channel="comres_tcp",
        created_at=now - timedelta(days=days_ago + 1),
        last_seen_at=now - timedelta(days=days_ago),
    )
    session.add(d)
    session.commit()
    return d


def test_port_tombstone_does_not_block_other_port(session):
    """端口规则只挡本口；换 USB 口同 MAC 仍可建档。"""
    p = wirelog.provision_host(session, display_name="ttl-port", operator="t")
    catalog.comres_port_tombstone_add(
        session, node_id=p["node_id"], com_name="COM28", usb_serial=USB_A,
        actor_email="a@x")
    n_before = session.query(Device).count()
    # 被挡：同口
    r1 = _hb(session, p, com="COM28", mac=MAC, sn=SN, usb=USB_A)
    session.expire_all()
    assert r1["ports"][0].get("device_id") is None
    assert session.query(Device).count() == n_before
    # 不被挡：换口
    r2 = _hb(session, p, com="COM21", mac=MAC, sn=SN, usb=USB_B)
    session.expire_all()
    assert r2["ports"][0]["bound_device_id"]
    assert session.query(Device).count() == n_before + 1


def test_device_tombstone_blocks_across_ports(session):
    """设备级规则跨端口命中：任意口同 MAC 都不建档。"""
    p = wirelog.provision_host(session, display_name="ttl-dev", operator="t")
    hb = _hb(session, p, com="COM28", mac=MAC, sn=SN, usb=USB_A)
    device_id = hb["ports"][0]["bound_device_id"]
    # 只写设备级（ignore_port=True → include_port=False）
    catalog.device_unregister(
        session, device_id, actor_email="a@x", is_admin=True, ignore_port=True)
    session.expire_all()
    keys = {t.match_key for t in session.query(ComresDeviceTombstone).all()}
    assert f"mac:{mac_match_key(MAC)}" in keys
    assert not any(k.startswith("port:") for k in keys)
    n_before = session.query(Device).count()
    r = _hb(session, p, com="COM21", mac=MAC, sn=SN, usb=USB_B)
    session.expire_all()
    assert r["ports"][0].get("device_id") is None
    assert session.query(Device).count() == n_before


def test_ttl_retires_without_tombstone(session):
    """TTL 回收只 retire，不写 tombstone；可被心跳复用复活。"""
    d = _seed_stale(session, days_ago=10, owner="172.16.10.25",
                    registered_by="172.16.10.25")
    r = comres.retire_stale_placeholders(session, days=7, actor="t")
    session.expire_all()
    assert r["retired_count"] == 1
    assert r["retired"][0]["device_id"] == d.device_id
    assert session.query(ComresDeviceTombstone).count() == 0
    dev = session.get(Device, d.device_id)
    assert dev.status == DeviceStatus.RETIRED
    assert dev.retired_at is not None
    evs = session.query(AuditEvent).filter_by(
        action="comres_placeholder_auto_retire").all()
    assert evs and evs[-1].device_id == d.device_id

    # 幂等：再跑不重复 retire
    r2 = comres.retire_stale_placeholders(session, days=7, actor="t")
    assert r2["retired_count"] == 0

    # 心跳可复用复活（无 tombstone）
    p = wirelog.provision_host(session, display_name="ttl-revive", operator="t")
    hb = _hb(session, p, mac=MAC, sn=SN)
    session.expire_all()
    assert hb["ports"][0]["bound_device_id"] == d.device_id
    assert session.get(Device, d.device_id).status == DeviceStatus.PENDING


def test_ttl_skips_fresh_human_and_leased(session):
    """未超龄 / 人工邮箱 / 有 active lease → 不回收。"""
    fresh = _seed_stale(session, days_ago=2, mac="aa:bb:cc:00:00:01", sn="F1")
    human = _seed_stale(session, days_ago=30, mac="aa:bb:cc:00:00:02", sn="H1",
                        owner="bob@x", registered_by="bob@x")
    leased = _seed_stale(session, days_ago=30, mac="aa:bb:cc:00:00:03", sn="L1")
    principal = session.query(Principal).first()
    session.add(Lease(
        lease_id=f"l-{leased.device_id}", device_id=leased.device_id,
        principal_id=principal.id, ttl_minutes=10,
        state="GRANTED", created_at=utcnow(),
    ))
    session.commit()
    r = comres.retire_stale_placeholders(session, days=7, actor="t")
    session.expire_all()
    assert r["retired_count"] == 0
    assert session.get(Device, fresh.device_id).status == DeviceStatus.OFFLINE
    assert session.get(Device, human.device_id).status == DeviceStatus.OFFLINE
    assert session.get(Device, leased.device_id).status == DeviceStatus.OFFLINE


def test_unregister_vs_purge_semantics(session):
    """unregister=ignored+设备级；purge 默认设备级+端口级；purge(keep=False)仅端口。"""
    p = wirelog.provision_host(session, display_name="ttl-sem", operator="t")
    hb = _hb(session, p, mac=MAC, sn=SN, usb=USB_A)
    did = hb["ports"][0]["bound_device_id"]
    catalog.device_unregister(
        session, did, actor_email="a@x", is_admin=True, ignore_port=True)
    session.expire_all()
    assert session.get(Device, did).status == DeviceStatus.IGNORED
    assert session.query(ComresDeviceTombstone).filter_by(kind="device").count() >= 1
    assert session.query(ComresDeviceTombstone).filter_by(kind="port").count() == 0

    # 清掉后重建再 purge
    for t in session.query(ComresDeviceTombstone).all():
        session.delete(t)
    session.commit()
    # 先恢复 ignored 才能再建同 mac？心跳会因 ignored 兜底跳过。
    # 换新 mac 建档再 purge。
    mac2 = "fe:93:1a:fd:a0:99"
    sn2 = "TTL-SN-PURGE"
    hb2 = _hb(session, p, mac=mac2, sn=sn2, usb=USB_B, com="COM9")
    did2 = hb2["ports"][0]["bound_device_id"]
    r = catalog.device_purge(session, did2, actor_email="a@x", is_admin=True)
    session.expire_all()
    assert r["keep_device_rule"] is True
    assert r["device_keys"]
    assert r["port_keys"]
    kinds = {t.kind for t in session.query(ComresDeviceTombstone).all()}
    assert "device" in kinds and "port" in kinds


def test_purge_stale_api_admin(db, session):
    """POST /api/comres/placeholders/purge-stale 需 admin；成功返回 counts。"""
    from fastapi.testclient import TestClient
    from app import web_auth
    from app.models import Credential

    _seed_stale(session, days_ago=14, mac="fe:93:1a:fd:b0:01", sn="API-TTL")
    s = db.session()
    try:
        admin = s.query(Credential).filter(Credential.role == "admin").first()
        user = s.query(Credential).filter(Credential.role != "admin").first()
        if admin is None or user is None:
            pytest.skip("need admin + non-admin credentials")
        admin_cookie = {web_auth.SESSION_COOKIE: web_auth.make_session(admin.id)}
        user_cookie = {web_auth.SESSION_COOKIE: web_auth.make_session(user.id)}
    finally:
        s.close()
    from app.main import app
    client = TestClient(app)
    assert client.post("/api/comres/placeholders/purge-stale").status_code == 401
    assert client.post(
        "/api/comres/placeholders/purge-stale", cookies=user_cookie,
    ).status_code == 403
    r = client.post(
        "/api/comres/placeholders/purge-stale?days=7", cookies=admin_cookie,
    )
    assert r.status_code == 200
    body = r.json()
    assert body["retired_count"] >= 1
    assert "scanned" in body and "retired" in body
