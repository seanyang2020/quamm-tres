"""Exercise the pinned deskserialhub submodule or a DESKSERIALHUB_ROOT checkout."""
import os
from pathlib import Path

import pytest

from app.domain import catalog, comres, wirelog
from app.migrations import migrate
from app.models import Device, ProductType, WireLogPortBinding
from app.utils import utcnow


@pytest.fixture(autouse=True)
def endpoint_checkout(monkeypatch):
    override = os.getenv("DESKSERIALHUB_ROOT")
    default_root = Path(__file__).resolve().parents[1] / "vendor" / "deskserialhub"
    root = Path(override).expanduser().resolve() if override else default_root
    if not (root / "registrar" / "collector.py").is_file():
        hint = "Check DESKSERIALHUB_ROOT" if override else "Run git submodule update --init --recursive"
        pytest.fail(f"Missing registrar/collector.py under {root}. {hint}.", pytrace=False)
    monkeypatch.syspath_prepend(str(root))


@pytest.mark.register_reach
def test_endpoint_to_detail(db, monkeypatch):
    from registrar.collector import StandaloneCollector

    monkeypatch.setattr(comres, "_tcp_probe", lambda *args: (True, None))
    with db.session() as session:
        migrate(session)
        host = wirelog.provision_host(session, display_name="offline-fixture", operator="t")
        did = "dev_c8bafc5fa0"
        session.add(Device(device_id=did, display_name="fixture", sn="BMG26500099",
                           owner="t", source="serial", status="offline", health_level="L0",
                           created_at=utcnow()))
        session.commit()
        port = {"com": "COM3", "sn": "1a86:55d3:586D017905", "online": True,
                "tcp_endpoint": "tcp://127.0.0.1:20041",
                "fingerprint": {"schema": "fp.v2", "identity": {
                    "sn": "BMG26500099", "sn_src": "cmd"}}}
        rows = StandaloneCollector.build_ports([port])
        assert rows[0]["usb_serial"] == port["sn"]
        assert rows[0]["sn"] == "BMG26500099"
        payload = {"node_id": host["node_id"], "local_ip": "127.0.0.1", "ports": rows}
        comres.register(session, host["node_token"], payload)
        session.expire_all()
        b = session.query(WireLogPortBinding).one()
        assert b.allocated_by == "auto:fp_sn" and b.bound_device_id == did
        info = catalog.device_info(session, did)
        assert (info["serial_ports"], info["serial_openable"], info["status"]) == (1, True, "available")
        port["fingerprint"] = None
        payload["ports"] = StandaloneCollector.build_ports([port])
        assert payload["ports"][0]["identity_state"] == "unknown"
        comres.heartbeat(session, host["node_token"], payload)
        info = catalog.device_info(session, did)
        assert (info["serial_ports"], info["serial_openable"], info["status"]) == (0, False, "offline")
        assert session.query(Device).count() == 1


def test_power_reporter_to_tres(db, monkeypatch):
    """Use the real reporter and HTTP handler against an isolated test database."""
    import json
    from types import SimpleNamespace
    from urllib.parse import urlsplit

    from starlette.testclient import TestClient
    from registrar.config import TresConfig
    from registrar.powerres import PowerResReporter, power_snapshot
    from registrar.tres_client import TresClient
    from app.main import app
    from app.models import PowerResInventory

    with db.session() as s:
        host = wirelog.provision_host(s, display_name="power-contract", operator="test")
    client = TestClient(app)
    sent = []

    def forward(request, **kwargs):
        sent.append(request)
        headers = dict(request.header_items())
        response = client.post(urlsplit(request.full_url).path, content=request.data, headers=headers)
        assert response.status_code == 200, response.text
        return SimpleNamespace(status=response.status_code, headers=response.headers,
                               read=lambda: response.content, close=lambda: None), "read"

    nid = host["node_id"]
    cfg = TresConfig(base_url="http://testserver", node_token=host["node_token"], node_id=nid)
    transport = TresClient(cfg, retries=0, reachability=None)
    monkeypatch.setattr(transport, "_open_split", forward)
    reporter = PowerResReporter(transport)
    assert reporter.sync(nid, [], revision=1)
    rows = power_snapshot({"enabled": True, "devices": [{
        "id": "rack", "device_state": "ok", "last_probe_at_ms": 1780000000123,
        "channels": [{"ch": 1, "state": "off", "endpoint": "tcp://127.0.0.1:9200"}],
    }]})
    assert reporter.sync(nid, rows, revision=2)
    assert transport.powerres_sync(json.loads(sent[0].data))["ignored"]
    with db.session() as s:
        assert s.query(PowerResInventory).one().power_dev == "rack"
    status = client.get("/api/node-res/resource-status", headers={
        "Authorization": "Bearer " + host["node_token"],
    })
    assert status.status_code == 200
    power = status.json()["resources"][0]
    assert power["key"] == "rack:CH1" and power["device_state"] == "ok"
    assert power["last_probe_at_ms"] == 1780000000123 and "reach_ok" not in power
    assert reporter.sync(nid, [], revision=3)
    with db.session() as s:
        assert s.query(PowerResInventory).count() == 0


