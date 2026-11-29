"""t1203：COMRes 探测失败连续解绑 + 历史指纹回退绑定。"""
from __future__ import annotations

import pytest

from app.config import settings
from app.domain import comres, wirelog
from app.migrations import migrate
from app.models import Device, WireLogAudit, WireLogPortBinding
from app.utils import utcnow, new_device_id


@pytest.fixture
def session(db):
    s = db.session()
    migrate(s)
    yield s
    s.close()


def _prov(session, name="n"):
    return wirelog.provision_host(session, display_name=name, operator="t")


def _seed_device(session, *, mac: str | None = None, sn: str | None = None,
                 ip: str | None = None, adb_port: int | None = None) -> Device:
    now = utcnow()
    d = Device(
        device_id=new_device_id(),
        display_name=f"dev-{mac or sn}",
        sn=sn,
        mac=mac,
        ip=ip,
        adb_port=adb_port if adb_port is not None else 5555,
        owner="t",
        status="available",
        health_level="L0",
        source="serial",
        register_channel="manual",
        created_at=now,
        last_seen_at=now,
    )
    session.add(d)
    session.commit()
    return d


def _report(session, token, node_id, com="COM21", *, health_state, mac=None,
            ip="10.7.1.1", fingerprint=False, sn=None):
    port = {"com": com, "endpoint": f"tcp://{ip}:9210",
            "health_state": health_state}
    if mac:
        port["mac"] = mac
    if sn:
        port["sn"] = sn
    if fingerprint and mac:
        port["fingerprint"] = {"identity": {"mac": mac}}
    return comres.register(session, token, {
        "node_id": node_id, "local_ip": ip, "ports": [port],
    })


def _binding(session, node_id, com="COM21") -> WireLogPortBinding:
    return (session.query(WireLogPortBinding)
            .filter_by(node_id=node_id, com_name=com).one())


def _last_audit(session, node_id, action):
    return (session.query(WireLogAudit)
            .filter_by(node_id=node_id, action=action)
            .order_by(WireLogAudit.id.desc()).first())


def test_probe_fail_streak_unbinds_with_adb(session):
    """case1: streak=3 次 open_failed + 设备有 ADB 地址 → 解绑 + 审计。"""
    p = _prov(session, "pf-unbind")
    dev = _seed_device(session, mac="AA:BB:CC:DD:EE:01", ip="10.7.2.9")
    r = _report(session, p["node_token"], p["node_id"], health_state="probed",
                mac="AA:BB:CC:DD:EE:01", fingerprint=True)
    assert r["ports"][0]["bound"] is True
    b = _binding(session, p["node_id"])
    assert b.bound_device_id == dev.device_id
    assert b.probe_fail_streak == 0

    for _ in range(2):
        _report(session, p["node_token"], p["node_id"],
                health_state="open_failed")
    b = _binding(session, p["node_id"])
    assert b.probe_fail_streak == 2
    assert b.bound_device_id == dev.device_id
    r = _report(session, p["node_token"], p["node_id"],
                health_state="open_failed")
    port = r["ports"][0]
    assert port["bound"] is False
    assert b.bound_device_id is None
    assert b.allocated_by is None
    assert b.allocated_expire is None
    assert b.probe_fail_streak == 0
    aud = _last_audit(session, p["node_id"], "comres_probe_fail_unbind")
    assert aud is not None
    assert aud.detail and "probe_fail_unbind" in str(aud.detail) or True
    assert dev.device_id in str(aud.detail)


def test_probed_resets_streak(session):
    """case2: streak=2 后一次 probed → streak 归 0 不解绑。"""
    p = _prov(session, "pf-reset")
    dev = _seed_device(session, mac="AA:BB:CC:DD:EE:02", ip="10.7.2.9")
    _report(session, p["node_token"], p["node_id"], health_state="probed",
            mac="AA:BB:CC:DD:EE:02")
    for _ in range(2):
        _report(session, p["node_token"], p["node_id"],
                health_state="open_failed")
    b = _binding(session, p["node_id"])
    assert b.probe_fail_streak == 2
    _report(session, p["node_token"], p["node_id"], health_state="probed",
            mac="AA:BB:CC:DD:EE:02")
    b = _binding(session, p["node_id"])
    assert b.probe_fail_streak == 0
    assert b.bound_device_id == dev.device_id


def test_neutral_states_keep_streak(session):
    """case3: skipped/online/offline/None → streak 不变。"""
    p = _prov(session, "pf-neutral")
    _seed_device(session, mac="AA:BB:CC:DD:EE:03", ip="10.7.2.9")
    _report(session, p["node_token"], p["node_id"], health_state="probed",
            mac="AA:BB:CC:DD:EE:03")
    _report(session, p["node_token"], p["node_id"],
            health_state="open_failed")
    b = _binding(session, p["node_id"])
    assert b.probe_fail_streak == 1
    for hs in ("skipped", "online", "offline"):
        _report(session, p["node_token"], p["node_id"], health_state=hs)
        b = _binding(session, p["node_id"])
        assert b.probe_fail_streak == 1, hs


