"""1.2.10：os_kind 机型回填脚本（dry-run / apply / 不覆盖 manual）。"""
from __future__ import annotations

from app.models import Device, ProductType
from app.utils import utcnow
from scripts.backfill_os_kind import run_backfill


def _ensure_pt(session, code: str) -> None:
    if session.get(ProductType, code) is None:
        session.add(
            ProductType(
                type_code=code,
                display_name=code,
                has_screen=False,
                has_led=False,
                serial_count=0,
                adb_port=5555,
                enabled=True,
                created_at=utcnow(),
            )
        )
        session.commit()


def _add_device(session, device_id: str, model_class: str, **kwargs) -> Device:
    d = Device(
        device_id=device_id,
        display_name=device_id,
        model_class=model_class,
        owner="tester@corp.com",
        status="available",
        health_level="L3",
        created_at=utcnow(),
        **kwargs,
    )
    session.add(d)
    session.commit()
    return d


def test_backfill_dry_run_and_apply(db):
    s = db.session()
    try:
        for code in ("framex", "安卓平板_Q312", "Android-phone", "liteIPC", "mystery_board"):
            _ensure_pt(s, code)

        _add_device(s, "dev-xos-1", "framex")
        _add_device(s, "dev-and-1", "安卓平板_Q312")
        _add_device(s, "dev-and-2", "Android-phone")
        _add_device(s, "dev-xos-2", "liteIPC")
        _add_device(
            s, "dev-manual-1", "framex",
            os_kind="nuttx", os_kind_source="manual", probe_confidence=100,
        )

        plan = run_backfill(s, apply=False)
        # dry-run 不改库
        assert s.get(Device, "dev-xos-1").os_kind is None
        assert s.get(Device, "dev-manual-1").os_kind == "nuttx"
        assert plan["skipped_manual"] == 1

        plan2 = run_backfill(s, apply=True)
        s.expire_all()

        assert s.get(Device, "dev-xos-1").os_kind == "linux_xos"
        assert s.get(Device, "dev-xos-1").os_kind_source == "product_type"
        assert s.get(Device, "dev-xos-1").probe_confidence == 50
        assert s.get(Device, "dev-and-1").os_kind == "android"
        assert s.get(Device, "dev-and-2").os_kind == "android"
        assert s.get(Device, "dev-xos-2").os_kind == "linux_xos"
        # manual 不被覆盖
        assert s.get(Device, "dev-manual-1").os_kind == "nuttx"
        assert s.get(Device, "dev-manual-1").os_kind_source == "manual"

        # 机型表已写
        assert s.get(ProductType, "framex").os_kind == "linux_xos"
        assert s.get(ProductType, "安卓平板_Q312").os_kind == "android"

        counts = plan2.get("family_counts_after") or {}
        assert counts.get("linux_xos", 0) == 2
        assert counts.get("android", 0) == 2
        assert counts.get("nuttx", 0) == 1
    finally:
        s.close()


def test_backfill_skips_probe_source(db):
    s = db.session()
    try:
        _ensure_pt(s, "framex")
        _add_device(
            s, "dev-probe-1", "framex",
            os_kind="android", os_kind_source="probe", probe_confidence=95,
        )
        run_backfill(s, apply=True)
        s.expire_all()
        d = s.get(Device, "dev-probe-1")
        assert d.os_kind == "android"
        assert d.os_kind_source == "probe"
    finally:
        s.close()


