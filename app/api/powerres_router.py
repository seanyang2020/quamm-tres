"""PowerRes 北向路由：电源资源 inventory / bind / sync。

管理面：web_auth.require_login。
节点面 sync：Bearer node_token（与 comres_router 一致）。
"""
from __future__ import annotations

from fastapi import APIRouter, Body, Depends, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session
from pydantic import BaseModel, StrictBool, StrictInt

from app import web_auth
from app.api.endpoint_version import require_desk_version
from app.db import get_session
from app.domain import powerres, powerres_lease, wirelog, node_res
from app.domain import powerreboot
from app.domain.catalog import DomainError

router = APIRouter(prefix="/powerres", tags=["powerres"])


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
        elif "NOT_FOUND" in code or code == "POWERRES_UNKNOWN_CHANNEL":
            status = 404
        elif (
            "BUSY" in code
            or "HELD" in code
            or "UNREGISTERED" in code
            or "OFFLINE" in code
            or "DEVICE_MISSING" in code
            or "OCCUPIED" in code
        ):
            status = 409
        else:
            status = 400
        raise HTTPException(status_code=status, detail={
            "code": e.code, "message": e.message, "detail": e.detail,
        })


class ReconcileRequest(BaseModel):
    dry_run: StrictBool = True


class PruneRequest(ReconcileRequest):
    older_than_days: StrictInt = 30
    confirm: StrictBool = False


@router.post("/reconcile")
def reconcile(
    payload: ReconcileRequest = Body(default_factory=ReconcileRequest),
    session: Session = Depends(get_session),
    identity=Depends(web_auth.require_admin),
):
    return _domain_http(powerres.reconcile, session, dry_run=payload.dry_run, actor=identity.email)


@router.post("/prune-stale")
def prune_stale(
    payload: PruneRequest = Body(default_factory=PruneRequest),
    session: Session = Depends(get_session),
    identity=Depends(web_auth.require_admin),
):
    return _domain_http(powerres.prune_stale, session, older_than_days=payload.older_than_days,
                        dry_run=payload.dry_run, confirm=payload.confirm, actor=identity.email)


@router.get("/diagnostics")
def diagnostics(session: Session = Depends(get_session), _id=Depends(web_auth.require_admin)):
    return powerres.diagnostics(session)


@router.get("/overview")
def overview(
    session: Session = Depends(get_session),
    _id=Depends(web_auth.require_login),
):
    """只含有 power 资源或已有绑定的节点，供前端节点下拉。"""
    return _domain_http(powerres.overview, session)


@router.get("/inventory")
def inventory(
    node_id: str = Query(...),
    session: Session = Depends(get_session),
    _id=Depends(web_auth.require_login),
):
    """0.54.44：返回 {rev, channels}（节点级 rev + 通道完整行）。"""
    return _domain_http(powerres.get_inventory, session, node_id)


@router.get("/changes")
def changes(
    node_id: str = Query(...),
    since: int = Query(0),
    session: Session = Depends(get_session),
    _id=Depends(web_auth.require_login),
):
    """0.54.44：增量读取变更（since 之后变更的完整行 + removed）；truncated 时前端回退全量。"""
    return _domain_http(powerres.changes, session, node_id, since)


@router.post("/inventory")
def inventory_upsert(
    payload: dict = Body(...),
    session: Session = Depends(get_session),
    _id=Depends(web_auth.require_admin),
):
    """手工登记电源资源（无 hub 上报时的兜底）；幂等 upsert。"""
    return _domain_http(
        powerres.upsert_inventory_item,
        session,
        payload.get("node_id"),
        payload.get("power_dev"),
        payload.get("channel"),
        name=payload.get("name"),
        com=payload.get("com"),
        endpoint=payload.get("endpoint"),
        state=payload.get("state"),
        location=payload.get("location"),
        driver=payload.get("driver"),
    )


@router.post("/remove-absent")
def remove_absent(payload: dict = Body(...), session: Session = Depends(get_session),
                  identity=Depends(web_auth.require_admin)):
    from app.domain.resource_removal import remove_absent
    if payload.get("confirm") is not True or not payload.get("node_id") or not payload.get("power_dev"):
        raise HTTPException(400, "请核实节点、插线板和受影响的设备后确认")
    return _domain_http(remove_absent, session, payload["node_id"], payload["power_dev"],
                        payload.get("channels"), identity.email)


