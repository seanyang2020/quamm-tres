"""远程诊断 v1 会话域：临时目录、假时钟、假数据，不连真实设备。"""
from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from starlette.websockets import WebSocketDisconnect

from app.api import diag_router
from app.domain.diag_sessions import (
    DiagError,
    DiagSessionService,
    EventBuffer,
    FileStore,
    authorize_session,
    bind_service,
    can_transition,
    heartbeat_hint,
    sanitize_snapshot,
    transition,
)


T0 = datetime(2026, 12, 24, 9, 0, 0, tzinfo=timezone.utc)


class FakeClock:
    def __init__(self, start: datetime = T0) -> None:
        self._now = start

    def now(self) -> datetime:
        return self._now

    def advance(self, seconds: int) -> None:
        self._now = self._now + timedelta(seconds=seconds)


NODES = {
    "node-a": {
        "node_id": "node-a",
        "site": "site-1",
        "edition": "main",
        "boot_id": "boot-a1",
        "wiring_generation": 3,
        "online": True,
    },
    "node-b": {
        "node_id": "node-b",
        "site": "site-1",
        "edition": "feat",
        "boot_id": "boot-b1",
        "wiring_generation": 1,
        "online": False,
    },
    "node-c": {
        "node_id": "node-c",
        "site": "site-2",
        "edition": "main",
        "boot_id": "boot-c1",
        "wiring_generation": 2,
        "online": True,
    },
}

OPERATOR = {"kind": "operator", "id": "ops-1", "site": "site-1", "role": "ops"}
OPERATOR_OTHER_SITE = {"kind": "operator", "id": "ops-2", "site": "site-2", "role": "ops"}
NODE_A = {
    "kind": "node",
    "id": "node-a",
    "node_id": "node-a",
    "site": "site-1",
    "boot_id": "boot-a1",
    "edition": "main",
    "wiring_generation": 3,
}
NODE_B = {
    "kind": "node",
    "id": "node-b",
    "node_id": "node-b",
    "site": "site-1",
    "boot_id": "boot-b1",
    "edition": "feat",
    "wiring_generation": 1,
}
TOKENS = {
    "op-1": OPERATOR,
    "op-2": OPERATOR_OTHER_SITE,
    "nd-a": NODE_A,
    "nd-b": NODE_B,
}


def lookup_node(node_id: str):
    ctx = NODES.get(node_id)
    return dict(ctx) if ctx else None


def resolve_principal(token: str | None):
    if not token:
        return None
    principal = TOKENS.get(token)
    return dict(principal) if principal else None


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def store(tmp_path):
    return FileStore(tmp_path / "diag-store")


@pytest.fixture
def service(clock, store):
    svc = DiagSessionService(
        store=store,
        clock=clock,
        lookup_node=lookup_node,
        queue_ttl_s=120,
    )
    bind_service(svc)
    yield svc
    bind_service(None)


@pytest.fixture
def client(service):
    api = FastAPI()
    api.include_router(diag_router.router, prefix="/api")
    diag_router.configure(
        service=service,
        resolve_principal=resolve_principal,
        allowed_origins=["https://tres.example"],
    )
    with TestClient(api) as test_client:
        yield test_client
    diag_router.reset()


def _create(service, **overrides):
    payload = dict(
        node_id="node-a",
        ports=["COM4", "COM5"],
        mode="snapshot",
        reason="inspect skip",
        ticket_ref="TICKET-1",
        ttl=None,
    )
    payload.update(overrides)
    return service.create_session(OPERATOR, **payload)


def _auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def test_create_binds_scope_and_returns_contract(service):
    created = _create(service)
    assert set(created) >= {"session_id", "state", "expires_at"}
    assert created["state"] == "queued"
    assert created["expires_at"] == "2026-12-24T09:02:00Z"
    view = service.get_session(OPERATOR, created["session_id"])
    assert view["site"] == "site-1"
    assert view["node_id"] == "node-a"
    assert view["edition"] == "main"
    assert view["boot_id"] == "boot-a1"
    assert view["ports"] == ["COM4", "COM5"]
    assert view["wiring_generation"] == 3
    assert view["operator"] == "ops-1"
    assert view["mode"] == "snapshot"
    assert view["claimed_at"] is None
    assert view["snapshot"] is None
    assert view["reject_reason"] is None


