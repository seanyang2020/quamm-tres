"""远程诊断 v1 HTTP / WSS 路由。

前缀由挂载方加上 /api，本路由自身为 /diagnostics。
独立认证：不读 cookie、不读生产配置、不挂 app.main。
服务、主体解析和 Origin 白名单均通过 configure() 注入。
"""
from __future__ import annotations

from typing import Any, Callable

from fastapi import APIRouter, Body, Header, HTTPException, Query, WebSocket, WebSocketDisconnect
from app.domain.diag_sessions import (
    DiagError,
    DiagSessionService,
    bind_service,
    get_bound_service,
    reject_unsafe_payload,
)

router = APIRouter(prefix="/diagnostics", tags=["diagnostics"])

_runtime: dict[str, Any] = {
    "service": None,
    "resolve_principal": None,
    "allowed_origins": None,
}


def configure(
    *,
    service: DiagSessionService,
    resolve_principal: Callable[[str | None], dict | None],
    allowed_origins: list[str] | set[str] | None = None,
) -> None:
    """注入会话服务与独立认证解析器。"""
    _runtime["service"] = service
    _runtime["resolve_principal"] = resolve_principal
    _runtime["allowed_origins"] = set(allowed_origins) if allowed_origins is not None else None
    bind_service(service)


def reset() -> None:
    _runtime["service"] = None
    _runtime["resolve_principal"] = None
    _runtime["allowed_origins"] = None
    bind_service(None)


def _service() -> DiagSessionService:
    service = _runtime.get("service")
    if service is None:
        try:
            return get_bound_service()
        except DiagError as exc:
            raise HTTPException(status_code=exc.status, detail=_detail(exc)) from exc
    return service


def _detail(exc: DiagError) -> dict:
    body = {"code": exc.code, "message": exc.message}
    if exc.detail is not None:
        body["detail"] = exc.detail
    return body


def _bearer(authorization: str | None) -> str | None:
    if not authorization:
        return None
    if authorization.lower().startswith("bearer "):
        return authorization.split(" ", 1)[1].strip() or None
    return None


def _principal(authorization: str | None) -> dict:
    resolver = _runtime.get("resolve_principal")
    if resolver is None:
        raise HTTPException(status_code=503, detail={"code": "DIAG_NOT_CONFIGURED", "message": "认证解析器未注入"})
    token = _bearer(authorization)
    principal = resolver(token)
    if not principal:
        raise HTTPException(status_code=401, detail={"code": "DIAG_UNAUTHORIZED", "message": "未知授权"})
    return principal


def _call(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except PermissionError as exc:
        raise HTTPException(
            status_code=403,
            detail={"code": "DIAG_FORBIDDEN", "message": str(exc) or "拒绝"},
        ) from exc
    except DiagError as exc:
        raise HTTPException(status_code=exc.status, detail=_detail(exc)) from exc


@router.post("/sessions")
def create_session(
    payload: dict = Body(...),
    authorization: str | None = Header(default=None),
):
    principal = _principal(authorization)
    service = _service()
    _call(reject_unsafe_payload, payload)
    return _call(
        service.create_session,
        principal,
        node_id=payload.get("node_id"),
        ports=payload.get("ports"),
        mode=payload.get("mode"),
        reason=payload.get("reason"),
        ticket_ref=payload.get("ticket_ref"),
        ttl=payload.get("ttl"),
    )


@router.post("/claim")
def claim_session(
    payload: dict = Body(...),
    authorization: str | None = Header(default=None),
):
    principal = _principal(authorization)
    service = _service()
    _call(reject_unsafe_payload, payload)
    return _call(
        service.claim,
        principal,
        node_id=payload.get("node_id"),
        session_id=payload.get("session_id"),
        boot_id=payload.get("boot_id"),
        edition=payload.get("edition"),
        wiring_generation=payload.get("wiring_generation"),
        reject=bool(payload.get("reject")),
        reject_reason=payload.get("reject_reason"),
    )


@router.get("/sessions/{session_id}")
def get_session(
    session_id: str,
    authorization: str | None = Header(default=None),
):
    principal = _principal(authorization)
    return _call(_service().get_session, principal, session_id)


@router.post("/sessions/{session_id}/stop")
def stop_session(
    session_id: str,
    payload: dict | None = Body(default=None),
    authorization: str | None = Header(default=None),
):
    principal = _principal(authorization)
    reason = None
    if isinstance(payload, dict):
        _call(reject_unsafe_payload, payload)
        reason = payload.get("reason")
    return _call(_service().stop, principal, session_id, reason)


@router.post("/sessions/{session_id}/events")
def post_events(
    session_id: str,
    payload: dict = Body(...),
    authorization: str | None = Header(default=None),
):
    principal = _principal(authorization)
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail={"code": "DIAG_INVALID", "message": "请求体必须是对象"})
    _call(reject_unsafe_payload, payload)
    envelope = {
        "events": payload.get("events") if payload.get("events") is not None else [],
        "ack_seq": payload.get("ack_seq"),
        "gap": payload.get("gap"),
    }
    return _call(_service().ingest_events, principal, session_id, envelope)


