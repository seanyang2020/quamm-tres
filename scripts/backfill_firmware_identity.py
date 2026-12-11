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
)
from app.domain.os_probe import (  # noqa: E402
    OS_KIND_ANDROID,
    OS_KIND_LINUX,
    OS_KIND_LINUX_XOS,
    OS_KIND_UNKNOWN,
    PRODUCT_TYPE_OS_KIND,
)
from app.models import Device, ProductType  # noqa: E402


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
            # 无法拆分时仍给稳定 key（按机型名，仅作回填兜底）
            props["device"] = d.model_class
            props["brand"] = props["brand"] or "android"
        ident = identity_from_android_props(props)
    else:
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
                "project": bi.get("project") or cfg.get("product_name") or d.project_name,
                "platform": bi.get("platform"),
                "product_name": d.project_name,
            }
        project = (
            (bi.get("project") if bi else None)
            or d.project_name
            or (cfg.get("product_name") if cfg else None)
            or d.model_class
        )
        if kind not in (OS_KIND_LINUX_XOS, OS_KIND_LINUX):
            if kind == OS_KIND_UNKNOWN and project:
                kind = OS_KIND_LINUX_XOS if (bi or cfg.get("state") == "fingerprinted") else kind
        if kind == OS_KIND_UNKNOWN:
            return None
        if kind == OS_KIND_LINUX:
            ident = identity_from_linux_config(
                {"project": project or "linux"},
                product_name=d.project_name,
                os_kind=OS_KIND_LINUX,
            )
        else:
            ident = identity_from_linux_config(
                bi,
                product_name=d.project_name,
                board_id=d.board_id,
                os_kind=OS_KIND_LINUX_XOS,
                db_config=db_config,
            )
            if not (bi or db_config) and project:
                ident = identity_from_linux_config(
                    {"project": project},
                    product_name=d.project_name,
                    board_id=d.board_id,
                    os_kind=OS_KIND_LINUX_XOS,
                )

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
        "product_name": ident.get("product_name") or d.project_name,
        "changed": changed or not d.fw_family_key,
        "identity": ident,
    }


def plan_backfill(session) -> dict:
    rows: list[dict] = []
    skipped = 0
    for d in session.query(Device).all():
        plan = _plan_one(session, d)
        if plan is None:
            skipped += 1
            continue
        rows.append(plan)

    family_counts: Counter = Counter()
    for r in rows:
        family_counts[r["fw_family_label"] or r["fw_family_key"]] += 1

    return {
        "device_plan": rows,
        "skipped": skipped,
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