def test_trace_ttl_default_and_max(service):
    created = _create(service, mode="trace")
    assert created["expires_at"] == "2026-12-24T09:10:00Z"
    with pytest.raises(DiagError) as exc:
        _create(service, node_id="node-b", mode="trace", ttl=1801)
    assert exc.value.code == "DIAG_INVALID_TTL"
    created_max = _create(service, node_id="node-b", mode="trace", ttl=1800)
    assert created_max["expires_at"] == "2026-12-24T09:30:00Z"


def test_unknown_auth_rejected(service):
    with pytest.raises(PermissionError):
        service.create_session(None, node_id="node-a", ports=["COM4"], mode="snapshot",
                               reason="x", ticket_ref="T")
    with pytest.raises(PermissionError):
        service.authorize_session({"kind": "ghost", "id": "x"}, None, "create")
    with pytest.raises(PermissionError):
        authorize_session({"id": "ops-1"}, None, "create")


def test_authorize_session_returns_trusted_mapping(service):
    created = _create(service)
    mapping = authorize_session(OPERATOR, created["session_id"], "view")
    assert mapping["session_id"] == created["session_id"]
    assert mapping["node_id"] == "node-a"
    assert mapping["site"] == "site-1"
    assert mapping["ports"] == ["COM4", "COM5"]
    with pytest.raises(PermissionError):
        authorize_session(OPERATOR_OTHER_SITE, created["session_id"], "view")


def test_cross_node_claim_forbidden(service):
    created = _create(service)
    with pytest.raises(PermissionError):
        service.claim(
            NODE_B,
            node_id="node-a",
            session_id=created["session_id"],
            boot_id="boot-b1",
            edition="feat",
            wiring_generation=1,
        )
    with pytest.raises(PermissionError):
        service.claim(
            NODE_B,
            node_id="node-b",
            session_id=created["session_id"],
            boot_id="boot-b1",
            edition="feat",
            wiring_generation=1,
        )


def test_claim_and_duplicate_claim(service):
    created = _create(service)
    claimed = service.claim(
        NODE_A,
        node_id="node-a",
        session_id=created["session_id"],
        boot_id="boot-a1",
        edition="main",
        wiring_generation=3,
    )
    assert claimed["state"] == "claimed"
    assert claimed["actions"] == ["snapshot"]
    assert "token" not in claimed
    with pytest.raises(DiagError) as exc:
        service.claim(
            NODE_A,
            node_id="node-a",
            session_id=created["session_id"],
            boot_id="boot-a1",
            edition="main",
            wiring_generation=3,
        )
    assert exc.value.code == "DIAG_ALREADY_CLAIMED"
    assert exc.value.status == 409


def test_concurrent_claim_mutex(service):
    created = _create(service)
    results = []
    errors = []

    def worker():
        try:
            results.append(
                service.claim(
                    NODE_A,
                    node_id="node-a",
                    session_id=created["session_id"],
                    boot_id="boot-a1",
                    edition="main",
                    wiring_generation=3,
                )
            )
        except (DiagError, PermissionError) as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(results) == 1
    assert results[0]["state"] == "claimed"
    assert len(errors) == 7


def test_second_session_on_same_node_rejected(service):
    _create(service)
    with pytest.raises(DiagError) as exc:
        _create(service, ticket_ref="TICKET-2")
    assert exc.value.code == "DIAG_NODE_BUSY"


def test_revoke_stop(service):
    created = _create(service)
    stopped = service.stop(OPERATOR, created["session_id"], reason="operator_cancel")
    assert stopped["state"] == "revoked"
    view = service.get_session(OPERATOR, created["session_id"])
    assert view["state"] == "revoked"
    with pytest.raises(DiagError):
        service.claim(
            NODE_A,
            node_id="node-a",
            session_id=created["session_id"],
            boot_id="boot-a1",
            edition="main",
            wiring_generation=3,
        )


def test_offline_queue_expires(service, clock):
    created = _create(service, node_id="node-b", ports=["COM1"], mode="trace")
    assert service.heartbeat_for_node("node-b") == {"diag_pending": True}
    clock.advance(121)
    view = service.get_session(OPERATOR, created["session_id"])
    assert view["state"] == "expired"
    assert service.heartbeat_for_node("node-b") == {"diag_pending": False}
    with pytest.raises(DiagError) as exc:
        service.claim(
            NODE_B,
            node_id="node-b",
            session_id=created["session_id"],
            boot_id="boot-b1",
            edition="feat",
            wiring_generation=1,
        )
    assert exc.value.status == 409


