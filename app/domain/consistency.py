"""设备工程配置一致性检查（v0.31 / v1.2.14）。

数据源按 os_kind 分派：
- linux_xos：Device.eng_config（/etc/build-info）
- android：Device.build_config（getprop 解析；需实测证据）
- linux：有 eng_config 则同 XOS；否则 not_applicable
- nuttx / rtthread：not_applicable

判定维度：
1. 指纹态 state：fingerprinted / legacy / unknown / not_applicable
2. 机型-配置 verdict（XOS）：ProductType.defconfig vs build_info.gz_filename
3. Android 包性质 verdict：vendor_release / eng_build / unknown
4. 机型-实况（弱检测）：model_class vs project_name
5. 重复登记：同 ADB 地址或同 MAC

Android fingerprinted（1.2.14.1）：``build_type`` 非空且 ``platform`` 或
``build_id`` 至少一个非空；仅 brand/device 的占位不算已采集。

重复登记在 check_device 中打标；自 0.54.35 起 catalog/leasing 另以
``find_adb_duplicate_ids`` 将重复设备置 ``claimable=false`` 并从分配池排除。
"""
from __future__ import annotations

import json
import logging
from collections import defaultdict
from typing import Any

from sqlalchemy.orm import Session

from app.models import Device, ProductType

logger = logging.getLogger(__name__)


def _load_eng_config(d: Device) -> dict:
    raw = getattr(d, "eng_config", None)
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def _load_build_config(d: Device) -> dict:
    raw = getattr(d, "build_config", None)
    if not raw:
        return {}
    if isinstance(raw, dict):
        return raw
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def defconfig_short(name: str | None) -> str | None:
    """project_framex_defconfig -> framex（前端展示用短名）"""
    if not name:
        return None
    n = name
    if n.startswith("project_"):
        n = n[len("project_"):]
    if n.endswith("_defconfig"):
        n = n[: -len("_defconfig")]
    return n or None


def android_package_verdict(build_config: dict | None) -> str:
    """Android 包性质：vendor_release / eng_build / unknown。"""
    bc = build_config or {}
    build_type = (bc.get("build_type") or "").strip().lower()
    tags = (bc.get("build_tags") or "").strip().lower()
    if build_type == "userdebug" or "test-keys" in tags:
        return "eng_build"
    if build_type == "user":
        if not tags or "release-keys" in tags:
            return "vendor_release"
        return "unknown"
    return "unknown"


def _other_devices(session: Session, d: Device):
    """同池其它设备。Device.adb_address 是 property，不能直接进 query，取 ip+port 拼。

    重复登记判据只认真实身份：ADB 地址（ip+port）或 MAC；同 config_sha256
    只说明同一批次固件，多台同型号设备共用镜像是正常现象，不算重复。
    """
    return (
        session.query(Device.device_id, Device.ip, Device.adb_port, Device.mac)
        .filter(Device.device_id != d.device_id, Device.status != "retired")
        .all()
    )


def find_adb_duplicate_ids(session: Session, d: Device) -> list[str]:
    """公共口径：与 d 同 ADB 地址（ip+adb_port）或同 MAC 的其它非 retired 设备。

    供 check_device 打标与 catalog/leasing 的可申请闸复用（0.54.35），
    避免两处口径漂移。返回排序去重后的 device_id 列表。
    """
    dup_ids: list[str] = []
    my_ip = (d.ip or "").strip()
    my_port = d.adb_port or 5555
    my_mac = (d.mac or "").strip().lower()
    for other_id, other_ip, other_port, other_mac in _other_devices(session, d):
        if my_ip and other_ip and other_ip.strip() == my_ip and (other_port or 5555) == my_port:
            dup_ids.append(other_id)
            continue
        if my_mac and other_mac and other_mac.strip().lower() == my_mac:
            dup_ids.append(other_id)
    return sorted(set(dup_ids))


