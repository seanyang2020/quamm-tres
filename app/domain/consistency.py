"""设备工程配置一致性检查（v0.31）。

数据源：Device.eng_config（探测时写入的 build-info + config.gz 关键项）。

判定维度：
1. 指纹态 state：fingerprinted（有 build-info）/ legacy（能连但老固件）/ unknown
2. 机型-配置 verdict：ProductType.defconfig（期望）vs build_info.gz_filename（实际）
3. 机型-实况（弱检测）：model_class vs 探测到的 project_name，legacy 设备也适用
4. 重复登记：同 ADB 地址（ip+adb_port）或同 MAC 出现多个 device_id
   （同 config_sha256 / sha8 只说明同镜像，多板共用合法，不算重复）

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


def devices_with_adb_duplicates(session: Session) -> set[str]:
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
    dup: set[str] = set()
    for ids in by_addr.values():
        if len(ids) > 1:
            dup.update(ids)
    for ids in by_mac.values():
        if len(ids) > 1:
            dup.update(ids)
    return dup


def check_device(session: Session, d: Device) -> dict[str, Any]:
    """返回单台设备的配置检查结果（给 API 与前端消费）。"""
    payload = _load_eng_config(d)
    bi = payload.get("build_info") or {}
    eng = payload.get("eng_config") or {}

    expected = None
    if d.model_class:
        pt = session.get(ProductType, d.model_class)
        expected = getattr(pt, "defconfig", None) if pt is not None else None

    defconfig = bi.get("gz_filename") or None
    sha256 = bi.get("config_sha256") or None

    if bi or defconfig:
        state = "fingerprinted"
    elif d.health_level in ("L2", "L3"):
        # 当前可达但不能读 build-info：老固件
        state = "legacy"
    elif d.last_seen_at is not None:
        # 曾经可达、现在离线：仍按老固件记录，但离线不计入在线覆盖率
        state = "legacy"
    else:
        state = "unknown"

    issues: list[str] = []
    verdict = "unknown"

    # ---- 重复登记：同 ADB 地址 / 同 MAC ----
    dup_ids = find_adb_duplicate_ids(session, d)
    if dup_ids:
        issues.append("重复登记：" + "、".join(sorted(set(dup_ids))))
        verdict = "duplicate"

    # ---- 机型-配置一致性（强检测，需 build-info）----
    if state == "fingerprinted" and expected and defconfig:
        if expected != defconfig:
            issues.append("配置不符：期望 %s，实际 %s" % (expected, defconfig))
            if verdict in ("unknown", "ok"):
                verdict = "mismatch_defconfig"
        elif verdict == "unknown":
            verdict = "ok"

    # ---- 机型-实况一致性（弱检测，legacy 也适用）----
    if d.project_name and d.model_class and d.project_name != d.model_class:
        # 只有 project_name 是已知机型代码时才认定为矛盾，避免把别名误报
        if session.get(ProductType, d.project_name) is not None:
            issues.append("机型不符：登记 %s，实况 %s" % (d.model_class, d.project_name))
            if verdict in ("unknown", "ok"):
                verdict = "mismatch_model"

    return {
        "state": state,
        "defconfig": defconfig,
        "defconfig_short": defconfig_short(defconfig),
        "sha8": (sha256 or "")[:8] or None,
        "git": bi.get("project_git") or None,
        "built_at": bi.get("built_at") or None,
        "host": bi.get("host") or None,
        "product_name": d.project_name,
        "expected_defconfig": expected,
        "expected_short": defconfig_short(expected),
        "verdict": verdict,
        "duplicate_ids": dup_ids,
        "issues": issues,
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
