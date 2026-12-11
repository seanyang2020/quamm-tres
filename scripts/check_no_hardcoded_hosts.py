#!/usr/bin/env python3
"""硬编码守卫（1.2.7）：地址字面量 + 凭据字面量。

覆盖范围：app/、scripts/、web/src/、deploy/、systemd/（跳过 node_modules / dist / .venv / var）。

两类规则：
1. 地址：IPv4 / http(s) URL。白名单=行内 ``# config-literal: <理由>``（任意注释语法均可）。
   豁免：URL scheme 片段、回环地址、localhost、docstring 示例。
2. 凭据：``password/secret/api_key/... = "<非占位值>"``。
   白名单=行内 ``guard-allow-secret: <理由>``；占位值（空串、xxx、<...>、$ENV、{{...}}）自动放过。

用法：
    python scripts/check_no_hardcoded_hosts.py            # 扫默认根
    python scripts/check_no_hardcoded_hosts.py app web/src # 指定目录
"""
from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

DEFAULT_ROOTS = ("app", "scripts", "web/src", "deploy", "systemd")
SCAN_SUFFIXES = {".py", ".js", ".mjs", ".vue", ".sh", ".toml", ".conf", ".env", ".yml", ".yaml"}
SKIP_DIRS = {"node_modules", "dist", ".venv", "__pycache__", "var", ".git", "tests"}

_IPV4_RE = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])")
_URL_RE = re.compile(r"https?://[^\s\"'<>]+", re.IGNORECASE)
_CRED_RE = re.compile(
    r"(?i)\b(password|passwd|pwd|secret|api[_-]?key|access[_-]?key|private[_-]?key|token)\b"
    r"[\"']?\s*[:=]\s*[\"']([^\"'\n]{4,})[\"']"
)
_SCHEME_ONLY = {"http://", "https://"}
_LOCAL_HOSTS = {"127.0.0.1", "0.0.0.0"}
_PLACEHOLDER_RE = re.compile(
    r"^(?:|x+|\*+|\.+|…+|CHANGE_?ME|<[^>]*>|\$\{[^}]*\}|\$[A-Z_]+|\{\{[^}]*\}\}|-\s*)$",
    re.IGNORECASE,
)
_MARK_HOST = "config-literal:"
_MARK_SECRET = "guard-allow-secret:"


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