@pytest.mark.register_reach
def test_desk_only_lease_capabilities_and_control(db, monkeypatch):
    from app.domain import lease_serial, leasing
    from app.mcp import server
    from registrar.collector import StandaloneCollector
    from registrar.main import compose_payload

    monkeypatch.setattr(comres, "_tcp_probe", lambda *a: (True, None))
    monkeypatch.setattr(leasing, "_provision_serial_token", lambda *a: None)
    calls = []

    def post(node, payload, **kwargs):
        calls.append(payload)
        return {"ok": True}

    monkeypatch.setattr(lease_serial, "_post", post)
    did = "dev_desk_01"
    with db.session() as s:
        migrate(s)
        host = wirelog.provision_host(s, display_name="desk", operator="t")
        s.add(Device(device_id=did, display_name="desk", sn="REALBOARD001", owner="t",
                     source="serial", status="offline", health_level="L0", created_at=utcnow()))
        s.commit()
        base = {"node_id": host["node_id"], "local_ip": "127.0.0.1",
                "caps": {"local_token": "fake-node-token"}, "config": {"http_port": 8770}}
        port = {"com": "COM7", "sn": "bridge7", "online": True, "desk_control_sn": "bridge7",
                "tcp_endpoint": "tcp://127.0.0.1:20007",
                "fingerprint": {"schema": "fp.v2", "identity": {"sn": "REALBOARD001", "sn_src": "cmd"}}}
        passive = dict(port, com="COM8", sn="bridge8", tcp_endpoint="tcp://127.0.0.1:20008")
        passive.pop("desk_control_sn")
        rows = StandaloneCollector.build_ports([port, passive])
        reg = compose_payload(base, rows, registration=True)
        hb = compose_payload(base, rows)
        assert "serial_control" not in hb["caps"] and "_desk_control_sn" not in str(hb)
        assert list(reg["caps"]["serial_control"]["ports"]) == ["COM7"]
        comres.register(s, host["node_token"], reg)
        comres.heartbeat(s, host["node_token"], hb)
        for b in s.query(WireLogPortBinding):
            b.reach_ok, b.last_checked_at = True, utcnow()
            b.bound_device_id = did
            b.baud = 115200
        d = s.get(Device, did)
        s.merge(ProductType(type_code="framex", display_name="FrameX", created_at=utcnow()))
        s.flush()
        d.model_class = "framex"
        d.status, d.health_level = "available", "L3"
        s.commit()

    user = "user01@corp.com"
    grant = db.call(user, server.res_apply, target=did, agent_info="tester/1")
    assert grant["state"] == "GRANTED", grant
    channels = {c["com"]: c for c in grant["serial_channels"]}
    assert "res_serial_modem_recv" in channels["COM7"]["capabilities"]["tools"]
    assert not channels["COM8"]["capabilities"]
    assert "fake-node-token" not in str(grant)
    assert db.call(user, server.res_apply, target=did, agent_info="tester/1")["serial_channels"]
    args = {"lease_id": grant["lease"]["lease_id"], "slot": channels["COM7"]["source"]["slot"]}
    assert db.call("user02@corp.com", server.res_serial_open, **args)["error"] == "FORBIDDEN"
    passive_args = dict(args, slot=channels["COM8"]["source"]["slot"])
    assert db.call(user, server.res_serial_open, **passive_args)["error"] == "SERIAL_UNSUPPORTED"
    assert not calls
    assert channels["COM7"]["recovery"]["tool"] == "res_qm10xd_recovery"
    assert "recovery" not in channels["COM8"]
    target = dict(args, node_id=host["node_id"])
    assert db.call("user02@corp.com", server.res_qm10xd_recovery, **target)["error"] == "FORBIDDEN"
    plan = db.call(user, server.res_qm10xd_recovery, **target)
    assert plan["dedicated_power_cycle"] is False
    assert "boot-uboot" in plan["preserve"]
    assert [x["op"] for x in calls] == ["status"]
    ep = reg["caps"]["serial_control"]["ports"]["COM7"]["endpoint"]
    assert db.call("user02@corp.com", server.res_serial_stream, endpoint=ep)["error"] == "SERIAL_TARGET"
    owned, = db.call(user, server.res_serial_targets)["ports"]
    assert owned["state"] == "owned" and owned["com"] == "COM7" and owned["endpoint"] == ep
    assert db.call("user02@corp.com", server.res_serial_targets) == {"ports": []}
    catalog = db.call("user02@corp.com", server.res_serial_targets, include_catalog=True)
    assert not catalog["ports"]
    blocked = [p for station in catalog["stations"] for p in station["blocked"] if p["com"] == "COM7"]
    assert blocked and all(set(p) == {"com", "reason"} for p in blocked)
    assert ep not in str(catalog)
    assert db.call(user, server.res_serial_targets, include_catalog=True)["ports"] == [owned]
    assert db.call(user, server.res_serial_stream, endpoint=ep, resource_id="stale")["error"] == "PORT_CHANGED"
    assert db.call(user, server.res_serial_stream, endpoint=ep)["ok"]
    assert calls[-1]["op"] == "stream" and calls[-1]["port_sn"] == "bridge7"
    assert db.call(user, server.res_serial_set_params, params={"baud": 921600}, **args)["ok"]
    assert calls[-1]["port_sn"] == "bridge7" and calls[-1]["params"]["baud"] == 921600
    assert db.call(user, server.res_serial_modem_recv, protocol="ymodem", **args)["ok"]
    assert "baud" not in calls[-1] and "params" not in calls[-1]
    db.call(user, server.res_renew, lease_id=args["lease_id"])
    assert calls[-1]["op"] == "extend"
    db.call(user, server.res_release, lease_id=args["lease_id"])
    assert calls[-1]["op"] == "release"
    assert db.call(user, server.res_serial_open, **args)["error"] == "LEASE_EXPIRED"


