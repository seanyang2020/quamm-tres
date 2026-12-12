#!/usr/bin/env python3
"""回填设备固件品类身份（fw_family_*）（默认 dry-run）。

优先：TRES 已有 ``eng_config`` / consistency config 指纹（fingerprinted → sha8+defconfig_short）；
legacy：用 ``/etc/product_name`` 等价字段（``device.project_name``）推断。
不覆盖 ``os_kind_source in (probe, manual)`` 的 os_kind；但可补空的 family 字段。
``--apply`` 才写库。

  .venv/bin/python scripts/backfill_firmware_identity.py --db quamm_res.db
  .venv/bin/python scripts/backfill_firmware_identity.py --db quamm_res.db --apply
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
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
)
from app.models import Device, ProductType  # noqa: E402


def _s(v) -> str:
    return str(v).strip() if v is not None else ""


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
        "build_config": ident.get("build_config"),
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
    for d in session.query(Device).all():
        plan = _plan_one(session, d)
        if plan is None:
            skipped_detail.append(
                {
                    "device_id": d.device_id,
                    "display_name": d.display_name,
                    "reason": _skip_reason(d),
                }
            )
            continue
        rows.append(plan)

    family_counts: Counter = Counter()
    for r in rows:
        family_counts[r["fw_family_label"] or r["fw_family_key"]] += 1

    return {
        "device_plan": rows,
        "skipped": len(skipped_detail),
        "skipped_detail": skipped_detail,
        "would_write": sum(1 for r in rows if r["changed"]),
        "family_counts": dict(family_counts),
        "protected_probe_manual": sum(1 for r in rows if r["protect_os"]),
    }


def apply_backfill(session, plan: dict) -> None:
    for row in plan["device_plan"]:
        if not row["changed"]:
            continue
        d = session.get(Device, row["device_id"])
        if d is None:
            continue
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
        if bc is not None:
            d.build_config = json.dumps(bc, ensure_ascii=False)
        if row.get("product_name") and not d.product_name:
            d.product_name = row["product_name"]
    session.commit()


def print_stats(plan: dict, *, apply: bool) -> None:
    mode = "APPLY" if apply else "DRY-RUN"
    print(f"[{mode}] device 可写 {plan['would_write']} 台 "
          f"(跳过无法推断={plan['skipped']}，保护 probe/manual={plan['protected_probe_manual']})")
    print(f"[{mode}] family 台数表：")
    for label, n in sorted(plan["family_counts"].items(), key=lambda x: (-x[1], x[0])):
        print(f"  {n:3d}  {label}")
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
        for d in session.query(Device).all():
            after[d.fw_family_label or d.fw_family_key or "（空）"] += 1
        plan["family_counts_after"] = dict(after)
    return plan


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", required=True, help="SQLite 数据库路径")
    ap.add_argument("--apply", action="store_true", help="真正写库（缺省 dry-run）")
    args = ap.parse_args()

    url = args.db if args.db.startswith("sqlite:///") else f"sqlite:///{args.db}"
    configure(url)
    init_db()
    session = get_session_factory()()
    try:
        from app.migrations import migrate

        migrate(session)
        session.commit()
        plan = run_backfill(session, apply=args.apply)
        print_stats(plan, apply=args.apply)
        if not args.apply:
            print("dry-run：未写库；加 --apply 才落库")
        else:
            print("已写库。写后 family：", plan.get("family_counts_after"))
        return 0
    finally:
        session.close()


if __name__ == "__main__":
    raise SystemExit(main())
