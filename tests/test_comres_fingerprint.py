"""t981：设备指纹落库 / 匹配顺序 MAC→SN→IP / resources 与单查接口。"""
from __future__ import annotations

import json

import pytest
from sqlalchemy import inspect
from starlette.testclient import TestClient

from app import web_auth
from app.domain import comres, wirelog
from app.migrations import migrate
from app.models import Credential, Device, Principal, WireLogAudit, WireLogPortBinding
from app.utils import utcnow, new_device_id


@pytest.fixture
def session(db):
    s = db.session()
    migrate(s)
    yield s
    s.close()


@pytest.fixture
def client(db):
    s = db.session()
    try:
        migrate(s)
    finally:
        s.close()
    from app.main import app
    return TestClient(app)


@pytest.fixture
def admin_cookie(db):
    s = db.session()
    try:
        cred = s.query(Credential).filter_by(role="admin").first()
        if cred is None:
            cred = s.query(Credential).first()
            assert cred is not None
            p = s.get(Principal, cred.principal_id)
            p.is_admin = True
            cred.role = "admin"
            s.commit()
        return {web_auth.SESSION_COOKIE: web_auth.make_session(cred.id)}
    finally:
        s.close()


def _prov(session, name="fp-n"):
    return wirelog.provision_host(session, display_name=name, operator="t")


def _seed_device(session, *, sn=None, mac=None, ip=None) -> Device:
    now = utcnow()
    d = Device(
        device_id=new_device_id(),
        display_name=f"dev-{sn or mac or ip}",
        sn=sn,
        mac=mac,
        ip=ip,
        owner="t",
        status="available",
        health_level="L0",
        source="serial",
        register_channel="manual",
        created_at=now,
        last_seen_at=now,
    )
    session.add(d)
    session.commit()
    return d


def _sample_fp(**overrides):
    fp = {
        "schema": "fp.v1",
        "collected_at": "2026-11-22T07:00:00Z",
        "source": "probe",
        "pattern_id": "linux-generic",
        "verdict": "ok",
        "identity": {
            "mac": "aa:bb:cc:dd:ee:01",
            "mac_iface": "wlan0",
            "sn": "SN-FP-001",
            "ip": "10.9.1.10",
            "ip_iface": "wlan0",
        },
        "net": [
            {"iface": "wlan0", "mac": "aa:bb:cc:dd:ee:01", "ip": "10.9.1.10", "up": True},
            {"iface": "eth0", "mac": "aa:bb:cc:dd:ee:02", "ip": "10.9.1.11", "up": False},
        ],
        "system": {
            "os": "Linux", "kernel": "5.15.0", "hostname": "dut-1",
            "project": "demo", "model": "X1",
            "build_info": "build-1", "proc_version": "Linux version 5.15",
            "uname": "Linux dut-1 5.15.0",
        },
        "raw": {
            "uname": "Linux dut-1 5.15.0",
            "cmdline": "console=ttyS0",
            "build_info": "build-1",
            "ifconfig": "wlan0 ...",
        },
        "errors": [],
    }
    fp.update(overrides)
    return fp


def test_migrate_fingerprint_column_idempotent(session):
    migrate(session)
    migrate(session)
    cols = {c["name"] for c in inspect(session.get_bind()).get_columns("wl_port_binding")}
    assert "fingerprint_json" in cols


def test_register_persists_fingerprint_and_backfill(session):
    p = _prov(session, "fp-reg")
    fp = _sample_fp()
    r = comres.register(session, p["node_token"], {
        "node_id": p["node_id"], "local_ip": "10.9.0.1",
        "ports": [{
            "com": "COM-FP1", "endpoint": "tcp://10.9.0.1:9401",
            "health_state": "online",
            "fingerprint": fp,
        }],
    })
    assert r["ok"] is True
    b = (session.query(WireLogPortBinding)
         .filter_by(node_id=p["node_id"], com_name="COM-FP1").one())
    stored = json.loads(b.fingerprint_json)
    assert stored["schema"] == "fp.v1"
    assert stored["verdict"] == "ok"
    assert b.shell_mac == "aa:bb:cc:dd:ee:01"
    assert b.shell_ip == "10.9.1.10"

    audits = (session.query(WireLogAudit)
              .filter_by(node_id=p["node_id"], action="comres_fingerprint_update")
              .all())
    assert len(audits) == 1
    detail = json.loads(audits[0].detail)
    assert detail["first"] is True
    assert detail["verdict"] == "ok"


