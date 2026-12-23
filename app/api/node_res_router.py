"""节点资源状态 / detach（TRES 1.2.0）。

鉴权：Bearer node_token（与 comres / wirelog 同口径）。
挂载：app.main include_router(..., prefix="/api") + router prefix="/node-res"。
"""
from __future__ import annotations

from fastapi import APIRouter, Body, Depends, Header, HTTPException, Query
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from app.db import get_session
from app.domain import node_res
from app.domain.catalog import DomainError

router = APIRouter(prefix="/node-res", tags=["node-res"])


def _bearer(authorization: str | None) -> str:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="缺少 Bearer token")
    return authorization.split(" ", 1)[1].strip()


def _domain_http(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except DomainError as e:
        if e.code == node_res.CODE_RESOURCE_DETACHED:
            return JSONResponse(
                status_code=409,
                content=node_res.resource_detached_http_body(e),
            )
        code = e.code or ""
        if "UNAUTHORIZED" in code or "RETIRED" in code:
            status = 401
        elif code == "RESOURCE_ALREADY_BOUND":
            status = 409
        elif "NOT_FOUND" in code:
            status = 404
        else:
            status = 400
        raise HTTPException(status_code=status, detail={
            "code": e.code, "message": e.message, "detail": e.detail,
        })


@router.get("/resource-status")
def resource_status(
    authorization: str | None = Header(default=None),
    node_id: str | None = Query(default=None),
    session: Session = Depends(get_session),
):
    token = _bearer(authorization)
    return _domain_http(node_res.resource_status, session, token, node_id)


@router.post("/detach")
def detach(
    authorization: str | None = Header(default=None),
    payload: dict = Body(...),
    session: Session = Depends(get_session),
):
    token = _bearer(authorization)
    return _domain_http(
        node_res.detach,
        session,
        token,
        kind=payload.get("kind"),
        key=payload.get("key"),
        reason=payload.get("reason"),
        force=bool(payload.get("force")),
        force_device=bool(payload.get("force_device")),
        node_id=payload.get("node_id"),
    )


@router.get("/debug")
def debug_candidates(authorization: str | None = Header(default=None),
                     session: Session = Depends(get_session)):
    from app.domain import debug
    return _domain_http(debug.node_catalog, session, _bearer(authorization))


@router.post("/debug")
def publish_debug(authorization: str | None = Header(default=None),
                  payload: dict = Body(...), session: Session = Depends(get_session)):
    from app.domain import debug
    return _domain_http(debug.node_catalog, session, _bearer(authorization), payload)
