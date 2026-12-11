#!/usr/bin/env python3
"""按机型回填 product_type.os_kind 与 device.os_kind（默认 dry-run）。

规则见方案 2.3 / app.domain.os_probe.PRODUCT_TYPE_OS_KIND：
- 先写 product_type.os_kind；
- 再按机型回填 device.os_kind，默认 os_kind_source='product_type'，probe_confidence=50；
- bmglass 等（PRODUCT_TYPE_OS_KIND_MANUAL_SOURCE）写 os_kind_source='manual'；
- **不覆盖** 已有 os_kind_source 为 manual / probe 的设备行；
- 未映射机型保持 unknown。

  .venv/bin/python scripts/backfill_os_kind.py --db quamm_res.db
  .venv/bin/python scripts/backfill_os_kind.py --db quamm_res.db --apply
"""
from __future__ import annotations

import argparse
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.db import configure, get_session_factory, init_db  # noqa: E402
from app.domain.os_probe import (  # noqa: E402
    OS_KIND_UNKNOWN,
    PRODUCT_TYPE_OS_KIND,
    PRODUCT_TYPE_OS_KIND_MANUAL_SOURCE,
)
from app.models import Device, ProductType  # noqa: E402


def _source_for_model(model_class: str | None) -> str:
    if (model_class or "") in PRODUCT_TYPE_OS_KIND_MANUAL_SOURCE:
        return "manual"
    return "product_type"


def plan_backfill(session) -> dict:
    """计算回填计划（不写库）。"""
    pt_updates: list[tuple[str, str, str]] = []  # type_code, before, after
    for pt in session.query(ProductType).order_by(ProductType.type_code).all():
        mapped = PRODUCT_TYPE_OS_KIND.get(pt.type_code)
        if not mapped:
            continue
        before = (pt.os_kind or OS_KIND_UNKNOWN).strip() or OS_KIND_UNKNOWN
        if before != mapped:
            pt_updates.append((pt.type_code, before, mapped))

    # 设备：按 model_class 映射；跳过 manual/probe
    device_plan: list[dict] = []
    skipped_manual = 0
    skipped_probe = 0
    for d in session.query(Device).all():
        src = (d.os_kind_source or "").strip()
        if src == "manual":
            skipped_manual += 1
            continue
        if src == "probe":
            skipped_probe += 1
            continue
        mapped = PRODUCT_TYPE_OS_KIND.get(d.model_class or "")
        target = mapped or OS_KIND_UNKNOWN
        want_src = _source_for_model(d.model_class)
        before = d.os_kind
        device_plan.append(
            {
                "device_id": d.device_id,
                "model_class": d.model_class,
                "before": before,
                "after": target,
                "want_source": want_src,
                "changed": before != target or src != want_src,
            }
        )

    family_after = Counter()
    for row in device_plan:
        family_after[row["after"]] += 1
    # 把跳过的 manual/probe 也计入统计（读当前值）
    for d in session.query(Device).all():
        src = (d.os_kind_source or "").strip()
        if src in ("manual", "probe"):
            family_after[d.os_kind or OS_KIND_UNKNOWN] += 1

    return {
        "product_type_updates": pt_updates,
        "device_plan": device_plan,
        "skipped_manual": skipped_manual,
        "skipped_probe": skipped_probe,
        "family_counts": dict(family_after),
        "would_write_devices": sum(1 for r in device_plan if r["changed"]),
    }


def apply_backfill(session, plan: dict) -> None:
    pt_map = {code: after for code, _before, after in plan["product_type_updates"]}
    # 即使 before==after，映射表内机型也统一写成映射值（幂等）
    for type_code, mapped in PRODUCT_TYPE_OS_KIND.items():
        pt = session.get(ProductType, type_code)
        if pt is None:
            continue
        pt.os_kind = mapped
        # 顺带把未在 updates 列表里、但值已正确的也盖一次（幂等）
        _ = pt_map.get(type_code)

    for row in plan["device_plan"]:
        want_src = row.get("want_source") or _source_for_model(row.get("model_class"))
        d = session.get(Device, row["device_id"])
        if d is None:
            continue
        # plan 已跳过既有 manual/probe；此处再防一次
        if (d.os_kind_source or "") in ("manual", "probe"):
            continue
        d.os_kind = row["after"]
        d.os_kind_source = want_src
        if row["changed"]:
            d.probe_confidence = 50
        elif not d.probe_confidence:
            d.probe_confidence = 50

    session.commit()


def print_stats(plan: dict, *, apply: bool) -> None:
    mode = "APPLY" if apply else "DRY-RUN"
    print(f"[{mode}] product_type 将更新 {len(plan['product_type_updates'])} 条：")
    for code, before, after in plan["product_type_updates"]:
        print(f"  {code}: {before} -> {after}")
    print(
        f"[{mode}] device 可写 {plan['would_write_devices']} 台 "
        f"(跳过 manual={plan['skipped_manual']} probe={plan['skipped_probe']})"
    )
    print(f"[{mode}] family 台数统计：")
    for kind, n in sorted(plan["family_counts"].items(), key=lambda x: (-x[1], x[0])):
        print(f"  {kind}: {n}")


def run_backfill(session, *, apply: bool = False) -> dict:
    """供单测与 CLI 共用。"""
    plan = plan_backfill(session)
    if apply:
        apply_backfill(session, plan)
        # 再统计一次写后分布
        after = Counter()
        for d in session.query(Device).all():
            after[d.os_kind or OS_KIND_UNKNOWN] += 1
        plan["family_counts_after"] = dict(after)
    return plan


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", required=True, help="SQLite 数据库路径（sqlite:/// 前缀可省）")
    ap.add_argument("--apply", action="store_true", help="真正写库（缺省 dry-run）")
    args = ap.parse_args()

    url = args.db if args.db.startswith("sqlite:///") else f"sqlite:///{args.db}"
    configure(url)
    init_db()
    session = get_session_factory()()
    try:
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