def test_heartbeat_without_fingerprint_keeps_old(session):
    p = _prov(session, "fp-keep")
    fp = _sample_fp(verdict="partial")
    comres.register(session, p["node_token"], {
        "node_id": p["node_id"], "local_ip": "10.9.0.2",
        "ports": [{
            "com": "COM-KEEP", "endpoint": "tcp://10.9.0.2:9402",
            "health_state": "online", "fingerprint": fp,
        }],
    })
    b = (session.query(WireLogPortBinding)
         .filter_by(node_id=p["node_id"], com_name="COM-KEEP").one())
    old = b.fingerprint_json
    assert old

    comres.heartbeat(session, p["node_token"], {
        "node_id": p["node_id"], "local_ip": "10.9.0.2",
        "ports": [{
            "com": "COM-KEEP", "endpoint": "tcp://10.9.0.2:9402",
            "health_state": "online",
            # 无 fingerprint
        }],
    })
    session.refresh(b)
    assert b.fingerprint_json == old
    assert json.loads(b.fingerprint_json)["verdict"] == "partial"


def test_identity_backfill_only_when_shell_empty(session):
    p = _prov(session, "fp-bf")
    fp = _sample_fp()
    comres.register(session, p["node_token"], {
        "node_id": p["node_id"], "local_ip": "10.9.0.3",
        "ports": [{
            "com": "COM-BF", "endpoint": "tcp://10.9.0.3:9403",
            "health_state": "online",
            "mac": "11:22:33:44:55:66",
            "ip": "10.9.0.99",
            "fingerprint": fp,
        }],
    })
    b = (session.query(WireLogPortBinding)
         .filter_by(node_id=p["node_id"], com_name="COM-BF").one())
    # 顶层 mac/ip 已写入，identity 不覆盖
    assert b.shell_mac == "11:22:33:44:55:66"
    assert b.shell_ip == "10.9.0.99"


def test_match_mac_beats_sn(session):
    """同端口同时带 MAC(命中 A) 与 SN(命中 B) → 应以 MAC 优先。"""
    p = _prov(session, "fp-ord")
    mac_dev = _seed_device(session, mac="aa:bb:cc:11:22:33", sn="SN-OTHER")
    sn_dev = _seed_device(session, sn="SN-TARGET", mac="ff:ff:ff:00:00:01")
    assert mac_dev.device_id != sn_dev.device_id

    r = comres.register(session, p["node_token"], {
        "node_id": p["node_id"], "local_ip": "10.9.0.4",
        "ports": [{
            "com": "COM-ORD", "endpoint": "tcp://10.9.0.4:9404",
            "health_state": "online",
            "sn": "SN-TARGET",
            "mac": "aa:bb:cc:11:22:33",
        }],
    })
    port = r["ports"][0]
    assert port["bound_device_id"] == mac_dev.device_id
    # allocated_by 含 basis
    b = (session.query(WireLogPortBinding)
         .filter_by(node_id=p["node_id"], com_name="COM-ORD").one())
    assert (b.allocated_by or "").startswith("auto:mac")


def test_match_sn_beats_ip(session):
    p = _prov(session, "fp-snip")
    sn_dev = _seed_device(session, sn="SN-WIN", ip="10.1.1.1")
    ip_dev = _seed_device(session, sn="SN-LOSE", ip="10.9.9.9")

    r = comres.register(session, p["node_token"], {
        "node_id": p["node_id"], "local_ip": "10.9.0.5",
        "ports": [{
            "com": "COM-SNIP", "endpoint": "tcp://10.9.0.5:9405",
            "health_state": "online",
            "sn": "SN-WIN",
            "ip": "10.9.9.9",
        }],
    })
    assert r["ports"][0]["bound_device_id"] == sn_dev.device_id
    assert r["ports"][0]["bound_device_id"] != ip_dev.device_id
    b = (session.query(WireLogPortBinding)
         .filter_by(node_id=p["node_id"], com_name="COM-SNIP").one())
    assert (b.allocated_by or "").startswith("auto:sn")


def test_match_fp_mac_basis(session):
    p = _prov(session, "fp-basis")
    mac_dev = _seed_device(session, mac="aa:bb:cc:dd:ee:01")
    sn_dev = _seed_device(session, sn="SN-TOP-ONLY")

    # 顶层 SN 命中 sn_dev；fingerprint.identity.mac 命中 mac_dev → MAC 优先
    fp = _sample_fp()
    fp["identity"] = {
        **fp["identity"],
        "sn": "SN-UNUSED",  # 避免回填撞 sn_dev 唯一约束
    }
    r = comres.register(session, p["node_token"], {
        "node_id": p["node_id"], "local_ip": "10.9.0.6",
        "ports": [{
            "com": "COM-BASIS", "endpoint": "tcp://10.9.0.6:9406",
            "health_state": "online",
            "sn": "SN-TOP-ONLY",
            "fingerprint": fp,
        }],
    })
    assert r["ports"][0]["bound_device_id"] == mac_dev.device_id
    assert r["ports"][0]["bound_device_id"] != sn_dev.device_id
    b = (session.query(WireLogPortBinding)
         .filter_by(node_id=p["node_id"], com_name="COM-BASIS").one())
    assert b.allocated_by == "auto:fp_mac"


