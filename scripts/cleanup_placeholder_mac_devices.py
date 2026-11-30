#!/usr/bin/env python3
"""清理库内占位 MAC 设备行（L4 数据治理，0.54.27）。

默认 ``--dry-run`` 列出命中 ``is_placeholder_mac`` 的 device 行；
``--apply --clear-mac`` 将对应行的 ``mac`` 置为 NULL（不删设备、不 retire）。

不要用 ``wl_merge_mac_conflicts`` 处理本问题。

示例：

  .venv/bin/python scripts/cleanup_placeholder_mac_devices.py --db /data/tres.db
  .venv/bin/python scripts/cleanup_placeholder_mac_devices.py --db /data/tres.db \\
      --apply --clear-mac
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.db import configure, get_session_factory, init_db  # noqa: E402
from app.domain.identity import is_placeholder_mac, mac_match_key  # noqa: E402
from app.models import Device  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", required=True, help="SQLite 数据库路径（sqlite:/// 前缀可省）")
    ap.add_argument("--apply", action="store_true", help="真正写库（缺省 dry-run）")
    ap.add_argument(
        "--clear-mac",
        action="store_true",
        help="配合 --apply：将占位 mac 置为 NULL",
    )
    args = ap.parse_args()

    if args.apply and not args.clear_mac:
        raise SystemExit("--apply 必须同时带 --clear-mac（本脚本仅支持清 mac）")

    url = args.db if args.db.startswith("sqlite:///") else f"sqlite:///{args.db}"
    configure(url)
    init_db()
    session = get_session_factory()()

    try:
        rows = session.query(Device).filter(Device.mac.isnot(None)).all()
        hits = [d for d in rows if is_placeholder_mac(d.mac)]
        if not hits:
            print("无占位 MAC 设备行")
            return 0

        print(f"命中 {len(hits)} 行占位 MAC：")
        for d in hits:
            key = mac_match_key(d.mac) or "-"
            print(
                f"  {d.device_id}  status={d.status}  mac={d.mac}  key={key}  "
                f"ip={d.ip or '-'}  sn={d.sn or '-'}"
            )

        if not args.apply:
            print("dry-run：未写库；加 --apply --clear-mac 才置 mac=NULL")
            return 0

        for d in hits:
            d.mac = None
        session.commit()
        print(f"已将 {len(hits)} 行 mac 置为 NULL")
        return 0
    finally:
        session.close()


if __name__ == "__main__":
    raise SystemExit(main())