def test_backfill_bmglass_nuttx_manual(db):
    """bmglass → nuttx，os_kind_source=manual；QMF1 开发板保持 unknown。"""
    s = db.session()
    try:
        for code in ("bmglass", "QMF1开发板", "QMF1开发板8GB", "QMA1开发板"):
            _ensure_pt(s, code)

        _add_device(s, "dev-bmg-1", "bmglass")
        _add_device(s, "dev-qmf1", "QMF1开发板")
        _add_device(s, "dev-qmf1-8g", "QMF1开发板8GB")
        _add_device(s, "dev-qma1", "QMA1开发板")

        run_backfill(s, apply=True)
        s.expire_all()

        bmg = s.get(Device, "dev-bmg-1")
        assert bmg.os_kind == "nuttx"
        assert bmg.os_kind_source == "manual"
        assert bmg.probe_confidence == 50

        assert s.get(ProductType, "bmglass").os_kind == "nuttx"

        assert s.get(Device, "dev-qmf1").os_kind == "unknown"
        assert s.get(Device, "dev-qmf1-8g").os_kind == "unknown"

        qma1 = s.get(Device, "dev-qma1")
        assert qma1.os_kind == "linux"
        assert qma1.os_kind_source == "product_type"
    finally:
        s.close()


def test_firmware_identity_backfill_dry_run_apply_and_manual(db):
    """1.2.11：identity 回填 dry-run 不写库、apply 计数正确、manual 不被覆盖 os_kind。"""
    import json

    from scripts.backfill_firmware_identity import run_backfill as run_fw

    s = db.session()
    try:
        _ensure_pt(s, "framex")
        _ensure_pt(s, "nxf7e")
        eng = json.dumps(
            {
                "build_info": {
                    "project": "framex",
                    "platform": "qm10xd",
                    "gz_filename": "project_framex_defconfig",
                    "config_sha256": "49dd3bc055cbea188cbecd06cff9017d2ee904eb22536089f3637f373e6830ec",
                    "project_git": "a649d61",
                    "built_at": "2026-12-11T06:24:17Z",
                    "host": "web01",
                }
            },
            ensure_ascii=False,
        )
        _add_device(s, "dev-fx-1", "framex", eng_config=eng, project_name="framex")
        _add_device(
            s, "dev-manual-fx", "framex",
            eng_config=eng, project_name="framex",
            os_kind="nuttx", os_kind_source="manual", probe_confidence=100,
        )
        _add_device(s, "dev-nx-1", "nxf7e", project_name="nxf7e")

        plan = run_fw(s, apply=False)
        assert s.get(Device, "dev-fx-1").fw_family_key is None
        assert plan["would_write"] >= 1

        plan2 = run_fw(s, apply=True)
        s.expire_all()
        fx = s.get(Device, "dev-fx-1")
        assert fx.fw_family_key
        assert fx.fw_family_label and "framex" in fx.fw_family_label
        assert fx.os_kind == "linux_xos"

        man = s.get(Device, "dev-manual-fx")
        assert man.os_kind == "nuttx"
        assert man.os_kind_source == "manual"
        # family 仍可补
        assert man.fw_family_key

        assert plan2.get("family_counts_after")
    finally:
        s.close()


def test_seed_os_version_from_firmware_version(db):
    """1.2.13：firmware_version 有值 → 播种 os_version + probe_evidence seed。"""
    import json

    from scripts.backfill_firmware_identity import run_backfill as run_fw

    s = db.session()
    try:
        _ensure_pt(s, "framex")
        eng = json.dumps(
            {
                "build_info": {
                    "project": "framex",
                    "platform": "qm10xd",
                    "gz_filename": "project_framex_defconfig",
                    "config_sha256": "49dd3bc055cbea188cbecd06cff9017d2ee904eb22536089f3637f373e6830ec",
                    "project_git": "a649d61",
                    "built_at": "2026-12-11T06:24:17Z",
                    "host": "web01",
                }
            },
            ensure_ascii=False,
        )
        _add_device(
            s, "dev-seed-fwv", "framex",
            eng_config=eng, project_name="framex",
            firmware_version="V1.00.01.125",
        )
        plan = run_fw(s, apply=False)
        assert s.get(Device, "dev-seed-fwv").os_version is None
        assert plan["seeded_os_version"] >= 1

        run_fw(s, apply=True)
        s.expire_all()
        d = s.get(Device, "dev-seed-fwv")
        assert d.os_version == "V1.00.01.125"
        assert d.probe_confidence == 60
        # os_kind_source 由 family 回填写 product_type，但播种本身不改已有 source
        ev = json.loads(d.probe_evidence or "[]")
        seed_rows = [e for e in ev if isinstance(e, dict) and e.get("rule") == "seed"]
        assert seed_rows, ev
        assert seed_rows[-1].get("source") == "firmware_version"
        assert "V1.00.01.125" in (seed_rows[-1].get("snippet") or "")
        # 能匹配默认 version_pattern → 归一化写回 firmware_version
        assert d.firmware_version == "1.0.1.125"
    finally:
        s.close()


