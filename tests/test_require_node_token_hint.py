"""1.2.4：require_node 错误 token → 401 + NODE_TOKEN_INVALID/hint。"""
from __future__ import annotations

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from app import web_auth
from app.domain import wirelog
from app.migrations import migrate


@pytest.fixture
def session(db):
    s = db.session()
    migrate(s)
    yield s
    s.close()


def _request_with_bearer(token: str) -> Request:
    raw = f"Bearer {token}".encode("utf-8")
    return Request({
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/api/test",
        "raw_path": b"/api/test",
        "query_string": b"",
        "headers": [(b"authorization", raw)],
        "client": ("127.0.0.1", 12345),
        "server": ("test", 80),
    })


def test_require_node_invalid_token_has_code_hint(session):
    web_auth._invalid_token_warned.clear()
    wirelog.provision_host(session, display_name="tok-hint", operator="t")
    req = _request_with_bearer("rr_this_is_not_a_valid_node_token_xx")
    with pytest.raises(HTTPException) as ei:
        web_auth.require_node(req, session)
    assert ei.value.status_code == 401
    detail = ei.value.detail
    assert isinstance(detail, dict)
    assert detail.get("code") == "NODE_TOKEN_INVALID"
    assert "hint" in detail
    assert "重新签发" in detail["hint"] or "apply" in detail["hint"]
