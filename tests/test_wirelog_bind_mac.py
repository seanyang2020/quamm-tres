"""wirelog bind / auto_bind：MAC 归一化；retired / 占位不绑。"""
from __future__ import annotations

import pytest

from app.constants import DeviceStatus
from app.domain import wirelog
from app.domain.catalog import DomainError
from app.migrations import migrate
from app.models import Device, WireLogPortBinding
from app.utils import new_device_id, utcnow

PLACEHOLDER = "04:a1:a2:a3:a4:a5"
MAC = "a0:ac:78:a0:d6:c6"
MAC_NOCOLON = "a0ac78a0d6c6"


@pytest.fixture
def session(db):
    s = db.session()
    migrate(s)
    yield s
    s.close()


def _prov(session, name="bind-mac"):
    return wirelog.provision_host(session, display_name=name, operator="t")


def _seed_device(session, *, mac=None, status="available", name=None) -> Device:
    now = utcnow()
    d = Device(
        device_id=new_device_id(),
        display_name=name or f"dev-{mac}",
        mac=mac,
        owner="t",
        status=status,
        health_level="L0",
        source="serial",
        register_channel="manual",
        created_at=now,
        last_seen_at=now,
        retired_at=now if status == DeviceStatus.RETIRED else None,
    )
    session.add(d)
    session.commit()
    return d


def _make_binding(session, node_id, slot=1, shell_mac=None) -> WireLogPortBinding:
    b = WireLogPortBinding(
        node_id=node_id,
        slot=slot,
        shell_mac=shell_mac,
        bound_device_id=None,
        health_state="online",
    )
    session.add(b)
    session.commit()
    return b


def test_bind_port_normalized_mac(session):
    """冒号 shell_mac 可绑无冒号 device.mac。"""
    p = _prov(session, "norm")
    available = _seed_device(session, mac=MAC_NOCOLON, name="nocolon")
    b = _make_binding(session, p["node_id"], shell_mac=MAC)
    out = wirelog.bind_port(session, p["node_id"], b.slot)
    assert out["device_id"] == available.device_id
    session.expire_all()
    b2 = (
        session.query(WireLogPortBinding)
        .filter_by(node_id=p["node_id"], slot=b.slot)
        .one()
    )
    assert b2.bound_device_id == available.device_id


def test_bind_port_skips_retired(session):
    p = _prov(session, "retired")
    _seed_device(session, mac=MAC, status=DeviceStatus.RETIRED, name="gone")
    b = _make_binding(session, p["node_id"], shell_mac=MAC)
    with pytest.raises(DomainError) as ei:
        wirelog.bind_port(session, p["node_id"], b.slot)
    assert ei.value.code == "WL_DEVICE_NOT_FOUND"


def test_bind_port_skips_placeholder(session):
    p = _prov(session, "ph")
    _seed_device(session, mac=PLACEHOLDER, name="ph-dev")
    b = _make_binding(session, p["node_id"], shell_mac=PLACEHOLDER)
    with pytest.raises(DomainError) as ei:
        wirelog.bind_port(session, p["node_id"], b.slot)
    assert ei.value.code == "WL_DEVICE_NOT_FOUND"


def test_maybe_auto_bind_normalized_and_skips_placeholder(session):
    p = _prov(session, "auto")
    available = _seed_device(session, mac=MAC_NOCOLON, name="ok")
    b = _make_binding(session, p["node_id"], shell_mac=None)
    # 可用 MAC → 绑定
    wirelog._maybe_auto_bind(session, b, {"shell_mac": MAC})
    assert b.bound_device_id == available.device_id
    # 清绑后占位不绑
    b.bound_device_id = None
    session.commit()
    _seed_device(session, mac=PLACEHOLDER, name="ph2")
    wirelog._maybe_auto_bind(session, b, {"shell_mac": PLACEHOLDER})
    assert b.bound_device_id is None


def test_manual_confirm_overrides_observation_and_preserves_assets(session):
    from app.domain import association, port_identity
    from app.models import PortIdentity
    n = _prov(session)["node_id"]
    a = _seed_device(session, mac=MAC)
    d = _seed_device(session, mac="72:da:a2:5a:82:72", name="HAPS")
    d.ip, d.adb_port = "172.16.10.74", 16555
    b = _make_binding(session, n, shell_mac=MAC)
    b.com_name, b.bound_device_id = "COM30", a.device_id
    session.add(PortIdentity(node_id=n, com="COM30", usb="bridge"))
    session.commit()
    item, = association.options(session, d.device_id)["items"]
    assert "不一致" in item["reason"]
    expected = dict(expected_device_id=a.device_id, expected_usb="bridge", expected_com="COM30")
    with pytest.raises(DomainError):
        wirelog.bind_port(session, n, 1, d.device_id)
    with pytest.raises(DomainError):
        wirelog.bind_port(session, n, 1, d.device_id, confirm=True, expected={**expected, "expected_usb": "other"})
    assert b.bound_device_id == a.device_id
    with pytest.raises(DomainError):
        wirelog.bind_port(session, n, 1, d.device_id, confirm=True, expected=expected)
    wirelog.force_bind(session, n, dict(slot=1, device_id=d.device_id, confirm=True, force=True,
        expected_owner_type="physical", expected_owner_device_id=a.device_id,
        expected_revision=item["revision"], reason="现场核实"), "admin")
    assert b.bound_device_id == d.device_id and b.auto_device_id is None
    assert (d.display_name, d.ip, d.adb_port, d.mac) == ("HAPS", "172.16.10.74", 16555, "72:da:a2:5a:82:72")
    d.locked = True
    session.commit()
    with pytest.raises(DomainError):
        wirelog.bind_port(session, n, 1, d.device_id, confirm=True, unbind=True)
    d.locked = False
    session.commit()
    wirelog.bind_port(session, n, 1, d.device_id, confirm=True, unbind=True)
    assert not b.bound_device_id
    assert port_identity.observe(session, b, {"usb_serial":"bridge", "identity_state":"fresh"})
    assert not association.matches(session, None, "0123456789")
