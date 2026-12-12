"""TRES 1.2.14：配置列按 os_kind 分派 + 探测合并固件识别。"""
from __future__ import annotations

import json
from datetime import datetime

from app.constants import DeviceStatus, HealthLevel
from app.domain import consistency
from app.domain.probe import ProbeResult
from app.models import Device, ProductType


def _ensure_pt(session, code="QM102V"):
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


def _mk_device(session, *, device_id, os_kind=None, eng_config=None, build_config=None,
               health="L3", fw_family_key=None, **extra):
    kwargs = dict(
        device_id=device_id,
        display_name=device_id,
        model_class=extra.pop("model_class", None),
        owner="owner@corp.com",
        status=DeviceStatus.AVAILABLE,
        health_level=health,
        ip=extra.pop("ip", "10.10.0.50"),
        adb_port=5555,
        source="real",
        os_kind=os_kind,
        eng_config=json.dumps(eng_config) if isinstance(eng_config, dict) else eng_config,
        build_config=json.dumps(build_config) if isinstance(build_config, dict) else build_config,
        fw_family_key=fw_family_key,
        created_at=datetime(2026, 1, 1),
        **extra,
    )
    d = Device(**kwargs)
    session.add(d)
    return d


# ---- check_device 按 os_kind 分派 ----


def test_android_with_build_config_fingerprinted_vendor_release(db):
    s = db.session()
    d = _mk_device(
        s,
        device_id="dev_and_user",
        os_kind="android",
        fw_family_key="abcdef0123456789deadbeef",
        build_config={
            "brand": "OSCAL",
            "device": "Pad_70_WiFi",
            "platform": "rk3562",
            "build_type": "user",
            "build_tags": "release-keys",
            "build_id": "UQ1A.240105.002",
        },
    )
    s.commit()
    c = consistency.check_device(s, d)
    assert c["state"] == "fingerprinted"
    assert c["config_applicable"] is True
    assert c["config_source"] == "getprop"
    assert c["verdict"] == "vendor_release"
    assert c["defconfig_short"] == "Pad_70_WiFi"
    assert c["sha8"] == "abcdef01"
    s.close()


def test_android_userdebug_eng_build(db):
    s = db.session()
    d = _mk_device(
        s,
        device_id="dev_and_ud",
        os_kind="android",
        fw_family_key="1122334455667788",
        build_config={
            "brand": "OSCAL",
            "device": "Pad_70_WiFi",
            "platform": "rk3562",
            "build_type": "userdebug",
            "build_tags": "test-keys",
            "build_id": "UP1A.231105.003",
        },
    )
    s.commit()
    c = consistency.check_device(s, d)
    assert c["state"] == "fingerprinted"
    assert c["verdict"] == "eng_build"
    assert c["config_source"] == "getprop"
    s.close()


def test_android_user_without_tags_is_vendor_release(db):
    s = db.session()
    d = _mk_device(
        s,
        device_id="dev_and_user_notags",
        os_kind="android",
        build_config={
            "brand": "A",
            "device": "B",
            "platform": "rk3562",
            "build_type": "user",
        },
    )
    s.commit()
    c = consistency.check_device(s, d)
    assert c["verdict"] == "vendor_release"
    s.close()


def test_android_without_build_config_unknown(db):
    s = db.session()
    d = _mk_device(s, device_id="dev_and_empty", os_kind="android", health="L3")
    s.commit()
    c = consistency.check_device(s, d)
    assert c["state"] == "unknown"
    assert c["config_applicable"] is True
    assert c["config_source"] == "none"
    assert c["verdict"] == "unknown"
    assert c["defconfig_short"] is None
    # 不再误判为 legacy（老固件）
    assert c["state"] != "legacy"
    s.close()


