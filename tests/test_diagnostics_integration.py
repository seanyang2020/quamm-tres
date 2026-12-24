import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import diagnostics as routes
from app.domain.diagnostics import Runtime
from app.web_auth import require_admin


@pytest.mark.parametrize("mode", ["snapshot", "trace"])
def test_paired_read_only_lifecycle(monkeypatch, mode):
    monkeypatch.syspath_prepend(
        os.getenv(
            "DESKSERIALHUB_ROOT",
            str(Path(__file__).resolve().parents[1] / "vendor/deskserialhub"),
        )
    )
    from registrar.diagnostics import Bridge, NodeClient, EDITION
    from registrar.diag_client import HttpResponse

    token = "fake-diagnostic-" + "a" * 32
    origin = "https://diag.example.test"
    rt = Runtime(
        dict(
            site="lab",
            origins=[origin],
            nodes={
                "n1": dict(
                    edition=EDITION, sha256=hashlib.sha256(token.encode()).hexdigest()
                )
            },
        )
    )
    monkeypatch.setattr(routes, "runtime", rt)
    app = FastAPI()
    app.include_router(routes.router, prefix="/api")
    app.dependency_overrides[require_admin] = lambda: SimpleNamespace(
        email="admin", assist_id=None
    )
    web = TestClient(app, base_url=origin, headers={"Origin": origin})

    class Http:
        def request(self, method, url, headers, body, timeout):
            resp = web.request(method, url, headers=headers, content=body)
            assert resp.status_code == 200, (url, resp.text)
            return HttpResponse(resp.status_code, resp.content, url=url)

    bridge = Bridge(NodeClient(origin, token, http_transport=Http()), "n1", "lab")
    bridge.worker.prefer_wss = False
    bridge.collect(
        [
            dict(
                com="COM4",
                online=True,
                reg_enabled=True,
                sn="secret-adapter",
                tcp_endpoint="tcp://ignored",
            ),
            dict(com="COM5", online=True, sn="another"),
        ],
        [],
        {"COM5": "串口被占用"},
    )
    hello = bridge.decorate(dict(node_id="n1"))
    assert "secret-adapter" not in str(hello)
    assert rt.hint(hello, {}) == {"diag_pending": False}
    base = "/api/diagnostics/sessions"
    payload = dict(
        node_id="n1",
        ports=["COM4"],
        mode=mode,
        reason="registration",
        ticket_ref="test001",
    )
    assert web.post(base, json=dict(payload, ports=["COM7"])).status_code == 403
    r = web.post(base, json=payload)
    assert r.status_code == 200, r.text
    sid = r.json()["session_id"]
    assert web.post("/api/diagnostics/claim", json={}).status_code == 403
    bridge.observe(rt.hint(hello, {}), "heartbeat")
    for _ in range(3):
        bridge.worker.run_once()
    data = web.get(base + "/" + sid).json()
    assert data.get("snapshot"), (data, bridge.worker.state, bridge.worker.stats)
    assert data["snapshot"]["ports"][0]["com"] == "COM4"
    events = web.get(base + "/" + sid + "/events").json()
    assert "secret-adapter" not in str(events) and "COM5" not in str(events)
    assert events["ack_seq"] >= 1
    with pytest.raises(PermissionError):
        rt.status(rt.operator("other"), sid)
    if mode == "trace":
        assert web.post(base + "/" + sid + "/stop").status_code == 200
        assert web.get(base + "/" + sid + "/events").status_code == 403
        bridge.worker.run_once()
        assert bridge.worker.state == "revoked"
    else:
        assert data["state"] == "completed"


def test_wss_fenced_publisher_and_mcp(monkeypatch):
    from app.api.diag_stream import create_diag_stream_router
    from app.domain import diagnostics
    from app.mcp import server

    token = "test-token-" + "b" * 32
    origin = "https://diag.example.test"
    rt = Runtime(
        dict(
            site="lab",
            origins=[origin],
            nodes={
                "n1": dict(
                    edition="main", sha256=hashlib.sha256(token.encode()).hexdigest()
                )
            },
        )
    )
    monkeypatch.setattr(routes, "runtime", rt)
    monkeypatch.setattr(diagnostics, "runtime", rt)
    auth = SimpleNamespace(is_admin=False, email="operator", qmflash_scope=False)
    monkeypatch.setattr(server, "require_auth", lambda: auth)
    app = FastAPI()
    app.include_router(
        create_diag_stream_router(
            authorize_session=rt.authorize,
            service=rt,
            websocket_only=True,
            allowed_origins=[origin],
            resolve_ws_principal=routes.ws_actor,
        ),
        prefix="/api",
    )
    web = TestClient(app)
    hint = dict(
        edition="main", boot_id="boot", wiring_generation="wire", ports=["COM4"]
    )
    rt.hint(dict(node_id="n1", diag_v1=hint), {})
    args = ("n1", ["COM4"], "reason", "ticket-1", "trace")
    from inspect import isfunction

    def invoke(fn, *a):
        return (fn if isfunction(fn) else fn.fn)(*a)

    assert invoke(server.diag_start, *args)["error"] == "FORBIDDEN"
    auth.is_admin = True
    sid = invoke(server.diag_start, *args)["session_id"]
    rt.claim(rt.node(token), dict(hint, distro="main"))
    headers = {"origin": origin, "authorization": "Bearer " + token}
    addr = f"wss://diag.example.test/api/diagnostics/sessions/{sid}/stream?role=publish"
    with web.websocket_connect(addr, headers=headers) as ws:
        payload = dict(
            type="events",
            events=[
                dict(
                    session_id=sid,
                    boot_id="boot",
                    seq=1,
                    com="COM4",
                    stage="probe",
                    result="timeout",
                )
            ],
        )
        for _ in range(2):
            ws.send_json(payload)
            assert ws.receive_json()["ack_seq"] == 1
        assert len(invoke(server.diag_events, sid)["events"]) == 1
        assert invoke(server.diag_stop, sid)["state"] == "revoked"
        ws.send_json(payload)
        assert ws.receive()["type"] == "websocket.close"


def test_registry_closed_by_default(monkeypatch, tmp_path):
    from app.domain.diagnostics import load_registry

    monkeypatch.delenv("TRES_DIAGNOSTICS_CONFIG", raising=False)
    assert not load_registry()
    config = tmp_path / "registry.json"
    monkeypatch.setenv("TRES_DIAGNOSTICS_CONFIG", str(config))
    item = dict(edition="main", sha256="a" * 64)
    data = dict(
        enabled=True,
        site="lab",
        origins=["https://trusted.example"],
        nodes={"one": item},
    )
    config.write_text(json.dumps(data))
    assert load_registry() == data
    data["nodes"]["two"] = item
    config.write_text(json.dumps(data))
    assert not load_registry()
    assert Runtime({}).hint({"diag_v1": True}, {"ok": True}) == {"ok": True}