@router.get("/sessions/{session_id}/events")
def get_events(
    session_id: str,
    after: int = Query(default=0),
    limit: int = Query(default=100),
    authorization: str | None = Header(default=None),
):
    principal = _principal(authorization)
    return _call(_service().read_events, principal, session_id, after, limit)


def _origin_allowed(origin: str | None, principal: dict) -> bool:
    allowed = _runtime.get("allowed_origins")
    kind = principal.get("kind")
    if kind == "node":
        return True
    if allowed is None:
        return True
    if not origin:
        return False
    return origin in allowed


@router.websocket("/sessions/{session_id}/stream")
async def session_stream(ws: WebSocket, session_id: str):
    authorization = ws.headers.get("authorization")
    origin = ws.headers.get("origin")
    try:
        principal = _principal(authorization)
    except HTTPException:
        await ws.close(code=4401)
        return
    if not _origin_allowed(origin, principal):
        await ws.close(code=4403)
        return

    service = _runtime.get("service")
    if service is None:
        await ws.close(code=1013)
        return

    kind = principal.get("kind")
    action = "subscribe" if kind == "operator" else "upload"
    try:
        mapping = service.authorize_session(principal, session_id, action)
    except PermissionError:
        await ws.close(code=4403)
        return
    except DiagError:
        await ws.close(code=4404)
        return

    await ws.accept()
    await ws.send_json({
        "type": "hello",
        "session_id": mapping.get("session_id"),
        "state": mapping.get("state"),
        "expires_at": mapping.get("expires_at"),
        "mode": mapping.get("mode"),
    })

    try:
        while True:
            # 每条消息重新确认权限与时效
            try:
                mapping = service.authorize_session(principal, session_id, action)
            except (PermissionError, DiagError):
                await ws.send_json({"type": "error", "message": "会话已失效或授权撤销"})
                await ws.close(code=4403)
                return
            if mapping.get("state") in {"completed", "rejected", "revoked", "expired", "failed"}:
                await ws.send_json({"type": "status", "state": mapping.get("state")})
                await ws.close(code=1000)
                return

            message = await ws.receive_json()
            if not isinstance(message, dict):
                await ws.send_json({"type": "error", "message": "消息必须是对象"})
                continue
            msg_type = message.get("type")
            if kind == "operator":
                if msg_type not in {"pull", "ping"}:
                    await ws.send_json({"type": "error", "message": "只读订阅不接受该消息类型"})
                    continue
                if msg_type == "ping":
                    await ws.send_json({"type": "pong", "state": mapping.get("state")})
                    continue
                after = int(message.get("after") or 0)
                limit = int(message.get("limit") or 100)
                batch = service.read_events(principal, session_id, after, limit)
                await ws.send_json({"type": "events", **batch})
            else:
                if msg_type not in {"events", "ping"}:
                    await ws.send_json({"type": "error", "message": "端侧仅可上传事件"})
                    continue
                if msg_type == "ping":
                    await ws.send_json({"type": "pong", "state": mapping.get("state")})
                    continue
                envelope = {
                    "events": message.get("events") if message.get("events") is not None else [],
                    "ack_seq": message.get("ack_seq"),
                    "gap": message.get("gap"),
                }
                try:
                    batch = service.ingest_events(principal, session_id, envelope)
                except (PermissionError, DiagError) as exc:
                    await ws.send_json({"type": "error", "message": str(exc)})
                    continue
                await ws.send_json({"type": "ack", **batch})
    except WebSocketDisconnect:
        return
