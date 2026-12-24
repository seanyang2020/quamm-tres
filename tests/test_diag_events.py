"""远程诊断 v1 事件与流：注入授权、白名单、去重、缺口、Origin、限流与过期。"""
from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.api.diag_stream import create_diag_stream_app
from app.domain.diag_events import (
    DiagEventError,
    DiagEventService,
    EventBuffer,
    SessionAuthError,
    sanitize_event,
    sanitize_snapshot,
    take_snapshot,
)

ORIGIN = "https://tres.example.test"
T0 = datetime(2026, 12, 24, 9, 0, 0, tzinfo=timezone.utc)


class FakeClock:
    def __init__(self, start: datetime = T0) -> None:
        self._now = start
        self._mono = 0.0
        self._lock = threading.Lock()

    def now(self) -> datetime:
        with self._lock:
            return self._now

    def monotonic(self) -> float:
        with self._lock:
            return self._mono

    def advance(self, seconds: float) -> None:
        with self._lock:
            self._now = self._now + timedelta(seconds=seconds)
            self._mono += seconds


def session_map(**overrides):
    base = {
        "session_id": "sess-1",
        "site": "lab-a",
        "node_id": "node-1",
        "distro": "main",
        "boot_id": "boot-1",
        "ports": ["COM4", "COM5"],
        "wiring_generation": 3,
        "operator": "alice",
        "mode": "trace",
        "expires_at": "2026-12-24T09:10:00Z",
        "state": "collecting",
    }
    base.update(overrides)
    return base


def make_event(seq: int, **overrides):
    event = {
        "session_id": "sess-1",
        "boot_id": "boot-1",
        "seq": seq,
        "ts_utc": "2026-12-24T09:00:01Z",
        "com": "COM4",
        "stage": "register",
        "result": "ok",
        "reason_code": None,
    }
    event.update(overrides)
    return event


class Authz:
    def __init__(self, mapping=None, deny=False) -> None:
        self.mapping = mapping or session_map()
        self.deny = deny
        self.calls: list[tuple] = []

    def __call__(self, principal, session_id, action):
        self.calls.append((principal, session_id, action))
        if self.deny or principal in (None, "", "anon"):
            raise PermissionError("denied")
        if session_id != self.mapping["session_id"]:
            raise PermissionError("unknown session")
        return dict(self.mapping)


def principal_from_header(conn):
    return conn.headers.get("x-diag-principal")


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def authz():
    return Authz()


@pytest.fixture
def service(authz, clock):
    return DiagEventService(authorize_session=authz, clock=clock)