@router.delete("/inventory")
def inventory_delete(
    node_id: str = Query(...),
    power_dev: str = Query(...),
    channel: int = Query(...),
    session: Session = Depends(get_session),
    _id=Depends(web_auth.require_admin),
):
    return _domain_http(
        powerres.delete_inventory_item,
        session,
        node_id,
        power_dev,
        channel,
    )


@router.get("/binding-counts")
def binding_counts(session: Session = Depends(get_session), _id=Depends(web_auth.require_login)):
    """Count enabled channels across nodes, matching the device-wide limit."""
    from sqlalchemy import func
    from app.models import PowerResBinding
    return dict(powerres.current_bindings(session)
                .with_entities(PowerResBinding.device_id, func.count(PowerResBinding.id))
                .group_by(PowerResBinding.device_id).all())


@router.get("/bindings")
def bindings(
    node_id: str = Query(...),
    session: Session = Depends(get_session),
    _id=Depends(web_auth.require_login),
):
    return _domain_http(powerres.list_bindings, session, node_id)


@router.post("/bind")
def bind(
    payload: dict = Body(...),
    session: Session = Depends(get_session),
    _id=Depends(web_auth.require_admin),
):
    return _domain_http(
        powerres.bind,
        session,
        payload.get("node_id"),
        payload.get("power_dev"),
        payload.get("channel"),
        payload.get("endpoint"),
        device_id=payload.get("device_id"),
        label=payload.get("label"),
        com=payload.get("com"),
        slot=payload.get("slot"),
        **({"note": payload.get("note")} if "note" in payload else {}),
    )


@router.post("/binding/note")
def binding_note(
    payload: dict = Body(...),
    session: Session = Depends(get_session),
    _id=Depends(web_auth.require_admin),
):
    """管理员更新电源绑定备注。空串或 null 清空。"""
    return _domain_http(
        powerres.update_binding_note,
        session,
        payload.get("note"),
        binding_id=payload.get("id") if payload.get("id") is not None else payload.get("binding_id"),
        node_id=payload.get("node_id"),
        power_dev=payload.get("power_dev"),
        channel=payload.get("channel"),
    )


@router.post("/unbind")
def unbind(
    payload: dict = Body(...),
    session: Session = Depends(get_session),
    _id=Depends(web_auth.require_admin),
):
    return _domain_http(
        powerres.unbind,
        session,
        payload.get("node_id"),
        payload.get("power_dev"),
        payload.get("channel"),
    )


@router.post("/action")
def channel_action(
    payload: dict = Body(...),
    session: Session = Depends(get_session),
    identity=Depends(web_auth.require_admin),
):
    """PT7a：管理员通道级开/关/重启/查询（不经被测设备 DeviceSerialPort）。"""
    return _domain_http(
        powerres.channel_action,
        session,
        payload.get("node_id"),
        payload.get("power_dev"),
        payload.get("channel"),
        payload.get("action"),
        by=f"web:{identity.email}",
        hold_ms=payload.get("hold_ms"),
        force=bool(payload.get("force")),
        reason=payload.get("reason"),
        refresh=bool(payload.get("refresh")),
    )


@router.post("/lease/acquire")
def lease_acquire(
    payload: dict = Body(...),
    session: Session = Depends(get_session),
    identity=Depends(web_auth.require_admin),
):
    """0.54.42：获取/续约通道业务租约（同 holder 幂等续约；他人持有 → 409）。"""
    return _domain_http(
        powerres_lease.acquire,
        session,
        payload.get("node_id"),
        payload.get("power_dev"),
        payload.get("channel"),
        f"web:{identity.email}",
        ttl_sec=payload.get("ttl_sec"),
        created_by=f"web:{identity.email}",
        reason=payload.get("reason"),
    )


@router.post("/lease/renew")
def lease_renew(
    payload: dict = Body(...),
    session: Session = Depends(get_session),
    identity=Depends(web_auth.require_admin),
):
    return _domain_http(
        powerres_lease.renew,
        session,
        payload.get("node_id"),
        payload.get("power_dev"),
        payload.get("channel"),
        f"web:{identity.email}",
        ttl_sec=payload.get("ttl_sec"),
    )


