#!/usr/bin/env python3
"""手动 / systemd timer 刷新 XOS Daily 固件基线（v1.2.15）。

优先由 worker 每日 04:10 自动跑；本脚本用于：
- 临时手动刷新；
- worker 不便挂 cron 时用 systemd timer 调用。

用法：
  .venv/bin/python scripts/refresh_baselines.py
  .venv/bin/python scripts/refresh_baselines.py --projects framex,liteIPC
  RES_BASELINE_XOS_DAILY_URL=http://…/Daily/XOS/ \\
    .venv/bin/python scripts/refresh_baselines.py
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def main() -> int:
    parser = argparse.ArgumentParser(description="Refresh XOS firmware baselines from Daily")
    parser.add_argument(
        "--base",
        default="",
        help="Daily/XOS 根 URL；默认 RES_BASELINE_XOS_DAILY_URL 或 db_source daily",
    )
    parser.add_argument(
        "--projects",
        default="",
        help="逗号分隔项目过滤；空=全部",
    )
    parser.add_argument("--json", action="store_true", help="打印 JSON 报告")
    args = parser.parse_args()

    from app.db import SessionLocal, init_db
    from app.domain import baseline as baseline_svc
    from app.migrations import migrate
    from app.seed import seed_product_types

    init_db()
    session = SessionLocal()
    try:
        migrate(session)
        seed_product_types(session)
        base = (args.base or "").strip() or baseline_svc.default_daily_base()
        if not base:
            print("ERROR: no Daily base URL configured", file=sys.stderr)
            return 2
        only = [p.strip() for p in args.projects.split(",") if p.strip()] or None
        result = baseline_svc.refresh_xos_baselines(
            session, base, only_projects=only, updated_by="script"
        )
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            print(f"base={base}")
            print(
                f"updated={len(result['updated'])} "
                f"unmatched={len(result['unmatched_projects'])} "
                f"failed={len(result['failed'])}"
            )
            for row in result["updated"]:
                fams = ",".join(row.get("families") or []) or "-"
                print(
                    f"  {row['project']}\t{row['tag']}\t{row.get('built_at') or '-'}\t"
                    f"families={fams}"
                )
            if result["unmatched_projects"]:
                print("unmatched projects:", ", ".join(result["unmatched_projects"][:40]))
                if len(result["unmatched_projects"]) > 40:
                    print(f"  ... +{len(result['unmatched_projects']) - 40} more")
            print("matched families:", ", ".join(result.get("matched_families") or []) or "-")
            print(
                "unmatched families:", ", ".join(result.get("unmatched_families") or []) or "-"
            )
            for f in result["failed"]:
                print(f"FAILED {f.get('project')}: {f.get('error')}", file=sys.stderr)
        return 0 if not result["failed"] else 1
    finally:
        session.close()


if __name__ == "__main__":
    raise SystemExit(main())
