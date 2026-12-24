"""客户端自更新 manifest（0.54.32）。

路径对齐 deskserialhub elsb/update/client.py 的硬编码：
  GET {server_url}/api/update/manifest?channel=<ch>

返回字段对齐 elsb/update/package.py Manifest：version / build / sha256 / size /
url / channel / notes / filename / name（客户端实际读取 version / build / sha256 /
size / url / notes / channel / filename）。

鉴权：登录 cookie 或 Authorization: Bearer <node_token> 二者其一
（P2：客户端进程无网页 session，靠 node_token 拉包）。
包名兼容：优先 elsb，其次 deskserialhub / tres-serialhub；platform=Windows。
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from fastapi import Request
from app import web_auth
from app.db import get_session
from app.models import WlPackage

router = APIRouter(prefix="/update")

# 发布名历史兼容：库内现行多为 elsb；旧包可能是 deskserialhub / tres-serialhub
_PACKAGE_NAMES = ("elsb", "deskserialhub", "tres-serialhub")
_ALLOWED_CHANNELS = ("prod", "beta")
_PLATFORM = "Windows"


def _pkg_manifest(pkg: WlPackage) -> dict:
    return {
        "version": pkg.version,
        "build": "",
        "sha256": pkg.sha256,
        "size": int(pkg.size_bytes or 0),
        # 客户端带 node_token 即可下载（见 packages_router.download）
        "url": f"/api/packages/{pkg.id}/download",
        "notes": pkg.notes or "",
        "filename": pkg.filename or "",
        "channel": pkg.channel or "prod",
        "name": pkg.name,
    }


def _find_client_package(session: Session, channel: str) -> WlPackage | None:
    """按优先级找最新 Windows 安装包：elsb → deskserialhub → tres-serialhub。"""
    for name in _PACKAGE_NAMES:
        pkg = (
            session.query(WlPackage)
            .filter_by(name=name, channel=channel, platform=_PLATFORM)
            .order_by(WlPackage.id.desc())
            .first()
        )
        if pkg is not None:
            return pkg
    return None


@router.get("/manifest")
def get_manifest(
    channel: str | None = Query(default=None),
    session: Session = Depends(get_session),
    _id=Depends(web_auth.require_login_or_node),
):
    ch = (channel or "").strip().lower() or "prod"
    if ch == "stable":
        # 兼容 deskserialhub UpdateCfg 默认 channel="stable"
        ch = "prod"
    if ch not in _ALLOWED_CHANNELS:
        raise HTTPException(status_code=400, detail="channel 只能是 prod|beta")
    pkg = _find_client_package(session, ch)
    if pkg is None:
        raise HTTPException(status_code=404, detail="该渠道暂无 elsb 安装包")
    return _pkg_manifest(pkg)


@router.post("/idle-window")
def reserve_idle_window(
    session: Session = Depends(get_session),
    identity=Depends(web_auth.require_login_or_node),
):
    """Only the authenticated endpoint can reserve its own restart window."""
    from app.domain import endpoint_update

    if not isinstance(identity, web_auth.NodeIdentity):
        raise HTTPException(status_code=403, detail="需要节点凭据")
    granted = endpoint_update.reserve(session, identity.node_id)
    session.commit()
    return {"granted": granted, "ttl_s": endpoint_update.WINDOW_SECONDS if granted else 0}


@router.post("/port-identity")
def port_identity_action(body: dict, session: Session = Depends(get_session),
                         identity=Depends(web_auth.require_login_or_node)):
    from app.domain import port_identity
    from app.domain.catalog import DomainError
    if not isinstance(identity, web_auth.NodeIdentity):
        raise HTTPException(status_code=403, detail="需要节点凭据")
    try:
        return port_identity.handle(session, identity.node_id, body)
    except DomainError as exc:
        session.rollback()
        raise HTTPException(status_code=409, detail=exc.message) from exc


@router.get("/nodes/{node_id}/check")
def update_check_status(node_id: str, identity=Depends(web_auth.require_admin)):
    from app.domain.update_checks import checks
    if identity.assist_id:
        raise HTTPException(403, "临时登录不可检查更新")
    return checks.status(node_id)


@router.post("/nodes/{node_id}/check")
def request_update_check(node_id: str, request: Request, session: Session=Depends(get_session),
                         identity=Depends(web_auth.require_admin)):
    from app.domain.update_checks import checks
    if identity.assist_id or request.headers.get("X-TRES-Action") != "check-update":
        raise HTTPException(403, "需要管理员本人操作")
    return checks.enqueue(session,node_id,identity.email)
