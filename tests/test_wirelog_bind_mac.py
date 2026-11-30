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
