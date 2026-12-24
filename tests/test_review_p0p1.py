"""Review P0/P1：心跳兜底、release ACK、caps 保留、错误码、派生票可观测。"""
from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

import httpx
import pytest

from app.constants import LeaseState
from app.domain import comres, lease_serial, leasing, serial_token, wirelog
from app.domain.catalog import DomainError
from app.migrations import migrate
from app.models import Device, Lease, Principal, WireLogNode, WireLogPortBinding
from app.utils import utcnow
from tests.conftest import register_device
from tests.mock_device import MockDevice


@pytest.fixture
def session(db):
    s = db.session()
    migrate(s)
    yield s
    s.close()


def _prov(session, name="p0"):
    return wirelog.provision_host(session, display_name=name, operator="t")


def _node_with_control(session, *, name="ctl", ip="10.9.8.1", com="COM3"):
    p = _prov(session, name)
    comres.register(session, p["node_token"], {
        "node_id": p["node_id"],
        "local_ip": ip,
        "caps": {
            "local_token": "node-local",
            "serial_control": {
                "version": 1,
                "ports": {com: {"port_sn": "sn-1", "endpoint": f"tcp://{ip}:20001"}},
            },
        },
        "config": {"http_port": 8787},
        "ports": [{"com": com, "endpoint": f"tcp://{ip}:20001", "health_state": "online"}],
    })
    return p


def test_register_without_caps_keeps_serial_control(session):
    p = _node_with_control(session, name="keep-caps")
    node = session.get(WireLogNode, p["node_id"])
    assert "serial_control" in (node.caps_json or {})
    comres.register(session, p["node_token"], {
        "node_id": p["node_id"], "local_ip": "10.9.8.1",
        "ports": [{"com": "COM3", "endpoint": "tcp://10.9.8.1:20001", "health_state": "online"}],
    })
    node = session.get(WireLogNode, p["node_id"])
    assert "serial_control" in (node.caps_json or {})
    assert node.caps_json["serial_control"]["ports"]["COM3"]["port_sn"] == "sn-1"


def test_register_caps_null_keeps_serial_control(session):
    p = _node_with_control(session, name="keep-null")
    comres.register(session, p["node_token"], {
        "node_id": p["node_id"], "local_ip": "10.9.8.1", "caps": None,
        "ports": [{"com": "COM3", "endpoint": "tcp://10.9.8.1:20001", "health_state": "online"}],
    })
    node = session.get(WireLogNode, p["node_id"])
    assert "serial_control" in (node.caps_json or {})


def test_register_explicit_null_serial_control_clears(session):
    p = _node_with_control(session, name="clear-null")
    comres.register(session, p["node_token"], {
        "node_id": p["node_id"], "local_ip": "10.9.8.1",
        "caps": {"local_token": "node-local", "serial_control": None},
        "ports": [{"com": "COM3", "endpoint": "tcp://10.9.8.1:20001", "health_state": "online"}],
    })
    node = session.get(WireLogNode, p["node_id"])
    assert "serial_control" not in (node.caps_json or {})
    assert node.caps_json.get("local_token") == "node-local"


def test_register_new_caps_replaces_serial_control(session):
    p = _node_with_control(session, name="replace-caps")
    comres.register(session, p["node_token"], {
        "node_id": p["node_id"], "local_ip": "10.9.8.1",
        "caps": {
            "local_token": "node-local",
            "serial_control": {
                "version": 1,
                "ports": {"COM9": {"port_sn": "sn-9", "endpoint": "tcp://10.9.8.1:20009"}},
            },
        },
        "ports": [{"com": "COM9", "endpoint": "tcp://10.9.8.1:20009", "health_state": "online"}],
    })
    node = session.get(WireLogNode, p["node_id"])
    ports = node.caps_json["serial_control"]["ports"]
    assert list(ports) == ["COM9"]


