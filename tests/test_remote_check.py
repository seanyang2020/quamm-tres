from types import SimpleNamespace as NS
from unittest.mock import Mock
from app.domain.update_checks import UpdateChecks
from app.mcp import server
from app.api import update_router
from fastapi import FastAPI
from fastapi.testclient import TestClient


def test_targeted_expiring_and_repeat():
    now = [0]
    service = UpdateChecks(lambda: now[0])
    db = Mock()
    db.get.return_value = NS(status="online")
    body = dict(node_id="n", app_version="1.2.69", update_check_v1="enabled")
    assert service.enqueue(db, "n", "op").get("error")
    assert service.heartbeat(body, {"ok": True}) == {"ok": True}
    req = service.enqueue(db, "n", "op")
    assert service.enqueue(db, "n", "op")["coalesced"]
    assert service.heartbeat(dict(body, node_id="other"), {}) == {}
    reply = service.heartbeat(body, {})
    assert set(reply["update_check"]) == {"node_id", "id"}
    assert reply["update_check"]["id"] == req["request_id"]
    assert (
        service.heartbeat(
            dict(body, update_check_ack={"state": "current", "id": "bad"}), {}
        )
        == reply
    )
    ack = dict(id=req["request_id"], state="current")
    assert service.heartbeat(dict(body, update_check_ack=ack), {}) == {}
    assert service.status("n")["state"] == "current"
    assert service.enqueue(db, "n", "op")["coalesced"]
    now[0] += 301
    assert service.enqueue(db, "n", "op")["request_id"] != req["request_id"]
    now[0] += 901
    assert service.heartbeat(body, {}) == {}
    assert service.status("n")["state"] == "expired"
    for policy in ("manual", "disabled", None, {}):
        assert service.heartbeat(dict(body, update_check_v1=policy), {}) == {}
        assert service.enqueue(db, "n", "op").get("error")


def test_mcp_and_web_share_queue(monkeypatch):
    from app.domain import update_checks

    service = UpdateChecks()
    monkeypatch.setattr(update_checks, "checks", service)
    service.heartbeat(dict(node_id="n", update_check_v1="enabled"), {})
    auth = NS(is_admin=False, qmflash_scope=False, email="tester", assist_id=None)
    monkeypatch.setattr(server, "require_auth", lambda: auth)
    fn = server.endpoint_check_update
    fn = getattr(fn, "fn", fn)
    assert fn("n")["error"] == "FORBIDDEN"
    auth.is_admin = True
    db = Mock()
    db.get.return_value = NS(status="online")
    app = FastAPI()
    app.include_router(update_router.router, prefix="/api")
    app.dependency_overrides[update_router.get_session] = lambda: db
    app.dependency_overrides[update_router.web_auth.require_admin] = lambda: auth
    web = TestClient(app)
    url = "/api/update/nodes/n/check"
    headers = {"X-TRES-Action": "check-update"}
    assert web.post(url).status_code == 403
    auth.assist_id = "assist"
    assert web.post(url, headers=headers).status_code == 403
    auth.assist_id = None
    result = web.post(url, headers=headers).json()
    assert result["state"] == "queued"
    assert fn("n", True)["request_id"] == result["request_id"]
    assert web.get(url).json()["request_id"] == result["request_id"]


def test_authenticated_heartbeat_round_trip(monkeypatch):
    import os
    from pathlib import Path

    monkeypatch.syspath_prepend(
        os.getenv(
            "DESKSERIALHUB_ROOT",
            str(Path(__file__).resolve().parents[1] / "vendor/deskserialhub"),
        )
    )
    from registrar.tres_client import TresClient
    from elsb.update import remote

    box = remote.Mailbox()
    service = UpdateChecks()
    base = "https://example.invalid"
    desktop = NS(
        mailbox=box, check_policy="enabled", app=NS(cfg=NS(tres=NS(base_url=base)))
    )
    monkeypatch.setattr(remote, "desktop", desktop)
    client = TresClient.__new__(TresClient)
    client._base_url = base
    client._use_comres = True
    client._request = lambda method, path, payload, **kw: service.heartbeat(
        payload, {"ports": []}
    )
    client.heartbeat({"node_id": "desk"})
    queued = service.enqueue(Mock(), "desk", "tester")
    client.heartbeat({"node_id": "desk"})
    key = box.take(base)
    assert key == queued["request_id"]
    box.finish(key, "waiting_idle")
    client.heartbeat({"node_id": "desk"})
    assert service.status("desk")["state"] == "waiting_idle"
    assert not box.pending
