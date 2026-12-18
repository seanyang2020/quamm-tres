"""1.2.5：comres 健壮性 / 安全护栏（畸形 payload、限流、apply 准入）。"""
from __future__ import annotations

import pytest
from sqlalchemy.exc import IntegrityError
from starlette.testclient import TestClient

from app.domain import comres, comres_apply, wirelog
from app.domain.catalog import DomainError
from app.migrations import migrate
from app.models import WireLogPortBinding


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


def _prov(session, name="g"):
    return wirelog.provision_host(session, display_name=name, operator="t")


def test_slot_zero_rejected(session):
    p = _prov(session, "slot0")
    with pytest.raises(DomainError) as ei:
        comres.heartbeat(session, p["node_token"], {
            "node_id": p["node_id"],
            "ports": [{"slot": 0, "com": "COM0",
                       "endpoint": "tcp://127.0.0.1:20000",
                       "health_state": "online"}],
        })
    assert ei.value.code == "COMRES_BAD_SLOT"
    assert session.query(WireLogPortBinding).filter_by(
        node_id=p["node_id"], slot=0,
    ).count() == 0


def test_duplicate_com_key_rejected(session):
    p = _prov(session, "dup-ck")
    with pytest.raises(DomainError) as ei:
        comres.heartbeat(session, p["node_token"], {
            "node_id": p["node_id"],
            "ports": [
                {"slot": 1, "com": "COM1", "com_key": "10.0.0.1:9001",
                 "endpoint": "tcp://10.0.0.1:9001"},
                {"slot": 2, "com": "COM2", "com_key": "10.0.0.1:9001",
                 "endpoint": "tcp://10.0.0.1:9002"},
            ],
        })
    assert ei.value.code == "COMRES_DUP_PORT"


def test_too_many_ports_rejected(session):
    p = _prov(session, "many")
    ports = [
        {"slot": i + 1, "com": f"COM{i}",
         "endpoint": f"tcp://10.0.0.2:{10000 + i}"}
        for i in range(1000)
    ]
    with pytest.raises(DomainError) as ei:
        comres.heartbeat(session, p["node_token"], {
            "node_id": p["node_id"], "ports": ports,
        })
    assert ei.value.code == "COMRES_TOO_MANY_PORTS"


def test_huge_client_id_rejected(client):
    r = client.post("/api/comres/apply", json={
        "client_id": "x" * (2 * 1024 * 1024),
        "display_name": "huge",
    })
    assert r.status_code == 400
    detail = r.json().get("detail") or {}
    if isinstance(detail, dict):
        assert detail.get("code") == "COMRES_BAD_CLIENT_ID"


def test_integrity_error_maps_to_port_conflict(session, monkeypatch):
    p = _prov(session, "integ")
    comres.register(session, p["node_token"], {
        "node_id": p["node_id"], "local_ip": "10.0.0.3",
        "ports": [{"slot": 1, "com": "COM1",
                   "endpoint": "tcp://10.0.0.3:9101"}],
    })

    real_commit = session.commit

    def boom():
        raise IntegrityError("stmt", {}, Exception(
            "UNIQUE constraint failed: wl_port_binding.node_id, "
            "wl_port_binding.com_key"
        ))

    monkeypatch.setattr(session, "commit", boom)
    with pytest.raises(DomainError) as ei:
        comres.heartbeat(session, p["node_token"], {
            "node_id": p["node_id"],
            "ports": [{"slot": 1, "com": "COM1",
                       "endpoint": "tcp://10.0.0.3:9101",
                       "com_key": "10.0.0.3:9101"}],
        })
    assert ei.value.code == "COMRES_PORT_CONFLICT"
    assert ei.value.detail.get("com") == "COM1"
    # 恢复 session 以便 fixture teardown
    monkeypatch.setattr(session, "commit", real_commit)
    session.rollback()


