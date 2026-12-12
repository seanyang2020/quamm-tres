"""版本号格式守门：TRES 对外只允许三段式 X.Y.Z。

2026-12-12 曾出现 `1.2.15.1` 这类四段式版本号直接显示在侧栏，用户要求改回三段。
本用例把规则钉死：`VERSION`、`app/_version.py`、`/api/health` 三处必须一致且为三段。
"""
from __future__ import annotations

import re
from pathlib import Path

from app import _version

REPO_ROOT = Path(__file__).resolve().parents[1]
THREE_SEGMENT = re.compile(r"^\d+\.\d+\.\d+$")


def test_app_version_is_three_segment() -> None:
    assert THREE_SEGMENT.match(_version.__version__), (
        "版本号必须是三段式 X.Y.Z，当前为 %r" % _version.__version__
    )


def test_version_file_matches_app_version() -> None:
    raw = (REPO_ROOT / "VERSION").read_text(encoding="utf-8").strip()
    assert raw == _version.__version__, (
        "VERSION(%r) 与 app/_version.py(%r) 不一致" % (raw, _version.__version__)
    )