@pytest.fixture
def client(authz, clock, service, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    app = create_diag_stream_app(
        authorize_session=authz,
        resolve_principal=principal_from_header,
        resolve_ws_principal=principal_from_header,
        clock=clock,
        allowed_origins=[ORIGIN],
        service=service,
        stream_tick_s=0.05,
    )
    with TestClient(app) as test_client:
        yield test_client


def _headers(principal="node-agent"):
    return {"x-diag-principal": principal, "origin": ORIGIN}


def test_event_buffer_read_empty(clock):
    buf = EventBuffer(clock=clock)
    assert buf.read(0, 10) == {"events": [], "ack_seq": 0, "gap": False}


def test_event_buffer_seq_starts_at_one_and_read_after(clock, service):
    service.ingest(
        principal="node-agent",
        session_id="sess-1",
        payload={"events": [make_event(1), make_event(2, com="COM5")]},
    )
    page = service.read_events(
        principal="alice", session_id="sess-1", after=1, limit=10
    )
    assert [e["seq"] for e in page["events"]] == [2]
    assert page["ack_seq"] == 2
    assert page["gap"] is False
    assert set(page) >= {"events", "ack_seq", "gap"}


def test_seq_dedup_and_gap_then_fill(service):
    first = service.ingest(
        principal="node-agent",
        session_id="sess-1",
        payload={"events": [make_event(1), make_event(3)]},
    )
    assert first["ack_seq"] == 1
    assert first["gap"] is True
    dup = service.ingest(
        principal="node-agent",
        session_id="sess-1",
        payload={"events": [make_event(1), make_event(3)]},
    )
    assert dup["events"] == []
    assert dup["ack_seq"] == 1
    filled = service.ingest(
        principal="node-agent",
        session_id="sess-1",
        payload={"events": [make_event(2)]},
    )
    assert filled["ack_seq"] == 3
    assert filled["gap"] is False


def test_whitelist_strips_unknown_and_fills_null(service):
    raw = make_event(1, extra_note="drop-me")
    raw.pop("reason_code")
    raw.pop("result")
    out = service.ingest(
        principal="node-agent",
        session_id="sess-1",
        payload={"events": [raw]},
    )
    event = out["events"][0]
    assert "extra_note" not in event
    assert event["reason_code"] is None
    assert event["result"] is None
    assert event["ts_utc"] == "2026-12-24T09:00:01Z"


@pytest.mark.parametrize(
    "bad",
    [
        {"raw": "UUUU"},
        {"serial_raw": "boot log"},
        {"node_token": "secret"},
        {"command": "reboot"},
        {"file": "/etc/passwd"},
        {"path": "C:/logs"},
    ],
)
def test_reject_forbidden_fields(service, bad):
    event = make_event(1)
    event.update(bad)
    with pytest.raises(DiagEventError):
        service.ingest(
            principal="node-agent",
            session_id="sess-1",
            payload={"events": [event]},
        )
    assert service.known_sessions() == []


def test_snapshot_whitelist_and_injected_builder():
    def build_snapshot(ports, cache):
        assert list(ports) == ["COM4"]
        assert cache == {"COM4": {"online": True}}
        return {
            "ports": [{
                "com": "COM4",
                "selected": True,
                "online": True,
                "tcp": {"listening": True, "assigned": True, "port": 9101},
                "identity_state": "unknown",
                "skip_reason": None,
                "binding": {"bound": True, "state": "idle", "device_id": "dev_1"},
                "debug": "nope",
            }]
        }

    snap = take_snapshot(build_snapshot, ["COM4"], {"COM4": {"online": True}})
    port = snap["ports"][0]
    assert set(port) == {
        "com", "selected", "online", "tcp", "identity_state", "skip_reason", "binding",
    }
    assert "debug" not in port


def test_snapshot_rejects_credentials():
    with pytest.raises(DiagEventError):
        sanitize_snapshot({
            "ports": [{
                "com": "COM4",
                "selected": True,
                "online": True,
                "tcp": None,
                "identity_state": None,
                "skip_reason": None,
                "binding": {"token": "abc"},
            }]
        })


def test_unauthorized_does_not_cache(clock):
    authz = Authz(deny=True)
    svc = DiagEventService(authorize_session=authz, clock=clock)
    with pytest.raises(PermissionError):
        svc.ingest(
            principal="anon",
            session_id="sess-1",
            payload={"events": [make_event(1)]},
        )
    assert svc.known_sessions() == []
    with pytest.raises(PermissionError):
        svc.get_snapshot(principal="anon", session_id="sess-1")
    with pytest.raises(PermissionError):
        svc.read_events(principal="anon", session_id="sess-1")


def test_incomplete_binding_rejected(clock):
    authz = Authz(mapping=session_map(boot_id=None))
    svc = DiagEventService(authorize_session=authz, clock=clock)
    with pytest.raises(SessionAuthError):
        svc.ingest(
            principal="node-agent",
            session_id="sess-1",
            payload={"events": [make_event(1)]},
        )
    assert svc.known_sessions() == []


def test_boot_id_and_port_must_match_session(service):
    with pytest.raises(DiagEventError):
        service.ingest(
            principal="node-agent",
            session_id="sess-1",
            payload={"events": [make_event(1, boot_id="other-boot")]},
        )
    with pytest.raises(DiagEventError):
        service.ingest(
            principal="node-agent",
            session_id="sess-1",
            payload={"events": [make_event(1, com="COM9")]},
        )


def test_queued_state_cannot_write(clock):
    authz = Authz(mapping=session_map(state="queued"))
    svc = DiagEventService(authorize_session=authz, clock=clock)
    with pytest.raises(SessionAuthError):
        svc.ingest(
            principal="node-agent",
            session_id="sess-1",
            payload={"events": [make_event(1)]},
        )
    assert svc.known_sessions() == []


def test_http_post_and_get_events(client, authz):
    posted = client.post(
        "/api/diagnostics/sessions/sess-1/events",
        headers=_headers(),
        json={"events": [make_event(1), make_event(2)]},
    )
    assert posted.status_code == 200, posted.text
    body = posted.json()
    assert body["ack_seq"] == 2
    assert body["gap"] is False
    assert [e["seq"] for e in body["events"]] == [1, 2]
    got = client.get(
        "/api/diagnostics/sessions/sess-1/events",
        headers=_headers("alice"),
        params={"after": 1, "limit": 10},
    )
    assert got.status_code == 200
    assert [e["seq"] for e in got.json()["events"]] == [2]
    actions = [c[2] for c in authz.calls]
    assert "events.write" in actions
    assert "events.read" in actions


def test_http_unknown_auth_rejected_without_cache(client, service):
    resp = client.post(
        "/api/diagnostics/sessions/sess-1/events",
        headers=_headers("anon"),
        json={"events": [make_event(1)]},
    )
    assert resp.status_code == 403
    assert service.known_sessions() == []


def test_http_post_snapshot_whitelist(client, service):
    resp = client.post(
        "/api/diagnostics/sessions/sess-1/events",
        headers=_headers(),
        json={
            "events": [],
            "snapshot": {
                "ports": [{
                    "com": "COM4",
                    "selected": True,
                    "online": False,
                    "tcp": None,
                    "identity_state": "fresh",
                    "skip_reason": "leased",
                    "binding": None,
                }]
            },
        },
    )
    assert resp.status_code == 200, resp.text
    snap = service.get_snapshot(principal="alice", session_id="sess-1")
    assert snap["ports"][0]["skip_reason"] == "leased"
    assert snap["ports"][0]["tcp"] is None


def test_rate_limit_drops_without_blocking(clock):
    authz = Authz()
    svc = DiagEventService(
        authorize_session=authz,
        clock=clock,
        buffer_factory=lambda: EventBuffer(
            clock=clock, rate_bytes_per_s=200, quota_bytes=10_000
        ),
    )
    first = svc.ingest(
        principal="node-agent",
        session_id="sess-1",
        payload={"events": [make_event(1)]},
    )
    assert first["ack_seq"] == 1
    second = svc.ingest(
        principal="node-agent",
        session_id="sess-1",
        payload={"events": [make_event(2)]},
    )
    assert second["ack_seq"] == 1
    assert second["gap"] is True
    clock.advance(1.1)
    third = svc.ingest(
        principal="node-agent",
        session_id="sess-1",
        payload={"events": [make_event(2)]},
    )
    assert third["ack_seq"] == 2


def test_expired_session_rejected(clock, service, authz):
    clock.advance(601)
    with pytest.raises(SessionAuthError):
        service.ingest(
            principal="node-agent",
            session_id="sess-1",
            payload={"events": [make_event(1)]},
        )


def test_no_disk_writes(client, tmp_path):
    before = {p.name for p in tmp_path.iterdir()}
    client.post(
        "/api/diagnostics/sessions/sess-1/events",
        headers=_headers(),
        json={"events": [make_event(1)]},
    )
    after = {p.name for p in tmp_path.iterdir()}
    assert after == before


def test_wss_rejects_bad_origin(client):
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect(
            "/api/diagnostics/sessions/sess-1/stream?role=subscribe",
            headers={"x-diag-principal": "alice", "origin": "https://evil.example"},
        ) as ws:
            ws.receive_json()


def test_wss_subscribe_requires_origin(client):
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect(
            "/api/diagnostics/sessions/sess-1/stream?role=subscribe",
            headers={"x-diag-principal": "alice"},
        ) as ws:
            ws.receive_json()


def test_wss_publish_subscribe_and_reconnect_catchup(client, authz):
    with client.websocket_connect(
        "/api/diagnostics/sessions/sess-1/stream?role=publish",
        headers={"x-diag-principal": "node-agent", "origin": ORIGIN},
    ) as pub:
        pub.send_json({"type": "events", "events": [make_event(1), make_event(2)]})
        ack = pub.receive_json()
        assert ack["type"] == "ack"
        assert ack["ack_seq"] == 2

    with client.websocket_connect(
        "/api/diagnostics/sessions/sess-1/stream?role=subscribe&after=1",
        headers={"x-diag-principal": "alice", "origin": ORIGIN},
    ) as sub:
        catchup = sub.receive_json()
        assert catchup["type"] == "events"
        assert [e["seq"] for e in catchup["events"]] == [2]
        assert catchup["gap"] is False
        sub.send_json({"type": "catchup", "after": 0})
        replay = sub.receive_json()
        assert [e["seq"] for e in replay["events"]] == [1, 2]
    assert any(c[2] == "stream.publish" for c in authz.calls)
    assert any(c[2] == "stream.subscribe" for c in authz.calls)


def test_wss_live_publish_reaches_subscriber(client):
    with client.websocket_connect(
        "/api/diagnostics/sessions/sess-1/stream?role=subscribe",
        headers={"x-diag-principal": "alice", "origin": ORIGIN},
    ) as sub:
        hello = sub.receive_json()
        assert hello["type"] == "events"
        assert hello["events"] == []
        posted = client.post(
            "/api/diagnostics/sessions/sess-1/events",
            headers=_headers(),
            json={"events": [make_event(1)]},
        )
        assert posted.status_code == 200, posted.text
        pushed = sub.receive_json()
        assert pushed["type"] == "events"
        assert [e["seq"] for e in pushed["events"]] == [1]
        assert pushed["ack_seq"] == 1


def test_wss_seq_dedup_and_gap(client):
    with client.websocket_connect(
        "/api/diagnostics/sessions/sess-1/stream?role=publish",
        headers={"x-diag-principal": "node-agent"},
    ) as pub:
        pub.send_json({"type": "events", "events": [make_event(1), make_event(3)]})
        ack = pub.receive_json()
        assert ack["ack_seq"] == 1
        assert ack["gap"] is True
        pub.send_json({"type": "events", "events": [make_event(1)]})
        ack2 = pub.receive_json()
        assert ack2["events"] == []
        pub.send_json({"type": "events", "events": [make_event(2)]})
        ack3 = pub.receive_json()
        assert ack3["ack_seq"] == 3
        assert ack3["gap"] is False


def test_wss_rechecks_auth_each_batch(client, authz):
    with client.websocket_connect(
        "/api/diagnostics/sessions/sess-1/stream?role=publish",
        headers={"x-diag-principal": "node-agent"},
    ) as pub:
        before = len(authz.calls)
        pub.send_json({"type": "events", "events": [make_event(1)]})
        pub.receive_json()
        mid = len(authz.calls)
        pub.send_json({"type": "events", "events": [make_event(2)]})
        pub.receive_json()
        assert mid > before
        assert len(authz.calls) > mid


def test_wss_expires_and_closes(client, clock):
    with client.websocket_connect(
        "/api/diagnostics/sessions/sess-1/stream?role=subscribe",
        headers={"x-diag-principal": "alice", "origin": ORIGIN},
    ) as sub:
        sub.receive_json()
        clock.advance(601)
        with pytest.raises(WebSocketDisconnect):
            for _ in range(40):
                sub.receive_json()


def test_wss_unknown_message_type_rejected(client):
    with client.websocket_connect(
        "/api/diagnostics/sessions/sess-1/stream?role=publish",
        headers={"x-diag-principal": "node-agent"},
    ) as pub:
        pub.send_json({"type": "command", "command": "reboot"})
        with pytest.raises(WebSocketDisconnect):
            pub.receive_json()


def test_sanitize_event_requires_seq_from_one():
    with pytest.raises(DiagEventError):
        sanitize_event(make_event(0), session=session_map())


def test_authorize_called_on_get_after_revoke(client, authz):
    client.post(
        "/api/diagnostics/sessions/sess-1/events",
        headers=_headers(),
        json={"events": [make_event(1)]},
    )
    authz.deny = True
    resp = client.get(
        "/api/diagnostics/sessions/sess-1/events",
        headers=_headers("alice"),
    )
    assert resp.status_code == 403
