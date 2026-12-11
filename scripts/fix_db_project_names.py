#!/usr/bin/env python3
"""修正 product_type.db_project_name 中不可达的 http(s) 工程 URL（默认 dry-run）。

- 遍历 product_type.db_project_name，只对 http(s) 值做 url_ok（HEAD）探测；
- 不可达项用列表页启发式给建议：在各级祖先目录的列表页里找与失效 URL 末段
  同名的子目录，拼成 .../同名/ 后再验证可达（例：/versions/nxf7e/nxf7e/ →
  /nxf7e/nxf7e/ 这类同名单级上移）；
- --map TYPE_CODE=URL 可人工指定建议值；脚本不内置任何业务机型/URL；
- 默认 dry-run，只有显式 --apply 才写库并输出 before/after diff。

  python scripts/fix_db_project_names.py --db /data/tres.db
  python scripts/fix_db_project_names.py --db /data/tres.db --apply
  python scripts/fix_db_project_names.py --db /data/tres.db --map SOME_TYPE=http://host/proj/
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import db_source  # noqa: E402
from app.db import configure, get_session_factory, init_db  # noqa: E402
from app.domain.catalog import DomainError  # noqa: E402
from app.models import ProductType  # noqa: E402


def parse_pairs(values: list[str]) -> dict[str, str]:
    """解析可重复的 KEY=URL 覆盖项。"""
    out: dict[str, str] = {}
    for raw in values or []:
        key, sep, value = raw.partition("=")
        key, value = key.strip(), value.strip()
        if not sep or not key or not value.startswith(("http://", "https://")):
            raise SystemExit(f"非法 --map：{raw!r}（应为 TYPE_CODE=http(s)://...）")
        out[key] = value.rstrip("/") + "/"
    return out


def suggest_candidates(url: str, timeout: int = db_source.DEFAULT_TIMEOUT) -> list[str]:
    """列表页启发式：找各级祖先目录下与失效 URL 末段同名的可达子目录。"""
    parsed = urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return []
    root = f"{parsed.scheme}://{parsed.netloc}"
    segments = [s for s in parsed.path.split("/") if s]
    if not segments:
        return []
    leaf = segments[-1]

    out: list[str] = []

    def _add_if_reachable(candidate: str) -> None:
        if (candidate != url and candidate not in out
                and db_source.url_ok(candidate, timeout=timeout)):
            out.append(candidate)

    for depth in range(len(segments)):
        prefix = segments[:depth]
        parent = root + "/" + "/".join(prefix) + "/" if prefix else root + "/"
        try:
            entries = db_source._entries(parent)
        except DomainError:
            continue
        for entry in entries:
            if not entry["is_dir"] or entry["name"] != leaf:
                continue
            candidate = parent.rstrip("/") + "/" + leaf + "/"
            # 同名目录内再套一层同名目录时优先取内层（/versions/x/x/ → /x/x/）
            nested = None
            try:
                inner = db_source._entries(candidate)
                if any(e["is_dir"] and e["name"] == leaf for e in inner):
                    nested = candidate.rstrip("/") + "/" + leaf + "/"
            except DomainError:
                pass
            if nested and db_source.url_ok(nested, timeout=timeout):
                _add_if_reachable(nested)
            else:
                _add_if_reachable(candidate)
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", required=True, help="SQLite 数据库路径（sqlite:/// 前缀可省）")
    ap.add_argument("--apply", action="store_true", help="真正写库（缺省 dry-run 只打印）")
    ap.add_argument("--map", action="append", default=[], metavar="TYPE_CODE=URL",
                    help="人工指定建议 URL，可重复；优先于启发式")
    ap.add_argument("--timeout", type=int, default=db_source.DEFAULT_TIMEOUT,
                    help=f"HTTP 探测超时秒数（默认 {db_source.DEFAULT_TIMEOUT}）")
    args = ap.parse_args()

    overrides = parse_pairs(args.map)
    url = args.db if args.db.startswith("sqlite:///") else f"sqlite:///{args.db}"
    configure(url)
    init_db()
    session = get_session_factory()()
    changes: list[dict] = []
    try:
        for pt in session.query(ProductType).order_by(ProductType.type_code).all():
            before = (pt.db_project_name or "").strip()
            if not before.startswith(("http://", "https://")):
                continue  # 相对工程名/别名/空值不靠 HTTP 判断，留给人核对
            if db_source.url_ok(before, timeout=args.timeout):
                continue

            status = db_source.url_status(before, timeout=args.timeout)
            shown = status if status is not None else "无响应"
            suggestions = [overrides[pt.type_code]] if pt.type_code in overrides else \
                suggest_candidates(before, timeout=args.timeout)
            print(f"[unreachable] {pt.type_code}: {before}（HTTP {shown}）")
            if not suggestions:
                print("  建议：未找到同名可用目录，请人工核对后 --map 指定")
                continue
            for candidate in suggestions:
                print(f"  建议：{candidate}")
            if len(suggestions) == 1:
                changes.append({"type_code": pt.type_code, "before": before,
                                "after": suggestions[0], "row": pt})
            else:
                print("  多个候选：请用 --map TYPE_CODE=URL 明确指定后再 --apply")

        if not changes:
            print("没有可自动修正的条目。")
            return 0
        print(f"\n共 {len(changes)} 条变更：")
        for c in changes:
            print(f"  [{c['type_code']}] {c['before']} -> {c['after']}")
        if not args.apply:
            print("\ndry-run：未写库。确认无误后加 --apply 执行。")
            return 0
        for c in changes:
            c["row"].db_project_name = c["after"]
        session.commit()
        print("\n已写库（--apply）。")
        return 0
    finally:
        session.close()


if __name__ == "__main__":
    raise SystemExit(main())