def test_desktop_restart_window(db, monkeypatch):
    import io
    import json
    from starlette.testclient import TestClient
    from app.main import app
    from elsb.config import Config
    from elsb.update import idle

    with db.session() as session:
        migrate(session)
        node = wirelog.provision_host(session, display_name="idle-window", operator="test")
    client = TestClient(app)
    cfg = Config()
    cfg.tres.base_url = "http://testserver"

    def forward(request, **kwargs):
        assert kwargs["quiet"]
        result = client.request(request.get_method(), request.full_url, headers=dict(request.header_items()))
        assert result.status_code == 200
        return io.BytesIO(json.dumps(result.json()).encode())

    monkeypatch.setattr(idle, "open_url", forward)
    assert idle.reserve_window(cfg, node["node_token"]) > 0
    assert idle.reserve_window(cfg, node["node_token"]) == 0


@pytest.mark.register_reach
@pytest.mark.parametrize("legacy", [True, False])
def test_multi_nic_endpoint_to_tres(db, monkeypatch, legacy):
    from elsb.core.probe.fingerprint import build_fingerprint
    from registrar.collector import StandaloneCollector
    from app.models import DeviceMacAlias
    monkeypatch.setattr(comres, "_tcp_probe", lambda *args: (True, None))
    fp = build_fingerprint({}, raw={
        "net_wlan0": "wlan0 Link encap:Ethernet HWaddr FE:45:23:DA:74:84\n inet addr:192.168.0.1\n UP BROADCAST",
        "net_fallback": "eth0 Link encap:Ethernet HWaddr 00:0E:C6:7B:24:BA\n inet addr:172.16.10.192\n UP BROADCAST",
    }, pattern_id="nuttx-nsh")
    assert fp["identity"]["mac_iface"] == "eth0"
    if legacy:
        fp["identity"].update(mac="fe:45:23:da:74:84", mac_iface="wlan0", ip="192.168.0.1", ip_iface="wlan0")
    port = {"com": "COM16", "sn": "0403:6001:BRIDGE", "online": True,
            "tcp_endpoint": "tcp://127.0.0.1:9260", "fingerprint": fp}
    with db.session() as session:
        migrate(session)
        host = wirelog.provision_host(session, display_name="dual", operator="t")
        d = Device(device_id="dev_multi", display_name="original", mac="00:0e:c6:7b:24:ba",
                   owner="t", status="available", source="real", created_at=utcnow())
        session.add(d)
        session.commit()
        for fn in (comres.register, comres.heartbeat):
            rows = StandaloneCollector.build_ports([port])
            assert len(rows[0]["fingerprint"]["net"]) == 2
            if legacy:
                rows[0].pop("identity_state")
            fn(session, host["node_token"], {"node_id": host["node_id"], "ports": rows})
            session.expire_all()
            assert session.query(Device).count() == 1 and not d.sn
            assert session.query(WireLogPortBinding).one().bound_device_id == d.device_id
            assert d.ip == "172.16.10.192"
            assert not session.query(DeviceMacAlias).count()  # 本地管理地址不可静默认领