def duplicate_index(session: Session) -> dict[str, list[str]]:
    """一次查询标出所有「存在 ADB/MAC 重复」的非 retired device_id。

    与 ``find_adb_duplicate_ids`` 同口径，供 ``list_devices(claimable_only=True)``
    批量预过滤，避免对每台设备再扫全表。
    """
    rows = (
        session.query(Device.device_id, Device.ip, Device.adb_port, Device.mac)
        .filter(Device.status != "retired")
        .all()
    )
    by_addr: dict[tuple[str, int], list[str]] = defaultdict(list)
    by_mac: dict[str, list[str]] = defaultdict(list)
    for did, ip, port, mac in rows:
        ip_n = (ip or "").strip()
        if ip_n:
            by_addr[(ip_n, port or 5555)].append(did)
        mac_n = (mac or "").strip().lower()
        if mac_n:
            by_mac[mac_n].append(did)
    dup = defaultdict(set)
    for group in (*by_addr.values(), *by_mac.values()):
        if len(group) > 1:
            for did in group:
                dup[did].update(group)
    return {did: sorted(others - {did}) for did, others in dup.items()}


def devices_with_adb_duplicates(session: Session) -> set[str]:
    return set(duplicate_index(session))


def _xos_fingerprint_state(d: Device, bi: dict, defconfig: str | None) -> str:
    """linux_xos（及有 eng_config 的 linux）指纹态。"""
    if bi or defconfig:
        return "fingerprinted"
    if d.health_level in ("L2", "L3"):
        return "legacy"
    if d.last_seen_at is not None:
        return "legacy"
    return "unknown"