@router.post("/lease/release")
def lease_release(
    payload: dict = Body(...),
    session: Session = Depends(get_session),
    identity=Depends(web_auth.require_admin),
):
    return _domain_http(
        powerres_lease.release,
        session,
        payload.get("node_id"),
        payload.get("power_dev"),
        payload.get("channel"),
        f"web:{identity.email}",
        reason=payload.get("reason"),
    )


@router.get("/leases")
def leases(
    node_id: str = Query(...),
    session: Session = Depends(get_session),
    _id=Depends(web_auth.require_login),
):
    """当前节点 active 租约列表（供前端通道行渲染）。"""
    return _domain_http(powerres_lease.list_leases, session, node_id)


@router.post("/sync")
def sync(
    request: Request,
    authorization: str | None = Header(default=None),
    payload: dict = Body(...),
    session: Session = Depends(get_session),
):
    """节点上报电源 inventory；node_id 缺省用 token 对应节点。"""
    token = _bearer(authorization)

    def _run():
        node = wirelog._auth_node(session, token)
        node_id = (payload.get("node_id") or "").strip() or node.node_id
        if node_id != node.node_id:
            raise DomainError(
                "POWERRES_NODE_MISMATCH",
                f"payload.node_id={node_id} 与 token 节点 {node.node_id} 不一致",
            )
        desk = require_desk_version(request, payload, stored_sw=node.sw_version)
        if desk and payload.get("sync_epoch") is None:
            raise DomainError("POWERRES_BAD_PAYLOAD", "DeskSerialHub 必须上报 sync_epoch 和 revision")
        # 只有显式 [] 才能清空全量清单。旧版纯删除 delta 可以不带 devices。
        devices = payload.get("devices", [] if not desk and payload.get("mode") == "delta" else None)
        # 0.54.44（P0-3）：hub 增量能力声明。
        # payload.incremental 显式声明优先；否则含 mode 字段即视为理解增量协议。
        if "incremental" in payload:
            incremental_declared = bool(payload.get("incremental"))
        elif "mode" in payload:
            incremental_declared = True
        else:
            incremental_declared = None
        # hub /api/ports power 段亦可带 sync_mode / full_reconcile_sec / 心跳
        cadence = payload.get("power") if isinstance(payload.get("power"), dict) else {}
        return powerres.sync_inventory(
            session,
            node_id,
            devices,
            mode=payload.get("mode") or "full",
            removed=payload.get("removed"),
            revision=payload.get("revision"),
            sync_epoch=payload.get("sync_epoch"),
            incremental_declared=incremental_declared,
            sync_mode=(
                payload.get("sync_mode")
                if payload.get("sync_mode") is not None
                else cadence.get("sync_mode")
            ),
            full_reconcile_sec=(
                payload.get("full_reconcile_sec")
                if payload.get("full_reconcile_sec") is not None
                else cadence.get("full_reconcile_sec")
            ),
            sync_heartbeat_s=(
                payload.get("sync_heartbeat_s")
                if payload.get("sync_heartbeat_s") is not None
                else (
                    cadence.get("sync_heartbeat_s")
                    if cadence.get("sync_heartbeat_s") is not None
                    else cadence.get("heartbeat_s")
                )
            ),
        )

    return _domain_http(_run)

@router.post("/reboot-test", status_code=202)
def reboot_test(
    payload: dict = Body(...),
    identity=Depends(web_auth.require_admin),
):
    """通道级重启测试：间隔/次数/停止由进程内单例 runner 执行。"""
    return _domain_http(
        powerreboot.start,
        payload.get("node_id"),
        payload.get("power_dev"),
        payload.get("channel"),
        payload.get("interval_s"),
        payload.get("repeat"),
        hold_ms=payload.get("hold_ms"),
        by=f"web:{identity.email}",
        confirm=bool(payload.get("confirm")),
    )


@router.post("/reboot-test/stop")
def reboot_test_stop(
    _id=Depends(web_auth.require_admin),
):
    return _domain_http(powerreboot.stop)


@router.get("/reboot-test/status")
def reboot_test_status(
    _id=Depends(web_auth.require_login),
):
    return _domain_http(powerreboot.status)
