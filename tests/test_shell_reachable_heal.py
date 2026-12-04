"""0.54.49：shell WS 连上自愈 shell_reachable；L0 有回显不清零。"""
from __future__ import annotations

import json
import socket
import threading
from datetime import datetime, timedelta

import pytest
from starlette.testclient import TestClient

from app import web_auth
from app.domain import comres, serial_probe, wirelog
from app.migrations import migrate
from app.models import Credential, Principal, WireLogPortBinding
from app.utils import utcnow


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


def _prov_online(session, name="heal-n"):
    from app.models import WireLogNode

    p = wirelog.provision_host(session, display_name=name, operator="t")
    n = session.get(WireLogNode, p["node_id"])
    n.status = "online"
    n.ip = "127.0.0.1"
    session.commit()
    return p


def _register_port(session, prov, *, com="COM3", endpoint="tcp://127.0.0.1:19999"):
    return comres.register(session, prov["node_token"], {
        "node_id": prov["node_id"], "local_ip": "127.0.0.1",
        "ports": [{"com": com, "endpoint": endpoint, "health_state": "probed"}],
    })


def _start_tcp_hold():
    """本地 TCP 监听：接受连接并保持，供 shell WS sock_connect。"""
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(5)
    port = srv.getsockname()[1]
    stop = threading.Event()
    clients: list[socket.socket] = []

    def run():
        srv.settimeout(0.3)
        while not stop.is_set():
            try:
                c, _ = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            clients.append(c)
            c.settimeout(0.3)
            try:
                while not stop.is_set():
                    try:
                        data = c.recv(4096)
                    except socket.timeout:
                        continue
                    if not data:
                        break
            finally:
                try:
                    c.close()
                except OSError:
                    pass
        try:
            srv.close()
        except OSError:
            pass

    t = threading.Thread(target=run, daemon=True)
    t.start()
    return port, stop


def test_shell_ws_connect_heals_shell_reachable(
        client, db, admin_cookie, monkeypatch):
    """sock_connect 成功后 shell_reachable 0→1、health_state=online、刷新 last_checked_at。"""
    tcp_port, stop = _start_tcp_hold()
    ep = f"tcp://127.0.0.1:{tcp_port}"
    old_checked = utcnow() - timedelta(hours=2)
    probe_keep = json.dumps({"status": "probed", "keep": True})

    s = db.session()
    try:
        migrate(s)
        p = _prov_online(s, "heal-ok")
        _register_port(s, p, com="COM3", endpoint=ep)
        b = (s.query(WireLogPortBinding)
             .filter_by(node_id=p["node_id"], com_name="COM3").one())
        b.shell_reachable = False
        b.health_state = "probed"
        b.last_checked_at = old_checked
        b.probe_json = probe_keep
        b.shell_mac = "a0:ac:78:a0:d7:50"
        b.shell_ip = "172.16.60.198"
        s.commit()
        node_id, slot = p["node_id"], b.slot
    finally:
        s.close()

    monkeypatch.setattr(comres, "_tcp_probe", lambda *a, **k: (True, None))

    try:
        with client.websocket_connect(
            f"/api/wirelog/nodes/{node_id}/ports/{slot}/shell",
            cookies=admin_cookie,
        ) as ws:
            msg = ws.receive_json()
            assert msg.get("type") == "status"
            assert msg.get("state") == "tcp"
    finally:
        stop.set()

    s2 = db.session()
    try:
        b2 = (s2.query(WireLogPortBinding)
              .filter_by(node_id=node_id, slot=slot).one())
        assert b2.shell_reachable is True
        assert b2.health_state == "online"
        assert b2.last_checked_at is not None
        assert b2.last_checked_at > old_checked
        assert b2.probe_json == probe_keep
    finally:
        s2.close()