@pytest.mark.register_reach
def test_android_eth0_without_board_sn(db, monkeypatch):
    from elsb.core.probe.fingerprint import build_fingerprint
    from registrar.collector import StandaloneCollector
    from app.domain.network_identity import detail
    from app.models import WireLogPortBinding
    monkeypatch.setattr(comres, "_tcp_probe", lambda *args: (True, None))
    fp = build_fingerprint({}, raw={"net_fallback":
        "eth0 Link encap:Ethernet HWaddr 02:a1:a2:a3:a4:a5 Driver dwmac-molchip\n"
        " inet addr:192.168.1.101 Mask:255.255.255.0\n UP BROADCAST RUNNING"})
    port = {"com": "COM30", "sn": "1209:0001:BRIDGE", "online": True,
            "tcp_endpoint": "tcp://127.0.0.1:9260", "fingerprint": fp}
    with db.session() as session:
        migrate(session)
        host = wirelog.provision_host(session, display_name="android", operator="t")
        for fn in (comres.register, comres.heartbeat):
            rows = StandaloneCollector.build_ports([port])
            assert rows[0]["identity_state"] == "fresh"
            fn(session, host["node_token"], {"node_id": host["node_id"], "ports": rows})
            d = session.query(Device).one()
            assert d.device_id == session.query(WireLogPortBinding).one().bound_device_id
            assert not d.sn and not d.mac
            assert detail(session, d)["interfaces"][0]["ip"] == "192.168.1.101"


@pytest.mark.register_reach
def test_correction_preserves_unknown_and_usb_scope(db, monkeypatch):
    from registrar.collector import StandaloneCollector
    from app.domain import port_identity
    from app.domain.catalog import DomainError
    monkeypatch.setattr(comres, "_tcp_probe", lambda *args: (True, None))
    with db.session() as session:
        migrate(session)
        host = wirelog.provision_host(session, display_name="android", operator="t")
        node = host["node_id"]
        port = dict(com="COM30", sn="1209:0001:BRIDGE", online=True, fingerprint=None,
                    tcp_endpoint="tcp://127.0.0.1:9260")
        def send(fn):
            rows = StandaloneCollector.build_ports([port])
            assert rows[0]["identity_state"] == "unknown"
            fn(session, host["node_token"], {"node_id": node, "ports": rows})
        send(comres.register)
        args = dict(com="COM30", usb=port["sn"])
        def action(a, **kw):
            return port_identity.handle(session, node, dict(args, action=a, **kw))
        did = action("save", fields={"uname": "Linux HAPS100", "sn": "BOARD-01"})["device_id"]
        send(comres.heartbeat)
        assert action("status")["device_id"] == did
        with pytest.raises(DomainError):
            action("probe", usb="another")
        action("clear")
        assert not session.get(Device, did).sn
        assert not action("status")["device_id"]


def test_endpoint_identity_http_contract(tmp_path, monkeypatch):
    import io
    import json
    from elsb import identity_client
    from elsb.config import Config
    from elsb.core.models import PortRecord
    cfg = Config()
    cfg.registry.data_dir = str(tmp_path)
    cfg.tres.base_url = "http://tres.invalid/"
    cfg.tres.node_token = "test-node"
    port = PortRecord(com="COM30", sn="1209:0001:BRIDGE", online=True)

    def capture(req, **kwargs):
        assert req.full_url == "http://tres.invalid/api/update/port-identity"
        assert req.get_header("Authorization") == "Bearer test-node"
        assert json.loads(req.data) == dict(com="COM30", usb=port.sn, action="save",
                                            fields={"sn": "BOARD-01"})
        return io.BytesIO(b'{"ok":true,"device_id":"dev_test"}')

    monkeypatch.setattr(identity_client, "open_url", capture)
    assert identity_client.request(cfg, port, "save", fields={"sn": "BOARD-01"})["ok"]
    identity_client.save(cfg, port.com, port.sn, {"mode": "slow"})
    assert identity_client.read(cfg, port.com, port.sn)["mode"] == "slow"
    assert not identity_client.read(cfg, port.com, "replacement")