def test_android_placeholder_build_config_unknown_uncaptured(db):
    """1.2.14.1：仅 brand/device 的占位 build_config → unknown/未采集。"""
    s = db.session()
    d = _mk_device(
        s,
        device_id="dev_and_ph",
        os_kind="android",
        build_config={
            "brand": "android",
            "device": "安卓平板_Q312",
            "platform": None,
            "build_type": None,
            "build_id": None,
        },
    )
    s.commit()
    c = consistency.check_device(s, d)
    assert c["state"] == "unknown"
    assert c["config_applicable"] is True
    assert c["config_source"] == "none"
    assert c["verdict"] == "unknown"
    assert c["defconfig_short"] is None
    s.close()


def test_android_probed_build_config_fingerprinted_vendor_release(db):
    """1.2.14.1：实测 platform + build_type=user → fingerprinted / vendor_release。"""
    s = db.session()
    d = _mk_device(
        s,
        device_id="dev_and_probed_user",
        os_kind="android",
        fw_family_key="feedface01234567",
        build_config={
            "brand": "OSCAL",
            "device": "Pad_70_WiFi",
            "platform": "rk3562",
            "build_type": "user",
            "build_tags": "release-keys",
            "build_id": "UP1A.231105.003.A1",
            "source": "getprop",
        },
    )
    s.commit()
    c = consistency.check_device(s, d)
    assert c["state"] == "fingerprinted"
    assert c["config_source"] == "getprop"
    assert c["verdict"] == "vendor_release"
    assert c["defconfig_short"] == "Pad_70_WiFi"
    s.close()


def test_android_probed_userdebug_test_keys_eng_build(db):
    """1.2.14.1：实测 userdebug + test-keys → eng_build。"""
    s = db.session()
    d = _mk_device(
        s,
        device_id="dev_and_probed_ud",
        os_kind="android",
        fw_family_key="aabbccddeeff0011",
        build_config={
            "brand": "rockchip",
            "device": "q312",
            "platform": "rk3562",
            "build_type": "userdebug",
            "build_tags": "test-keys",
            "build_id": "BP1A.250305.001",
            "source": "getprop",
        },
    )
    s.commit()
    c = consistency.check_device(s, d)
    assert c["state"] == "fingerprinted"
    assert c["verdict"] == "eng_build"
    assert c["config_source"] == "getprop"
    s.close()


def test_apply_probe_to_device_marks_build_config_source_getprop():
    """1.2.14.1：probe 写回 build_config 时补 source=getprop。"""
    from types import SimpleNamespace

    from app.domain.os_probe import apply_probe_to_device

    device = SimpleNamespace(build_config=None, os_kind=None, os_kind_source=None)
    apply_probe_to_device(
        device,
        {
            "os_kind": "android",
            "confidence": 90,
            "build_config": {
                "brand": "OSCAL",
                "device": "Pad_70_WiFi",
                "platform": "rk3562",
                "build_type": "user",
                "build_id": "UP1A.231105.003.A1",
            },
        },
    )
    bc = json.loads(device.build_config)
    assert bc["source"] == "getprop"
    assert bc["platform"] == "rk3562"


def test_backfill_does_not_persist_placeholder_build_config(db):
    """1.2.14.1：backfill 对 Android 占位身份不写 build_config。"""
    from scripts.backfill_firmware_identity import apply_backfill, plan_backfill

    s = db.session()
    try:
        _ensure_pt(s, "安卓平板_Q312")
        _mk_device(
            s,
            device_id="dev_bf_ph",
            os_kind=None,
            model_class="安卓平板_Q312",
            health="L0",
        )
        s.commit()
        plan = plan_backfill(s)
        row = next(r for r in plan["device_plan"] if r["device_id"] == "dev_bf_ph")
        assert row.get("build_config") is None
        apply_backfill(s, plan)
        s.expire_all()
        d = s.get(Device, "dev_bf_ph")
        assert d.build_config is None
        assert d.os_kind == "android"
        assert d.fw_family_label and "待探测" in (d.fw_family_label or "")
    finally:
        s.close()


