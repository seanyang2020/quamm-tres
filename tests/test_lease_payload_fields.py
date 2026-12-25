"""GET /api/leases 扩字段：coms / powercom / caps_summary；批量路径无逐设备 snapshot。"""
from __future__ import annotations

import pytest
from starlette.testclient import TestClient

from app import web_auth
from app.constants import DeviceStatus, HealthLevel
from app.domain import capabilities as cap_svc
from app.domain import wirelog
from app.migrations import migrate
from app.models import (
    Credential,
    Device,
    DeviceSerialPort,
    PowerResBinding,
    Principal,
    ProductType,
    Setting,
)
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


def _cookie(db, email: str) -> dict:
    s = db.session()
    try:
        p = s.query(Principal).filter(Principal.email == email).one()
        cred = s.query(Credential).filter(Credential.principal_id == p.id).first()
        assert cred is not None
        return {web_auth.SESSION_COOKIE: web_auth.make_session(cred.id)}
    finally:
        s.close()


def _add_device(
    session,
    device_id: str,
    *,
    ip: str = "10.0.11.1",
    model_class: str | None = None,
) -> Device:
    now = utcnow()
    d = Device(
        device_id=device_id,
        display_name=device_id,
        model_class=model_class,
        status=DeviceStatus.AVAILABLE,
        health_level=HealthLevel.L3,
        owner="owner@corp.com",
        source="mock",
        ip=ip,
        adb_port=5555,
        created_at=now,
        last_seen_at=now,
    )
    session.add(d)
    session.commit()
    return d


def _apply(client, cookies, device_id: str):
    r = client.post(
        "/api/leases/apply",
        cookies=cookies,
        json={"device_id": device_id, "ttl_minutes": 5},
    )
    assert r.status_code == 200, r.text
    return r.json()["lease"]


def test_leases_payload_with_coms_and_powercom(client, session, db):
    if session.get(ProductType, "QM_LEASE_PT") is None:
        session.add(
            ProductType(
                type_code="QM_LEASE_PT",
                display_name="租约测试机型",
                has_screen=False,
                has_led=False,
                serial_count=1,
                adb_port=5555,
                enabled=True,
                created_at=utcnow(),
            )
        )
        session.commit()
    _add_device(session, "dev_lease_payload_a", ip="10.0.11.2", model_class="QM_LEASE_PT")
    now = utcnow()
    session.add(
        DeviceSerialPort(
            device_id="dev_lease_payload_a",
            slot=1,
            role="log",
            transport="tcp",
            port_name="COM30",
            baudrate=115200,
            enabled=True,
            created_at=now,
        )
    )
    session.add(
        DeviceSerialPort(
            device_id="dev_lease_payload_a",
            slot=2,
            role="spare",
            transport="tcp",
            port_name="COM31",
            baudrate=9600,
            enabled=True,
            created_at=now,
        )
    )
    node = wirelog.provision_host(session, display_name="lease-payload-n", operator="t")
    nid = node["node_id"]
    session.add(
        PowerResBinding(
            node_id=nid,
            device_id="dev_lease_payload_a",
            slot=1,
            power_dev="bull1",
            channel=1,
            endpoint="tcp://127.0.0.1:9261",
            label="pwr-a",
            enabled=True,
            created_at=now,
            updated_at=now,
        )
    )
    session.commit()

    cookies = _cookie(db, "user01@corp.com")
    _apply(client, cookies, "dev_lease_payload_a")

    r = client.get("/api/leases", cookies=cookies)
    assert r.status_code == 200, r.text
    row = next(x for x in r.json() if x["device_id"] == "dev_lease_payload_a")
    assert row["device_ip"] == "10.0.11.2"
    assert row["device_model"] and "QM_LEASE_PT" in row["device_model"]
    assert "租约测试机型" in row["device_model"]
    assert row["origin"] == "web"
    assert isinstance(row["coms"], list) and len(row["coms"]) == 2
    assert row["coms"][0]["com"] == "COM30"
    assert row["coms"][0]["role"] == "log"
    assert row["coms"][0]["baud"] == 115200
    assert isinstance(row["powercom"], list) and len(row["powercom"]) == 1
    assert row["powercom"][0]["power_dev"] == "bull1"
    assert row["powercom"][0]["channel"] == 1
    assert row["powercom"][0]["enabled"] is True
    assert "note" in row["powercom"][0]
    assert row["powercom"][0]["note"] is None