def test_l_release_requires_released_true(monkeypatch):
    node = SimpleNamespace(node_id="n1", display_name="desk", ip="10.0.0.1",
                           config_json={}, caps_json={"local_token": "fake"})
    monkeypatch.setattr(lease_serial.serial_link, "_hub_token", lambda n: "test")
    monkeypatch.setattr(lease_serial.serial_link, "_hub_base", lambda n: "http://example.test")
    monkeypatch.setattr(
        httpx, "post",
        lambda *a, **k: httpx.Response(200, json={"ok": True}),
    )
    with pytest.raises(DomainError) as ei:
        lease_serial._post(node, {"op": "release", "lease_id": "L-abc"})
    assert ei.value.code == "RELEASE_UNCONFIRMED"
    monkeypatch.setattr(
        httpx, "post",
        lambda *a, **k: httpx.Response(200, json={"released": True}),
    )
    assert lease_serial._post(node, {"op": "release", "lease_id": "L-abc"})["released"] is True
    with pytest.raises(DomainError) as ei:
        monkeypatch.setattr(httpx, "post", lambda *a, **k: httpx.Response(200, json={"ok": True}))
        lease_serial._post(node, {"op": "release", "lease_id": "DL-abc"})
    assert ei.value.code == "RELEASE_UNCONFIRMED"


def _bound_lease(session, node_id, device_id="dev_p0_rel"):
    session.add(Device(device_id=device_id, display_name="p0", sn="SNP0", owner="t",
                       source="serial", status="available", health_level="L3",
                       created_at=utcnow()))
    b = session.query(WireLogPortBinding).filter_by(node_id=node_id).one()
    b.bound_device_id = device_id
    principal = session.query(Principal).first()
    now = utcnow()
    lease = Lease(
        lease_id="L-p0rel01", device_id=device_id, principal_id=principal.id,
        ttl_minutes=30, state=LeaseState.GRANTED, origin="agent",
        created_at=now, granted_at=now, expires_at=now + timedelta(minutes=30),
    )
    session.add(lease)
    session.commit()
    return lease


def test_lifecycle_finds_nodes_without_audit(session, monkeypatch):
    p = _node_with_control(session, name="no-audit")
    lease = _bound_lease(session, p["node_id"], "dev_p0_noaudit")
    seen = []

    def post(node, payload, **kw):
        seen.append((node.node_id, payload["op"]))
        return {"released": True}

    monkeypatch.setattr(lease_serial, "_post", post)
    lease_serial.lifecycle(session, lease, "release")
    assert seen == [(p["node_id"], "release")]
    session.commit()
    lease = session.get(Lease, lease.lease_id)
    assert not lease.serial_lifecycle_pending