def test_shell_ws_connect_fail_does_not_write(
        client, db, admin_cookie, monkeypatch):
    """连接失败时不回写 shell_reachable / health_state / last_checked_at。"""
    # 指向未监听端口；reach 探测放行，让失败发生在 sock_connect
    ep = "tcp://127.0.0.1:1"
    old_checked = datetime(2026, 1, 1, 12, 0, 0)
    probe_keep = json.dumps({"status": "probed"})

    s = db.session()
    try:
        migrate(s)
        p = _prov_online(s, "heal-fail")
        _register_port(s, p, com="COM9", endpoint=ep)
        b = (s.query(WireLogPortBinding)
             .filter_by(node_id=p["node_id"], com_name="COM9").one())
        b.shell_reachable = False
        b.health_state = "probed"
        b.last_checked_at = old_checked
        b.probe_json = probe_keep
        s.commit()
        node_id, slot = p["node_id"], b.slot
    finally:
        s.close()

    monkeypatch.setattr(comres, "_tcp_probe", lambda *a, **k: (True, None))

    with client.websocket_connect(
        f"/api/wirelog/nodes/{node_id}/ports/{slot}/shell",
        cookies=admin_cookie,
    ) as ws:
        msg = ws.receive_json()
        assert msg.get("type") == "error"
        assert "连不上" in (msg.get("message") or "")

    s2 = db.session()
    try:
        b2 = (s2.query(WireLogPortBinding)
              .filter_by(node_id=node_id, slot=slot).one())
        assert b2.shell_reachable is False
        assert b2.health_state == "probed"
        assert b2.last_checked_at == old_checked
        assert b2.probe_json == probe_keep
    finally:
        s2.close()


def test_probe_binding_l0_raw_keeps_shell_reachable(session, monkeypatch):
    """L0 且 raw 非空 → health_state=probe_partial，不清零 shell_reachable。"""
    p = _prov_online(session, "probe-partial")
    _register_port(session, p, com="COM7",
                   endpoint="tcp://127.0.0.1:19998")
    b = (session.query(WireLogPortBinding)
         .filter_by(node_id=p["node_id"], com_name="COM7").one())
    b.shell_reachable = True
    b.health_state = "online"
    session.commit()
    slot = b.slot

    class _FakeSock:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def settimeout(self, *_a):
            return None

        def sendall(self, *_a):
            return None

        def recv(self, *_a):
            # 垃圾回显：无 prompt、无 mac/ip 指纹
            return b"noise garbage from uart\r\n"

    monkeypatch.setattr(
        serial_probe.socket, "create_connection",
        lambda *a, **k: _FakeSock(),
    )
    # _read_tail 会循环 recv；第二次返回空结束
    calls = {"n": 0}

    def _recv(self, *_a):
        calls["n"] += 1
        if calls["n"] <= 2:
            return b"noise garbage from uart\r\n"
        return b""

    _FakeSock.recv = _recv

    r = serial_probe.probe_binding(session, p["node_id"], slot, timeout=0.5)
    assert r["level"] == "L0"
    assert r["raw_tail"].strip()

    session.refresh(b)
    assert b.shell_reachable is True
    assert b.health_state == "probe_partial"


def test_device_bindings_includes_last_checked_at(session):
    """弹窗数据源 device_bindings 透出 last_checked_at。"""
    from app.models import Device
    from app.constants import DeviceStatus, HealthLevel

    p = _prov_online(session, "bind-lca")
    _register_port(session, p, com="COM1", endpoint="tcp://127.0.0.1:9201")
    b = (session.query(WireLogPortBinding)
         .filter_by(node_id=p["node_id"], com_name="COM1").one())
    checked = utcnow()
    b.last_checked_at = checked
    b.shell_reachable = False
    dev = Device(
        device_id="dev_shell_lca_01",
        display_name="智能相册",
        model_class="QM102V",
        position_code="302-R8-001",
        owner="t@t.com",
        status=DeviceStatus.AVAILABLE,
        health_level=HealthLevel.L3,
        source="real",
        created_at=utcnow(),
    )
    session.add(dev)
    b.bound_device_id = dev.device_id
    session.commit()

    rows = wirelog.device_bindings(session, dev.device_id)
    assert len(rows) == 1
    assert rows[0]["last_checked_at"] == checked.isoformat()
    assert rows[0]["shell_reachable"] is False