def test_publish_unbound_debug_device(db, monkeypatch):
    from elsb.tres_node_res import TresNodeResClient
    from starlette.testclient import TestClient
    from app.main import app

    with db.session() as session:
        migrate(session)
        host = wirelog.provision_host(session, display_name="desk", operator="t")
        comres.register(session, host["node_token"], {
            "node_id": host["node_id"], "local_ip": "10.9.50.1",
            "ports": [{"com": "COM3", "endpoint": "tcp://10.9.50.1:9260", "health_state": "online"}],
        })
        from app.models import WireLogNode
        from app.domain import lease_serial
        session.get(WireLogNode,host["node_id"]).caps_json={"debug_guard":1}
        session.commit()
    monkeypatch.setattr(lease_serial,"_control",lambda *a:("adapter",{}))
    monkeypatch.setattr(lease_serial,"_post",lambda *a,**k:{"protected":True})
    hub = TresNodeResClient("http://testserver", host["node_token"])
    client = TestClient(app)

    def attempt(method, path, data):
        response = client.request(method, path, content=data, headers={
            "Authorization": "Bearer " + hub._node_token, "Content-Type": "application/json",
        })
        return response.json(), response.status_code

    monkeypatch.setattr(hub, "_attempt", attempt)
    row, = hub.debug_devices()["resources"]
    assert row["tcp_port"] == 9260 and row["key"] == "COM3"
    group = hub.debug_devices({"name":"test","purpose":"test","resource_ids":[row["resource_id"]]})
    assert group["device_id"].startswith("DBG-")
    assert group["claim_code"]
    assert "claim_code" not in hub.debug_devices()["devices"][0]
    assert not hub.debug_devices()["resources"]
    hub.debug_devices({"operation":"cancel","device_id":group["device_id"]})
    assert not hub.debug_devices()["devices"]