def test_resources_returns_fingerprint_fields(session, client, admin_cookie):
    p = _prov(session, "fp-res")
    comres.register(session, p["node_token"], {
        "node_id": p["node_id"], "local_ip": "10.9.0.7",
        "ports": [{
            "com": "COM-RES", "endpoint": "tcp://10.9.0.7:9407",
            "health_state": "online",
            "fingerprint": _sample_fp(verdict="failed"),
        }],
    })
    view = comres.list_resources(session)
    hit = [x for x in (view["pool"] + view["bound"] + view["allocated"]
                       + view["inactive"])
           if x["node_id"] == p["node_id"] and x["com"] == "COM-RES"]
    assert hit
    assert hit[0]["fp_verdict"] == "failed"
    assert isinstance(hit[0]["fingerprint"], dict)
    assert hit[0]["fingerprint"]["schema"] == "fp.v1"

    # HTTP 单查
    b = (session.query(WireLogPortBinding)
         .filter_by(node_id=p["node_id"], com_name="COM-RES").one())
    resp = client.get(
        f"/api/comres/ports/{p['node_id']}/{b.slot}/fingerprint",
        cookies=admin_cookie,
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["fp_verdict"] == "failed"
    assert body["fingerprint"]["identity"]["mac"] == "aa:bb:cc:dd:ee:01"


def test_fingerprint_change_audits_cleared_fields(session):
    p = _prov(session, "fp-clr")
    fp1 = _sample_fp()
    comres.register(session, p["node_token"], {
        "node_id": p["node_id"], "local_ip": "10.9.0.8",
        "ports": [{
            "com": "COM-CLR", "endpoint": "tcp://10.9.0.8:9408",
            "health_state": "online", "fingerprint": fp1,
        }],
    })
    fp2 = _sample_fp(verdict="partial")
    fp2["identity"] = {
        "mac": "aa:bb:cc:dd:ee:01",
        "mac_iface": "wlan0",
        "sn": "",  # SN 变为空
        "ip": "10.9.1.10",
        "ip_iface": "wlan0",
    }
    comres.heartbeat(session, p["node_token"], {
        "node_id": p["node_id"], "local_ip": "10.9.0.8",
        "ports": [{
            "com": "COM-CLR", "endpoint": "tcp://10.9.0.8:9408",
            "health_state": "online", "fingerprint": fp2,
        }],
    })
    audits = (session.query(WireLogAudit)
              .filter_by(node_id=p["node_id"], action="comres_fingerprint_update")
              .order_by(WireLogAudit.id).all())
    assert len(audits) == 2
    detail = json.loads(audits[1].detail)
    assert detail["first"] is False
    assert "identity.sn" in detail["cleared_fields"]


def test_register_ignores_empty_fingerprint(session):
    """空壳指纹（只有 schema/verdict，无任何身份与系统字段）不得入库，也不得覆盖旧值。"""
    p = _prov(session, "fp-empty")
    fp = _sample_fp()
    comres.register(session, p["node_token"], {
        "node_id": p["node_id"], "local_ip": "10.9.0.1",
        "ports": [{"com": "COM-EMP", "endpoint": "tcp://10.9.0.1:9411",
                   "health_state": "online", "fingerprint": fp}],
    })
    b = (session.query(WireLogPortBinding)
         .filter_by(node_id=p["node_id"], com_name="COM-EMP").one())
    assert b.fingerprint_json is not None

    shell = {
        "schema": "fp.v1", "verdict": "failed",
        "identity": {"mac": "", "sn": "", "ip": ""},
        "net": [],
        "system": {"os": "", "kernel": "", "hostname": "", "project": "",
                   "model": "", "build_info": "", "uname": "", "proc_version": ""},
        "raw": {}, "errors": [],
    }
    comres.register(session, p["node_token"], {
        "node_id": p["node_id"], "local_ip": "10.9.0.1",
        "ports": [{"com": "COM-EMP", "endpoint": "tcp://10.9.0.1:9411",
                   "health_state": "online", "fingerprint": shell}],
    })
    session.expire_all()
    b = (session.query(WireLogPortBinding)
         .filter_by(node_id=p["node_id"], com_name="COM-EMP").one())
    stored = json.loads(b.fingerprint_json)
    assert stored["identity"]["mac"] == "aa:bb:cc:dd:ee:01"


def test_register_empty_fingerprint_on_fresh_port_stays_null(session):
    p = _prov(session, "fp-empty2")
    comres.register(session, p["node_token"], {
        "node_id": p["node_id"], "local_ip": "10.9.0.2",
        "ports": [{"com": "COM-EMP2", "endpoint": "tcp://10.9.0.2:9421",
                   "health_state": "online",
                   "fingerprint": {"schema": "fp.v1", "verdict": "failed",
                                   "identity": {"mac": ""}, "net": [],
                                   "system": {}, "raw": {}, "errors": []}}],
    })
    b = (session.query(WireLogPortBinding)
         .filter_by(node_id=p["node_id"], com_name="COM-EMP2").one())
    assert b.fingerprint_json is None



@pytest.mark.parametrize("method", ["register", "heartbeat"])
@pytest.mark.parametrize("reverse", [True, False])
def test_batch_swap_and_unknown(session, monkeypatch, method, reverse):
    monkeypatch.setattr(comres, "_tcp_probe", lambda *a: (True, None))
    host = _prov(session)
    a, b = [_seed_device(session, sn=n) for n in ("BMG26500099", "SECOND")]

    def report(action, names):
        ports = [{"com": f"COM{i}", "endpoint": f"tcp://10.9.0.1:940{i}",
                  "identity_state": "fresh" if sn else "unknown",
                  "usb_serial": f"bridge:{i}", "fingerprint": {"identity": {"sn": sn}}}
                 for i, sn in enumerate(names)]
        action(session, host["node_token"], {"node_id": host["node_id"],
               "local_ip": "10.9.0.1", "ports": ports[::-1] if reverse else ports})
        session.expire_all()
        return [x.bound_device_id for x in session.query(WireLogPortBinding)
                .order_by(WireLogPortBinding.com_name)]

    assert report(comres.register, [a.sn, b.sn]) == [a.device_id, b.device_id]
    update = getattr(comres, method)
    assert report(update, [b.sn, a.sn]) == [b.device_id, a.device_id]
    assert report(update, [b.sn, a.sn]) == [b.device_id, a.device_id]
    assert report(update, [None, a.sn]) == [None, a.device_id]
    assert report(update, [a.sn, a.sn]) == [None, None]
    assert session.query(Device).count() == 2


def test_expired_auto_move_and_live_cross_node_conflict(session, monkeypatch):
    from datetime import timedelta
    from app.models import WireLogNode
    monkeypatch.setattr(comres, "_tcp_probe", lambda *a: (True, None))
    hosts = [_prov(session, f"host{i}") for i in range(2)]
    d = _seed_device(session, sn="BMG26500099")

    def report(i, com):
        host = hosts[i]
        ip = f"10.9.0.{i + 1}"
        comres.register(session, host["node_token"], {
            "node_id": host["node_id"], "local_ip": ip,
            "ports": [{"com": f"COM{com}", "endpoint": f"tcp://{ip}:{9400 + com}",
                       "identity_state": "fresh", "fingerprint": {"identity": {"sn": d.sn}}}],
        })
        session.expire_all()
        return session.query(WireLogPortBinding).filter_by(
            node_id=host["node_id"], com_name=f"COM{com}").one()

    first = report(0, 3)
    assert first.bound_device_id == d.device_id
    assert report(1, 4).bound_device_id is None
    first.allocated_expire = utcnow() - timedelta(seconds=1)
    session.get(WireLogNode, first.node_id).status = "offline"
    session.commit()
    comres.expire_allocations(session)
    assert first.allocated_by is None
    assert report(0, 16).bound_device_id == d.device_id
    assert first.bound_device_id is None
    assert session.query(Device).count() == 1


def test_conflicting_strong_keys_do_not_fill_or_create(session):
    host = _prov(session)
    a = _seed_device(session, sn="BMG26500099")
    b = _seed_device(session, mac="a0:ac:78:a0:d7:50")
    comres.register(session, host["node_token"], {
        "node_id": host["node_id"], "local_ip": "10.9.0.1",
        "ports": [{"com": "COM3", "endpoint": "tcp://10.9.0.1:9403",
                   "identity_state": "fresh",
                   "fingerprint": {"identity": {"sn": a.sn, "mac": b.mac}}}],
    })
    assert session.query(WireLogPortBinding).one().bound_device_id is None
    assert not a.mac and not b.sn
    assert session.query(Device).count() == 2


ETH = "00:0e:c6:7b:24:ba"
WIFI = "fe:45:23:da:74:84"


def _dual(host, cards=(ETH, WIFI), state="fresh"):
    return {"node_id": host["node_id"], "local_ip": "10.9.0.1", "ports": [{
        "com": "COM16", "usb_serial": "0403:6001:BRIDGE", "endpoint": "tcp://10.9.0.1:9260",
        "identity_state": state,
        "fingerprint": {"schema": "fp.v2", "identity": {"mac": cards[-1], "ip": "192.168.0.1"},
                        "net": [{"iface": "eth0" if mac == ETH else "wlan0", "mac": mac,
                                 "ip": "172.16.10.192" if mac == ETH else "192.168.0.1"}
                                for mac in cards]}}]}


@pytest.mark.register_reach
def test_admin_merge_dual_nic_and_alias(session, client, admin_cookie, monkeypatch):
    from app.models import DeviceMacAlias, DeviceSerialPort, PowerResBinding, Lease
    from app.domain import network_identity
    monkeypatch.setattr(comres, "_tcp_probe", lambda *args: (True, None))
    host = _prov(session)
    node = host["node_id"]
    keep = _seed_device(session, mac=ETH, ip="172.16.10.192")
    drop = _seed_device(session, mac=WIFI, ip="192.168.0.1")
    drop.display_name = "comres-" + WIFI
    drop.register_channel = "comres_tcp"
    session.commit()
    comres.register(session, host["node_token"], _dual(host, (WIFI,)))
    b = session.query(WireLogPortBinding).one()
    assert b.bound_device_id == drop.device_id
    comres.heartbeat(session, host["node_token"], _dual(host))
    assert b.bound_device_id == drop.device_id
    ep = "tcp://10.9.0.1:9266"
    session.add(DeviceSerialPort(device_id=drop.device_id, slot=1, role="power", endpoint=ep, created_at=utcnow()))
    session.add(PowerResBinding(node_id=node, device_id=drop.device_id, power_dev="bull1", slot=1,
                                channel=3, endpoint=ep, created_at=utcnow(), updated_at=utcnow()))
    session.commit()
    url = "/api/devices/" + keep.device_id + "/network-identity"
    body = {"action": "merge", "source": drop.device_id}
    assert client.post(url, json=body).status_code in (401, 403)
    assert network_identity.detail(session, keep)["candidates"][0]["device_id"] == drop.device_id
    lease = Lease(lease_id="protect", device_id=keep.device_id, principal_id=session.query(Principal).first().id,
                  ttl_minutes=10, state="GRANTED", created_at=utcnow())
    session.add(lease)
    session.commit()
    from app.domain import endpoint_update
    assert not endpoint_update.reserve(session, node)
    session.rollback()
    assert client.post(url, json=body, cookies=admin_cookie).status_code == 409
    session.expire_all()
    assert b.bound_device_id == drop.device_id and drop.mac == WIFI
    lease.state = "RELEASED"
    session.commit()
    resp = client.post(url, json=body, cookies=admin_cookie)
    assert resp.status_code == 200, resp.text
    session.expire_all()
    assert drop.status == "retired" and not drop.mac and not drop.ip
    assert session.query(DeviceSerialPort).one().device_id == keep.device_id
    assert session.query(PowerResBinding).one().device_id == keep.device_id
    assert session.query(DeviceMacAlias).one().mac_key == WIFI.replace(":", "")
    for cards in ((ETH, WIFI), (WIFI,), (ETH,)):
        comres.heartbeat(session, host["node_token"], _dual(host, cards))
        assert b.bound_device_id == keep.device_id and keep.ip == "172.16.10.192"
        assert session.query(Device).count() == 2 and drop.status == "retired"
    resp = client.post(url, json={"action": "primary", "mac": WIFI}, cookies=admin_cookie)
    assert resp.status_code == 200, resp.text
    session.expire_all()
    assert keep.mac == WIFI and keep.ip == "172.16.10.192"
    assert session.query(DeviceMacAlias).one().mac_key == ETH.replace(":", "")


@pytest.mark.register_reach
def test_in_use_binding_survives_unknown_and_hotplug(session, monkeypatch):
    from app.models import Lease
    monkeypatch.setattr(comres, "_tcp_probe", lambda *args: (True, None))
    h = _prov(session)
    d = _seed_device(session, mac=ETH, ip="172.16.10.192")
    comres.register(session, h["node_token"], _dual(h, (ETH,)))
    session.add(Lease(lease_id="live", device_id=d.device_id, state="EXPIRING", ttl_minutes=5,
                      principal_id=session.query(Principal).first().id, created_at=utcnow()))
    session.commit()
    for state in ("unknown", "fresh"):
        comres.heartbeat(session, h["node_token"], _dual(h, (WIFI,), state))
        session.expire_all()
        assert session.query(WireLogPortBinding).one().bound_device_id == d.device_id
        assert session.query(Device).count() == 1
        assert (d.mac, d.ip) == (ETH, "172.16.10.192")


@pytest.mark.register_reach
def test_multi_nic_stable_alias_and_local_confirmation(session, monkeypatch):
    from app.domain import network_identity
    from app.models import DeviceMacAlias
    monkeypatch.setattr(comres, "_tcp_probe", lambda *args: (True, None))
    h = _prov(session)
    d = _seed_device(session, mac=ETH, ip="172.16.10.192")
    stable = "a0:ac:78:a0:d7:50"
    comres.register(session, h["node_token"], _dual(h, (ETH, stable)))
    assert session.query(DeviceMacAlias).one().mac_key == stable.replace(":", "")
    comres.heartbeat(session, h["node_token"], _dual(h, (stable,)))
    b = session.query(WireLogPortBinding).one()
    assert b.bound_device_id == d.device_id
    comres.heartbeat(session, h["node_token"], _dual(h))
    assert session.query(DeviceMacAlias).count() == 1
    network_identity.confirm_alias(session, d.device_id, WIFI, "admin")
    assert session.query(DeviceMacAlias).count() == 2
    comres.heartbeat(session, h["node_token"], _dual(h, (WIFI,)))
    assert (b.bound_device_id, d.mac, d.ip) == (d.device_id, ETH, "172.16.10.192")
    assert session.query(Device).count() == 1


@pytest.mark.register_reach
def test_manual_multi_nic_preserved(session, monkeypatch):
    monkeypatch.setattr(comres, "_tcp_probe", lambda *args: (True, None))
    h = _prov(session)
    d = _seed_device(session, mac=ETH)
    comres.register(session, h["node_token"], _dual(h, (ETH,)))
    b = session.query(WireLogPortBinding).one()
    b.auto_device_id = b.allocated_by = b.allocated_expire = None
    session.commit()
    for state in ("fresh", "unknown"):
        comres.heartbeat(session, h["node_token"], _dual(h, (WIFI,), state))
        assert b.bound_device_id == d.device_id and not b.auto_device_id
        assert session.query(Device).count() == 1


@pytest.mark.register_reach
def test_shared_eth0_independent_real_registration(session, monkeypatch):
    from app.domain import network_identity
    monkeypatch.setattr(comres, "_tcp_probe", lambda *args: (True, None))
    mac = "02:a1:a2:a3:a4:a5"
    old = _seed_device(session, mac=mac)
    host = _prov(session)
    def request(com):
        payload = _dual(host)
        port = payload["ports"][0]
        port.update(com=com, endpoint="tcp://10.9.0.1:" + str(9260 + int(com[3:])))
        nic = dict(mac=mac, iface="eth0", ip="192.168.1.101", up=True)
        port["fingerprint"].update(source="probe", verdict="ok", net=[nic],
                                   identity=dict(mac=mac, mac_iface="eth0", ip=nic["ip"]))
        return payload
    req = request("COM30")
    req["ports"].extend(request("COM31")["ports"])
    comres.register(session, host["node_token"], req)
    b, other = session.query(WireLogPortBinding).order_by(WireLogPortBinding.com_name).all()
    did = b.bound_device_id
    assert did and other.bound_device_id and len({did, other.bound_device_id, old.device_id}) == 3
    assert old.mac == mac and old.status == "available"
    d = session.get(Device, did)
    detail = network_identity.detail(session, d)
    assert not detail["placeholder"] and not d.sn and not d.mac and not d.ip
    assert detail["interfaces"][0]["mac"] == mac and detail["interfaces"][0]["wired"]
    comres.heartbeat(session, host["node_token"], request("COM30"))
    assert b.bound_device_id == did and b.shell_mac == mac
    assert session.query(Device).count() == 3
    req = request("COM30")
    req["ports"][0]["identity_state"] = "unknown"
    comres.heartbeat(session, host["node_token"], req)
    assert b.bound_device_id is None
    comres.heartbeat(session, host["node_token"], request("COM30"))
    assert b.bound_device_id == did
    req = request("COM32")
    req["ports"][0]["fingerprint"]["net"] = []
    comres.register(session, host["node_token"], req)
    assert session.query(Device).count() == 3


@pytest.mark.register_reach
def test_manual_correction_scope_and_guard(session, client, monkeypatch):
    from app.domain import endpoint_update
    from app.domain.catalog import DomainError
    monkeypatch.setattr(comres, "_tcp_probe", lambda *args: (True, None))
    host = _prov(session)
    def payload(usb="BRIDGE"):
        row = _dual(host, state="unknown")
        row["ports"][0]["usb_serial"] = usb
        return row
    comres.register(session, host["node_token"], payload())
    def do(action, code=200, **kw):
        resp = client.post("/api/update/port-identity",
            headers={"Authorization": "Bearer " + host["node_token"]},
            json=dict(action=action, com="COM16", usb="BRIDGE", **kw))
        assert resp.status_code == code, resp.text
        return resp.json()
    do("save", 409, fields={"sn":"BRIDGE"})
    d = _seed_device(session, sn="OTHER-BOARD")
    do("save", 409, fields={"sn":d.sn})
    did = do("save", fields={"name":"HAPS100", "uname":"Linux test", "model":"HAPS"})["device_id"]
    assert do("status")["device_id"] == did
    assert not session.get(Device, did).sn
    comres.heartbeat(session, host["node_token"], payload())
    assert do("status")["device_id"] == did
    key = do("probe")["ticket"]
    do("probe", 409)
    do("clear", 409)
    with pytest.raises(DomainError):
        endpoint_update.require_device_available(session, did)
    session.rollback()
    do("finish", ticket=key)
    do("save", fields={"name":"HAPS100", "sn":"HAPS-001"})
    assert do("status")["device_id"] == did
    comres.heartbeat(session, host["node_token"], payload("OTHER-USB"))
    session.expire_all()
    assert not session.query(WireLogPortBinding).one().bound_device_id
    do("status", 409)


@pytest.mark.register_reach
def test_secondary_interface_adb_evidence_and_preview_revision(session, monkeypatch):
    from app.domain import association, serial_link
    from app.domain.catalog import DomainError
    from app.domain.probe import ProbeResult
    monkeypatch.setattr(comres, "_tcp_probe", lambda *a: (True, None))
    h = _prov(session)
    wifi = "a0:ac:78:a0:d7:66"
    ip = "172.16.60.208"
    d = _seed_device(session, ip=ip)
    d.source = "real"
    session.commit()
    def send(fn):
        data = _dual(h, (ETH, wifi))
        data["ports"][0]["fingerprint"]["net"][1]["ip"] = ip
        fn(session, h["node_token"], data)
        session.expire_all()
        return association.options(session, d.device_id)["items"][0]
    first = send(comres.register)
    assert first["match_level"] == "candidate" and ip in first["ips"]
    assert not first["bound_device_id"] and session.query(Device).count() == 1
    serial_link.record_adb_probe(d, utcnow(), ProbeResult("L3", mac=wifi))
    session.commit()
    b = session.query(WireLogPortBinding).one()
    with pytest.raises(DomainError, match="资料已变化"):
        association.guard(session, b, d.device_id, {"expected_revision": first["revision"]}, True, False)
    session.rollback()
    after = send(comres.heartbeat)
    assert after["match_level"] == "verified"
    assert after["bound_device_id"] == d.device_id and d.mac == wifi and d.ip == ip


@pytest.mark.register_reach
def test_no_cross_interface_mac_ip_pairing(session, monkeypatch):
    from app.domain import serial_link
    from app.domain.probe import ProbeResult
    monkeypatch.setattr(comres, "_tcp_probe", lambda *a: (True, None))
    host = _prov(session)
    target = _seed_device(session, ip="172.16.60.208")
    target.source = "real"
    serial_link.record_adb_probe(target, utcnow(), ProbeResult("L3", mac=ETH))
    session.commit()
    data = _dual(host, (ETH, "a0:ac:78:a0:d7:66"))
    data["ports"][0]["fingerprint"]["net"][1]["ip"] = target.ip
    comres.register(session, host["node_token"], data)
    session.expire_all()
    assert not session.query(WireLogPortBinding).one().bound_device_id
    assert session.query(Device).count() == 1 and not target.mac


@pytest.mark.register_reach
def test_android_same_local_mac_on_two_bridges_and_lease(session, monkeypatch):
    from app.models import Lease
    monkeypatch.setattr(comres, "_tcp_probe", lambda *args: (True, None))
    host = _prov(session)
    def request(mac):
        data = _dual(host, (mac,))
        row = data["ports"][0]
        fp = row["fingerprint"]
        fp.update(source="probe", verdict="ok", pattern_id="android-console")
        fp["net"][0].update(iface="eth0", ip="192.168.1.101")
        fp["identity"].update(mac_iface="eth0", ip="192.168.1.101", sn="0123456789")
        data["ports"].append(dict(row, com="COM31", usb_serial="BRIDGE2", endpoint="tcp://10.9.0.1:9261"))
        return data
    mac = "72:da:a2:5a:82:72"
    comres.register(session, host["node_token"], request(mac))
    rows = session.query(WireLogPortBinding).order_by(WireLogPortBinding.com_name).all()
    first, second = [row.bound_device_id for row in rows]
    assert first and second and first != second
    session.add(Lease(lease_id="wire", device_id=first, state="GRANTED", ttl_minutes=5,
                      principal_id=session.query(Principal).first().id, created_at=utcnow()))
    session.commit()
    comres.heartbeat(session, host["node_token"], request("72:da:a2:5a:82:74"))
    session.expire_all()
    assert [row.bound_device_id for row in rows] == [first, second]
    assert rows[0].shell_mac == mac and rows[1].shell_mac == "72:da:a2:5a:82:74"
    assert session.query(Device).count() == 2


def _android_local_mac_port(host, *, com="COM30", usb="1209:0001:SL08B16C9A27",
                            mac="72:da:a2:5a:82:72", ip="10.9.0.1", android=True,
                            identity_state="fresh"):
    port_n = 9260 if com == "COM30" else 9261
    fp = {
        "schema": "fp.v2", "source": "probe", "verdict": "ok",
        "pattern_id": "android-console" if android else "linux-generic",
        "identity": {"mac": mac, "mac_iface": "eth0", "ip": "192.168.1.101"},
        "net": [{"iface": "eth0", "mac": mac, "ip": "192.168.1.101", "up": True}],
        "system": {"os": "Android" if android else "Linux", "kernel": "5.10.0",
                   "model": "QUAMING-56"},
    }
    row = {"com": com, "usb_serial": usb, "endpoint": f"tcp://{ip}:{port_n}",
           "health_state": "online", "fingerprint": fp}
    if identity_state is not None:
        row["identity_state"] = identity_state
    return {"node_id": host["node_id"], "local_ip": ip, "ports": [row]}


@pytest.mark.register_reach
@pytest.mark.parametrize("resume", ["heartbeat", "register"])
def test_android_local_mac_same_origin_rebind_without_adb(session, monkeypatch, resume):
    from app.domain import probe as probe_mod
    monkeypatch.setattr(comres, "_tcp_probe", lambda *args: (True, None))
    adb_calls = []
    monkeypatch.setattr(probe_mod, "probe_device", lambda *a, **k: adb_calls.append((a, k)))
    host = _prov(session, "android-rebind")
    # 先按非 Android 路径建档，Device.mac 与 comres_origin 才会落到已有档案。
    comres.register(session, host["node_token"],
                    _android_local_mac_port(host, android=False))
    session.expire_all()
    device = session.query(Device).one()
    did, owner, mac, origin = device.device_id, "lab-owner", device.mac, device.eng_config
    device.owner = owner
    device.status = "offline"
    session.commit()
    comres.heartbeat(session, host["node_token"], _android_local_mac_port(host))
    session.expire_all()
    binding = session.query(WireLogPortBinding).one()
    assert binding.bound_device_id == did
    comres.heartbeat(session, host["node_token"],
                     _android_local_mac_port(host, identity_state="unknown"))
    session.expire_all()
    assert session.query(WireLogPortBinding).one().bound_device_id is None
    if resume == "register":
        comres.unregister(session, host["node_token"], {
            "node_id": host["node_id"],
            "ports": [{"com": "COM30", "endpoint": "tcp://10.9.0.1:9260"}],
        })
        session.expire_all()
        assert session.query(WireLogPortBinding).count() == 0
        comres.register(session, host["node_token"], _android_local_mac_port(host))
    else:
        comres.heartbeat(session, host["node_token"], _android_local_mac_port(host))
    session.expire_all()
    binding = session.query(WireLogPortBinding).one()
    device = session.get(Device, did)
    assert binding.bound_device_id == did
    assert session.query(Device).count() == 1
    assert (device.owner, device.mac, device.eng_config) == (owner, mac, origin)
    assert "adb_verified_at" not in (json.loads(device.eng_config or "{}") or {})
    assert adb_calls == []


@pytest.mark.register_reach
@pytest.mark.parametrize("other", ["port", "node"])
def test_android_local_mac_other_wiring_stays_conflict(session, monkeypatch, other):
    monkeypatch.setattr(comres, "_tcp_probe", lambda *args: (True, None))
    host = _prov(session, "android-origin")
    comres.register(session, host["node_token"],
                    _android_local_mac_port(host, android=False))
    session.expire_all()
    did = session.query(Device).one().device_id
    comres.heartbeat(session, host["node_token"],
                     _android_local_mac_port(host, identity_state="unknown"))
    session.expire_all()
    assert session.query(WireLogPortBinding).one().bound_device_id is None
    if other == "port":
        comres.heartbeat(session, host["node_token"],
                         _android_local_mac_port(host, com="COM31"))
        session.expire_all()
        rows = {row.com_name: row.bound_device_id
                for row in session.query(WireLogPortBinding)}
        assert rows.get("COM31") is None
        assert did not in rows.values()
    else:
        peer = _prov(session, "android-peer")
        comres.register(session, peer["node_token"],
                        _android_local_mac_port(peer, ip="10.9.0.2"))
        session.expire_all()
        peer_row = (session.query(WireLogPortBinding)
                    .filter_by(node_id=peer["node_id"], com_name="COM30").one())
        assert peer_row.bound_device_id is None
    assert session.query(Device).count() == 1
    conflict = [row for row in session.query(WireLogAudit)
                if row.action == "comres_identity_change" and row.result == "network_conflict"]
    assert conflict
