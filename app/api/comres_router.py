"""COMRes 北向路由（契约 §2.7）。

节点侧 register / unregister / heartbeat：Bearer node_token。
占用方 allocated-heartbeat、资源视图 resources：Web 登录（管理面）。
客户端自助申请 apply / 轮询：无需登录（限流）；审批与设置：登录 cookie。
旧 /api/wirelog/* 保持不变。
"""
from __future__ import annotations

from fastapi import APIRouter, Body, Depends, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from app.db import get_session
from app.domain import comres, comres_apply, comres_prune, node_res
from app.domain.catalog import DomainError
from app import web_auth

router = APIRouter(prefix="/comres")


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
        if e.code == "COMRES_RATE_LIMITED":
            raise HTTPException(status_code=429, detail={
                "code": e.code, "message": e.message, "detail": e.detail})
        status = 401 if "UNAUTHORIZED" in e.code or "RETIRED" in e.code else (
            404 if "NOT_FOUND" in e.code else 400)
        raise HTTPException(status_code=status, detail={
            "code": e.code, "message": e.message, "detail": e.detail})


def _client_ip(request: Request) -> str | None:
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip() or None
    if request.client:
        return request.client.host
    return None


@router.post("/register")
def register(authorization: str | None = Header(default=None),
             payload: dict = Body(...),
             session: Session = Depends(get_session)):
    token = _bearer(authorization)
    return _domain_http(comres.register, session, token, payload)


@router.post("/unregister")
def unregister(authorization: str | None = Header(default=None),
               payload: dict = Body(...),
               session: Session = Depends(get_session)):
    token = _bearer(authorization)
    return _domain_http(comres.unregister, session, token, payload)


@router.post("/heartbeat")
def heartbeat(authorization: str | None = Header(default=None),
              payload: dict = Body(...),
              session: Session = Depends(get_session)):
    token = _bearer(authorization)
    return _domain_http(comres.heartbeat, session, token, payload)


@router.post("/allocated-heartbeat")
def allocated_heartbeat(payload: dict = Body(...),
                        session: Session = Depends(get_session),
                        identity=Depends(web_auth.require_login)):
    return _domain_http(
        comres.allocated_heartbeat, session, payload,
        actor=getattr(identity, "email", None),
    )


@router.get("/resources")
def resources(session: Session = Depends(get_session),
              _id=Depends(web_auth.require_login)):
    return comres.list_resources(session)


@router.get("/console-url")
def get_console_url(node_id: str, slot: int | None = None,
                    session: Session = Depends(get_session),
                    _id=Depends(web_auth.require_login)):
    """控制台地址：带 token 片段，点开即用（不再手工填 token）。"""
    return _domain_http(comres.console_url, session, node_id, slot)


@router.get("/bundles")
def bundles(session: Session = Depends(get_session),
            _id=Depends(web_auth.require_login)):
    """设备资源包：ADB + 串口成套（同一台设备一次拿全）。"""
    from app.domain import bundle as bundle_svc

    return bundle_svc.build_bundles(session)


@router.get("/bundles/{device_id}")
def bundle_of_device(device_id: str,
                     session: Session = Depends(get_session),
                     _id=Depends(web_auth.require_login)):
    from app.domain import bundle as bundle_svc

    return _domain_http(bundle_svc.device_bundle, session, device_id)


@router.post("/recover")
def recover(payload: dict = Body(...),
            session: Session = Depends(get_session),
            identity=Depends(web_auth.require_login)):
    """串口恢复：readonly / restart_adbd / reboot（管理员或租约持有人）。"""
    from app.domain import serial_recover

    device_id = (payload or {}).get("device_id")
    level = (payload or {}).get("level")
    slot = (payload or {}).get("slot")
    if not device_id or not level:
        raise HTTPException(status_code=400, detail="device_id 与 level 必填")
    return _domain_http(
        serial_recover.recover, session,
        device_id=device_id, level=level,
        actor=getattr(identity, "email", "web"),
        email=getattr(identity, "email", ""),
        is_admin=getattr(identity, "role", "") == "admin",
        slot=int(slot) if slot is not None else None,
    )


@router.get("/recover/levels")
def recover_levels():
    """串口恢复可选级别（供 Web 渲染）。"""
    from app.domain import serial_recover

    return {
        "levels": [
            {"key": k, "label": v["label"], "commands": v["commands"]}
            for k, v in serial_recover.LEVELS.items()
        ]
    }


@router.get("/ports/{node_id}/{slot}/fingerprint")
def get_port_fingerprint(node_id: str, slot: int,
                         session: Session = Depends(get_session),
                         _id=Depends(web_auth.require_login)):
    """单端口设备指纹（fp.v1）；无则 fingerprint/fp_verdict 为 null。"""
    return _domain_http(comres.get_port_fingerprint, session, node_id, slot)


@router.post("/reachability")
def post_reachability(payload: dict = Body(default={}),
                      session: Session = Depends(get_session),
                      _id=Depends(web_auth.require_login)):
    """TRES→endpoint TCP 可达性探测；body 可选 ``{node_id?, slot?, timeout?}``。"""
    payload = payload or {}
    node_id = payload.get("node_id") or None
    slot = payload.get("slot")
    if slot is not None:
        try:
            slot = int(slot)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="slot 必须为整数")
    timeout = payload.get("timeout", 1.5)
    try:
        timeout = float(timeout)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="timeout 必须为数字")
    return comres.probe_reach(
        session, node_id=node_id, slot=slot, timeout=timeout,
    )


# ---------------- 客户端自助申请（无需登录，限流） ----------------

@router.post("/apply")
def post_apply(request: Request,
               payload: dict = Body(...),
               session: Session = Depends(get_session)):
    ip = _client_ip(request)
    _domain_http(comres_apply.check_rate_limit, f"apply:{ip or 'unknown'}")
    return _domain_http(comres_apply.apply_client, session, payload, source_ip=ip)