def test_heartbeat_hint_whitelist_only():
    hint = heartbeat_hint(True)
    assert hint == {"diag_pending": True}
    assert set(hint) == {"diag_pending"}
    blob = str(hint).lower()
    for banned in ("token", "http", "command", "secret", "url"):
        assert banned not in blob


def test_snapshot_whitelist_and_forbidden_fields():
    raw = {
        "ports": [
            {
                "com": "COM4",
                "selected": True,
                "online": True,
                "tcp": None,
                "identity_state": "fresh",
                "skip_reason": None,
                "binding": {"device_id": "dev_1", "generation": 3, "secret": "nope"},
                "raw": "AT+LOG",
            }
        ],
        "node_token": "abc",
    }
    with pytest.raises(DiagError):
        sanitize_snapshot(raw)
    cleaned = sanitize_snapshot({
        "ports": [
            {
                "com": "COM4",
                "selected": True,
                "online": False,
                "tcp": None,
                "identity_state": "unknown",
                "skip_reason": "not_selected",
                "binding": {"device_id": "dev_1", "generation": 3, "slot": 4},
                "extra": "drop-me",
            }
        ],
        "note": "drop",
    })
    port = cleaned["ports"][0]
    assert set(port) == {
        "com", "selected", "online", "tcp", "identity_state", "skip_reason", "binding",
    }
    assert port["tcp"] is None
    assert "extra" not in port
    assert port["binding"]["device_id"] == "dev_1"
    assert port["binding"]["wiring_generation"] is None


def test_event_buffer_seq_gap_and_cursor():
    buf = EventBuffer()
    buf.append({
        "session_id": "s1", "boot_id": "b", "seq": 1, "ts_utc": "2026-12-24T09:00:00Z",
        "com": "COM4", "stage": "register", "result": "ok", "reason_code": None,
    })
    buf.append({
        "session_id": "s1", "boot_id": "b", "seq": 3, "ts_utc": "2026-12-24T09:00:01Z",
        "com": "COM4", "stage": "heartbeat", "result": "ok", "reason_code": None,
    })
    first = buf.read(after=0, limit=1)
    assert first["events"][0]["seq"] == 1
    assert first["ack_seq"] == 1
    assert first["gap"] is True
    rest = buf.read(after=1, limit=10)
    assert [e["seq"] for e in rest["events"]] == [3]


def test_ingest_snapshot_completes_and_rejects_secrets(service):
    created = _create(service)
    service.claim(
        NODE_A,
        node_id="node-a",
        session_id=created["session_id"],
        boot_id="boot-a1",
        edition="main",
        wiring_generation=3,
    )
    with pytest.raises(DiagError):
        service.ingest_events(
            NODE_A,
            created["session_id"],
            {
                "events": [{
                    "session_id": created["session_id"],
                    "boot_id": "boot-a1",
                    "seq": 1,
                    "ts_utc": "2026-12-24T09:00:02Z",
                    "com": "COM4",
                    "stage": "snapshot",
                    "result": {"ports": [], "command": "dir"},
                    "reason_code": None,
                }],
                "ack_seq": 0,
                "gap": False,
            },
        )
    ack = service.ingest_events(
        NODE_A,
        created["session_id"],
        {
            "events": [{
                "session_id": created["session_id"],
                "boot_id": "boot-a1",
                "seq": 1,
                "ts_utc": "2026-12-24T09:00:02Z",
                "com": None,
                "stage": "snapshot",
                "result": {
                    "ports": [{
                        "com": "COM4",
                        "selected": True,
                        "online": True,
                        "tcp": "listening",
                        "identity_state": "fresh",
                        "skip_reason": None,
                        "binding": {"device_id": "dev_9", "generation": 3},
                    }]
                },
                "reason_code": None,
            }],
            "ack_seq": 0,
            "gap": False,
        },
    )
    assert ack["ack_seq"] == 1
    assert ack["gap"] is False
    view = service.get_session(OPERATOR, created["session_id"])
    assert view["state"] == "completed"
    assert view["snapshot"]["ports"][0]["com"] == "COM4"
    assert view["collected_at"] == "2026-12-24T09:00:00Z"


def test_illegal_transition():
    assert can_transition("queued", "claimed")
    assert not can_transition("queued", "completed")
    with pytest.raises(DiagError):
        transition("completed", "queued")
    assert transition("claimed", "collecting") == "collecting"


