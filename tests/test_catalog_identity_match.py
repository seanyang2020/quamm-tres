"""catalog 身份命中：占位不命中、wlan 命中、retired 复活清 retired_at、MAC 升级。"""
from __future__ import annotations

from datetime import timedelta

import pytest

from app.constants import DeviceStatus, HealthLevel, ProbeSource
from app.domain.catalog import _RegistrationForm, device_register, form_store
from app.domain.identity import match_device_by_identity
from app.migrations import migrate
from app.models import Device
from app.utils import new_device_id, new_form_id, utcnow

PLACEHOLDER = "04:a1:a2:a3:a4:a5"
WLAN = "8c:87:d0:17:a0:d8"


@pytest.fixture
def session(db):
    s = db.session()
    migrate(s)
    yield s
    s.close()


def _seed(session, *, mac=None, sn=None, ip=None, status="available",
          source="real", name=None) -> Device:
    now = utcnow()
    d = Device(
        device_id=new_device_id(),
        display_name=name or f"dev-{mac or sn or ip}",
        mac=mac,
        sn=sn,
        ip=ip,
        owner="t",
        status=status,
        health_level="L3",
        source=source,
        register_channel="manual",
        created_at=now,
        last_seen_at=now,
        retired_at=now if status == DeviceStatus.RETIRED else None,
    )
    session.add(d)
    session.commit()
    return d


def _put_form(probe: dict) -> str:
    now = utcnow()
    form = _RegistrationForm(
        form_id=new_form_id(),
        ip=probe.get("ip") or "10.0.0.1",
        port=probe.get("adb_port") or 5555,
        probe=probe,
        created_at=now,
        expires_at=now + timedelta(minutes=30),
        agent_info="pytest/1",
    )
    form_store.put(form)
    return form.form_id


def test_placeholder_mac_does_not_match(session):
    _seed(session, mac=PLACEHOLDER, ip="10.0.0.9", name="merged-bad")
    device, by = match_device_by_identity(session, {"mac": PLACEHOLDER, "ip": "10.0.0.10"})
    assert device is None
    assert by is None


def test_wlan_mac_matches_existing(session):
    live = _seed(session, mac=WLAN, ip="10.0.0.1", name="board-a")
    device, by = match_device_by_identity(session, {"mac": WLAN, "ip": "10.0.0.2"})
    assert device is not None
    assert device.device_id == live.device_id
    assert by == "mac"


def test_wlan_register_creates_new_when_only_placeholder_retired(session):
    """retire 后占位旧行不可因占位复活；wlan 注册应新建。"""
    old = _seed(
        session, mac=PLACEHOLDER, ip="10.0.0.9",
        status=DeviceStatus.RETIRED, name="old-placeholder",
    )
    form_id = _put_form({
        "ip": "10.0.0.11",
        "adb_port": 5555,
        "source": ProbeSource.REAL,
        "level": HealthLevel.L3,
        "mac": WLAN,
        "sn": None,
        "model": None,
    })
    out = device_register(
        session, form_id, position_code="LAB-01", owner="tech",
        actor_email="a@corp.com", agent_info="pytest/1",
    )
    assert out["matched_as"] == "new"
    assert out["device_id"] != old.device_id
    session.expire_all()
    assert session.get(Device, old.device_id).retired_at is not None
    assert session.get(Device, out["device_id"]).mac == WLAN


def test_unique_retired_usable_mac_revives_and_clears_retired_at(session):
    retired = _seed(
        session, mac=WLAN, ip="10.0.0.1",
        status=DeviceStatus.RETIRED, name="revivable",
    )
    form_id = _put_form({
        "ip": "10.0.0.2",
        "adb_port": 5555,
        "source": ProbeSource.REAL,
        "level": HealthLevel.L3,
        "mac": WLAN,
        "sn": None,
        "model": None,
    })
    out = device_register(
        session, form_id, position_code="LAB-02", owner="tech",
        actor_email="a@corp.com", agent_info="pytest/1",
    )
    assert out["matched_as"] == "existing"
    assert out["device_id"] == retired.device_id
    session.expire_all()
    d = session.get(Device, retired.device_id)
    assert d.retired_at is None
    assert d.status == DeviceStatus.AVAILABLE  # L3 → available


def test_multi_retired_same_mac_does_not_revive(session):
    _seed(session, mac=WLAN, status=DeviceStatus.RETIRED, name="r1")
    _seed(session, mac="8C:87:D0:17:A0:D8", status=DeviceStatus.RETIRED, name="r2")
    device, by = match_device_by_identity(session, {"mac": WLAN})
    assert device is None
    assert by is None


def test_existing_placeholder_upgraded_to_wlan(session):
    live = _seed(session, mac=PLACEHOLDER, ip="10.0.0.1", name="needs-upgrade")
    # 用 SN 命中（占位 mac 不能作键）
    live.sn = "SN-UPGRADE-01"
    session.commit()
    form_id = _put_form({
        "ip": "10.0.0.1",
        "adb_port": 5555,
        "source": ProbeSource.REAL,
        "level": HealthLevel.L3,
        "mac": WLAN,
        "sn": "SN-UPGRADE-01",
        "model": None,
    })
    out = device_register(
        session, form_id, position_code="LAB-03", owner="tech",
        actor_email="a@corp.com", agent_info="pytest/1",
    )
    assert out["matched_as"] == "existing"
    session.expire_all()
    assert session.get(Device, live.device_id).mac == WLAN


def test_sn_only_fills_when_empty(session):
    live = _seed(session, mac=WLAN, sn="KEEP-ME", name="has-sn")
    form_id = _put_form({
        "ip": "10.0.0.3",
        "adb_port": 5555,
        "source": ProbeSource.REAL,
        "level": HealthLevel.L3,
        "mac": WLAN,
        "sn": "NEW-SN",
        "model": None,
    })
    device_register(
        session, form_id, position_code="LAB-04", owner="tech",
        actor_email="a@corp.com", agent_info="pytest/1",
    )
    session.expire_all()
    assert session.get(Device, live.device_id).sn == "KEEP-ME"


def test_adb_registration_does_not_claim_generic_serial(session):
    old = _seed(session, sn="0123456789", ip="10.0.0.99")
    for ip in ("10.0.0.101", "10.0.0.102"):
        form_id = _put_form(dict(ip=ip, adb_port=5555, source=ProbeSource.REAL,
                                 level=HealthLevel.L3, sn="0123456789"))
        result = device_register(session, form_id, position_code="LAB-01", owner="tech",
                                 actor_email="a@corp.com", agent_info="pytest/1")
        assert result["device_id"] != old.device_id
        assert not session.get(Device, result["device_id"]).sn
    assert old.sn == "0123456789" and old.ip == "10.0.0.99"