@pytest.mark.register_reach
def test_debug_private_claim_roundtrip(db, monkeypatch, tmp_path):
    """Run real registration, MCP auth, and the endpoint exclusion code together."""
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from app.domain import debug, lease_serial
    from app.mcp import server
    from registrar.main import compose_payload
    from registrar.collector import StandaloneCollector
    from elsb.core.debug_guard import DebugGuard, check

    manager = SimpleNamespace(sessions={})
    port = SimpleNamespace(online=True, hidden=False, com="COM7")
    service = SimpleNamespace(
        registry=SimpleNamespace(get_port=lambda sn: port if sn == "usb7" else None),
        tcp=SimpleNamespace(assigned_port=lambda com: 20007, _conns={}),
        manager=manager, controls={}, revoked={}, call=AsyncMock(return_value={"ok": True}),
    )
    guard = manager.debug_guard = DebugGuard(service, SimpleNamespace(), tmp_path)
    monkeypatch.setattr(lease_serial, "_post", lambda node, body, **kw: asyncio.run(guard.call(body)))
    monkeypatch.setattr(comres, "_tcp_probe", lambda *a: (True, None))
    with db.session() as session:
        migrate(session)
        host = wirelog.provision_host(session, display_name="desk", operator="t")
        base = dict(node_id=host["node_id"], local_ip="127.0.0.1", caps={"local_token": "fixture"})
        rows = StandaloneCollector.build_ports([dict(com="COM7", sn="usb7", online=True,
            desk_control_sn="usb7", tcp_endpoint="tcp://127.0.0.1:20007")])
        reg = compose_payload(base, rows, registration=True)
        assert reg["caps"]["debug_guard"] == 1
        hb = compose_payload(base, rows)
        assert "debug_guard" not in hb["caps"]
        comres.register(session, host["node_token"], reg)
        comres.heartbeat(session, host["node_token"], hb)
        row, = debug.node_catalog(session, host["node_token"])["resources"]
        invite = debug.node_catalog(session, host["node_token"], dict(
            name="kit", purpose="test", recipient="user01@corp.com", resource_ids=[row["resource_id"]]))
    with pytest.raises(RuntimeError):
        check(manager, "tcp-com:COM7")
    params = dict(device_id=invite["device_id"], claim_code=invite["claim_code"], agent_info="tester/1")
    user = "user01@corp.com"
    assert not db.call(user, server.res_debug_resources)["resources"]
    assert not db.call(user, server.res_serial_targets)["ports"]
    assert db.call("user02@corp.com", server.res_debug_claim, **params)["error"] == "FORBIDDEN"
    grant = db.call(user, server.res_debug_claim, **params)
    assert grant["state"] == "GRANTED", grant
    lid = grant["lease"]["lease_id"]
    assert guard.owner("tcp-com:COM7") == lid
    selected_port, = db.call(user, server.res_serial_targets)["ports"]
    assert selected_port["state"] == "owned" and selected_port["resource_id"] == row["resource_id"]
    assert db.call(user, server.res_serial_stream, endpoint=row["endpoint"], resource_id=selected_port["resource_id"])["ok"]
    assert db.call(user, server.res_debug_claim, **params)["error"] == "FORBIDDEN"
    assert db.call(user, server.res_serial_open, lease_id=lid, slot=row["slot"])["ok"]
    assert db.call(user, server.res_debug_read, lease_id=lid, slot=row["slot"])["ok"]
    assert db.call(user, server.res_heartbeat, lease_id=lid)["lease_id"] == lid
    assert db.call(user, server.res_release, lease_id=lid)["ok"]
    assert not guard.owner("tcp-com:COM7")
    # Re-invite under the original ID. The endpoint protects the group
    # before the second principal claims it, then releases only that lease.
    did = invite["device_id"]
    guest = "user02@corp.com"
    with db.session() as session:
        share = debug.apply(session, db.auth(user), device_id=did, web=True, share=True)
    pending = guard.owner("tcp-com:COM7")
    assert pending and not guard.rows[pending]["active"]
    args = dict(device_id=did, claim_code=share["claim_code"], agent_info="guest/1")
    borrowed = db.call(guest, server.res_debug_claim, **args)
    assert borrowed["lease"]["lease_id"] == pending and guard.rows[pending]["active"]
    assert db.call(user, server.res_debug_claim, **args)["error"] == "FORBIDDEN"
    assert db.call(user, server.res_serial_open, lease_id=pending, slot=row["slot"])["error"] == "FORBIDDEN"
    assert db.call(guest, server.res_serial_open, lease_id=pending, slot=row["slot"])["ok"]
    assert db.call(guest, server.res_release, lease_id=pending)["ok"]
    assert not guard.owner("tcp-com:COM7")
    guest_idle, = db.call(guest, server.res_debug_resources)["devices"]
    assert guest_idle["device_id"] == did and guest_idle["share_scope"] == "shared"
    assert db.call(user, server.res_debug_resources)["devices"][0]["device_id"] == did
    # Zero-input MCP creation uses the same identity and guard as desktop publication.
    available, = db.call(user, server.res_serial_targets)["ports"]
    assert available == dict(selected_port, state="available")
    direct = db.call(user, server.res_debug_apply, resource_ids=[row["resource_id"]])
    assert direct["state"] == "GRANTED", direct
    assert direct["lease"]["name"] == "kit" and direct["lease"]["device_id"] == did
    assert db.call(user, server.res_release, lease_id=direct["lease"]["lease_id"])["ok"]
    from elsb.debug_cli import payload
    with db.session() as session:
        body = payload([row], request_id="desktop-test-01")
        from app.domain.catalog import DomainError
        from app.domain import debug_device
        with pytest.raises(DomainError) as exc:
            debug.node_catalog(session, host["node_token"], body)
        assert exc.value.code == "RESOURCE_ALREADY_BOUND"
        session.rollback()
        debug_device.manage(session, db.auth(user), did, "delete")
        created = debug.node_catalog(session, host["node_token"], body)
        assert created["request_id"] == body["request_id"]
        assert created["state"] == "RESERVED" and "COM7" in created["name"]
        debug.node_catalog(session, host["node_token"], dict(operation="cancel", device_id=created["device_id"]))
    assert not guard.owner("tcp-com:COM7")


@pytest.mark.register_reach
@pytest.mark.parametrize("state", [None, "fresh", "unknown"])
def test_ip_only_inventory_requires_fresh_adb_mac(db, monkeypatch, state):
    from elsb.core.probe.fingerprint import build_fingerprint
    from registrar.collector import StandaloneCollector
    from app.domain import serial_link
    from app.domain.probe import ProbeResult

    monkeypatch.setattr(comres, "_tcp_probe", lambda *args: (True, None))
    fp = build_fingerprint({}, raw={
        "net_fallback": "eth0 Link encap:Ethernet HWaddr 00:0E:C6:7B:24:BA\n inet addr:172.16.10.192\n UP BROADCAST",
    }, pattern_id="nuttx-nsh")
    port = dict(com="COM16", sn="0403:6001:BRIDGE", online=True,
                tcp_endpoint="tcp://127.0.0.1:9260", fingerprint=fp)
    with db.session() as session:
        migrate(session)
        host = wirelog.provision_host(session, display_name="test", operator="t")
        d = Device(device_id="dev_early", display_name="original", ip="172.16.10.192",
                   owner="t", status="available", source="real", created_at=utcnow())
        session.add(d)
        session.commit()
        for fn in (comres.register, comres.heartbeat):
            rows = StandaloneCollector.build_ports([port])
            if state is None:
                rows[0].pop("identity_state", None)
            else:
                rows[0]["identity_state"] = state
            fn(session, host["node_token"], {"node_id": host["node_id"], "ports": rows})
            session.expire_all()
            assert session.query(Device).count() == 1 and not d.sn
            bound = session.query(WireLogPortBinding).one().bound_device_id
            if fn == comres.register:
                assert not bound and not d.mac
                serial_link.record_adb_probe(d, utcnow(), ProbeResult("L3", mac="00:0e:c6:7b:24:ba"))
                session.commit()
            elif state == "unknown":
                assert not bound and not d.mac
            else:
                assert bound == d.device_id and d.mac == "00:0e:c6:7b:24:ba"


