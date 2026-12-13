"""TRES shell-newline 透传：GET/PUT 鉴权与端侧代理（mock HTTP，不连真机）。"""
from __future__ import annotations

import io
import json
from urllib.error import HTTPError, URLError

import pytest
from starlette.testclient import TestClient

from app import web_auth
from app.constants import DeviceStatus, HealthLevel
from app.migrations import migrate
from app.models import (
    Credential,
    Device,
    Principal,
    WireLogNode,
    WireLogPortBinding,
)
from app.utils import hash_token, new_token, token_prefix, utcnow
from app.secret_crypto import encrypt_secret


NODE_ID = "wl_nl_01"
COM_NAME = "COM16"
PORT_SN = "SN-NL-001"
HUB_TOKEN = "hub-local-token-nl"


@pytest.fixture
def session(db):
    s = db.session()
    migrate(s)
    yield s
    s.close()


@pytest.fixture
def client(db):
    s = db.session()
    try:
        migrate(s)
    finally:
        s.close()
    from app.main import app

    return TestClient(app)


@pytest.fixture
def admin_cookie(db):
    s = db.session()
    try:
        cred = s.query(Credential).filter_by(role="admin").first()
        if cred is None:
            cred = s.query(Credential).first()
            assert cred is not None
            p = s.get(Principal, cred.principal_id)
            p.is_admin = True
            cred.role = "admin"
            s.commit()
        return {web_auth.SESSION_COOKIE: web_auth.make_session(cred.id)}
    finally:
        s.close()


@pytest.fixture
def user_cookie(db):
    s = db.session()
    try:
        p = s.query(Principal).filter(Principal.email == "user01@corp.com").one()
        cred = s.query(Credential).filter(Credential.principal_id == p.id).first()
        assert cred is not None
        return {web_auth.SESSION_COOKIE: web_auth.make_session(cred.id)}
    finally:
        s.close()


def _add_node(
    session,
    *,
    node_id: str = NODE_ID,
    com_name: str | None = COM_NAME,
    bound_device_id: str | None = None,
    slot: int = 1,
) -> WireLogNode:
    plain = new_token()
    now = utcnow()
    node = WireLogNode(
        node_id=node_id,
        display_name="nl-node",
        model_class="pc",
        node_token_hash=hash_token(plain),
        token_prefix=token_prefix(plain),
        token_cipher=encrypt_secret(plain),
        hmac_key="ab" * 16,
        status="online",
        ip="172.16.10.99",
        caps_json={"local_token": HUB_TOKEN, "raw_tcp_port": 9001},
        config_json={"http_port": 8787, "advertise_host": "172.16.10.99"},
        provisioned_at=now,
        created_at=now,
    )
    session.add(node)
    session.flush()
    session.add(
        WireLogPortBinding(
            node_id=node_id,
            slot=slot,
            bound_device_id=bound_device_id,
            endpoint="tcp://127.0.0.1:9216",
            health_state="online",
            baud=115200,
            com_name=com_name,
        )
    )
    session.commit()
    return node


def _add_device(session, device_id: str = "dev_nl_01") -> Device:
    now = utcnow()
    d = Device(
        device_id=device_id,
        display_name=device_id,
        model_class=None,
        status=DeviceStatus.AVAILABLE,
        health_level=HealthLevel.L3,
        owner="t",
        source="mock",
        created_at=now,
    )
    session.add(d)
    session.commit()
    return d


def _path(slot: int = 1, node_id: str = NODE_ID) -> str:
    return f"/api/wirelog/nodes/{node_id}/ports/{slot}/shell-newline"


class _FakeResp:
    def __init__(self, payload, status: int = 200):
        raw = json.dumps(payload).encode("utf-8") if payload is not None else b""
        self._raw = raw
        self.status = status

    def read(self):
        return self._raw

    def getcode(self):
        return self.status

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _patch_hub(monkeypatch, handler):
    """handler(method, url, headers, body) -> FakeResp | raise."""

    def fake_urlopen(req, timeout=None):  # noqa: ARG001
        method = getattr(req, "method", None) or "GET"
        data = req.data
        body = None
        if data:
            body = json.loads(data.decode("utf-8"))
        headers = {k: v for k, v in req.header_items()}
        # 不得把 token 打进异常信息以外的可见处；这里只断言头存在
        assert headers.get("X-auth-token") or headers.get("X-Auth-Token") or any(
            k.lower() == "x-auth-token" for k in headers
        )
        return handler(method, req.full_url, headers, body)

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)


def test_get_shell_newline_ok(client, session, admin_cookie, monkeypatch):
    _add_node(session)

    def handler(method, url, headers, body):
        assert method == "GET"
        assert url.endswith("/api/ports")
        assert HUB_TOKEN not in url
        return _FakeResp(
            {
                "ports": [
                    {
                        "sn": PORT_SN,
                        "com": COM_NAME,
                        "display_newline": "normalize",
                        "enter_newline": "lf",
                    }
                ]
            }
        )

    _patch_hub(monkeypatch, handler)
    r = client.get(_path(), cookies=admin_cookie)
    assert r.status_code == 200, r.text
    data = r.json()
    assert data == {
        "display_newline": "normalize",
        "enter_newline": "lf",
        "source": "endpoint",
        "sn": PORT_SN,
    }
    assert HUB_TOKEN not in r.text