def test_node_reject(service):
    created = _create(service)
    rejected = service.claim(
        NODE_A,
        node_id="node-a",
        session_id=created["session_id"],
        reject=True,
        reject_reason="local_deny",
    )
    assert rejected["state"] == "rejected"
    assert rejected["reject_reason"] == "local_deny"


def test_http_create_claim_get_stop(client):
    created = client.post(
        "/api/diagnostics/sessions",
        headers=_auth("op-1"),
        json={
            "node_id": "node-a",
            "ports": ["COM4"],
            "mode": "trace",
            "reason": "trace bind",
            "ticket_ref": "TICKET-9",
            "ttl": 600,
        },
    )
    assert created.status_code == 200
    body = created.json()
    assert body["state"] == "queued"
    sid = body["session_id"]

    denied = client.post(
        "/api/diagnostics/sessions",
        json={"node_id": "node-a", "ports": ["COM4"], "mode": "snapshot",
              "reason": "x", "ticket_ref": "T"},
    )
    assert denied.status_code == 401

    unknown = client.get(f"/api/diagnostics/sessions/{sid}", headers=_auth("no-such"))
    assert unknown.status_code == 401

    cross = client.get(f"/api/diagnostics/sessions/{sid}", headers=_auth("op-2"))
    assert cross.status_code == 403

    claimed = client.post(
        "/api/diagnostics/claim",
        headers=_auth("nd-a"),
        json={
            "node_id": "node-a",
            "session_id": sid,
            "boot_id": "boot-a1",
            "edition": "main",
            "wiring_generation": 3,
        },
    )
    assert claimed.status_code == 200
    assert claimed.json()["state"] == "claimed"

    dup = client.post(
        "/api/diagnostics/claim",
        headers=_auth("nd-a"),
        json={
            "node_id": "node-a",
            "session_id": sid,
            "boot_id": "boot-a1",
            "edition": "main",
            "wiring_generation": 3,
        },
    )
    assert dup.status_code == 409

    stolen = client.post(
        "/api/diagnostics/claim",
        headers=_auth("nd-b"),
        json={
            "node_id": "node-b",
            "session_id": sid,
            "boot_id": "boot-b1",
            "edition": "feat",
            "wiring_generation": 1,
        },
    )
    assert stolen.status_code == 403

    view = client.get(f"/api/diagnostics/sessions/{sid}", headers=_auth("op-1"))
    assert view.status_code == 200
    data = view.json()
    assert data["session_id"] == sid
    assert data["operator"] == "ops-1"
    assert data["site"] == "site-1"
    assert data["edition"] == "main"
    assert data["boot_id"] == "boot-a1"
    assert data["wiring_generation"] == 3
    assert data["snapshot"] is None

    posted = client.post(
        f"/api/diagnostics/sessions/{sid}/events",
        headers=_auth("nd-a"),
        json={
            "events": [{
                "session_id": sid,
                "boot_id": "boot-a1",
                "seq": 1,
                "ts_utc": "2026-12-24T09:00:03Z",
                "com": "COM4",
                "stage": "bind",
                "result": "ok",
                "reason_code": None,
            }],
            "ack_seq": 0,
            "gap": False,
        },
    )
    assert posted.status_code == 200
    assert posted.json()["ack_seq"] == 1
    assert set(posted.json()) >= {"events", "ack_seq", "gap"}

    pulled = client.get(
        f"/api/diagnostics/sessions/{sid}/events",
        headers=_auth("op-1"),
        params={"after": 0},
    )
    assert pulled.status_code == 200
    assert pulled.json()["events"][0]["seq"] == 1
    later = client.get(
        f"/api/diagnostics/sessions/{sid}/events",
        headers=_auth("op-1"),
        params={"after": 1},
    )
    assert later.json()["events"] == []

    stopped = client.post(
        f"/api/diagnostics/sessions/{sid}/stop",
        headers=_auth("op-1"),
        json={"reason": "done"},
    )
    assert stopped.status_code == 200
    assert stopped.json()["state"] == "revoked"


