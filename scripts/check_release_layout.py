#!/usr/bin/env python3
"""发版布局守卫：确认 release 目录含运行必需的三件产物。

用法：python scripts/check_release_layout.py <release_dir>

发布脚本在打包后调用。缺 VERSION / app/_version.py / web/dist/index.html 任一即退出 1：
历史上半截发布让 /api/version 500、前端只剩一个「v」，这道检查拦住半成品。
"""
from __future__ import annotations

import sys
from pathlib import Path

REQUIRED = ("VERSION", "app/_version.py", "web/dist/index.html")


def check(root: Path) -> list[str]:
    """返回缺失或空的必需相对路径列表。"""
    missing = []
    for rel in REQUIRED:
        item = root / rel
        if not item.is_file() or item.stat().st_size == 0:
            missing.append(rel)
    return missing


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("用法：python scripts/check_release_layout.py <release_dir>", file=sys.stderr)
        return 2
    root = Path(argv[1])
    missing = check(root)
    if missing:
        print("release 布局缺件：" + ", ".join(missing), file=sys.stderr)
        return 1
    print(f"release 布局 OK：{root}（{', '.join(REQUIRED)}）")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
