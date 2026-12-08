"""v0.54.28：手动探测 ACL 放开 + last_probe_error 写入/清空。

- user 角色（非注册人）可探测他人设备
- 探测失败写入 last_probe_error；下次成功清空
"""
from __future__ import annotations

from datetime import datetime

from app.constants import DeviceStatus, HealthLevel
from app.domain.probe import ProbeResult
from app.models import Device, ProductType


def _ensure_product(session, code="QM102V"):
    if session.get(ProductType, code) is not None:
        return
    session.add(
        ProductType(
            type_code=code,
            display_name=code,
            has_screen=True,
            has_led=False,
            serial_count=2,
            adb_port=5555,
            enabled=True,
            created_at=datetime(2026, 1, 1),
        )
    )
    session.commit()


def _add_device(
    db,
    *,
    device_id,
    status=DeviceStatus.AVAILABLE,
    model="QM102V",
    ip="10.10.0.77",
    health="L3",
    failures=0,
    registered_by="owner@corp.com",
    last_probe_error=None,
):
    s = db.session()
    try:
        _ensure_product(s, model)
        d = Device(
            device_id=device_id,
            display_name=f"dev-{device_id}",
            model_class=model,
            position_code=f"302-R8-{device_id[-3:]}",
            owner="owner@corp.com",
            status=status,
            health_level=health,
            ip=ip,
            adb_port=5555,
            source="real",
            consecutive_failures=failures,
            registered_by=registered_by,
            register_channel="web_manual",
            last_probe_error=last_probe_error,
            created_at=datetime(2026, 1, 1),
        )
        s.add(d)
        s.commit()
    finally:
        s.close()


def test_user_non_owner_can_probe_others_device(db, monkeypatch):
    """user 角色（非注册人）可手动探测他人设备，返回正常结果。"""
    from app.domain.catalog import device_probe_registered

    _add_device(
        db,
        device_id="dev_acl_probe01",
        registered_by="owner@corp.com",
        status=DeviceStatus.PENDING,
        health="L0",
        failures=2,
    )

    def _l3(host, port=5555, timeout=5, source=None, **kwargs):
        return ProbeResult(
            level=HealthLevel.L3,
            mac="aa:bb:cc:dd:ee:11",
            model="QM102V",
            extra={"firmware_version": "1.0.0"},
        )

    monkeypatch.setattr("app.domain.catalog.probe_device", _l3)

    s = db.session()
    try:
        r = device_probe_registered(
            s,
            "dev_acl_probe01",
            actor_email="user01@corp.com",
            is_admin=False,
        )
        assert r["level"] == HealthLevel.L3, r
        assert r["promoted"] is True, r
        assert r["last_probe_error"] is None, r
        d = s.get(Device, "dev_acl_probe01")
        assert d.status == DeviceStatus.AVAILABLE
        assert d.health_level == HealthLevel.L3
        assert d.last_probe_error is None
    finally:
        s.close()


def test_last_probe_error_set_on_fail_and_cleared_on_success(db, monkeypatch):
    """探测失败写入 last_probe_error，下次成功清空（mock prober，不连真机）。"""
    from app.domain.catalog import device_probe_registered

    _add_device(
        db,
        device_id="dev_err_probe01",
        registered_by="admin@corp.com",
        status=DeviceStatus.AVAILABLE,
        health="L3",
    )

    def _fail(host, port=5555, timeout=5, source=None, **kwargs):
        return ProbeResult(
            level=HealthLevel.L0,
            error="adb 连接未授权（unauthorized），需在设备上确认调试授权",
        )

    monkeypatch.setattr("app.domain.catalog.probe_device", _fail)

    s = db.session()
    try:
        r = device_probe_registered(
            s, "dev_err_probe01", actor_email="user01@corp.com", is_admin=False,
        )
        assert r["level"] == HealthLevel.L0, r
        assert "unauthorized" in (r.get("last_probe_error") or ""), r
        d = s.get(Device, "dev_err_probe01")
        assert d.last_probe_error and "unauthorized" in d.last_probe_error
        assert d.status == DeviceStatus.OFFLINE  # available + 手动失败 → demote
    finally:
        s.close()

    def _ok(host, port=5555, timeout=5, source=None, **kwargs):
        return ProbeResult(
            level=HealthLevel.L3,
            mac="aa:bb:cc:dd:ee:22",
            model="QM102V",
            extra={"firmware_version": "1.0.1"},
        )

    monkeypatch.setattr("app.domain.catalog.probe_device", _ok)

    s = db.session()
    try:
        r2 = device_probe_registered(
            s, "dev_err_probe01", actor_email="user01@corp.com", is_admin=False,
        )
        assert r2["level"] == HealthLevel.L3, r2
        assert r2["last_probe_error"] is None, r2
        d = s.get(Device, "dev_err_probe01")
        assert d.last_probe_error is None
        assert d.health_level == HealthLevel.L3
        assert d.status == DeviceStatus.AVAILABLE  # offline + L3 → promote
    finally:
        s.close()


def test_prober_real_unauthorized_error_message(monkeypatch):
    """RealXosProber：connect 输出含 unauthorized 时 error 字段可读。"""
    from app.domain import prober_real

    monkeypatch.setattr(prober_real, "tcp_port_open", lambda *a, **k: True)
    monkeypatch.setattr(
        prober_real,
        "_run",
        lambda cmd, timeout=5: (
            (0, "failed to connect to '172.16.60.217:5555': unauthorized")
            if cmd and cmd[0] == "connect"
            else (0, "")
        ),
    )
    result = prober_real.RealXosProber().probe("172.16.60.217", 5555, 5)
    assert result.level == HealthLevel.L0
    assert result.error and "unauthorized" in result.error
    assert result.extra.get("error") == result.error


def test_prober_real_tcp_closed_error_message(monkeypatch):
    from app.domain import prober_real

    monkeypatch.setattr(prober_real, "tcp_port_open", lambda *a, **k: False)
    result = prober_real.RealXosProber().probe("10.0.0.1", 5555, 5)
    assert result.level == HealthLevel.L0
    assert result.error and "5555" in result.error and "不可达" in result.error
