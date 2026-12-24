"""Operator cookie and independently provisioned node credentials never substitute for one another."""

from fastapi import APIRouter, Depends, HTTPException, Request
from app.web_auth import require_admin, parse_bearer_token
from app.domain.diagnostics import runtime, DiagError
from app.api.diag_stream import create_diag_stream_router

router = APIRouter(prefix="/diagnostics", tags=["diagnostics"])


def call(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except PermissionError:
        raise HTTPException(403, "诊断未启用或无权限") from None
    except DiagError as exc:
        raise HTTPException(exc.status, exc.code) from None


def operator(request: Request, user=Depends(require_admin)):
    if user.assist_id or request.url.scheme != "https":
        raise HTTPException(403, "需要 HTTPS 和管理员本人登录")
    if request.method == "POST" and request.headers.get(
        "origin"
    ) not in runtime.cfg.get("origins", []):
        raise HTTPException(403, "未授权来源")
    return call(runtime.operator, user.email)


def paired(conn):
    if conn.url.scheme in ("https", "wss"):
        return runtime.node(parse_bearer_token(conn.headers.get("authorization")))
    raise PermissionError()


def node(request: Request):
    return call(paired, request)


@router.get("/nodes/{node_id}")
def capabilities(node_id: str, actor=Depends(operator)):
    ctx = runtime.lookup(node_id)
    return {"diag_v1": bool(ctx), "ports": ctx["ports"] if ctx else []}


@router.post("/sessions")
def create(payload: dict, actor=Depends(operator)):
    return call(
        runtime.start,
        actor,
        **{
            k: payload.get(k)
            for k in ("node_id", "ports", "mode", "reason", "ticket_ref", "ttl")
        },
    )


@router.post("/claim")
def claim(payload: dict, actor=Depends(node)):
    return call(runtime.claim, actor, payload)


@router.get("/sessions/{sid}")
def status(sid: str, actor=Depends(operator)):
    return call(runtime.status, actor, sid)


@router.post("/sessions/{sid}/stop")
def stop(sid: str, actor=Depends(operator)):
    return call(runtime.stop, actor, sid)


@router.get("/node/{sid}")
def node_status(sid: str, actor=Depends(node)):
    data = call(runtime.status, actor, sid)
    return {k: data[k] for k in ("session_id", "state", "expires_at")}


@router.post("/node/{sid}/stop")
def node_stop(sid: str, actor=Depends(node)):
    return call(runtime.stop, actor, sid)


@router.get("/sessions/{sid}/events")
def events(sid: str, after: int = 0, limit: int = 100, actor=Depends(operator)):
    return call(runtime.read, actor, sid, after, limit)


@router.post("/sessions/{sid}/events")
def upload(sid: str, payload: dict, actor=Depends(node)):
    return call(runtime.ingest, principal=actor, session_id=sid, payload=payload)


def ws_actor(conn):
    try:
        return paired(conn)
    except PermissionError:
        return None


stream = create_diag_stream_router(
    authorize_session=runtime.authorize,
    service=runtime,
    websocket_only=True,
    allowed_origins=runtime.cfg.get("origins", []),
    resolve_ws_principal=ws_actor,
)
