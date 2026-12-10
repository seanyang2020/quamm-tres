"""1.2.3：register 即时可达性探测 + node-res reach_* 暴露。"""
from __future__ import annotations

import pytest

from app.domain import comres, node_res, wirelog
from app.migrations import migrate
from app.models import WireLogNode, WireLogPortBinding

pytestmark = pytest.mark.register_reach


@pytest.fixture
def session(db):
    s = db.session()
    migrate(s)
    yield s
    s.close()


def _prov_online(session, name="reg-reach"):
    p = wirelog.provision_host(session, display_name=name, operator="t")
    n = session.get(WireLogNode, p["node_id"])
    n.status = "online"
    n.ip = "127.0.0.1"
    session.commit()
    return p


def test_register_new_port_probes_and_reports_failed(session, monkeypatch):
    p = _prov_online(session, "new-fail")
    calls = {"n": 0}

    def _probe(ep, timeout):
        calls["n"] += 1
        return False, "timeout"

    monkeypatch.setattr(comres, "_tcp_probe", _probe)
    resp = comres.register(session, p["node_token"], {
        "node_id": p["node_id"], "local_ip": "127.0.0.1",
        "ports": [{"com": "COM1", "endpoint": "tcp://127.0.0.1:19991",
                   "health_state": "online"}],
    })
    assert resp["ok"] is True
    assert calls["n"] == 1
    reach = resp["reach"]
    assert reach["checked"] == 1 and reach["ok"] == 0
    assert len(reach["failed"]) == 1
    assert reach["failed"][0]["com"] == "COM1"
    assert reach["failed"][0]["error"] == "timeout"
    assert reach["failed"][0]["endpoint"] == "tcp://127.0.0.1:19991"
    ports = resp["ports"]
    assert ports[0].get("reach_ok") is False
    b = (session.query(WireLogPortBinding)
         .filter_by(node_id=p["node_id"], com_name="COM1").one())
    assert b.reach_ok is False and b.reach_error == "timeout"
    assert b.reach_checked_at is not None


def test_register_unchanged_port_skips_probe(session, monkeypatch):
    p = _prov_online(session, "unchanged")
    calls = {"n": 0}

    def _probe(ep, timeout):
        calls["n"] += 1
        return True, None

    monkeypatch.setattr(comres, "_tcp_probe", _probe)
    payload = {
        "node_id": p["node_id"], "local_ip": "127.0.0.1",
        "ports": [{"com": "COM2", "endpoint": "tcp://127.0.0.1:19992",
                   "health_state": "online"}],
    }
    r1 = comres.register(session, p["node_token"], payload)
    assert r1["reach"]["checked"] == 1
    assert calls["n"] == 1

    r2 = comres.register(session, p["node_token"], payload)
    assert r2["ok"] is True
    assert r2["reach"]["checked"] == 0
    assert r2["reach"]["failed"] == []
    assert calls["n"] == 1  # 未再探测


def test_register_probe_exception_still_ok(session, monkeypatch):
    p = _prov_online(session, "exc-ok")

    def _boom(ep, timeout):
        raise RuntimeError("boom")

    monkeypatch.setattr(comres, "_tcp_probe", _boom)
    resp = comres.register(session, p["node_token"], {
        "node_id": p["node_id"], "local_ip": "127.0.0.1",
        "ports": [{"com": "COM3", "endpoint": "tcp://127.0.0.1:19993",
                   "health_state": "online"}],
    })
    assert resp["ok"] is True
    assert "reach" in resp
    # 异常归一为 failed，不阻断
    assert resp["reach"]["checked"] == 1
    assert resp["reach"]["ok"] == 0
    assert resp["reach"]["failed"][0]["error"] == "error"


def test_register_endpoint_change_reprobes(session, monkeypatch):
    p = _prov_online(session, "ep-chg")
    seen = []

    def _probe(ep, timeout):
        seen.append(ep)
        return (True, None) if ep.endswith(":19994") else (False, "refused")

    monkeypatch.setattr(comres, "_tcp_probe", _probe)
    comres.register(session, p["node_token"], {
        "node_id": p["node_id"], "local_ip": "127.0.0.1",
        "ports": [{"com": "COM4", "endpoint": "tcp://127.0.0.1:19994",
                   "health_state": "online"}],
    })
    b = (session.query(WireLogPortBinding)
         .filter_by(node_id=p["node_id"], com_name="COM4").one())
    assert b.reach_ok is True

    resp = comres.register(session, p["node_token"], {
        "node_id": p["node_id"], "local_ip": "127.0.0.1",
        "ports": [{"com": "COM4", "endpoint": "tcp://127.0.0.1:19995",
                   "health_state": "online"}],
    })
    assert resp["reach"]["checked"] == 1
    assert resp["reach"]["ok"] == 0
    assert resp["reach"]["failed"][0]["error"] == "refused"
    assert "tcp://127.0.0.1:19995" in seen
    session.refresh(b)
    assert b.endpoint == "tcp://127.0.0.1:19995"
    assert b.reach_ok is False and b.reach_error == "refused"


def test_register_probe_cap_at_8(session, monkeypatch):
    p = _prov_online(session, "cap8")
    calls = {"n": 0}

    def _probe(ep, timeout):
        calls["n"] += 1
        return True, None

    monkeypatch.setattr(comres, "_tcp_probe", _probe)
    ports = [
        {"com": f"COM{i}", "slot": i,
         "endpoint": f"tcp://127.0.0.1:{19000 + i}",
         "health_state": "online"}
        for i in range(1, 12)  # 11 口
    ]
    resp = comres.register(session, p["node_token"], {
        "node_id": p["node_id"], "local_ip": "127.0.0.1",
        "ports": ports,
    })
    assert resp["ok"] is True
    assert resp["reach"]["checked"] == 8
    assert calls["n"] == 8
    # 未探测的口 reach_* 仍空（留给 worker）
    unchecked = (
        session.query(WireLogPortBinding)
        .filter_by(node_id=p["node_id"])
        .filter(WireLogPortBinding.reach_checked_at.is_(None))
        .count()
    )
    assert unchecked == 3


def test_tcp_com_item_includes_reach_fields(session, monkeypatch):
    p = _prov_online(session, "nr-reach")
    monkeypatch.setattr(comres, "_tcp_probe", lambda *a, **k: (False, "no_route"))
    comres.register(session, p["node_token"], {
        "node_id": p["node_id"], "local_ip": "127.0.0.1",
        "ports": [{"com": "COM9", "endpoint": "tcp://127.0.0.1:19999",
                   "health_state": "online"}],
    })
    b = (session.query(WireLogPortBinding)
         .filter_by(node_id=p["node_id"], com_name="COM9").one())
    item = node_res._tcp_com_item(b, lease=None, device=None, now=None)
    assert item["reach_ok"] is False
    assert item["reach_error"] == "no_route"
    assert item["reach_checked_at"]


def test_reach_interval_default_60():
    from app.config import Settings
    assert Settings.model_fields["comres_reach_interval_s"].default == 60