def check_device(
    session: Session,
    d: Device,
    *,
    baseline_index: dict | None = None,
    duplicates=None,
) -> dict[str, Any]:
    """返回单台设备的配置检查结果（给 API 与前端消费）。

    v1.2.14：按 os_kind 分派数据源；新增 config_applicable / config_source；
    state 增加 not_applicable；Android 用包性质 verdict。
    v1.2.15：追加 baseline（verdict/delta/baseline_tag）；可传入
    baseline_index 避免列表 N+1。
    """
    payload = _load_eng_config(d)
    bi = payload.get("build_info") or {}

    expected = None
    if d.model_class:
        pt = session.get(ProductType, d.model_class)
        expected = getattr(pt, "defconfig", None) if pt is not None else None

    defconfig = bi.get("gz_filename") or None
    sha256 = bi.get("config_sha256") or None
    os_kind = (getattr(d, "os_kind", None) or "").strip()

    # ---- 按 os_kind 分派指纹态 / 数据源 ----
    config_applicable = True
    config_source = "build_info"
    state = "unknown"
    short = defconfig_short(defconfig)
    sha8 = (sha256 or "")[:8] or None
    git = bi.get("project_git") or None
    built_at = bi.get("built_at") or None
    host = bi.get("host") or None
    android_bc: dict = {}

    if os_kind == "android":
        android_bc = _load_build_config(d)
        device_tok = (android_bc.get("device") or "").strip()
        platform = (android_bc.get("platform") or "").strip()
        build_id = (android_bc.get("build_id") or "").strip()
        build_type = (android_bc.get("build_type") or "").strip()
        # 实测证据：platform 或 build_id 至少一个非空，且 build_type 非空。
        # 仅有 brand/device 的占位 build_config 不算已采集。
        has_probe_evidence = bool(build_type) and (bool(platform) or bool(build_id))
        if has_probe_evidence:
            config_source = "getprop"
            state = "fingerprinted"
            short = device_tok or None
            fam_key = (getattr(d, "fw_family_key", None) or "") or ""
            sha8 = fam_key[:8] or None
            git = None
            built_at = android_bc.get("date_utc") or None
            host = None
            defconfig = None
        else:
            # 有采集手段但未采集（或仅有占位值）
            state = "unknown"
            config_source = "none"
            config_applicable = True
            short = None
            sha8 = None
            defconfig = None
            git = None
            built_at = None
            host = None
    elif os_kind == "linux_xos":
        config_source = "build_info"
        state = _xos_fingerprint_state(d, bi, defconfig)
    elif os_kind == "linux":
        if bi or defconfig:
            config_source = "build_info"
            state = "fingerprinted"
        else:
            config_applicable = False
            config_source = "none"
            state = "not_applicable"
            short = None
            sha8 = None
            defconfig = None
            git = None
            built_at = None
            host = None
    elif os_kind in ("nuttx", "rtthread"):
        config_applicable = False
        config_source = "none"
        state = "not_applicable"
        short = None
        sha8 = None
        defconfig = None
        git = None
        built_at = None
        host = None
    elif os_kind in ("", "unknown"):
        # 未识别：若已有 eng_config 指纹，仍按 XOS 逻辑（兼容未回填 os_kind 的存量）
        if bi or defconfig:
            config_source = "build_info"
            state = "fingerprinted"
        else:
            config_applicable = False
            config_source = "none"
            state = "unknown"
            short = None
            sha8 = None
    else:
        # 未知新品类：有 eng_config 则展示，否则不适用
        if bi or defconfig:
            config_source = "build_info"
            state = _xos_fingerprint_state(d, bi, defconfig)
        else:
            config_applicable = False
            config_source = "none"
            state = "not_applicable"
            short = None
            sha8 = None

    issues: list[str] = []
    verdict = "unknown"

    # ---- 重复登记：同 ADB 地址 / 同 MAC ----
    dup_ids = find_adb_duplicate_ids(session, d) if duplicates is None else duplicates.get(d.device_id, [])
    if dup_ids:
        issues.append("重复登记：" + "、".join(sorted(set(dup_ids))))
        verdict = "duplicate"

    # ---- Android 包性质（不引入 defconfig）----
    if os_kind == "android" and verdict != "duplicate":
        if state == "fingerprinted":
            verdict = android_package_verdict(android_bc)
        else:
            verdict = "unknown"

    # ---- 机型-配置一致性（强检测，仅 XOS/有 build-info）----
    elif state == "fingerprinted" and expected and defconfig:
        if expected != defconfig:
            issues.append("配置不符：期望 %s，实际 %s" % (expected, defconfig))
            if verdict in ("unknown", "ok"):
                verdict = "mismatch_defconfig"
        elif verdict == "unknown":
            verdict = "ok"

    # ---- 机型-实况一致性（弱检测，legacy 也适用；Android 跳过）----
    if os_kind != "android" and d.project_name and d.model_class and d.project_name != d.model_class:
        # 只有 project_name 是已知机型代码时才认定为矛盾，避免把别名误报
        if session.get(ProductType, d.project_name) is not None:
            issues.append("机型不符：登记 %s，实况 %s" % (d.model_class, d.project_name))
            if verdict in ("unknown", "ok"):
                verdict = "mismatch_model"

    # v1.2.15：固件基线判定（无基线 / 解析不出 → 展示「无基线」，不猜落后）
    baseline_view: dict[str, Any]
    try:
        from app.domain import baseline as _baseline

        bl = _baseline.resolve_baseline(session, d, index=baseline_index)
        baseline_view = _baseline.judge(d, bl)
    except Exception:  # noqa: BLE001
        logger.exception("baseline judge failed for %s", getattr(d, "device_id", "?"))
        baseline_view = {
            "verdict": "no_baseline",
            "delta": None,
            "baseline_tag": None,
            "reason": "judge_error",
        }

    return {
        "state": state,
        "config_applicable": config_applicable,
        "config_source": config_source,
        "defconfig": defconfig,
        "defconfig_short": short,
        "sha8": sha8,
        "git": git,
        "built_at": built_at,
        "host": host,
        "product_name": d.project_name,
        "expected_defconfig": expected,
        "expected_short": defconfig_short(expected),
        "verdict": verdict,
        "duplicate_ids": dup_ids,
        "issues": issues,
        "build_config": android_bc if os_kind == "android" else None,
        "baseline": {
            "verdict": baseline_view.get("verdict"),
            "delta": baseline_view.get("delta"),
            "baseline_tag": baseline_view.get("baseline_tag"),
            "device_line": baseline_view.get("device_line"),
            "device_seq": baseline_view.get("device_seq"),
            "baseline_line": baseline_view.get("baseline_line"),
            "baseline_seq": baseline_view.get("baseline_seq"),
        },
    }