def test_xff_ignored_when_trusted_proxies_empty(client, db, monkeypatch):
    """TRES_TRUSTED_PROXIES 空时伪造 XFF 不能拆分限流桶。"""
    from app.api import comres_router
    from app.config import settings

    monkeypatch.setattr(settings, "tres_trusted_proxies", "")
    comres_router._parse_trusted_proxies.cache_clear()

    s = db.session()
    try:
        comres_apply.set_auto_approve(s, True)
    finally:
        s.close()

    # 压低限额便于断言；同一 client_id + 伪造 XFF：
    # 不信任代理时键=peer+client_id，不应因 XFF 拆桶
    monkeypatch.setattr(comres_apply, "_RATE_LIMIT", 5)

    codes = []
    for i in range(8):
        r = client.post(
            "/api/comres/apply",
            json={"client_id": "xff-same-client", "display_name": "n"},
            headers={"X-Forwarded-For": f"203.0.113.{i}"},
        )
        codes.append(r.status_code)

    assert 429 in codes, codes


def test_auto_approve_false_returns_202_without_token(client, db):
    s = db.session()
    try:
        comres_apply.set_auto_approve(s, False)
    finally:
        s.close()

    r = client.post("/api/comres/apply", json={
        "client_id": "pend-guard-0001",
        "display_name": "pending-desk",
    })
    assert r.status_code == 202
    body = r.json()
    assert body["status"] == "pending"
    assert body.get("request_id")
    assert "node_token" not in body


@pytest.mark.heartbeat_freq
def test_heartbeat_too_frequent(session):
    p = _prov(session, "freq")
    comres.register(session, p["node_token"], {
        "node_id": p["node_id"], "local_ip": "10.0.0.4",
        "heartbeat_interval_s": 60,
        "ports": [{"slot": 1, "com": "COM1",
                   "endpoint": "tcp://10.0.0.4:9104"}],
    })
    comres.reset_heartbeat_frequency_state()
    comres.heartbeat(session, p["node_token"], {
        "node_id": p["node_id"],
        "ports": [{"slot": 1, "com": "COM1",
                   "endpoint": "tcp://10.0.0.4:9104"}],
    })
    with pytest.raises(DomainError) as ei:
        comres.heartbeat(session, p["node_token"], {
            "node_id": p["node_id"],
            "ports": [{"slot": 1, "com": "COM1",
                       "endpoint": "tcp://10.0.0.4:9104"}],
        })
    assert ei.value.code == "COMRES_HEARTBEAT_TOO_FREQUENT"


def test_late_unregister_does_not_remove_reused_port(session):
    node = _prov(session)
    base = {"node_id": node["node_id"], "local_ip": "127.0.0.1"}
    token = node["node_token"]
    for port in (20041, 20055):
        comres.register(session, token, dict(base, ports=[
            {"com": "COM3", "endpoint": f"tcp://127.0.0.1:{port}"}
        ]))
    for stale in (
        {"com": "COM3", "endpoint": "tcp://127.0.0.1:20041"},
        {"com": "COM3", "endpoint": "127.0.0.1:20041", "com_key": "127.0.0.1:20055"},
        {"com": "COM4", "endpoint": "127.0.0.1:20055"},
    ):
        assert not comres.unregister(session, token, dict(base, ports=[stale]))["removed"]
    assert session.query(WireLogPortBinding).one().endpoint.endswith(":20055")
    assert len(comres.unregister(session, token, dict(base, com="COM3"))["removed"]) == 1


def test_unregister_accepts_current_endpoint_and_retries(session):
    node = _prov(session)
    base = {"node_id": node["node_id"], "local_ip": "127.0.0.1"}
    token = node["node_token"]
    comres.register(session, token, dict(base, ports=[
        {"com": "COM3", "endpoint": "tcp://127.0.0.1:20055"}
    ]))
    current = {"com": "COM3", "endpoint": "127.0.0.1:20055"}
    payload = dict(base, ports=[current, current])
    assert len(comres.unregister(session, token, payload)["removed"]) == 1
    assert not comres.unregister(session, token, payload)["removed"]
