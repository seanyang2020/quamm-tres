"""客户端自更新 manifest（P1，0.54.31）。

路径对齐 deskserialhub elsb/update/client.py 的硬编码：
  GET {server_url}/api/update/manifest?channel=<ch>

返回字段对齐 elsb/update/package.py Manifest：version / build / sha256 / size /
url / channel / notes / filename（客户端实际读取 version / build / sha256 /
size / url / notes / channel / filename）。

P1 鉴权：require_login（浏览器/已登录场景）。P2 需改为 node_token 匿名鉴权，
让未登录的客户端进程也能拉取 manifest —— 本任务不实现匿名。
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from app import web_auth
from app.db import get_session
from app.models import WlPackage

router = APIRouter(prefix="/update")

_PACKAGE_NAME = "deskserialhub"
_ALLOWED_CHANNELS = ("prod", "beta")


def _pkg_manifest(pkg: WlPackage) -> dict:
    return {
        "version": pkg.version,
        "build": "",
        "sha256": pkg.sha256,
        "size": int(pkg.size_bytes or 0),
        "url": f"/api/packages/{pkg.id}/download",
        "notes": pkg.notes or "",
        "filename": pkg.filename or "",
        "channel": pkg.channel or "prod",
    }


@router.get("/manifest")
def get_manifest(channel: str | None = Query(default=None),
                 session: Session = Depends(get_session),
                 _id=Depends(web_auth.require_login)):
    ch = (channel or "").strip().lower() or "prod"
    if ch == "stable":
        # 兼容 deskserialhub UpdateCfg 默认 channel="stable"
        ch = "prod"
    if ch not in _ALLOWED_CHANNELS:
        raise HTTPException(status_code=400, detail="channel 只能是 prod|beta")
    pkg = (
        session.query(WlPackage)
        .filter_by(name=_PACKAGE_NAME, channel=ch)
        .order_by(WlPackage.id.desc())
        .first()
    )
    if pkg is None:
        raise HTTPException(status_code=404, detail="该渠道暂无 deskserialhub 安装包")
    return _pkg_manifest(pkg)