def test_linux_xos_with_eng_config_fingerprinted(db):
    s = db.session()
    d = _mk_device(
        s,
        device_id="dev_xos_fp",
        os_kind="linux_xos",
        eng_config={
            "build_info": {
                "gz_filename": "project_framex_defconfig",
                "config_sha256": "deadbeefcafebabe01234567",
                "project_git": "v1.2.3",
            }
        },
    )
    s.commit()
    c = consistency.check_device(s, d)
    assert c["state"] == "fingerprinted"
    assert c["config_applicable"] is True
    assert c["config_source"] == "build_info"
    assert c["defconfig_short"] == "framex"
    assert c["sha8"] == "deadbeef"
    s.close()


def test_linux_xos_without_eng_config_legacy(db):
    s = db.session()
    d = _mk_device(s, device_id="dev_xos_legacy", os_kind="linux_xos", health="L3")
    s.commit()
    c = consistency.check_device(s, d)
    assert c["state"] == "legacy"
    assert c["config_applicable"] is True
    assert c["config_source"] == "build_info"
    s.close()


def test_linux_generic_without_eng_config_not_applicable(db):
    s = db.session()
    d = _mk_device(s, device_id="dev_qma1", os_kind="linux", health="L3")
    s.commit()
    c = consistency.check_device(s, d)
    assert c["state"] == "not_applicable"
    assert c["config_applicable"] is False
    assert c["config_source"] == "none"
    s.close()


def test_linux_generic_with_eng_config_fingerprinted(db):
    s = db.session()
    d = _mk_device(
        s,
        device_id="dev_linux_fp",
        os_kind="linux",
        eng_config={"build_info": {"gz_filename": "project_qma1_defconfig",
                                   "config_sha256": "aabbccddeeff0011"}},
    )
    s.commit()
    c = consistency.check_device(s, d)
    assert c["state"] == "fingerprinted"
    assert c["config_source"] == "build_info"
    s.close()


def test_nuttx_not_applicable(db):
    s = db.session()
    d = _mk_device(s, device_id="dev_nuttx", os_kind="nuttx", health="L3")
    s.commit()
    c = consistency.check_device(s, d)
    assert c["state"] == "not_applicable"
    assert c["config_applicable"] is False
    assert c["config_source"] == "none"
    s.close()


def test_unknown_os_kind_unknown_state(db):
    s = db.session()
    d = _mk_device(s, device_id="dev_unk", os_kind="unknown")
    s.commit()
    c = consistency.check_device(s, d)
    assert c["state"] == "unknown"
    assert c["config_source"] == "none"
    s.close()


def test_android_package_verdict_helper():
    assert consistency.android_package_verdict(
        {"build_type": "user", "build_tags": "release-keys"}
    ) == "vendor_release"
    assert consistency.android_package_verdict(
        {"build_type": "userdebug"}
    ) == "eng_build"
    assert consistency.android_package_verdict(
        {"build_type": "user", "build_tags": "test-keys"}
    ) == "eng_build"
    assert consistency.android_package_verdict({}) == "unknown"


# ---- device_probe_registered 合并固件 ----


def test_probe_registered_l3_runs_firmware_probe(db, monkeypatch):
    from app.domain.catalog import device_probe_registered

    s = db.session()
    _ensure_pt(s)
    d = _mk_device(
        s, device_id="dev_merge_l3", os_kind=None, model_class="QM102V", ip="10.10.0.88"
    )
    s.commit()
    s.close()

    def _l3(host, port=5555, timeout=5, source=None, **kwargs):
        return ProbeResult(level=HealthLevel.L3, mac="aa:bb:cc:dd:ee:01")

    called = {"os": 0}

    def _fake_os(session, device):
        called["os"] += 1
        device.os_kind = "android"
        device.os_kind_source = "probe"
        device.os_version = "14"
        device.fw_family_label = "Android·OSCAL-Pad_70_WiFi"
        device.fw_family_key = "abc12345deadbeef"
        device.build_config = json.dumps(
            {
                "brand": "OSCAL",
                "device": "Pad_70_WiFi",
                "platform": "rk3562",
                "build_type": "user",
                "build_tags": "release-keys",
                "build_id": "UQ1A.240105.002",
                "source": "getprop",
            }
        )
        return {
            "os_kind": "android",
            "os_version": "14",
            "fw_family_label": "Android·OSCAL-Pad_70_WiFi",
            "fw_family_key": "abc12345deadbeef",
            "confidence": 95,
            "source": "probe",
            "binding": {"verdict": "ok"},
        }

    monkeypatch.setattr("app.domain.catalog.probe_device", _l3)
    monkeypatch.setattr("app.domain.catalog._run_device_os_probe", _fake_os)

    s = db.session()
    try:
        r = device_probe_registered(
            s, "dev_merge_l3", actor_email="admin@corp.com", is_admin=True
        )
        assert r["level"] == HealthLevel.L3
        assert called["os"] == 1
        assert "firmware" in r
        assert r["firmware"]["os_kind"] == "android"
        assert r["firmware"]["fw_family_label"] == "Android·OSCAL-Pad_70_WiFi"
        assert r["firmware"]["os_version"] == "14"
        assert r["firmware"]["config_state"] == "fingerprinted"
        d2 = s.get(Device, "dev_merge_l3")
        assert d2.os_kind == "android"
        assert d2.fw_family_label == "Android·OSCAL-Pad_70_WiFi"
    finally:
        s.close()