def test_seed_os_version_from_android_fingerprint(db):
    """1.2.13：仅 Android fingerprint → os_version=release、fw_build_id=incremental。"""
    import json

    from scripts.backfill_firmware_identity import run_backfill as run_fw

    s = db.session()
    try:
        _ensure_pt(s, "安卓平板_Q312")
        fp = "rockchip/q312/q312:15/BP1A.250305.001/6:userdebug/test-keys"
        _add_device(
            s, "dev-seed-fp", "安卓平板_Q312",
            build_fingerprint=fp,
            os_kind="android",
            os_kind_source="product_type",
        )
        run_fw(s, apply=True)
        s.expire_all()
        d = s.get(Device, "dev-seed-fp")
        assert d.os_version == "15"
        assert d.fw_build_id == "6"
        assert d.probe_confidence == 60
        assert d.os_kind_source == "product_type"  # 播种不改 source
        ev = json.loads(d.probe_evidence or "[]")
        seed_rows = [e for e in ev if isinstance(e, dict) and e.get("rule") == "seed"]
        assert seed_rows and seed_rows[-1].get("source") == "build_fingerprint"
    finally:
        s.close()


def test_seed_no_version_evidence_counted(db):
    """1.2.13：firmware_version 与 build_fingerprint 皆空 → os_version 仍空，计入无版本证据。"""
    import json

    from scripts.backfill_firmware_identity import run_backfill as run_fw

    s = db.session()
    try:
        _ensure_pt(s, "framex")
        eng = json.dumps(
            {
                "build_info": {
                    "project": "framex",
                    "platform": "qm10xd",
                    "gz_filename": "project_framex_defconfig",
                    "config_sha256": "49dd3bc055cbea188cbecd06cff9017d2ee904eb22536089f3637f373e6830ec",
                    "project_git": "a649d61",
                    "built_at": "2026-12-11T06:24:17Z",
                    "host": "web01",
                }
            },
            ensure_ascii=False,
        )
        _add_device(s, "dev-seed-empty", "framex", eng_config=eng, project_name="framex")
        plan = run_fw(s, apply=True)
        s.expire_all()
        d = s.get(Device, "dev-seed-empty")
        assert d.os_version is None or d.os_version == ""
        assert plan["no_version_evidence"] >= 1
        # 无 seed evidence
        if d.probe_evidence:
            ev = json.loads(d.probe_evidence)
            assert not any(isinstance(e, dict) and e.get("rule") == "seed" for e in ev)
    finally:
        s.close()


def test_seed_non_android_fingerprint_only_fw_build_id(db):
    """1.2.13：非 Android 指纹只写 fw_build_id，不猜 os_version。"""
    from scripts.backfill_firmware_identity import run_backfill as run_fw

    s = db.session()
    try:
        _ensure_pt(s, "framex")
        _add_device(
            s, "dev-seed-nfp", "framex",
            project_name="framex",
            build_fingerprint="V1.00.00.888",
        )
        run_fw(s, apply=True)
        s.expire_all()
        d = s.get(Device, "dev-seed-nfp")
        assert not (d.os_version or "").strip()
        assert d.fw_build_id == "V1.00.00.888"
        assert d.probe_confidence == 60
    finally:
        s.close()

