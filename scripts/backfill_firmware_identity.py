#!/usr/bin/env python3
"""回填设备固件品类身份（fw_family_*）+ 播种 os_version（默认 dry-run）。

优先：TRES 已有 ``eng_config`` / consistency config 指纹（fingerprinted → sha8+defconfig_short）；
legacy：用 ``/etc/product_name`` 等价字段（``device.project_name``）推断。
不覆盖 ``os_kind_source in (probe, manual)`` 的 os_kind；但可补空的 family 字段。

1.2.13：当 ``os_version`` 为空时，按 ``firmware_version`` → Android ``build_fingerprint``
顺序播种展示版本；非 Android 指纹只写 ``fw_build_id``；两者皆空计「无版本证据」。
``os_kind_source`` 不动；播种写 ``probe_evidence`` seed 记录且 ``probe_confidence=60``。

``--apply`` 才写库。

1.2.14.1：Android 占位 ``build_config``（仅 brand/device）不再落库；
``--clean-placeholder-build-config`` 清理现库占位（默认 dry-run，``--apply`` 才写）。

  .venv/bin/python scripts/backfill_firmware_identity.py --db quamm_res.db
  .venv/bin/python scripts/backfill_firmware_identity.py --db quamm_res.db --apply
  .venv/bin/python scripts/backfill_firmware_identity.py --db copy.db --clean-placeholder-build-config
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.db import configure, get_session_factory, init_db  # noqa: E402
from app.domain import consistency  # noqa: E402
from app.domain.firmware_family import (  # noqa: E402
    identity_from_android_props,
    identity_from_linux_config,
    is_sdk_package,
    normalize_family_label,
)
from app.domain.os_probe import (  # noqa: E402
    OS_KIND_ANDROID,
    OS_KIND_LINUX,
    OS_KIND_LINUX_XOS,
    OS_KIND_UNKNOWN,
    PRODUCT_TYPE_OS_KIND,
    normalize_version,
)
from app.models import Device, ProductType  # noqa: E402

_ANDROID_FP_TYPE = re.compile(r":(user|userdebug)(/|$)")


def _s(v) -> str:
    return str(v).strip() if v is not None else ""


def _parse_build_config(raw) -> dict | None:
    """device.build_config（JSON 文本）→ dict；坏数据 None。"""
    if raw is None or raw == "":
        return None
    if isinstance(raw, dict):
        return raw
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return None
    return data if isinstance(data, dict) else None


def is_real_android_build_config(bc: dict | None) -> bool:
    """真 Android 指纹：platform 或 build_id 至少一个非空（占位 brand/device 不算）。"""
    if not isinstance(bc, dict):
        return False
    platform = _s(bc.get("platform"))
    build_id = _s(bc.get("build_id"))
    return bool(platform) or bool(build_id)


def is_placeholder_build_config(bc: dict | None) -> bool:
    """Android 占位：有 brand/device，且 platform/build_type/build_id 全空。

    不误伤 linux build-info 摘要（含 project / gz_filename 等、无 brand）。
    """
    if not isinstance(bc, dict):
        return False
    # Android 形态才清理
    if not (_s(bc.get("brand")) or _s(bc.get("device"))):
        return False
    if "project" in bc and "brand" not in bc:
        return False
    return not (
        _s(bc.get("platform")) or _s(bc.get("build_type")) or _s(bc.get("build_id"))
    )


def _eng_build_info(d: Device) -> dict:
    raw = getattr(d, "eng_config", None)
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return {}
    if not isinstance(data, dict):
        return {}
    bi = data.get("build_info") or {}
    return bi if isinstance(bi, dict) else {}


def _family_project(*candidates) -> str | None:
    """取第一个非空且非 SDK 包名的 project 候选（qmipcsdk → 回退 model_class）。"""
    for c in candidates:
        s = str(c).strip() if c else ""
        if s and not is_sdk_package(s):
            return s
    return None


def _skip_reason(d: Device) -> str:
    """被 _plan_one 跳过的原因（便于 dry-run 末尾逐台打印）。"""
    kind = (d.os_kind or "").strip()
    if kind and kind != OS_KIND_UNKNOWN:
        return "family 推断失败（缺少可用身份字段）"
    mc = (d.model_class or "").strip()
    pj = (d.project_name or "").strip()
    if not mc and not pj:
        return "os_kind=unknown，无 project_name 且无 model_class"
    if mc and mc not in PRODUCT_TYPE_OS_KIND:
        return f"os_kind=unknown，机型 {mc} 无 os_kind 映射且无 build-info/指纹配置"
    return "os_kind=unknown，且无 build-info / 指纹配置可推断 family"


def looks_like_android_fingerprint(fp: str) -> bool:
    """含 ``:user`` / ``:userdebug`` 形态的 Android build fingerprint。"""
    return bool(_ANDROID_FP_TYPE.search(_s(fp)))


def parse_android_fingerprint(fp: str) -> dict | None:
    """解析 ``brand/product/device:release/id/incremental:type/tags``。

    返回 ``{release, incremental, build_id, device}``；解析失败返回 None。
    """
    text = _s(fp)
    if not text or not looks_like_android_fingerprint(text):
        return None
    parts = text.split("/")
    if len(parts) < 5:
        return None
    # parts[2] = device:release
    if ":" not in parts[2]:
        return None
    device, release = parts[2].split(":", 1)
    build_id = parts[3]
    # parts[4] = incremental:type（type 可能再带后续段）
    inc_part = parts[4]
    incremental = inc_part.split(":", 1)[0] if inc_part else ""
    release = release.strip()
    incremental = incremental.strip()
    if not release:
        return None
    return {
        "device": device.strip(),
        "release": release,
        "build_id": build_id.strip(),
        "incremental": incremental or None,
    }


def _version_pattern_for(session, d: Device) -> str | None:
    mc = _s(d.model_class)
    if not mc:
        return None
    pt = session.get(ProductType, mc)
    if pt is None:
        return None
    return _s(pt.version_pattern) or None


def _append_seed_evidence(existing: str | None, *, source: str, snippet: str) -> str:
    ev: list = []
    if existing:
        try:
            parsed = json.loads(existing)
            if isinstance(parsed, list):
                ev = parsed
        except (ValueError, TypeError):
            ev = []
    ev.append({"rule": "seed", "source": source, "snippet": _s(snippet)[:200]})
    return json.dumps(ev, ensure_ascii=False)


def _plan_seed_version(session, d: Device) -> dict:
    """os_version 为空时从 legacy 字段播种；已有 os_version 则 no-op。"""
    out: dict = {
        "device_id": d.device_id,
        "seed_os_version": None,
        "seed_firmware_version": None,
        "seed_fw_build_id": None,
        "seed_source": None,
        "seed_snippet": None,
        "changed": False,
        "no_version_evidence": False,
        "had_os_version": bool(_s(d.os_version)),
    }
    if out["had_os_version"]:
        return out

    fwv = _s(d.firmware_version)
    fp = _s(d.build_fingerprint)
    pattern = _version_pattern_for(session, d)

    if fwv:
        out["seed_os_version"] = fwv
        out["seed_source"] = "firmware_version"
        out["seed_snippet"] = fwv
        norm = normalize_version(fwv, pattern)
        if norm and norm != fwv:
            # 匹配到 pattern → 写归一化；匹配不上 / 与原串相同 → 保留原串不动
            out["seed_firmware_version"] = norm
        elif norm is None:
            # 匹配不上：明确保留原串（不改 firmware_version）
            out["seed_firmware_version"] = None
        out["changed"] = True
        return out

    if fp:
        parsed = parse_android_fingerprint(fp)
        if parsed:
            out["seed_os_version"] = parsed["release"]
            out["seed_fw_build_id"] = parsed.get("incremental") or fp
            out["seed_source"] = "build_fingerprint"
            out["seed_snippet"] = fp
            out["changed"] = True
            return out
        # 非 Android 指纹：只写 fw_build_id，不猜 os_version
        out["seed_fw_build_id"] = fp
        out["seed_source"] = "build_fingerprint"
        out["seed_snippet"] = fp
        out["changed"] = True
        return out

    out["no_version_evidence"] = True
    return out


def _plan_one(session, d: Device) -> dict | None:
    """为单台设备计算 identity 计划；无法推断则 None。"""
    src = (d.os_kind_source or "").strip()
    protect_os = src in ("probe", "manual")

    kind = (d.os_kind or "").strip()
    if not kind or kind == OS_KIND_UNKNOWN:
        kind = PRODUCT_TYPE_OS_KIND.get(d.model_class or "", OS_KIND_UNKNOWN)

    cfg = consistency.check_device(session, d)
    bi = _eng_build_info(d)

    ident: dict
    from_fallback = False
    if kind == OS_KIND_ANDROID:
        # 本地库通常无 product.*；用 fingerprint / 已有字段兜底
        props = {
            "brand": d.product_brand,
            "device": d.product_device,
            "name": d.product_name,
            "model": d.product_model,
            "board_platform": d.board_platform,
            "fingerprint": d.build_fingerprint,
            "release": d.android_version,
            "display_id": d.os_version,
        }
        # fingerprint 可拆 brand/device
        if not props["device"] and d.build_fingerprint:
            parts = (d.build_fingerprint or "").split("/")
            if len(parts) >= 3:
                props["brand"] = props["brand"] or parts[0]
                props["device"] = parts[2].split(":", 1)[0]
        if not props["device"] and d.model_class:
            # 未经 probe：family 来自 model_class 回退 → 标签 Android·<device>(待探测)，
            # 不再拼 android- 前缀；brand 只用于稳定 key，不进标签。
            props["device"] = d.model_class
            props["brand"] = props["brand"] or "android"
            from_fallback = True
        ident = identity_from_android_props(props, from_fallback=from_fallback)
    else:
        # qmipcsdk 是 SDK 包名，不是品类维度：整条 project 链都过滤它，回退 model_class。
        pj = _family_project(
            (bi.get("project") if bi else None),
            d.project_name,
            (cfg.get("product_name") if cfg else None),
            d.model_class,
        )
        db_config = None
        if cfg.get("state") == "fingerprinted":
            db_config = {
                "defconfig_short": cfg.get("defconfig_short"),
                "sha8": cfg.get("sha8"),
                "config_sha256": bi.get("config_sha256") or cfg.get("sha8"),
                "git": cfg.get("git"),
                "built_at": cfg.get("built_at"),
                "host": cfg.get("host"),
                "defconfig": cfg.get("defconfig"),
                "project": pj,
                "platform": bi.get("platform"),
                "product_name": pj,
            }
        project = pj
        if kind not in (OS_KIND_LINUX_XOS, OS_KIND_LINUX):
            if kind == OS_KIND_UNKNOWN and project:
                kind = OS_KIND_LINUX_XOS if (bi or cfg.get("state") == "fingerprinted") else kind
        if kind == OS_KIND_UNKNOWN:
            return None
        if kind == OS_KIND_LINUX:
            ident = identity_from_linux_config(
                {"project": project or "linux"},
                product_name=pj,
                os_kind=OS_KIND_LINUX,
            )
        else:
            ident = identity_from_linux_config(
                bi,
                product_name=pj,
                board_id=d.board_id,
                os_kind=OS_KIND_LINUX_XOS,
                db_config=db_config,
            )
            if not (bi or db_config) and project:
                ident = identity_from_linux_config(
                    {"project": project},
                    product_name=pj,
                    board_id=d.board_id,
                    os_kind=OS_KIND_LINUX_XOS,
                )

    # 1.2.12：标签归一化（不改探测/identity key，只收敛同族异写的 family 标签）
    raw_label = _s(ident.get("fw_family_label"))
    label = normalize_family_label(raw_label)
    if label and label != raw_label:
        ident["fw_family_label"] = label

    # 1.2.14.1：占位 build_config（仅 brand/device）不落库；需真指纹 platform/build_id。
    bc = ident.get("build_config")
    if not is_real_android_build_config(bc if isinstance(bc, dict) else None):
        # linux identity 的 build_config 走另一套字段，android 才拦；非 dict 也丢弃。
        if kind == OS_KIND_ANDROID or (ident.get("os_kind") == OS_KIND_ANDROID):
            bc = None
            ident = {**ident, "build_config": None}

    changed = (
        d.fw_family_key != ident.get("fw_family_key")
        or d.fw_family_label != ident.get("fw_family_label")
        or d.fw_build_key != ident.get("fw_build_key")
        or (not protect_os and d.os_kind != ident.get("os_kind") and ident.get("os_kind"))
    )
    return {
        "device_id": d.device_id,
        "model_class": d.model_class,
        "protect_os": protect_os,
        "os_kind_before": d.os_kind,
        "os_kind_after": d.os_kind if protect_os else (ident.get("os_kind") or kind),
        "fw_family_key": ident.get("fw_family_key"),
        "fw_family_label": ident.get("fw_family_label"),
        "fw_build_key": ident.get("fw_build_key"),
        "fw_build_id": ident.get("fw_build_id") or d.fw_build_id,
        "fw_built_at": ident.get("fw_built_at") or d.fw_built_at,
        "build_config": bc,
        # 优先用归一化后 identity 的 project，避免把 qmipcsdk 这类 SDK 包名写回设备。
        "product_name": ident.get("product_name") or ident.get("project") or d.project_name,
        # 未经 probe、由 product_type/model_class 回退得到 family → confidence 封顶 50。
        "family_from_fallback": bool(from_fallback or ident.get("family_from_fallback")),
        "changed": changed or not d.fw_family_key,
        "identity": ident,
    }


def plan_backfill(session) -> dict:
    rows: list[dict] = []
    skipped_detail: list[dict] = []
    seed_plans: list[dict] = []
    osv_before = 0
    devices = session.query(Device).all()

    for d in devices:
        if _s(d.os_version):
            osv_before += 1
        seed = _plan_seed_version(session, d)
        seed_plans.append(seed)

        plan = _plan_one(session, d)
        if plan is None:
            skipped_detail.append(
                {
                    "device_id": d.device_id,
                    "display_name": d.display_name,
                    "reason": _skip_reason(d),
                }
            )
            # family 跳过仍可播种
            if seed["changed"]:
                rows.append(
                    {
                        "device_id": d.device_id,
                        "model_class": d.model_class,
                        "protect_os": True,
                        "os_kind_before": d.os_kind,
                        "os_kind_after": d.os_kind,
                        "fw_family_key": d.fw_family_key,
                        "fw_family_label": d.fw_family_label,
                        "fw_build_key": d.fw_build_key,
                        "fw_build_id": d.fw_build_id,
                        "fw_built_at": d.fw_built_at,
                        "build_config": None,
                        "product_name": d.product_name,
                        "family_from_fallback": False,
                        "changed": True,
                        "identity": None,
                        "seed": seed,
                        "family_skipped": True,
                    }
                )
            continue
        plan["seed"] = seed
        plan["family_skipped"] = False
        if seed["changed"]:
            plan["changed"] = True
        rows.append(plan)

    family_counts: Counter = Counter()
    for r in rows:
        if r.get("family_skipped"):
            continue
        family_counts[r["fw_family_label"] or r["fw_family_key"]] += 1

    seeded_osv = sum(1 for s in seed_plans if s.get("seed_os_version"))
    no_fields = sum(1 for s in seed_plans if s.get("no_version_evidence"))
    seed_fw_only = sum(
        1
        for s in seed_plans
        if s.get("changed") and not s.get("seed_os_version") and s.get("seed_fw_build_id")
    )
    osv_after = osv_before + seeded_osv
    # 验收口径：无版本证据 = total - os_version 非空（含「仅非 Android 指纹」仍空 os_version）
    no_evidence = len(devices) - osv_after

    # 每族版本样例（播种后的展示值；缺省用已有 os_version）
    family_version_samples: dict[str, list[str]] = defaultdict(list)
    by_id = {d.device_id: d for d in devices}
    for r in rows:
        if r.get("family_skipped"):
            continue
        label = r.get("fw_family_label") or r.get("fw_family_key") or "（空）"
        d = by_id.get(r["device_id"])
        seed = r.get("seed") or {}
        ver = _s(seed.get("seed_os_version")) or (_s(d.os_version) if d else "")
        if ver and ver not in family_version_samples[label]:
            if len(family_version_samples[label]) < 2:
                family_version_samples[label].append(ver)

    return {
        "device_plan": rows,
        "seed_plans": seed_plans,
        "skipped": len(skipped_detail),
        "skipped_detail": skipped_detail,
        "would_write": sum(1 for r in rows if r["changed"]),
        "family_counts": dict(family_counts),
        "protected_probe_manual": sum(1 for r in rows if r["protect_os"]),
        "os_version_before": osv_before,
        "os_version_after": osv_after,
        "seeded_os_version": seeded_osv,
        "seed_fw_build_id_only": seed_fw_only,
        "no_version_evidence": no_evidence,
        "no_version_fields": no_fields,
        "family_version_samples": dict(family_version_samples),
        "device_total": len(devices),
    }


def _apply_seed(d: Device, seed: dict) -> None:
    if not seed or not seed.get("changed"):
        return
    if seed.get("seed_os_version"):
        d.os_version = seed["seed_os_version"]
    if seed.get("seed_firmware_version"):
        d.firmware_version = seed["seed_firmware_version"]
    if seed.get("seed_fw_build_id"):
        d.fw_build_id = seed["seed_fw_build_id"]
    # os_kind_source 不动；confidence 取 60；追加 seed evidence
    d.probe_confidence = 60
    d.probe_evidence = _append_seed_evidence(
        d.probe_evidence,
        source=seed.get("seed_source") or "unknown",
        snippet=seed.get("seed_snippet") or "",
    )


def apply_backfill(session, plan: dict) -> None:
    for row in plan["device_plan"]:
        d = session.get(Device, row["device_id"])
        if d is None:
            continue
        seed = row.get("seed") or {}
        if row.get("changed") and not row.get("family_skipped"):
            if not row["protect_os"]:
                d.os_kind = row["os_kind_after"]
                if (d.os_kind_source or "") not in ("probe", "manual"):
                    d.os_kind_source = "product_type"
                    if not d.probe_confidence:
                        d.probe_confidence = 50
                if row.get("family_from_fallback"):
                    # 未经 probe 的回退族不得伪装成高置信探测结果。
                    d.probe_confidence = min(d.probe_confidence or 50, 50)
            d.fw_family_key = row["fw_family_key"]
            d.fw_family_label = row["fw_family_label"]
            d.fw_build_key = row["fw_build_key"]
            if row.get("fw_build_id"):
                d.fw_build_id = row["fw_build_id"]
            if row.get("fw_built_at"):
                d.fw_built_at = row["fw_built_at"]
            bc = row.get("build_config")
            if isinstance(bc, dict):
                os_after = row.get("os_kind_after") or d.os_kind or ""
                # Android：仅真指纹（platform/build_id 非空）才写；占位不落库。
                # 其它 os_kind：沿用 identity 产出的 build_config（build-info 摘要）。
                if os_after == OS_KIND_ANDROID:
                    if is_real_android_build_config(bc):
                        d.build_config = json.dumps(bc, ensure_ascii=False)
                else:
                    d.build_config = json.dumps(bc, ensure_ascii=False)
            if row.get("product_name") and not d.product_name:
                d.product_name = row["product_name"]
        # 播种在 family 写完后执行（可覆盖 fw_build_id；不改 os_kind_source）
        _apply_seed(d, seed)
        # 仅 seed、family 未变的行也要落库
        if not row.get("changed") and not seed.get("changed"):
            continue
    session.commit()


def print_stats(plan: dict, *, apply: bool) -> None:
    mode = "APPLY" if apply else "DRY-RUN"
    print(f"[{mode}] device 可写 {plan['would_write']} 台 "
          f"(跳过无法推断={plan['skipped']}，保护 probe/manual={plan['protected_probe_manual']})")
    print(
        f"[{mode}] os_version 播种前非空 {plan['os_version_before']} "
        f"| 播种后非空 {plan['os_version_after']} "
        f"| 本轮播种 {plan['seeded_os_version']} "
        f"| 仅写 fw_build_id {plan['seed_fw_build_id_only']} "
        f"| 无版本证据 {plan['no_version_evidence']} "
        f"(= total {plan['device_total']} − 非空；其中两字段皆空 {plan.get('no_version_fields', '?')})"
    )
    print(f"[{mode}] family 台数表：")
    samples = plan.get("family_version_samples") or {}
    for label, n in sorted(plan["family_counts"].items(), key=lambda x: (-x[1], x[0])):
        vers = samples.get(label) or []
        sample_txt = ("  样例: " + " / ".join(vers)) if vers else "  样例: （无）"
        print(f"  {n:3d}  {label}{sample_txt}")
    skipped_detail = plan.get("skipped_detail") or []
    if skipped_detail:
        print(f"[{mode}] 跳过设备明细（共 {len(skipped_detail)} 台）：")
        for item in skipped_detail:
            print(
                f"  {item['device_id']}  {item['display_name']}  — {item['reason']}"
            )


def run_backfill(session, *, apply: bool = False) -> dict:
    plan = plan_backfill(session)
    if apply:
        apply_backfill(session, plan)
        after = Counter()
        osv_n = 0
        for d in session.query(Device).all():
            after[d.fw_family_label or d.fw_family_key or "（空）"] += 1
            if _s(d.os_version):
                osv_n += 1
        plan["family_counts_after"] = dict(after)
        plan["os_version_after_applied"] = osv_n
    return plan


def plan_clean_placeholder_build_config(session) -> dict:
    """找出 build_config 中 platform/build_type/build_id 全空的记录。"""
    rows: list[dict] = []
    for d in session.query(Device).all():
        bc = _parse_build_config(getattr(d, "build_config", None))
        if bc is None:
            continue
        if not is_placeholder_build_config(bc):
            continue
        rows.append(
            {
                "device_id": d.device_id,
                "display_name": d.display_name,
                "os_kind": d.os_kind,
                "fw_family_label": d.fw_family_label,
                "brand": bc.get("brand"),
                "device": bc.get("device"),
            }
        )
    return {"would_clean": len(rows), "devices": rows}


def apply_clean_placeholder_build_config(session, plan: dict) -> int:
    n = 0
    for row in plan.get("devices") or []:
        d = session.get(Device, row["device_id"])
        if d is None:
            continue
        d.build_config = None
        n += 1
    session.commit()
    return n


def print_clean_stats(plan: dict, *, apply: bool) -> None:
    mode = "APPLY" if apply else "DRY-RUN"
    n = plan.get("would_clean") or 0
    print(f"[{mode}] 将清理 {n} 台占位 build_config（platform/build_type/build_id 全空）")
    for row in plan.get("devices") or []:
        print(
            f"  {row['device_id']}  {row.get('display_name') or ''}  "
            f"os_kind={row.get('os_kind')}  "
            f"brand={row.get('brand')}  device={row.get('device')}  "
            f"family={row.get('fw_family_label') or ''}"
        )


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", required=True, help="SQLite 数据库路径")
    ap.add_argument("--apply", action="store_true", help="真正写库（缺省 dry-run）")
    ap.add_argument(
        "--clean-placeholder-build-config",
        action="store_true",
        help="清理占位 build_config（platform/build_type/build_id 全空→None；默认 dry-run）",
    )
    args = ap.parse_args()

    url = args.db if args.db.startswith("sqlite:///") else f"sqlite:///{args.db}"
    configure(url)
    init_db()
    session = get_session_factory()()
    try:
        from app.migrations import migrate

        migrate(session)
        session.commit()
        if args.clean_placeholder_build_config:
            plan = plan_clean_placeholder_build_config(session)
            print_clean_stats(plan, apply=args.apply)
            if args.apply:
                n = apply_clean_placeholder_build_config(session, plan)
                print(f"已清理 {n} 台。")
            else:
                print("dry-run：未写库；加 --apply 才落库")
            return 0

        plan = run_backfill(session, apply=args.apply)
        print_stats(plan, apply=args.apply)
        if not args.apply:
            print("dry-run：未写库；加 --apply 才落库")
        else:
            print("已写库。写后 family：", plan.get("family_counts_after"))
            print("写后 os_version 非空：", plan.get("os_version_after_applied"))
        return 0
    finally:
        session.close()


if __name__ == "__main__":
    raise SystemExit(main())
