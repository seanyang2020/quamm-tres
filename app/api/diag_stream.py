"""远程诊断 v1：事件批量读写与 WSS 发布/订阅。

HTTP 前缀由挂载方决定，本路由自身前缀为 /diagnostics。
授权、时钟、Origin 白名单与主体解析全部注入。每批请求和每条流消息都重新调用
authorize_session；未知授权拒绝。不落盘、不缓存未授权会话。
"""
from __future__ import annotations

import asyncio
from typing import Any, Callable, Iterable

from fastapi import APIRouter, FastAPI, HTTPException, Query, Request, WebSocket
from fastapi.responses import JSONResponse
from starlette.websockets import WebSocketDisconnect, WebSocketState

from app.domain.diag_events import (
    DEFAULT_READ_LIMIT,
    DiagEventError,
    DiagEventService,
    SessionAuthError,
    SystemClock,
)

ResolvePrincipal = Callable[[Any], Any]


def _deny_principal(_conn: Any) -> Any:
    return None


def _http_error(exc: Exception) -> HTTPException:
    if isinstance(exc, (PermissionError, SessionAuthError)):
        return HTTPException(status_code=403, detail="unauthorized")
    if isinstance(exc, DiagEventError):
        return HTTPException(status_code=400, detail=str(exc))
    return HTTPException(status_code=400, detail="bad request")


class StreamHub:
    """按会话扇出已消毒事件。订阅者断开即移除。"""

    def __init__(self) -> None:
        self._subs: dict[str, set[asyncio.Queue]] = {}
        self._lock = asyncio.Lock()

    async def add(self, session_id: str) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue()
        async with self._lock:
            self._subs.setdefault(session_id, set()).add(queue)
        return queue

    async def remove(self, session_id: str, queue: asyncio.Queue) -> None:
        async with self._lock:
            group = self._subs.get(session_id)
            if not group:
                return
            group.discard(queue)
            if not group:
                self._subs.pop(session_id, None)

    async def close_session(self, session_id: str) -> None:
        async with self._lock:
            queues = list(self._subs.pop(session_id, set()))
        for queue in queues:
            await queue.put({"type": "close", "reason": "session_closed"})

    def publish(self, session_id: str, payload: dict[str, Any]) -> None:
        group = self._subs.get(session_id)
        if not group:
            return
        for queue in list(group):
            try:
                queue.put_nowait(payload)
            except asyncio.QueueFull:
                continue