def test_lifecycle_failure_pending_then_worker_retry(session, monkeypatch):
    p = _node_with_control(session, name="retry-rel")
    lease = _bound_lease(session, p["node_id"], "dev_p0_retry")
    calls = {"n": 0}

    def post(node, payload, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            raise DomainError("SERIAL_UNREACHABLE", "down")
        return {"released": True}

    monkeypatch.setattr(lease_serial, "_post", post)
    before = lease_serial.metrics_snapshot()["lease_serial_release_fail_total"]
    lease_serial.lifecycle(session, lease, "release")
    session.commit()
    lease = session.get(Lease, lease.lease_id)
    assert lease.serial_lifecycle_pending
    assert lease.serial_lifecycle_pending["op"] == "release"
    assert lease_serial.metrics_snapshot()["lease_serial_release_fail_total"] == before + 1
    # 到期后 worker 重试成功
    pending = dict(lease.serial_lifecycle_pending)
    pending["next_at"] = (utcnow() - timedelta(seconds=1)).isoformat()
    lease.serial_lifecycle_pending = pending
    session.commit()
    done = lease_serial.retry_pending_lifecycle(session)
    assert done == 1
    lease = session.get(Lease, lease.lease_id)
    assert lease.serial_lifecycle_pending is None
    assert calls["n"] == 2


@pytest.mark.parametrize("endpoint_code,http_status", [
    ("JOB_NOT_FOUND", 404),
    ("BAD_LEASE", 400),
    ("PORT_NOT_SHARED", 409),
    ("DEBUG_NOT_CLAIMED", 409),
    ("PORT_CHANGED", 409),
    ("LEASE_EXPIRED", 403),
])
def test_endpoint_code_maps_to_domain_error(monkeypatch, endpoint_code, http_status):
    node = SimpleNamespace(node_id="n1", display_name="desk", ip="10.0.0.1",
                           config_json={}, caps_json={"local_token": "fake"})
    monkeypatch.setattr(lease_serial.serial_link, "_hub_token", lambda n: "test")
    monkeypatch.setattr(lease_serial.serial_link, "_hub_base", lambda n: "http://example.test")
    monkeypatch.setattr(
        httpx, "post",
        lambda *a, **k: httpx.Response(http_status, json={"detail": {"code": endpoint_code}}),
    )
    with pytest.raises(DomainError) as ei:
        lease_serial._post(node, {"op": "status", "lease_id": "L-abc", "com": "COM3"})
    assert ei.value.code == endpoint_code
    assert "retryable" in ei.value.detail
    mapped, _msg, info = lease_serial.map_endpoint_error(endpoint_code, http_status)
    assert mapped == endpoint_code
    assert info["endpoint_code"] == endpoint_code


def test_timeout_for_ops():
    assert lease_serial.timeout_for("status") == 8
    assert lease_serial.timeout_for("get_params") == 8
    assert lease_serial.timeout_for("write") == 12
    assert lease_serial.timeout_for("open") == 20
    assert lease_serial.timeout_for("modem_send") == 90
    assert lease_serial.timeout_for("release") == 12
    assert lease_serial.timeout_for("extend") == 12


def test_unreachable_includes_exc_class(monkeypatch):
    node = SimpleNamespace(node_id="n1", display_name="desk", ip="10.0.0.1",
                           config_json={}, caps_json={"local_token": "fake"})
    monkeypatch.setattr(lease_serial.serial_link, "_hub_token", lambda n: "test")
    monkeypatch.setattr(lease_serial.serial_link, "_hub_base", lambda n: "http://example.test")

    def boom(*a, **k):
        raise httpx.TimeoutException("timed out")

    monkeypatch.setattr(httpx, "post", boom)
    with pytest.raises(DomainError) as ei:
        lease_serial._post(node, {"op": "status", "lease_id": "L-abc"})
    assert ei.value.code == "SERIAL_UNREACHABLE"
    assert ei.value.detail.get("exc_class") == "timeout"
    assert ei.value.detail.get("retryable") is True


def test_apply_serial_token_failed_still_granted(db, monkeypatch):
    from app.mcp.server import res_apply

    dev = MockDevice(model="QM102V").start()
    try:
        reg = register_device(db, "user01@corp.com", dev, "302-P0-01", "owner@corp.com")

        def boom(*a, **k):
            raise RuntimeError("mcp down")

        monkeypatch.setattr(serial_token, "provision", boom)
        r = db.call("user01@corp.com", res_apply, target=reg["device_id"],
                    purpose="p1-token", expected_minutes=20)
        assert r["state"] == "GRANTED", r
        assert r["serial_token_state"] == "failed"
        assert r["lease"]["serial_token_state"] == "failed"
        assert "serial_access" not in r
        dumped = str(r)
        assert "rt_" not in dumped
        s = db.session()
        try:
            lease = s.get(Lease, r["lease"]["lease_id"])
            assert lease.serial_grant == serial_token.GRANT_FAILED
            mine = leasing.my_leases(s, db.auth("user01@corp.com"))
            hit = next(x for x in mine if x["lease_id"] == lease.lease_id)
            assert hit["serial_token_state"] == "failed"
            assert "token" not in hit
        finally:
            s.close()
    finally:
        dev.stop()


def test_serial_token_retry_failed_to_ok(session, monkeypatch):
    p = _node_with_control(session, name="tok-retry")
    lease = _bound_lease(session, p["node_id"], "dev_p0_tok")
    lease.serial_grant = serial_token.GRANT_FAILED
    session.commit()

    def provision_ok(sess, lease, device=None, *, actor="system", want_plain=False):
        serial_token._set_grant(lease, serial_token.GRANT_GRANTED, {"label": "lease:" + lease.lease_id})
        sess.flush()
        return {"granted": True, "label": "lease:" + lease.lease_id}

    monkeypatch.setattr(serial_token, "provision", provision_ok)
    done = serial_token.retry_pending(session)
    assert done == 1
    lease = session.get(Lease, lease.lease_id)
    assert serial_token.public_token_state(lease.serial_grant) == "ok"
