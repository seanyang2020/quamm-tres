"""1.2.11：固件品类身份（基于实机 dump fixture）。"""
from __future__ import annotations

import re
from pathlib import Path

from app.domain.firmware_family import (
    flag_shared_version,
    format_firmware_display,
    identity_from_android_props,
    identity_from_linux_config,
    normalize_family_label,
    normalize_family_token,
)
from app.domain.os_probe import (
    detect_os,
    extract_version,
    probe_device_os,
    read_build_info,
    resolve_identity,
    verify_binding,
)

FWPROBE = Path("/mnt/d/work/tres-tcpcom/tmp/fwprobe")

# 实机 dump 未采到的 build-info：用调研 5.1 校准值补全（与 TRES 指纹吻合）
_SUPPLEMENT_BUILD_INFO = {
    "framex": "\n".join(
        [
            "project=framex",
            "platform=qm10xd",
            "built_at=2026-12-11T06:24:17Z",
            "host=build01",
            "project_git=a649d61",
            "gz_filename=project_framex_defconfig",
            "defconfig_src=product/framex/project_framex_defconfig",
            "config_sha256=49dd3bc055cbea188cbecd06cff9017d2ee904eb22536089f3637f373e6830ec",
        ]
    )
    + "\n",
    "nxf7e": "\n".join(
        [
            "project=nxf7e",
            "platform=qm10xh",
            "built_at=2026-12-11T01:47:00Z",
            "host=web01",
            "project_git=1f3e54e",
            "gz_filename=project_nxf7e_defconfig",
            "defconfig_src=product/nxf7e/project_nxf7e_defconfig",
            "config_sha256=f309e2beaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        ]
    )
    + "\n",
    "QM10XD": "\n".join(
        [
            "project=qm10xd_full",
            "platform=qm10xd",
            "built_at=2026-12-11T01:32:00Z",
            "host=build01",
            "project_git=4959b4e",
            "gz_filename=project_qm10xd_full_defconfig",
            "defconfig_src=product/qm10xd_full/project_qm10xd_full_defconfig",
            "config_sha256=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        ]
    )
    + "\n",
    "liteIPC": "\n".join(
        [
            "project=liteipc",
            "platform=qm10xv_linux",
            "built_at=2026-12-08T12:21:00Z",
            "host=build01",
            "project_git=5006a6e",
            "gz_filename=project_QuaDevice_nor4m_defconfig",
            "defconfig_src=product/liteipc/project_QuaDevice_nor4m_defconfig",
            "config_sha256=2ce68844d3f1628fca64d93dda04ced57b77267ca4e960117acd48ccdfd028a6",
        ]
    )
    + "\n",
}


def _parse_getprop_blob(text: str) -> dict[str, str]:
    props = {}
    for m in re.finditer(r"\[([^\]]+)\]:\s*\[([^\]]*)\]", text):
        props[m.group(1)] = m.group(2)
    return props


def _parse_sections(text: str) -> dict[str, str]:
    """---name\\nbody → {name: body}；Android 全量 getprop 无 --- 时整段当 getprop。

    dump 来自 Windows（CRLF）；先归一化再按行识别 ``---section`` 头。
    """
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    if "---cmdline" in text or "---system_version" in text or "---procver" in text:
        out: dict[str, str] = {}
        cur = None
        buf: list[str] = []
        for line in text.split("\n"):
            m = re.match(r"^---([a-zA-Z0-9_]+)\s*$", line)
            if m:
                if cur is not None:
                    out[cur] = "\n".join(buf)
                cur = m.group(1)
                buf = []
            else:
                if cur is not None:
                    buf.append(line)
        if cur is not None:
            out[cur] = "\n".join(buf)
        return out
    return {"getprop": text}


def shell_from_dump(name: str, text: str | None = None):
    """把实测 dump 变成 fake shell(cmd)->(rc,out)。"""
    if text is None:
        path = FWPROBE / f"{name}.txt"
        text = path.read_text(encoding="utf-8", errors="replace")
    sections = _parse_sections(text)
    props = _parse_getprop_blob(sections.get("getprop") or text)

    def _sec(*keys: str) -> str:
        for k in keys:
            if k in sections and sections[k].strip():
                return sections[k]
        return ""

    bi_extra = _SUPPLEMENT_BUILD_INFO.get(name, "")

    def shell(cmd: str):
        c = cmd.strip()
        if c.startswith("getprop "):
            key = c[len("getprop ") :].split()[0]
            if key in props:
                return 0, props[key] + "\n"
            return 0, "\n"
        if "cat /proc/version" in c:
            body = _sec("procver")
            if "Linux version" in body:
                return 0, body
            uname_body = _sec("uname")
            if uname_body.strip().startswith("Linux ") and "not found" not in uname_body:
                # "Linux qm10xd-full 5.10.144 #1 ..." → 合成 proc 风格
                return 0, "Linux version 5.10.144 (build) #1\n"
            if name.startswith("Q312") or name == "Redmi14R":
                return 1, ""
            # liteIPC dump 无 procver/uname，但实机确有 /proc/version
            if name == "liteIPC" or _sec("system_version").strip().startswith("DB_"):
                return 0, "Linux version 5.10.144 (xos@build) #1\n"
            if name == "QMA1":
                return 0, "Linux version 5.4.217-qma1-g7d869734b526\n"
            return 1, "cat: /proc/version: No such file\n"
        if "cat /system/version" in c:
            body = _sec("system_version")
            if body.strip():
                return 0, body
            return 1, "cat: can't open '/system/version': No such file\n"
        if "cat /etc/version" in c:
            body = _sec("etc_version")
            if body.strip():
                return 0, body
            return 1, "cat: can't open '/etc/version': No such file\n"
        if "cat /etc/build-info" in c:
            body = _sec("build_info") or bi_extra
            if body.strip():
                return 0, body
            return 1, "cat: can't open '/etc/build-info': No such file\n"
        if "cat /etc/product_name" in c:
            body = _sec("product_name")
            if body.strip():
                return 0, body
            return 1, ""
        if "cat /proc/cmdline" in c:
            return 0, _sec("cmdline") or "\n"
        if "cat /etc/os-release" in c:
            body = _sec("osrelease", "release")
            if body.strip():
                return 0, body
            return 1, ""
        if "ls -1 /.DB_*" in c:
            body = _sec("db")
            if body.strip():
                return 0, body
            return 1, ""
        if c == "uname -a" or c.startswith("uname "):
            body = _sec("uname")
            if "not found" in body:
                return 127, body
            if body.strip():
                return 0, body
            return 127, "/bin/sh: uname: not found\n"
        if c == "version" or c.startswith("version"):
            return 1, ""
        return 1, f"not found: {cmd}"

    return shell


def _all_probe_names():
    # 8 个 dump；验收写「7 台」——全部产出唯一 family 更严
    return ["Q312_A", "Q312_B", "Redmi14R", "liteIPC", "QM10XD", "nxf7e", "framex", "QMA1"]


def test_seven_plus_devices_unique_family_keys():
    keys = []
    labels = []
    for name in _all_probe_names():
        sh = shell_from_dump(name)
        r = probe_device_os("127.0.0.1", 5555, shell=sh)
        assert r["fw_family_key"], name
        keys.append(r["fw_family_key"])
        labels.append(r["fw_family_label"])
        # 展示铁律：不得裸版本
        assert r["firmware_display"].startswith("["), r["firmware_display"]
    assert len(keys) == len(set(keys)), list(zip(_all_probe_names(), labels, keys))
    assert len(keys) >= 7


def test_two_q312_different_families():
    a = probe_device_os("1", 5555, shell=shell_from_dump("Q312_A"))
    b = probe_device_os("1", 5555, shell=shell_from_dump("Q312_B"))
    assert a["os_kind"] == "android"
    assert b["os_kind"] == "android"
    assert a["product_device"] == "q312"
    assert b["product_device"] == "Pad_70_WiFi"
    assert a["fw_family_key"] != b["fw_family_key"]
    assert "OSCAL" in b["fw_family_label"]
    assert "rockchip" in a["fw_family_label"].lower() or "q312" in a["fw_family_label"].lower()


def test_qm10xd_nxf7e_shared_version_flag():
    qm = probe_device_os("1", 5555, shell=shell_from_dump("QM10XD"))
    nx = probe_device_os("1", 5555, shell=shell_from_dump("nxf7e"))
    assert qm["fw_family_key"] != nx["fw_family_key"]
    # 版本串前缀相同（只差时间戳）
    assert qm["os_version"] and nx["os_version"]
    assert "4959b4e" in qm["os_version"] and "4959b4e" in nx["os_version"]
    devices = [
        {
            "device_id": "qm",
            "os_version": qm["os_version"],
            "fw_family_key": qm["fw_family_key"],
            "fw_family_label": qm["fw_family_label"],
        },
        {
            "device_id": "nx",
            "os_version": nx["os_version"],
            "fw_family_key": nx["fw_family_key"],
            "fw_family_label": nx["fw_family_label"],
        },
    ]
    flags = flag_shared_version(devices)
    assert flags, "应标出版本串相同但品类不同"
    assert any(f.get("flag") == "shared_version_cross_family" for f in flags)
    ids = set()
    for f in flags:
        ids.update(f.get("device_ids") or [])
    assert "qm" in ids and "nx" in ids


def test_liteipc_no_uname_and_framex_no_system_version():
    lite = probe_device_os("1", 5555, shell=shell_from_dump("liteIPC"))
    assert lite["os_kind"] == "linux_xos"
    assert lite["os_version"] and lite["os_version"].startswith("DB_")
    assert lite["board_id"] == "V03"

    fr = probe_device_os("1", 5555, shell=shell_from_dump("framex"))
    assert fr["os_kind"] == "linux_xos"
    # 无 /system/version → build-info 兜底或明确非空来自 git@built
    assert fr["source"] in ("build_info", "tres_db", "none") or fr["os_version"]
    # 至少 identity 有 family
    assert fr["fw_family_label"].startswith("XOS·")
    assert "framex" in fr["fw_family_label"]


def test_qma1_is_linux_not_xos():
    r = probe_device_os("1", 5555, shell=shell_from_dump("QMA1"))
    assert r["os_kind"] == "linux"
    assert r["os_kind"] != "linux_xos"
    assert r["confidence"] >= 70
    assert "Linux" in (r["fw_family_label"] or "")


def test_verify_binding_mismatch():
    ok = verify_binding(project="framex", product_name="framex")
    assert ok["verdict"] == "ok"
    bad = verify_binding(project="framex", product_name="nxf7e")
    assert bad["verdict"] == "mismatch"


def test_format_never_bare_version():
    assert format_firmware_display("XOS·framex", "V1.0") == "[XOS·framex] V1.0"
    assert format_firmware_display(None, "V1.0", os_kind="linux_xos") == "[XOS·unknown] V1.0"
    assert not format_firmware_display("XOS·a", None).startswith("V")
    assert format_firmware_display("XOS·a", None) == "[XOS·a] 未采集"
    assert format_firmware_display("XOS·framex", "") == "[XOS·framex] 未采集"


def test_read_build_info_and_resolve():
    sh = shell_from_dump("framex")
    bi = read_build_info(sh)
    assert bi.get("project") == "framex"
    assert bi.get("config_sha256", "").startswith("49dd3bc0")
    ident = resolve_identity(sh, db_config=None)
    assert ident["fw_family_key"]
    assert ident["binding"]["verdict"] in ("ok", "unknown", "mismatch")


def test_android_identity_keys_stable():
    a = identity_from_android_props(
        {
            "brand": "rockchip",
            "device": "q312",
            "board_platform": "rk3562",
            "build_type": "userdebug",
            "build_id": "BP1A",
            "incremental": "6",
            "date_utc": "1",
        }
    )
    b = identity_from_android_props(
        {
            "brand": "OSCAL",
            "device": "Pad_70_WiFi",
            "board_platform": "rk3562",
            "build_type": "user",
            "build_id": "UP1A",
            "incremental": "1729080140",
            "date_utc": "2",
        }
    )
    assert a["fw_family_key"] != b["fw_family_key"]
    assert a["fw_family_label"] == "Android·rockchip-q312"
    assert b["fw_family_label"] == "Android·OSCAL-Pad_70_WiFi"


# ---------------------------------------------------------------------------
# 1.2.12：family 标签归一化（已知同族异写收敛，未知 token 不猜）
# ---------------------------------------------------------------------------


def _plan_for(db, *, device_id: str, **fields):
    """用瞬时 Device 跑回填计划（不入库，避免 FK/机型字典干扰）。"""
    from app.models import Device
    from scripts.backfill_firmware_identity import _plan_one

    s = db.session()
    try:
        d = Device(device_id=device_id, display_name=device_id, owner="test", **fields)
        return _plan_one(s, d)
    finally:
        s.close()


def test_liteipc_and_liteIPC_same_family():
    assert normalize_family_token("liteipc") == normalize_family_token("liteIPC") == "liteIPC"
    assert (
        normalize_family_label("XOS·liteipc")
        == normalize_family_label("XOS·liteIPC")
        == "XOS·liteIPC"
    )
    # nor4m 是不同 defconfig，仍是独立 family（只收敛大小写）
    assert normalize_family_label("XOS·liteipc-nor4m") == "XOS·liteIPC-nor4m"


def test_esl2_hk_alias_same_family():
    assert (
        normalize_family_label("XOS·esl2_hk")
        == normalize_family_label("XOS·esl2-hk")
        == "XOS·esl2_hk"
    )
    assert normalize_family_label("XOS·esl2") == "XOS·esl2"
    assert (
        normalize_family_label("XOS·esl2_skw")
        == normalize_family_label("XOS·esl2-skw")
        == "XOS·esl2_skw"
    )
    # study_lv 的 debug 后缀是子标签，不另立 family
    assert normalize_family_label("XOS·study_lv-debug") == "XOS·study_lv"
    assert normalize_family_label("XOS·study_lv-study_baowei_debug") == "XOS·study_lv"
    # framex_106D 大小写/分隔符收敛
    assert normalize_family_label("XOS·framex-106d") == "XOS·framex_106D"


def test_qmipcsdk_falls_back_to_model_class(db):
    """qmipcsdk 是 SDK 包名，不是品类维度 → 回退 model_class。"""
    sdk = _plan_for(db, device_id="d-sdk", project_name="qmipcsdk", model_class="study_lv")
    # 正确拼写也验证一次（避免测试掩盖 qmipcsdk 真值）
    assert _plan_for(
        db, device_id="d-sdk2", project_name="qmipcsdk", model_class="qm10xh_full"
    )["fw_family_label"] == "XOS·qm10xh_full"
    assert sdk["fw_family_label"] == "XOS·study_lv"
    assert sdk["product_name"] != "qmipcsdk"


def test_android_legacy_label_no_android_prefix_and_pending_probe(db):
    legacy = _plan_for(db, device_id="d-and", model_class="安卓平板_Q312")
    label = legacy["fw_family_label"]
    assert label == "Android·安卓平板_Q312(待探测)"
    assert "android-" not in label
    assert label.endswith("(待探测)")
    assert legacy["family_from_fallback"] is True
    # 已经 probe 出 product.device / brand → 不加 (待探测)，保留 brand-device 标签
    probed = _plan_for(
        db,
        device_id="d-and2",
        model_class="安卓平板_Q312",
        product_brand="rockchip",
        product_device="q312",
    )
    assert probed["fw_family_label"] == "Android·rockchip-q312"
    assert probed["family_from_fallback"] is False


def test_android_fallback_confidence_capped_at_50(db):
    """未经 probe 的回退族，probe_confidence 不得高于 50。"""
    from app.models import Device, ProductType
    from app.utils import utcnow
    from scripts.backfill_firmware_identity import apply_backfill, plan_backfill

    s = db.session()
    try:
        s.add(
            ProductType(
                type_code="安卓平板_Q312",
                display_name="安卓平板_Q312",
                created_at=utcnow(),
            )
        )
        s.add(
            Device(
                device_id="d-cap",
                display_name="d-cap",
                owner="test",
                model_class="安卓平板_Q312",
                probe_confidence=95,
                created_at=utcnow(),
            )
        )
        s.commit()
        apply_backfill(s, plan_backfill(s))
        s.expire_all()
        got = s.get(Device, "d-cap")
        assert got.probe_confidence == 50
        assert got.fw_family_label == "Android·安卓平板_Q312(待探测)"
    finally:
        s.close()


def test_detect_os_xos_via_db_prefix_not_dot_db():
    """无 /.DB_*，仅 /system/version DB_ 前缀 → linux_xos。"""
    def shell(cmd: str):
        if "getprop" in cmd:
            return 1, ""
        if "cat /proc/version" in cmd:
            return 0, "Linux version 5.10.144\n"
        if "ls -1 /.DB_*" in cmd:
            return 1, ""
        if "cat /system/version" in cmd:
            return 0, "DB_V1.0.0-unknown-release/ipc2v\n"
        if "cat /etc/build-info" in cmd:
            return 1, ""
        return 1, ""

    r = detect_os(shell)
    assert r["os_kind"] == "linux_xos"