def _scan_python(path: Path) -> list[tuple[int, str, str]]:
    source = path.read_text(encoding="utf-8")
    lines = source.splitlines()
    tree = ast.parse(source, filename=str(path))
    docs = _docstring_lines(tree)
    hits: list[tuple[int, str, str]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
            continue
        value = node.value
        # ---- 地址规则 ----
        if node.lineno not in docs and value not in _SCHEME_ONLY:
            # 去掉回环地址后再判定，避免 "tcp://127.0.0.1:" 这类模板被误报
            probe = _LOOPBACK_RE.sub("", value)
            kinds = []
            if _IPV4_RE.search(probe):
                kinds.append("IPv4")
            real_urls = [
                u for u in _URL_RE.findall(value)
                if not re.match(r"https?://(127\.|0\.0\.0\.0|localhost)", u, re.IGNORECASE)
            ]
            if real_urls:
                kinds.append("URL")
            if kinds and value.strip() not in _LOCAL_HOSTS:
                span = range(node.lineno, (node.end_lineno or node.lineno) + 1)
                if not any(_MARK_HOST in lines[i - 1] for i in span if 0 < i <= len(lines)):
                    hits.append((node.lineno, "/".join(kinds), value[:80]))
        # ---- 凭据规则的 Python 侧：常量出现在 password/secret 类变量赋值里难以判定，
        # 交给下面的整行文本规则统一处理，避免误报。
    return hits


def _scan_text(path: Path) -> list[tuple[int, str, str]]:
    """非 Python 文件 + 所有文件的凭据**文本**规则（逐行）。"""
    hits: list[tuple[int, str, str]] = []
    for idx, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
        if _MARK_SECRET in line:
            continue
        for m in _CRED_RE.finditer(line):
            value = m.group(2).strip()
            if _PLACEHOLDER_RE.match(value):
                continue
            if value.startswith(("os.environ", "settings.", "env(", "process.env")):
                continue
            hits.append((idx, "凭据", f"{m.group(1)} = {value[:6]}***"))
    return hits


_LOOPBACK_RE = re.compile(r"\b127\.\d{1,3}\.\d{1,3}\.\d{1,3}\b|\b0\.0\.0\.0\b")


def _scan_hosts_text(path: Path) -> list[tuple[int, str, str]]:
    """文本规则：只用于非 .py 文件（.py 的 f-string 模板交给 AST 判定）。"""
    hits: list[tuple[int, str, str]] = []
    for idx, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
        if _MARK_HOST in line or line.lstrip().startswith(("#", "//", "<!--", "*")):
            continue
        if "placeholder=" in line:  # UI 输入框示例（如 172.16.60.16）不是运行时地址
            continue
        host_part = None  # noqa: F841 - 保留占位，便于后续扩展
        ips = [ip for ip in _IPV4_RE.findall(line) if not ip.startswith("127.") and ip != "0.0.0.0"]
        kinds = []
        if ips:
            kinds.append("IPv4")
        if _URL_RE.search(line) and any(
            not re.match(r"https?://(127\.0\.0\.1|0\.0\.0\.0|localhost)", u)
            for u in _URL_RE.findall(line)
        ):
            kinds.append("URL")
        if kinds:
            hits.append((idx, "/".join(kinds), line.strip()[:80]))
    return hits


ALLOWLIST_NAME = "scripts/guard_allowlist.txt"


def _load_allowlist() -> list[tuple[str, str]]:
    """读取豁免清单：每行 `glob # 理由`（glob 相对仓库根）。"""
    base = Path(__file__).resolve().parent.parent
    path = base / ALLOWLIST_NAME
    if not path.exists():
        return []
    out: list[tuple[str, str]] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "#" not in line:
            continue
        glob, _, reason = line.partition("#")
        glob = glob.strip()
        if glob:
            out.append((glob, reason.strip()))
    return out


def _allowlisted(rel: str, rules: list[tuple[str, str]]) -> bool:
    from fnmatch import fnmatch

    return any(fnmatch(rel, glob) for glob, _ in rules)


def _iter_files(roots: list[Path]) -> list[Path]:
    out: list[Path] = []
    for root in roots:
        if root.is_file():
            out.append(root)
            continue
        for path in sorted(root.rglob("*")):
            if not path.is_file() or path.suffix not in SCAN_SUFFIXES:
                continue
            if any(part in SKIP_DIRS for part in path.parts):
                continue
            out.append(path)
    return out


def main(argv: list[str]) -> int:
    base = Path(__file__).resolve().parent.parent
    roots = [Path(a) if Path(a).is_absolute() else base / a for a in argv[1:]] or [
        base / r for r in DEFAULT_ROOTS
    ]
    existing = [r for r in roots if r.exists()]
    if not existing:
        print(f"没有可扫描目录：{[str(r) for r in roots]}", file=sys.stderr)
        return 2
    violations: list[str] = []
    allow_rules = _load_allowlist()
    for path in _iter_files(existing):
        rel = path.relative_to(base) if base in path.parents else path
        if _allowlisted(str(rel).replace("\\", "/"), allow_rules):
            continue
        try:
            if path.suffix == ".py":
                for line, kind, value in _scan_python(path):
                    violations.append(f"{rel}:{line}: {kind} 字面量 {value!r}")
            else:
                for line, kind, value in _scan_hosts_text(path):
                    violations.append(f"{rel}:{line}: {kind} 字面量 {value}")
            for line, kind, value in _scan_text(path):
                violations.append(f"{rel}:{line}: {kind}字面量 {value}")
        except (SyntaxError, UnicodeError) as exc:
            print(f"扫描失败 {path}: {exc}", file=sys.stderr)
            return 2
    if violations:
        print("检测到硬编码地址/凭据（行内 `# config-literal: 理由` / `guard-allow-secret: 理由` 可豁免）：",
              file=sys.stderr)
        for item in violations:
            print("  " + item, file=sys.stderr)
        return 1
    print(f"硬编码守卫 OK：{', '.join(str(Path(r).relative_to(base)) if base in Path(r).parents else str(r) for r in existing)} 无未豁免的地址/凭据字面量")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