@pytest.mark.register_reach
def test_confirm_shared_adb_from_node(db, monkeypatch):
    from registrar.collector import StandaloneCollector
    from app.domain import port_identity
    from app.domain.catalog import DomainError
    from app.models import WireLogNode
    monkeypatch.setattr(comres, "_tcp_probe", lambda *a: (True, None))
    with db.session() as s:
        migrate(s)
        host = wirelog.provision_host(s, display_name="HAPS", operator="t")
        n = host["node_id"]
        port = dict(com="COM30", sn="1209:0001:BRIDGE", online=True, fingerprint=None,
                    tcp_endpoint="tcp://172.16.10.74:9260")
        body = {"node_id": n, "ports": StandaloneCollector.build_ports([port])}
        comres.register(s, host["node_token"], body)
        s.get(WireLogNode, n).ip = "172.16.10.74"
        did = "dev_34d3282911"
        mac = "72:da:a2:5a:82:72"
        s.add(Device(device_id=did, display_name="HAPS", ip="172.16.10.74", adb_port=16555,
                     sn="0123456789", mac=mac, owner="t", source="real", status="pending",
                     health_level="L0", created_at=utcnow()))
        s.commit()
        def act(action, **kw):
            return port_identity.handle(s, n, dict(action=action, com="COM30", usb=port["sn"],
                                                   fields={"mac": mac}, **kw))
        candidate = act("preview")["candidate"]
        assert candidate["device_id"] == did and candidate["revision"]
        with pytest.raises(DomainError):
            act("associate", target=did, confirm=True, revision="changed")
        s.rollback()
        with pytest.raises(DomainError):
            act("associate", target=did)
        with pytest.raises(DomainError):
            act("associate", target="other", confirm=True)
        assert act("associate", target=did, confirm=True, revision=candidate["revision"])["device_id"] == did
        assert act("status")["binding"] == "manual"
        comres.heartbeat(s, host["node_token"], body)
        assert act("status")["device_id"] == did
        assert s.get(Device, did).adb_port == 16555


@pytest.mark.register_reach
def test_android_local_mac_rotation_per_wire(db, monkeypatch):
    from registrar.collector import StandaloneCollector
    from app.domain import network_identity, port_identity
    monkeypatch.setattr(comres, "_tcp_probe", lambda *a: (True, None))
    with db.session() as s:
        migrate(s)
        host = wirelog.provision_host(s, display_name="HAPS", operator="t")
        usb = "1209:0001:BRIDGE"
        def report(mac, fn=comres.heartbeat):
            fp = dict(schema="fp.v2", source="probe", verdict="ok", pattern_id="android-console",
                      identity=dict(mac=mac, mac_iface="eth0", sn="0123456789", ip="192.168.1.101"),
                      net=[dict(iface="eth0", mac=mac, up=True, ip="192.168.1.101")])
            rows = StandaloneCollector.build_ports([dict(com="COM30", sn=usb, online=True,
                tcp_endpoint="tcp://172.16.10.74:9260", fingerprint=fp)])
            assert not rows[0].get("sn") and not rows[0]["fingerprint"]["identity"]["sn"]
            assert fp["identity"]["sn"] == "0123456789"
            fn(s, host["node_token"], dict(node_id=host["node_id"], ports=rows))
            s.expire_all()
            return s.query(WireLogPortBinding).one().bound_device_id
        did = report("02:a1:a2:a3:a4:a5", comres.register)
        assert did and report("72:da:a2:5a:82:72") == did
        d = s.query(Device).one()
        from app.domain import serial_link
        serial_link.apply_fingerprint_fields(d, {"identity": {
            "ip": "192.168.1.101", "mac": "72:da:a2:5a:82:72", "sn": "0123456789"}})
        assert not d.ip and not d.mac and not d.sn
        assert network_identity.detail(s, d)["interfaces"][0]["mac"] == "72:da:a2:5a:82:72"
        assert port_identity.handle(s, host["node_id"], dict(
            action="status", com="COM30", usb=usb))["binding"] == "automatic"


