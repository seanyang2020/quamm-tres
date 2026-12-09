"""心跳/续约一致性：renew 刷新 last_heartbeat_at；apply/health 心跳块字段。"""
from __future__ import annotations

from datetime import timedelta

from app.constants import LeaseState
from app.domain import leasing
from app.mcp.server import res_apply, res_health, res_renew
from app.models import Lease
from app.runtime_config import set_runtime_value
from app.utils import utcnow

from tests.conftest import register_device
from tests.mock_device import MockDevice


def test_renew_refreshes_last_heartbeat_and_extends_expiry(db):
    """a) renew 后 last_heartbeat_at 前进且 expires_at 延长。"""
    dev = MockDevice(model="QM102V").start()
    try:
        reg = register_device(db, "user01@corp.com", dev, "302-HB-01", "owner@corp.com")
        r = db.call(
            "user01@corp.com",
            res_apply,
            target=reg["device_id"],
            purpose="hb-renew",
            expected_minutes=40,
        )
        assert r["state"] == "GRANTED", r
        lease_id = r["lease"]["lease_id"]
        before_exp = r["lease"]["expires_at"]

        s = db.session()
        try:
            lease = s.get(Lease, lease_id)
            # 模拟时间流逝：心跳时间变旧
            lease.last_heartbeat_at = utcnow() - timedelta(minutes=30)
            s.commit()
            old_hb = lease.last_heartbeat_at
        finally:
            s.close()

        rr = db.call("user01@corp.com", res_renew, lease_id=lease_id, extra_minutes=30)
        assert not rr.get("error"), rr
        assert rr["expires_at"] > before_exp

        s = db.session()
        try:
            lease = s.get(Lease, lease_id)
            assert lease.last_heartbeat_at is not None
            assert lease.last_heartbeat_at > old_hb
            assert lease.expires_at.isoformat() == rr["expires_at"]
        finally:
            s.close()
    finally:
        dev.stop()


def test_renew_only_survives_heartbeat_scan(db):
    """b) 只 renew、不 heartbeat：先把 last_heartbeat 改旧，renew 一次后再 scan，不被回收。"""
    dev = MockDevice(model="QM102V").start()
    try:
        s = db.session()
        try:
            set_runtime_value(s, "heartbeat_required", True)
            set_runtime_value(s, "heartbeat_interval_minutes", 75)
            set_runtime_value(s, "heartbeat_miss_grace_minutes", 10)
        finally:
            s.close()

        reg = register_device(db, "user01@corp.com", dev, "302-HB-02", "owner@corp.com")
        r = db.call(
            "user01@corp.com",
            res_apply,
            target=reg["device_id"],
            purpose="hb-scan",
            expected_minutes=40,
        )
        assert r["state"] == "GRANTED", r
        lease_id = r["lease"]["lease_id"]

        # 模拟 interval+grace 已过、本应被 heartbeat_scan 回收
        s = db.session()
        try:
            lease = s.get(Lease, lease_id)
            lease.last_heartbeat_at = utcnow() - timedelta(minutes=100)
            s.commit()
        finally:
            s.close()

        # 只 renew（不调 heartbeat）应刷新 last_heartbeat_at
        rr = db.call("user01@corp.com", res_renew, lease_id=lease_id, extra_minutes=30)
        assert not rr.get("error"), rr

        s = db.session()
        try:
            n = leasing.heartbeat_scan(s)
            assert n == 0
            lease = s.get(Lease, lease_id)
            assert lease.state in LeaseState.ACTIVE
        finally:
            s.close()
    finally:
        dev.stop()


def test_res_health_heartbeat_block_fields(db):
    """c) res_health 的 heartbeat 块含 tool/how_to/effective_deadline_rule/ttl_minutes。"""
    out = db.call("user01@corp.com", res_health)
    assert not out.get("error"), out
    hb = out["heartbeat"]
    assert hb["tool"] == "res_heartbeat"
    assert "how_to" in hb and "res_renew" in hb["how_to"]
    assert hb["effective_deadline_rule"] == (
        "min(ttl_minutes, heartbeat_interval_minutes + heartbeat_miss_grace_minutes)"
    )
    assert isinstance(hb["ttl_minutes"], int) and hb["ttl_minutes"] > 0
    assert hb["next_heartbeat_by"] is None  # 无租约


def test_apply_heartbeat_block_new_fields(db):
    """d) apply 响应 heartbeat 块含新字段。"""
    dev = MockDevice(model="QM102V").start()
    try:
        reg = register_device(db, "user01@corp.com", dev, "302-HB-03", "owner@corp.com")
        r = db.call(
            "user01@corp.com",
            res_apply,
            target=reg["device_id"],
            purpose="hb-apply",
            expected_minutes=40,
        )
        assert r["state"] == "GRANTED", r
        hb = r["heartbeat"]
        assert hb["tool"] == "res_heartbeat"
        assert "effective_deadline_rule" in hb
        assert hb["effective_deadline_rule"] == (
            "min(ttl_minutes, heartbeat_interval_minutes + heartbeat_miss_grace_minutes)"
        )
        assert isinstance(hb["ttl_minutes"], int) and hb["ttl_minutes"] > 0
        assert "min(TTL" in hb["how_to"] or "min(TTL," in hb["how_to"]
        assert "res_renew" in hb["how_to"]
        assert hb.get("next_heartbeat_by")
    finally:
        dev.stop()