def test_get_shell_newline_endpoint_unreachable(client, session, admin_cookie, monkeypatch):
    _add_node(session)

    def boom(*_a, **_k):
        raise URLError("timed out")

    monkeypatch.setattr("urllib.request.urlopen", boom)
    r = client.get(_path(), cookies=admin_cookie)
    assert r.status_code == 503, r.text
    detail = r.json()["detail"]
    assert detail["code"] == "ENDPOINT_UNREACHABLE"
    assert "message" in detail


def test_get_shell_newline_requires_login(client, session):
    _add_node(session)
    r = client.get(_path())
    assert r.status_code == 401


def test_put_shell_newline_forbidden_without_lease(
    client, session, user_cookie, monkeypatch
):
    """绑定了设备且无活跃租约 → PUT 403（与 shell can_write 一致）。"""
    _add_device(session, "dev_nl_busy")
    _add_node(session, bound_device_id="dev_nl_busy")

    def handler(*_a, **_k):
        raise AssertionError("无权时不应打到端侧")

    _patch_hub(monkeypatch, handler)
    r = client.put(
        _path(),
        cookies=user_cookie,
        json={"display_newline": "raw", "enter_newline": "crlf"},
    )
    assert r.status_code == 403, r.text
    assert r.json()["detail"]["code"] == "SHELL_WRITE_DENIED"


def test_put_shell_newline_ok(client, session, admin_cookie, monkeypatch):
    """admin 无租约时自动短租，可写；mock 端侧 PUT params。"""
    _add_device(session, "dev_nl_rw")
    _add_node(session, bound_device_id="dev_nl_rw")
    calls: list[tuple] = []

    def handler(method, url, headers, body):
        calls.append((method, url, body))
        if method == "GET" and url.endswith("/api/ports"):
            return _FakeResp(
                {
                    "ports": [
                        {
                            "sn": PORT_SN,
                            "com_name": COM_NAME,
                            "display_newline": "auto",
                            "enter_newline": "cr",
                        }
                    ]
                }
            )
        if method == "PUT" and f"/api/ports/{PORT_SN}/params" in url:
            assert body == {
                "display_newline": "normalize",
                "enter_newline": "lf",
            }
            return _FakeResp(
                {
                    "display_newline": "normalize",
                    "enter_newline": "lf",
                    "sn": PORT_SN,
                }
            )
        raise AssertionError(f"unexpected {method} {url}")

    _patch_hub(monkeypatch, handler)
    r = client.put(
        _path(),
        cookies=admin_cookie,
        json={"display_newline": "normalize", "enter_newline": "lf"},
    )
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["display_newline"] == "normalize"
    assert data["enter_newline"] == "lf"
    assert data["source"] == "endpoint"
    assert data["sn"] == PORT_SN
    assert HUB_TOKEN not in r.text
    assert any(c[0] == "PUT" for c in calls)


def test_get_shell_newline_port_not_matched_409(client, session, admin_cookie, monkeypatch):
    _add_node(session)

    def handler(method, url, headers, body):
        return _FakeResp(
            {
                "ports": [
                    {
                        "sn": "OTHER",
                        "com": "COM99",
                        "display_newline": "auto",
                        "enter_newline": "cr",
                    }
                ]
            }
        )

    _patch_hub(monkeypatch, handler)
    r = client.get(_path(), cookies=admin_cookie)
    assert r.status_code == 409, r.text
    assert r.json()["detail"]["code"] == "PORT_NOT_MATCHED"


def test_get_shell_newline_binding_missing_404(client, session, admin_cookie):
    _add_node(session)
    r = client.get(_path(slot=9), cookies=admin_cookie)
    assert r.status_code == 404, r.text
    assert r.json()["detail"]["code"] == "BINDING_NOT_FOUND"


def test_get_shell_newline_com_name_missing_409(client, session, admin_cookie, monkeypatch):
    _add_node(session, com_name=None)

    def handler(*_a, **_k):
        raise AssertionError("无 com_name 不应打端侧")

    _patch_hub(monkeypatch, handler)
    r = client.get(_path(), cookies=admin_cookie)
    assert r.status_code == 409, r.text
    assert r.json()["detail"]["code"] == "COM_NAME_MISSING"


def test_put_endpoint_http_error_502(client, session, admin_cookie, monkeypatch):
    _add_node(session)  # 未绑设备 → 无租约门禁

    def handler(method, url, headers, body):
        if method == "GET":
            return _FakeResp(
                {
                    "ports": [
                        {
                            "sn": PORT_SN,
                            "com": COM_NAME,
                            "display_newline": "auto",
                            "enter_newline": "cr",
                        }
                    ]
                }
            )
        raise HTTPError(
            url,
            400,
            "bad",
            hdrs=None,
            fp=io.BytesIO(b'{"message":"bad params"}'),
        )

    _patch_hub(monkeypatch, handler)
    r = client.put(
        _path(),
        cookies=admin_cookie,
        json={"display_newline": "raw", "enter_newline": "cr"},
    )
    assert r.status_code == 502, r.text
    assert r.json()["detail"]["code"] == "ENDPOINT_REJECTED"