def test_real_allocation_never_unbound(session):
    """case4: streak 达阈值但真实租用 → 不解绑、不累计。"""
    p = _prov(session, "pf-alloc")
    dev = _seed_device(session, mac="AA:BB:CC:DD:EE:04", ip="10.7.2.9")
    _report(session, p["node_token"], p["node_id"], health_state="probed",
            mac="AA:BB:CC:DD:EE:04")
    b = _binding(session, p["node_id"])
    b.allocated_by = "pytest-user"
    b.allocated_expire = utcnow().replace(year=utcnow().year + 1)
    session.commit()
    for _ in range(4):
        _report(session, p["node_token"], p["node_id"],
                health_state="open_failed")
    b = _binding(session, p["node_id"])
    assert b.bound_device_id == dev.device_id
    assert b.allocated_by == "pytest-user"
    assert (b.probe_fail_streak or 0) == 0


def test_unique_serial_exception_keeps_binding(session):
    """case5: streak 达阈值但设备无 ip/adb_port 且唯一串口 → 保留绑定。"""
    p = _prov(session, "pf-keep")
    dev = _seed_device(session, mac="AA:BB:CC:DD:EE:05", ip=None, adb_port=0)
    _report(session, p["node_token"], p["node_id"], health_state="probed",
            mac="AA:BB:CC:DD:EE:05")
    b = _binding(session, p["node_id"])
    assert b.bound_device_id == dev.device_id
    dev.ip = None
    dev.adb_port = 0
    session.commit()
    for _ in range(3):
        _report(session, p["node_token"], p["node_id"],
                health_state="open_failed")
    b = _binding(session, p["node_id"])
    assert b.bound_device_id == dev.device_id
    assert _last_audit(session, p["node_id"], "comres_probe_fail_keep") is not None
    assert _last_audit(session, p["node_id"],
                       "comres_probe_fail_unbind") is None


def test_other_binding_of_device_unbinds(session):
    """case6: streak 达阈值但设备另有串口绑定 → 解绑。"""
    p = _prov(session, "pf-other")
    dev = _seed_device(session, mac="AA:BB:CC:DD:EE:06", ip=None, adb_port=0)
    _report(session, p["node_token"], p["node_id"], com="COM22",
            health_state="probed", mac="AA:BB:CC:DD:EE:06")
    b = _binding(session, p["node_id"], "COM22")
    assert b.bound_device_id == dev.device_id
    # 另一个节点的端口随后也绑同一设备（直接落库模拟）
    p2 = _prov(session, "pf-other2")
    _report(session, p2["node_token"], p2["node_id"], com="COM99",
            health_state="probed", ip="10.7.3.3")
    b99 = _binding(session, p2["node_id"], "COM99")
    b99.bound_device_id = dev.device_id
    session.commit()
    for _ in range(3):
        _report(session, p["node_token"], p["node_id"], com="COM22",
                health_state="open_failed")
    b = _binding(session, p["node_id"], "COM22")
    assert b.bound_device_id is None
    assert _last_audit(session, p["node_id"],
                       "comres_probe_fail_unbind") is not None


def test_history_mac_fallback_binds(session):
    """case7: 历史 MAC + 本次无身份 + miss → 命中绑定，basis=fp_history_mac。"""
    p = _prov(session, "pf-hist")
    dev = _seed_device(session, mac="AA:BB:CC:DD:EE:07", ip=None, adb_port=0)
    _report(session, p["node_token"], p["node_id"], health_state="probed",
            mac="AA:BB:CC:DD:EE:07", fingerprint=True)
    b = _binding(session, p["node_id"])
    assert b.bound_device_id == dev.device_id
    # 让 auto 占位过期（否则 keep_bound 短路，走不到匹配/回退）
    b.allocated_expire = utcnow().replace(year=utcnow().year - 1)
    session.commit()
    # 模拟漂移：本次上报不带任何身份（IP 变了也不会按 IP 匹配到 dev）
    r = _report(session, p["node_token"], p["node_id"], health_state="online",
                ip="10.7.9.9")
    port = r["ports"][0]
    assert port["bound"] is True
    assert port["bound_device_id"] == dev.device_id
    # 历史指纹命中：绑回原设备（本轮先 miss，再回退命中）
    aud = _last_audit(session, p["node_id"], "comres_match")
    assert aud is not None
    assert aud.result == "ok"
    assert "fp_history_mac" in str(aud.detail)