def test_probe_registered_l1_skips_firmware_probe(db, monkeypatch):
    from app.domain.catalog import device_probe_registered

    s = db.session()
    _ensure_pt(s)
    _mk_device(
        s, device_id="dev_merge_l1", os_kind=None, model_class="QM102V",
        ip="10.10.0.89", health="L0",
    )
    s.commit()
    s.close()

    def _l1(host, port=5555, timeout=5, source=None, **kwargs):
        return ProbeResult(level=HealthLevel.L1, error="tcp ok, adb unauthorized")

    called = {"os": 0}

    def _fake_os(session, device):
        called["os"] += 1
        return {"os_kind": "android"}

    monkeypatch.setattr("app.domain.catalog.probe_device", _l1)
    monkeypatch.setattr("app.domain.catalog._run_device_os_probe", _fake_os)

    s = db.session()
    try:
        r = device_probe_registered(
            s, "dev_merge_l1", actor_email="admin@corp.com", is_admin=True
        )
        assert r["level"] == HealthLevel.L1
        assert called["os"] == 0
        assert "firmware" not in r or r.get("firmware") is None
    finally:
        s.close()


def test_device_probe_os_returns_fw_family_label(db, monkeypatch):
    from app.domain import catalog

    s = db.session()
    _ensure_pt(s)
    _mk_device(
        s, device_id="dev_probe_os_ret", os_kind=None, model_class="QM102V",
        ip="10.10.0.90",
    )
    s.commit()
    s.close()

    def _fake_os(session, device):
        device.os_kind = "android"
        device.fw_family_label = "Android·OSCAL-Pad_70_WiFi"
        device.fw_build_key = "buildkey123"
        device.build_config = json.dumps(
            {
                "brand": "OSCAL",
                "device": "Pad_70_WiFi",
                "platform": "rk3562",
                "build_type": "user",
                "build_id": "UQ1A.240105.002",
                "source": "getprop",
            }
        )
        return {
            "os_kind": "android",
            "os_version": "14",
            "fw_family_label": "Android·OSCAL-Pad_70_WiFi",
            "fw_build_key": "buildkey123",
            "fw_family_key": "fkey",
            "confidence": 95,
            "evidence": [],
            "build_config": {
                "brand": "OSCAL",
                "device": "Pad_70_WiFi",
                "platform": "rk3562",
                "build_type": "user",
                "build_id": "UQ1A.240105.002",
            },
        }

    monkeypatch.setattr("app.domain.catalog._run_device_os_probe", _fake_os)

    s = db.session()
    try:
        r = catalog.device_probe_os(
            s, "dev_probe_os_ret", actor_email="admin@corp.com"
        )
        assert r["fw_family_label"] == "Android·OSCAL-Pad_70_WiFi"
        assert r["fw_build_key"] == "buildkey123"
        assert r["config_state"] == "fingerprinted"
    finally:
        s.close()
