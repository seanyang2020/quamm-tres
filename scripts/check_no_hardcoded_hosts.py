#!/usr/bin/env python3
"""硬编码地址守卫：扫 app/ 下 Python 源码里的 IPv4 / http(s) 字面量。

白名单：在触发行行内写 ``# config-literal: <理由>``。
豁免：URL scheme 片段（"http://"）、本机回环（127.0.0.1 / 0.0.0.0 / localhost）、docstring 示例。

用法：python scripts/check_no_hardcoded_hosts.py [root]   # root 默认 <仓库>/app
"""
from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

_IPV4_RE = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])")
_URL_RE = re.compile(r"https?://[^\s\"'<>]+", re.IGNORECASE)
_SCHEME_ONLY = {"http://", "https://"}
_LOCAL_HOSTS = {"127.0.0.1", "0.0.0.0"}
_MARK = "# config-literal:"


def _docstring_lines(tree: ast.AST) -> set[int]:
    """收集 docstring 占据的行号（文档示例不视为运行时地址）。"""
    out: set[int] = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        body = getattr(node, "body", [])
        if not body:
            continue
        first = body[0]
        if (
            isinstance(first, ast.Expr)
            and isinstance(first.value, ast.Constant)
            and isinstance(first.value.value, str)
        ):
            doc = first.value
            out.update(range(doc.lineno, (doc.end_lineno or doc.lineno) + 1))
    return out


def _find_literals(path: Path) -> list[tuple[int, str, str]]:
    source = path.read_text(encoding="utf-8")
    lines = source.splitlines()
    tree = ast.parse(source, filename=str(path))
    docs = _docstring_lines(tree)
    hits: list[tuple[int, str, str]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
            continue
        if node.lineno in docs:
            continue
        value = node.value
        if value in _SCHEME_ONLY:
            continue
        kinds = []
        if _IPV4_RE.search(value):
            kinds.append("IPv4")
        if _URL_RE.search(value):
            kinds.append("URL")
        if not kinds:
            continue
        if value.strip() in _LOCAL_HOSTS:
            continue
        if "localhost" in value and not _IPV4_RE.search(value):
            continue
        span = range(node.lineno, (node.end_lineno or node.lineno) + 1)
        if any(_MARK in lines[i - 1] for i in span if 0 < i <= len(lines)):
            continue
        hits.append((node.lineno, "/".join(kinds), value[:80]))
    return sorted(hits)


def main(argv: list[str]) -> int:
    root = Path(argv[1]) if len(argv) > 1 else Path(__file__).resolve().parent.parent / "app"
    if not root.is_dir():
        print(f"目录不存在：{root}", file=sys.stderr)
        return 2
    violations = []
    for path in sorted(root.rglob("*.py")):
        try:
            hits = _find_literals(path)
        except (SyntaxError, UnicodeError) as exc:
            print(f"扫描失败 {path}: {exc}", file=sys.stderr)
            return 2
        for line, kind, value in hits:
            rel = path.relative_to(root.parent) if root.parent in path.parents else path
            violations.append(f"{rel}:{line}: {kind} 字面量 {value!r}")
    if violations:
        print("检测到硬编码地址（行内加 `# config-literal: <理由>` 可豁免）：", file=sys.stderr)
        for item in violations:
            print("  " + item, file=sys.stderr)
        return 1
    print(f"硬编码地址守卫 OK：{root} 无未豁免的 IPv4/http(s) 字面量")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
