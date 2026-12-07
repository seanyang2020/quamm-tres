"""子路径反代冒烟：/tres201/* 去掉前缀后静态资源应 200 且非空。

覆盖边界（本测不做）：
- TLS / cpolar 侧证书与域名
- WebSocket Upgrade 握手（需真实 ASGI + WS 客户端；线上另测）
- hash 路由前端交互 E2E
"""
from __future__ import annotations

from pathlib import Path

import pytest
from starlette.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
DIST = ROOT / "web" / "dist"
PREFIX = "/tres201"


class PrefixStripASGI:
    """极简前缀代理 ASGI 包装：不修改全局 app，仅本测使用。"""

    def __init__(self, app, prefix: str = PREFIX):
        self.app = app
        self.prefix = prefix.rstrip("/") or PREFIX

    async def __call__(self, scope, receive, send):
        if scope["type"] in ("http", "websocket"):
            path = scope.get("path") or "/"
            if path == self.prefix or path.startswith(self.prefix + "/"):
                scope = dict(scope)
                scope["path"] = path[len(self.prefix) :] or "/"
        await self.app(scope, receive, send)


@pytest.fixture(scope="module")
def dist_ready():
    if not (DIST / "index.html").is_file():
        pytest.skip("web/dist 未构建；先 cd web && npm run build")
    if not (DIST / "shell.html").is_file():
        pytest.skip("web/dist/shell.html 缺失")
    if not (DIST / "vendor" / "xterm.js").is_file():
        pytest.skip("web/dist/vendor/xterm.js 缺失")
    assets = list((DIST / "assets").glob("*.js")) if (DIST / "assets").is_dir() else []
    if not assets:
        pytest.skip("web/dist/assets/*.js 缺失")
    return True


@pytest.fixture
def client(dist_ready, db):
    _ = db
    from app.main import app

    return TestClient(PrefixStripASGI(app, PREFIX))


def test_subpath_shell_html_200(client):
    r = client.get(PREFIX + "/shell.html")
    assert r.status_code == 200, r.text[:200]
    assert len(r.content) > 100
    body = r.content.lower()
    assert b"vendor" in body or b"xterm" in body


def test_subpath_vendor_xterm_200(client):
    r = client.get(PREFIX + "/vendor/xterm.js")
    assert r.status_code == 200
    assert len(r.content) > 100


def test_subpath_assets_js_200(client):
    js_files = sorted((DIST / "assets").glob("*.js"))
    assert js_files, "no assets js"
    name = js_files[0].name
    r = client.get(f"{PREFIX}/assets/{name}")
    assert r.status_code == 200
    assert len(r.content) > 100