def create_diag_stream_router(
    *,
    authorize_session: Callable,
    resolve_principal: ResolvePrincipal | None = None,
    resolve_ws_principal: ResolvePrincipal | None = None,
    clock: Any | None = None,
    allowed_origins: Iterable[str] | None = None,
    service: DiagEventService | None = None,
    stream_tick_s: float = 1.0,
    websocket_only: bool = False,
) -> APIRouter:
    clock = clock or SystemClock()
    origins = frozenset(allowed_origins or ())
    svc = service or DiagEventService(authorize_session=authorize_session, clock=clock)
    resolve_http = resolve_principal or _deny_principal
    resolve_ws = resolve_ws_principal or resolve_principal or _deny_principal
    hub = StreamHub()
    router = APIRouter(prefix="/diagnostics")

    def _origin_ok(origin: str | None, *, required: bool) -> bool:
        if not origin:
            return not required
        if not origins:
            return False
        return origin in origins

    @router.post("/sessions/{session_id}/events")
    async def post_events(session_id: str, request: Request):
        principal = resolve_http(request)
        try:
            body = await request.json()
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=400, detail="invalid json") from exc
        try:
            result = svc.ingest(
                principal=principal,
                session_id=session_id,
                payload=body,
                action="events.write",
            )
        except (PermissionError, SessionAuthError, DiagEventError) as exc:
            raise _http_error(exc) from exc
        hub.publish(session_id, {"type": "events", **result})
        return result

    @router.get("/sessions/{session_id}/events")
    async def get_events(
        session_id: str,
        request: Request,
        after: int = Query(0),
        limit: int = Query(DEFAULT_READ_LIMIT),
    ):
        principal = resolve_http(request)
        try:
            return svc.read_events(
                principal=principal,
                session_id=session_id,
                after=after,
                limit=limit,
                action="events.read",
            )
        except (PermissionError, SessionAuthError, DiagEventError) as exc:
            raise _http_error(exc) from exc

    @router.websocket("/sessions/{session_id}/stream")
    async def session_stream(ws: WebSocket, session_id: str):
        role = (ws.query_params.get("role") or "").strip()
        origin = ws.headers.get("origin")
        after_raw = ws.query_params.get("after") or "0"
        try:
            after = int(after_raw)
        except ValueError:
            after = 0
        if role not in {"publish", "subscribe"}:
            await ws.close(code=4400)
            return
        required_origin = role == "subscribe"
        if not _origin_ok(origin, required=required_origin):
            await ws.close(code=4403)
            return
        principal = resolve_ws(ws)
        action = "stream.publish" if role == "publish" else "stream.subscribe"
        try:
            session = svc.authorize(principal, session_id, action)
        except (PermissionError, SessionAuthError):
            await ws.close(code=4403)
            return
        if session.get("expired") or session["state"] in {
            "expired", "revoked", "rejected", "failed", "completed",
        }:
            await ws.close(code=4408)
            return
        await ws.accept()
        queue = await hub.add(session_id) if role == "subscribe" else None
        try:
            if role == "subscribe":
                catchup = svc.read_events(
                    principal=principal,
                    session_id=session_id,
                    after=after,
                    action="events.read",
                )
                await ws.send_json({"type": "events", **catchup})
            while True:
                try:
                    if queue is None:
                        message = await asyncio.wait_for(
                            ws.receive_json(), timeout=stream_tick_s
                        )
                    else:
                        recv_task = asyncio.create_task(ws.receive_json())
                        push_task = asyncio.create_task(queue.get())
                        done, pending = await asyncio.wait(
                            {recv_task, push_task},
                            timeout=stream_tick_s,
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                        for task in pending:
                            task.cancel()
                            try:
                                await task
                            except (asyncio.CancelledError, Exception):
                                pass
                        if not done:
                            session = svc.authorize(principal, session_id, action)
                            if session.get("expired") or session["state"] in {
                                "expired", "revoked", "rejected", "failed", "completed",
                            }:
                                await ws.close(code=4408)
                                return
                            continue
                        finished = done.pop()
                        if finished is push_task:
                            payload = finished.result()
                            if payload.get("type") == "close":
                                await ws.close(code=4408)
                                return
                            session = svc.authorize(principal, session_id, action)
                            if session.get("expired"):
                                await ws.close(code=4408)
                                return
                            await ws.send_json(payload)
                            continue
                        message = finished.result()
                except asyncio.TimeoutError:
                    session = svc.authorize(principal, session_id, action)
                    if session.get("expired") or session["state"] in {
                        "expired", "revoked", "rejected", "failed", "completed",
                    }:
                        await ws.close(code=4408)
                        return
                    continue
                except WebSocketDisconnect:
                    return

                try:
                    session = svc.authorize(principal, session_id, action)
                except (PermissionError, SessionAuthError):
                    await ws.close(code=4403)
                    return
                if session.get("expired") or session["state"] in {
                    "expired", "revoked", "rejected", "failed", "completed",
                }:
                    await ws.close(code=4408)
                    return
                if not isinstance(message, dict):
                    await ws.close(code=4400)
                    return
                msg_type = message.get("type")
                if role == "subscribe":
                    if msg_type not in {"catchup", "subscribe", "ping"}:
                        await ws.close(code=4400)
                        return
                    if msg_type == "ping":
                        await ws.send_json({"type": "pong"})
                        continue
                    cursor = message.get("after", after)
                    catchup = svc.read_events(
                        principal=principal,
                        session_id=session_id,
                        after=int(cursor or 0),
                        action="events.read",
                    )
                    await ws.send_json({"type": "events", **catchup})
                    continue
                if msg_type != "events":
                    await ws.close(code=4400)
                    return
                try:
                    result = svc.ingest(
                        principal=principal,
                        session_id=session_id,
                        payload=message,
                        action="events.write",
                    )
                except (PermissionError, SessionAuthError):
                    await ws.close(code=4403)
                    return
                except DiagEventError as exc:
                    await ws.send_json({"type": "error", "reason": str(exc)})
                    continue
                hub.publish(session_id, {"type": "events", **result})
                await ws.send_json({"type": "ack", **result})
        finally:
            if queue is not None:
                await hub.remove(session_id, queue)
            if ws.client_state == WebSocketState.CONNECTED:
                try:
                    await ws.close()
                except Exception:  # noqa: BLE001
                    pass

    router.diag_service = svc  # type: ignore[attr-defined]
    if websocket_only:
        router.routes[:] = [r for r in router.routes if r.path.endswith('/stream')]
    router.stream_hub = hub  # type: ignore[attr-defined]
    return router


def create_diag_stream_app(**kwargs: Any) -> FastAPI:
    """测试与独立挂载入口。不注册到生产 app.main。"""
    app = FastAPI(title="diag-stream")
    app.include_router(create_diag_stream_router(**kwargs), prefix="/api")

    @app.exception_handler(PermissionError)
    async def _perm(_request: Request, _exc: PermissionError):
        return JSONResponse({"detail": "unauthorized"}, status_code=403)

    return app