def audit_pool(session: Session) -> dict[str, Any]:
    """全池配置体检：覆盖率、机型-配置错配、重复登记、指纹分布。

    只读，不修改任何设备状态。
    """
    devices = (
        session.query(Device).filter(Device.status != "retired").all()
    )
    rows = []
    for d in devices:
        c = check_device(session, d)
        rows.append(
            {
                "device_id": d.device_id,
                "display_name": d.display_name,
                "model_class": d.model_class,
                "position_code": d.position_code,
                "health_level": d.health_level,
                "status": d.status,
                "state": c["state"],
                "defconfig": c["defconfig"],
                "defconfig_short": c["defconfig_short"],
                "sha8": c["sha8"],
                "git": c["git"],
                "expected_defconfig": c["expected_defconfig"],
                "verdict": c["verdict"],
                "issues": c["issues"],
            }
        )

    total = len(rows)
    online = len([r for r in rows if r["health_level"] in ("L2", "L3")])
    fp = [r for r in rows if r["state"] == "fingerprinted"]
    legacy = [r for r in rows if r["state"] == "legacy"]
    unknown = [r for r in rows if r["state"] == "unknown"]

    # 重复登记：按 ADB 地址与 MAC 分组（同镜像不算重复）
    by_addr: dict[str, list[str]] = {}
    by_mac: dict[str, list[str]] = {}
    for d in devices:
        ip = (d.ip or "").strip()
        if ip:
            by_addr.setdefault(f"{ip}:{d.adb_port or 5555}", []).append(d.device_id)
        mac = (d.mac or "").strip().lower()
        if mac:
            by_mac.setdefault(mac, []).append(d.device_id)

    dup_groups: list[list[str]] = []
    seen_key: set[str] = set()
    for group in list(by_addr.values()) + list(by_mac.values()):
        if len(group) <= 1:
            continue
        key = "|".join(sorted(group))
        if key in seen_key:
            continue
        seen_key.add(key)
        dup_groups.append(sorted(group))

    # 存量重复巡检日志（不阻塞、不修改状态）：提示运维用 merge 接口清理
    if dup_groups:
        logger.warning(
            "consistency.audit_pool 发现重复登记 %d 组：%s",
            len(dup_groups),
            "; ".join(",".join(g) for g in dup_groups[:10]),
        )

    def _pct(n: int, base: int) -> float:
        return round(100.0 * n / base, 1) if base else 0.0

    mismatches = [r for r in rows if r["verdict"] in ("mismatch_defconfig", "mismatch_model")]

    by_defconfig: dict[str, list[str]] = {}
    for r in fp:
        if r["defconfig"]:
            by_defconfig.setdefault(r["defconfig"], []).append(r["sha8"] or "?")

    git_count: dict[str, int] = {}
    for r in fp:
        g = r["git"] or "unknown"
        git_count[g] = git_count.get(g, 0) + 1

    return {
        "total": total,
        "online": online,
        "fingerprinted": len(fp),
        "legacy": len(legacy),
        "unknown": len(unknown),
        "coverage": {
            "vs_total_pct": _pct(len(fp), total),
            "vs_online_pct": _pct(len(fp), online),
        },
        "verdicts": {
            v: len([r for r in rows if r["verdict"] == v])
            for v in ("ok", "duplicate", "mismatch_defconfig", "mismatch_model", "unknown")
        },
        "duplicate_groups": dup_groups,
        "mismatches": mismatches,
        "by_defconfig": {
            k: {"count": len(v), "shas": sorted(set(v))}
            for k, v in sorted(by_defconfig.items())
        },
        "git_versions": dict(sorted(git_count.items(), key=lambda kv: -kv[1])),
        "devices": rows,
    }