def test_leases_payload_without_coms_powercom(client, session, db):
    _add_device(session, "dev_lease_payload_bare", ip="10.0.11.3")
    cookies = _cookie(db, "user01@corp.com")
    _apply(client, cookies, "dev_lease_payload_bare")

    r = client.get("/api/leases", cookies=cookies)
    assert r.status_code == 200, r.text
    row = next(x for x in r.json() if x["device_id"] == "dev_lease_payload_bare")
    assert row["coms"] == []
    assert row["powercom"] == []
    assert "device_ip" in row
    assert "origin" in row


def test_leases_caps_disabled(client, session, db):
    _add_device(session, "dev_lease_caps_off", ip="10.0.11.4")
    session.add(Setting(key="capabilities_v1", value="false", updated_at=utcnow()))
    session.commit()
    cookies = _cookie(db, "user01@corp.com")
    _apply(client, cookies, "dev_lease_caps_off")

    r = client.get("/api/leases", cookies=cookies)
    assert r.status_code == 200, r.text
    row = next(x for x in r.json() if x["device_id"] == "dev_lease_caps_off")
    assert row.get("caps_summary") in (None, {})


def test_leases_caps_normal_summary(client, session, db):
    _add_device(session, "dev_lease_caps_on", ip="10.0.11.5")
    cookies = _cookie(db, "user01@corp.com")
    _apply(client, cookies, "dev_lease_caps_on")

    r = client.get("/api/leases", cookies=cookies)
    assert r.status_code == 200, r.text
    row = next(x for x in r.json() if x["device_id"] == "dev_lease_caps_on")
    # caps 开时至少有 summary 结构（可能全 unavailable）
    assert row.get("caps_summary") is not None
    s = row["caps_summary"]
    for k in ("revision", "adb", "serial", "power", "mode", "counts"):
        assert k in s


def test_leases_batch_summaries_not_per_device_snapshot(client, session, db, monkeypatch):
    """锁住 N+1：leases 必须一次 build_summaries，禁止逐设备 build_snapshot。"""
    _add_device(session, "dev_lease_batch_a", ip="10.0.11.6")
    _add_device(session, "dev_lease_batch_b", ip="10.0.11.7")
    cookies = _cookie(db, "admin@corp.com")
    _apply(client, cookies, "dev_lease_batch_a")
    # 第二台用另一用户，admin 列表可见全部
    cookies_u = _cookie(db, "user01@corp.com")
    _apply(client, cookies_u, "dev_lease_batch_b")

    snap_calls = {"n": 0}
    sum_calls = {"n": 0, "ids": None}
    real_snap = cap_svc.build_snapshot
    real_sum = cap_svc.build_summaries

    def counted_snap(session, device_id):
        snap_calls["n"] += 1
        return real_snap(session, device_id)

    def counted_sum(session, device_ids):
        sum_calls["n"] += 1
        sum_calls["ids"] = list(device_ids)
        return real_sum(session, device_ids)

    monkeypatch.setattr(cap_svc, "build_snapshot", counted_snap)
    monkeypatch.setattr(cap_svc, "build_summaries", counted_sum)

    r = client.get("/api/leases", cookies=cookies)
    assert r.status_code == 200, r.text
    rows = [x for x in r.json() if x["device_id"] in ("dev_lease_batch_a", "dev_lease_batch_b")]
    assert len(rows) == 2
    assert snap_calls["n"] == 0
    assert sum_calls["n"] == 1
    assert set(sum_calls["ids"] or []) >= {"dev_lease_batch_a", "dev_lease_batch_b"}


def test_leases_subquery_exception_degrades(client, session, db, monkeypatch):
    """子查询异常降级为空字段，不 500。"""
    _add_device(session, "dev_lease_degrade", ip="10.0.11.8")
    cookies = _cookie(db, "user01@corp.com")
    _apply(client, cookies, "dev_lease_degrade")

    from app.api import router as api_router

    def boom(*_a, **_k):
        raise RuntimeError("boom")

    monkeypatch.setattr(api_router, "_batch_lease_coms", boom)
    monkeypatch.setattr(api_router, "_batch_lease_powercom", boom)
    monkeypatch.setattr(api_router, "_batch_lease_caps_summaries", boom)

    r = client.get("/api/leases", cookies=cookies)
    assert r.status_code == 200, r.text
    row = next(x for x in r.json() if x["device_id"] == "dev_lease_degrade")
    assert row["coms"] == []
    assert row["powercom"] == []
    assert row.get("caps_summary") in (None, {})