@pytest.mark.register_reach
def test_weak_shell_is_scoped_and_history_is_not_a_live_identity(db, monkeypatch):
    from registrar.collector import StandaloneCollector
    from app.models import PortIdentity
    import json
    monkeypatch.setattr(comres, "_tcp_probe", lambda *args: (True, None))
    with db.session() as session:
        migrate(session)
        host = wirelog.provision_host(session, display_name="QUAMING-23", operator="t")
        node = host["node_id"]
        fp = {"identity": {"mac": "", "sn": ""}, "system": {
            "os": "Linux", "kernel": "Linux 4.9.129 (build)", "hostname": "ioctrl",
            "build_info": "project=liteipc\nplatform=qm10xv_linux\n"}}
        port = dict(com="COM4", sn="1a86:55d3:5CE4140044", online=True,
                    tcp_endpoint="tcp://127.0.0.1:9260", fingerprint=fp)

        def report(fn):
            ports = StandaloneCollector.build_ports([port])
            return fn(session, host["node_token"], dict(node_id=node, ports=ports))["ports"][0]

        first = report(comres.register)
        assert first["provisional"] and first["bound"]
        did = first["bound_device_id"]
        d = session.get(Device, did)
        assert not d.sn and not d.mac and d.status == "pending"
        assert "qm10xv_linux" in d.display_name
        assert report(comres.heartbeat)["bound_device_id"] == did
        comres.unregister(session, host["node_token"], dict(node_id=node, ports=[
            dict(com="COM4", endpoint=first["endpoint"], temporary_absence=True)]))
        saved = session.query(WireLogPortBinding).one()
        assert saved.health_state == "offline" and saved.bound_device_id == did
        assert report(comres.register)["bound_device_id"] == did
        port["fingerprint"] = None
        assert not report(comres.heartbeat)["bound"]
        assert json.loads(session.get(PortIdentity, (node, "COM4")).observed)["last_observed"]["system"]
        port["fingerprint"] = fp
        assert report(comres.heartbeat)["bound_device_id"] == did
        port.update(com="COM5", sn="1a86:55d3:5CE4140030", tcp_endpoint="tcp://127.0.0.1:9261")
        assert report(comres.register)["bound_device_id"] != did


@pytest.mark.register_reach
def test_reshare_requires_registration_and_probe_ignores_disabled_links(db, monkeypatch):
    from registrar.collector import StandaloneCollector
    from registrar.main import reconcile_ports
    from app.domain import port_identity
    from app.models import DeviceSerialPort
    monkeypatch.setattr(comres, "_tcp_probe", lambda *args: (True, None))
    with db.session() as s:
        migrate(s)
        host = wirelog.provision_host(s, display_name="QUAMING-53", operator="t")
        node = host["node_id"]
        port = dict(com="COM5", sn="0403:6001:A50285BIA", online=True,
                    tcp_endpoint="tcp://127.0.0.1:9263", fingerprint=None)
        ports = StandaloneCollector.build_ports([port])
        payload = dict(node_id=node, ports=ports)
        comres.register(s, host["node_token"], payload)
        b = s.query(WireLogPortBinding).one()
        b.detached_by_node = True
        s.commit()
        args = dict(com="COM5", usb=port["sn"], action="probe")
        with pytest.raises(catalog.DomainError, match="已收回"):
            port_identity.handle(s, node, args)
        status = {}
        reconcile_ports(status, comres.heartbeat(s, host["node_token"], payload), ports)
        pending = dict(status["_resync_ports"])
        assert "COM5" in pending and b.detached_by_node
        reconcile_ports(status, comres.register(s, host["node_token"], payload), ports, pending)
        assert not b.detached_by_node and not status["_resync_ports"]
        d = Device(device_id="dev_former", display_name="previous", owner="t", locked=True,
                   status="pending", created_at=utcnow())
        s.add(d)
        s.flush()
        link = DeviceSerialPort(device_id=d.device_id, slot=1, transport="tcp",
                                endpoint=b.endpoint, enabled=False, created_at=utcnow())
        s.add(link)
        s.commit()
        ticket = port_identity.handle(s, node, args)["ticket"]
        port_identity.handle(s, node, dict(args, action="finish", ticket=ticket))
        link.enabled = True
        s.commit()
        with pytest.raises(catalog.DomainError):
            port_identity.handle(s, node, args)