@router.get("/apply/{client_id}")
def get_apply(client_id: str,
              request: Request,
              session: Session = Depends(get_session)):
    ip = _client_ip(request)
    _domain_http(comres_apply.check_rate_limit, f"apply-get:{ip or 'unknown'}")
    return _domain_http(comres_apply.get_apply_status, session, client_id)


# ---------------- 管理面：审批 / 设置 ----------------

@router.get("/applications")
def get_applications(status: str | None = Query(default=None),
                     page: int = Query(default=1, ge=1),
                     page_size: int = Query(default=50, ge=1, le=200),
                     session: Session = Depends(get_session),
                     _id=Depends(web_auth.require_login)):
    return comres_apply.list_applications(
        session, status=status, page=page, page_size=page_size,
    )


@router.post("/applications/{request_id}/approve")
def post_approve(request_id: int,
                 payload: dict = Body(default={}),
                 session: Session = Depends(get_session),
                 identity=Depends(web_auth.require_login)):
    return _domain_http(
        comres_apply.approve_application, session, request_id,
        actor=getattr(identity, "email", None),
        note=(payload or {}).get("note"),
    )


@router.post("/applications/{request_id}/reject")
def post_reject(request_id: int,
                payload: dict = Body(...),
                session: Session = Depends(get_session),
                identity=Depends(web_auth.require_login)):
    return _domain_http(
        comres_apply.reject_application, session, request_id,
        reason=(payload or {}).get("reason") or "",
        actor=getattr(identity, "email", None),
    )


@router.post("/applications/{request_id}/revoke")
def post_revoke(request_id: int,
                session: Session = Depends(get_session),
                identity=Depends(web_auth.require_login)):
    return _domain_http(
        comres_apply.revoke_application, session, request_id,
        actor=getattr(identity, "email", None),
    )


@router.get("/apply-settings")
def get_apply_settings(session: Session = Depends(get_session),
                       _id=Depends(web_auth.require_login)):
    return {"auto_approve": comres_apply.get_auto_approve(session)}


@router.put("/apply-settings")
def put_apply_settings(payload: dict = Body(...),
                       session: Session = Depends(get_session),
                       _id=Depends(web_auth.require_login)):
    if "auto_approve" not in (payload or {}):
        raise HTTPException(status_code=400, detail="需要 auto_approve")
    val = payload["auto_approve"]
    if isinstance(val, str):
        enabled = val.strip().lower() in ("1", "true", "yes", "on")
    else:
        enabled = bool(val)
    return {"auto_approve": comres_apply.set_auto_approve(session, enabled)}


# ---------------- 客户端版本策略（P1，0.54.31） ----------------

@router.get("/version-policy")
def get_version_policy(session: Session = Depends(get_session),
                       _id=Depends(web_auth.require_login)):
    """当前策略 + 生效后的默认阈值（未命中 nodes/platforms 覆盖时）。"""
    policy = comres.get_version_policy(session)
    default = policy.get("default") if isinstance(policy, dict) else None
    return {
        "policy": policy,
        "effective": dict(default) if isinstance(default, dict) else {},
    }


@router.put("/version-policy")
def put_version_policy(payload: dict = Body(...),
                       session: Session = Depends(get_session),
                       identity=Depends(web_auth.require_admin)):
    """保存/清空客户端版本策略（admin）。非法字段 → 400 + 明确字段名。"""
    return _domain_http(
        comres.set_version_policy, session, payload,
        actor=getattr(identity, "email", None) or "admin",
    )


# ---------------- 维护：审计 / 清理无效资源（t942） ----------------

@router.get("/maintenance/audit")
def get_maintenance_audit(session: Session = Depends(get_session),
                          _id=Depends(web_auth.require_login)):
    """dry-run：duplicates / stale / orphan_nodes / allocated_zombie。"""
    return comres_prune.audit_maintenance(session)


@router.post("/maintenance/prune")
def post_maintenance_prune(payload: dict = Body(default={}),
                           session: Session = Depends(get_session),
                           identity=Depends(web_auth.require_login)):
    """按规则清理；body ``{dry_run?: bool}``，写 wl_audit。"""
    payload = payload or {}
    dry_run = bool(payload.get("dry_run", False))
    return comres_prune.prune_maintenance(
        session, dry_run=dry_run,
        actor=getattr(identity, "email", None) or "admin",
    )


@router.post("/placeholders/purge-stale")
def post_placeholders_purge_stale(
    days: int | None = Query(default=None, ge=1, le=365),
    session: Session = Depends(get_session),
    identity=Depends(web_auth.require_admin),
):
    """1.0.1：手动触发陈旧自动占位回收（retire，不写 tombstone）。

    Query ``days`` 覆盖默认 TTL；返回 scanned/retired 列表。
    """
    return comres.retire_stale_placeholders(
        session,
        days=days,
        actor=getattr(identity, "email", None) or "admin",
        commit=True,
    )


@router.post("/feedback")
def node_feedback(authorization: str | None = Header(default=None),
                  payload: dict = Body(...),
                  session: Session = Depends(get_session)):
    """节点侧提交问题反馈（Bearer node_token），直接进 TRES 反馈列表。

    body: {"category": "bug|improvement|question|praise", "content": "..."}
    """
    from app.domain import feedback as fb, wirelog

    token = _bearer(authorization)
    node = wirelog._auth_node(session, token)
    return _domain_http(
        fb.submit_feedback, session,
        credential=None,
        category=payload.get("category"),
        content=payload.get("content"),
        agent_label=str(payload.get("agent_label") or f"comres-node:{node.node_id}"),
    )