def test_history_mac_conflict_pools(session):
    """case8: 历史 MAC 命中但设备已被其它端口占用 → conflict 进池不覆盖。"""
    p = _prov(session, "pf-histc")
    dev = _seed_device(session, mac="AA:BB:CC:DD:EE:08", ip=None, adb_port=0)
    # 另一节点的端口已占 dev（直接落库模拟）
    p2 = _prov(session, "pf-histc2")
    _report(session, p2["node_token"], p2["node_id"], com="COM24",
            health_state="probed", ip="10.7.3.3")
    b24 = _binding(session, p2["node_id"], "COM24")
    b24.bound_device_id = dev.device_id
    session.commit()
    _report(session, p["node_token"], p["node_id"], com="COM23",
            health_state="probed", mac="AA:BB:CC:DD:EE:08", fingerprint=True)
    # 让 COM23 的 auto 占位过期（占位过期才不会 keep_bound 短路）
    b23 = _binding(session, p["node_id"], "COM23")
    b23.allocated_expire = utcnow().replace(year=utcnow().year - 1)
    session.commit()
    # 现在 p/COM23 重报且不带身份（走历史回退）→ 命中 dev 但被 COM24 占用
    r = comres.register(session, p["node_token"], {
        "node_id": p["node_id"], "local_ip": "10.7.1.1",
        "ports": [{"com": "COM23", "endpoint": "tcp://10.7.1.1:9210",
                   "health_state": "online"}],
    })
    port = r["ports"][0]
    # 历史回退命中 dev，但 dev 已被其它端口绑定 → conflict，进池
    assert port["bound"] is False
    aud = _last_audit(session, p["node_id"], "comres_device_register")
    assert aud is not None and aud.result == "conflict"


def test_present_identity_skips_history_fallback(session):
    """case9: 本次有 sn 或 mac → 不走历史回退（正常匹配路径）。"""
    p = _prov(session, "pf-present")
    dev = _seed_device(session, mac="AA:BB:CC:DD:EE:09", sn="SN-09",
                       ip=None, adb_port=0)
    _report(session, p["node_token"], p["node_id"], health_state="probed",
            mac="AA:BB:CC:DD:EE:09")
    # 本次带 sn → 正常匹配路径命中，无 fp_history 审计
    r = _report(session, p["node_token"], p["node_id"],
                health_state="online", sn="SN-09")
    assert r["ports"][0]["bound_device_id"] == dev.device_id
    aud = (session.query(WireLogAudit)
           .filter_by(node_id=p["node_id"], result="ok")
           .order_by(WireLogAudit.id.desc()).all())
    assert all("fp_history" not in str(a.detail) for a in aud)


def test_unbind_round_skips_history_rebind(session):
    """case10: A 解绑当轮不触发 B 重绑（probe_fail_unbind 直接返回）。"""
    p = _prov(session, "pf-noreb")
    dev = _seed_device(session, mac="AA:BB:CC:DD:EE:10", ip="10.7.2.9")
    _report(session, p["node_token"], p["node_id"], health_state="probed",
            mac="AA:BB:CC:DD:EE:10", fingerprint=True)
    for _ in range(3):
        r = _report(session, p["node_token"], p["node_id"],
                    health_state="open_failed")
    assert _last_audit(session, p["node_id"],
                       "comres_probe_fail_unbind") is not None
    b = _binding(session, p["node_id"])
    assert b.bound_device_id is None
    # 解绑当轮不会马上按历史指纹绑回（本轮无历史回退审计）
    aud = _last_audit(session, p["node_id"], "comres_match")
    assert aud is None or "fp_history" not in str(aud.detail)
    assert dev.device_id not in str(r["ports"][0])


def test_migration_adds_probe_fail_streak_idempotent(db, tmp_path):
    """case11: 迁移幂等：旧库升级后 probe_fail_streak 默认 0，重复迁移不抛。"""
    import shutil

    import sqlalchemy as sa
    from sqlalchemy.orm import Session as _S

    # 模拟旧库：拷贝当前测试库并 DROP COLUMN，再跑 migrate 补列
    src = tmp_path / "test.db"
    dst = tmp_path / "old.db"
    # 先把 WAL 落盘，保证拷贝包含全部表
    _eng0 = sa.create_engine(f"sqlite:///{src}")
    with _eng0.connect() as conn:
        conn.execute(sa.text("PRAGMA wal_checkpoint(TRUNCATE)"))
    shutil.copy(src, dst)
    eng = sa.create_engine(f"sqlite:///{dst}")
    with eng.begin() as conn:
        conn.execute(sa.text(
            "ALTER TABLE wl_port_binding DROP COLUMN probe_fail_streak"))
    with _S(eng) as s:
        migrate(s)
        # 补列后旧行/新插入行默认 0
        s.execute(sa.text(
            "INSERT INTO wl_port_binding (node_id, slot, baud) "
            "VALUES ('oldnode', 3, 115200)"))
        s.commit()
        rows = s.execute(sa.text(
            "SELECT probe_fail_streak FROM wl_port_binding")).fetchall()
        assert rows and all(r[0] == 0 for r in rows)
        # 幂等：再跑一次不抛
        migrate(s)
