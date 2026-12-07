"""门禁：禁止前端根路径资源/跳转；appBase 行为用例。

理由：把 appBase 放在 web/src/appBase.js（App.vue import + shell.html 内联镜像），
测试侧用 Python 镜像同一算法做行为断言，避免为单测引入 Node 运行时依赖；
同时对 App.vue / shell.html 做文本级扫描，防止回归手拼 '/'。
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP_VUE = ROOT / "web" / "src" / "App.vue"
SHELL_HTML = ROOT / "web" / "public" / "shell.html"
APP_BASE_JS = ROOT / "web" / "src" / "appBase.js"


def app_base(pathname: str | None) -> str:
    """与 web/src/appBase.js 同算法（Python 镜像）。"""
    p = "/" if pathname is None or pathname == "" else str(pathname)
    if not p.startswith("/"):
        p = "/" + p
    if p.endswith("/"):
        return p
    i = p.rfind("/")
    last = p[i + 1 :]
    if "." in last:
        return (p[: i + 1] or "/")
    return p + "/"


def app_url(path: str, pathname: str | None = None) -> str:
    base = app_base(pathname)
    rel = str(path or "").lstrip("/")
    return base + rel


def test_app_base_js_exists_and_exports():
    text = APP_BASE_JS.read_text(encoding="utf-8")
    assert "export function appBase" in text
    assert "export function appUrl" in text


def test_app_base_behavior_cases():
    assert app_base("/tres201/") == "/tres201/"
    assert app_base("/") == "/"
    assert app_base("/tres201") == "/tres201/"  # SPA 目录无尾斜杠
    assert app_base("/tres201/shell.html") == "/tres201/"
    assert app_base("") == "/"
    assert app_url("shell.html?x=1", "/tres201/") == "/tres201/shell.html?x=1"
    assert app_url("/api/foo", "/tres201") == "/tres201/api/foo"
    assert app_url("api/wirelog/nodes/n/ports/1/shell", "/tres201/shell.html") == (
        "/tres201/api/wirelog/nodes/n/ports/1/shell"
    )


def test_app_vue_no_root_path_literals():
    text = APP_VUE.read_text(encoding="utf-8")
    assert "from './appBase.js'" in text or 'from "./appBase.js"' in text
    assert "appUrl(" in text
    # 禁止典型根路径逃逸
    banned = [
        r"window\.open\('/",
        r'window\.open\("/',
        r'href="/',
        r"href='/",
        r'src="/',
        r"src='/",
    ]
    for pat in banned:
        hits = re.findall(pat, text)
        assert not hits, f"App.vue 仍含根路径引用 {pat!r}: {hits}"


def test_shell_html_relative_vendor_and_ws_base():
    text = SHELL_HTML.read_text(encoding="utf-8")
    assert 'href="vendor/xterm.css"' in text
    assert 'src="vendor/xterm.js"' in text
    assert 'src="vendor/addon-fit.js"' in text
    assert 'href="/vendor/' not in text
    assert 'src="/vendor/' not in text
    assert "function appBase" in text
    assert "appUrl(" in text
    # WS 必须经 base，不得写死根路径 '/api/wirelog/...'
    assert "'/api/wirelog" not in text
    assert '"/api/wirelog' not in text
    assert "api/wirelog/nodes/" in text
    assert "base=" in text  # 页脚排障