def test_http_offline_expire_and_file_store(client, clock, store):
    created = client.post(
        "/api/diagnostics/sessions",
        headers=_auth("op-1"),
        json={
            "node_id": "node-b",
            "ports": ["COM1"],
            "mode": "snapshot",
            "reason": "offline node",
            "ticket_ref": "TICKET-OFF",
        },
    )
    assert created.status_code == 200
    sid = created.json()["session_id"]
    clock.advance(120)
    view = client.get(f"/api/diagnostics/sessions/{sid}", headers=_auth("op-1"))
    assert view.json()["state"] == "expired"
    persisted = store.get_session(sid)
    assert persisted["state"] == "expired"
    assert (store.sessions_dir / f"{sid}.json").exists()


def test_http_rejects_raw_and_file_fields(client):
    created = client.post(
        "/api/diagnostics/sessions",
        headers=_auth("op-1"),
        json={
            "node_id": "node-a",
            "ports": ["COM4"],
            "mode": "snapshot",
            "reason": "snap",
            "ticket_ref": "TICKET-S",
        },
    )
    sid = created.json()["session_id"]
    client.post(
        "/api/diagnostics/claim",
        headers=_auth("nd-a"),
        json={
            "node_id": "node-a",
            "session_id": sid,
            "boot_id": "boot-a1",
            "edition": "main",
            "wiring_generation": 3,
        },
    )
    bad = client.post(
        f"/api/diagnostics/sessions/{sid}/events",
        headers=_auth("nd-a"),
        json={
            "events": [{
                "session_id": sid,
                "boot_id": "boot-a1",
                "seq": 1,
                "ts_utc": "2026-12-24T09:00:03Z",
                "com": "COM4",
                "stage": "snapshot",
                "result": {"raw": "boot log", "file": "/etc/passwd"},
                "reason_code": None,
            }],
            "ack_seq": 0,
            "gap": False,
        },
    )
    assert bad.status_code == 400


def test_websocket_operator_and_node(client):
    created = client.post(
        "/api/diagnostics/sessions",
        headers=_auth("op-1"),
        json={
            "node_id": "node-a",
            "ports": ["COM4"],
            "mode": "trace",
            "reason": "stream",
            "ticket_ref": "TICKET-W",
            "ttl": 600,
        },
    )
    sid = created.json()["session_id"]
    client.post(
        "/api/diagnostics/claim",
        headers=_auth("nd-a"),
        json={
            "node_id": "node-a",
            "session_id": sid,
            "boot_id": "boot-a1",
            "edition": "main",
            "wiring_generation": 3,
        },
    )
    with client.websocket_connect(
        f"/api/diagnostics/sessions/{sid}/stream",
        headers={**_auth("nd-a")},
    ) as ws:
        hello = ws.receive_json()
        assert hello["type"] == "hello"
        ws.send_json({
            "type": "events",
            "events": [{
                "session_id": sid,
                "boot_id": "boot-a1",
                "seq": 1,
                "ts_utc": "2026-12-24T09:00:04Z",
                "com": "COM4",
                "stage": "heartbeat",
                "result": "ok",
                "reason_code": None,
            }],
            "ack_seq": 0,
            "gap": False,
        })
        ack = ws.receive_json()
        assert ack["type"] == "ack"
        assert ack["ack_seq"] == 1

    with pytest.raises(WebSocketDisconnect) as denied:
        with client.websocket_connect(
            f"/api/diagnostics/sessions/{sid}/stream",
            headers={**_auth("op-1"), "Origin": "https://evil.example"},
        ):
            pass
    assert denied.value.code == 4403

    with client.websocket_connect(
        f"/api/diagnostics/sessions/{sid}/stream",
        headers={**_auth("op-1"), "Origin": "https://tres.example"},
    ) as ws:
        hello = ws.receive_json()
        assert hello["type"] == "hello"
        ws.send_json({"type": "pull", "after": 0, "limit": 10})
        batch = ws.receive_json()
        assert batch["type"] == "events"
        assert batch["events"][0]["seq"] == 1
        ws.send_json({"type": "events", "events": []})
        err = ws.receive_json()
        assert err["type"] == "error"


def test_audit_records_ticket_and_ports(service, store):
    created = _create(service)
    service.get_session(OPERATOR, created["session_id"])
    rows = store.list_audit()
    actions = [r["action"] for r in rows]
    assert "create" in actions
    assert "view" in actions
    view_row = [r for r in rows if r["action"] == "view"][0]
    assert view_row["ticket_ref"] == "TICKET-1"
    assert view_row["ports"] == ["COM4", "COM5"]
    assert view_row["actor"] == "ops-1"
    assert view_row["ts_utc"].endswith("Z")
