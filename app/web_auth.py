"""Web 登录会话（v0.11）：HttpOnly 签名 cookie + 角色依赖。

一套 rr_ token 两用：
- MCP 端仍走 Authorization: Bearer 头，完全不读 cookie（见 mcp/middleware.py）。
- Web 端用 /api/auth/login 以 rr_ token 换一个短期会话 cookie，后续请求带 cookie 即可。

cookie 里只存 credential_id，服务端每次请求复核凭据未吊销 / 未过期（吊销即时生效），
签名用 HMAC-SHA256，避免伪造。read-only 展示接口用 optional_identity（可匿名），
管理 / 写操作用 require_login（未登录 401）与 require_admin（user 403）。

0.54.32：节点侧可用 Authorization: Bearer <node_token>（复用 wl_node 哈希校验），
与 cookie 登录并行；见 optional_node / require_login_or_node。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import re
import time
from dataclasses import dataclass

from fastapi import Depends, HTTPException, Request
from sqlalchemy.orm import Session

from app.config import settings
from app.session_key import get_session_secret
from app.db import get_session
from app.domain.catalog import DomainError
from app.models import Contact, Credential, Principal, WireLogNode, LoginAssist
from app.utils import token_prefix, utcnow

SESSION_COOKIE = "quamm_session"
_ROLE_ADMIN = "admin"
_ROLE_USER = "user"

_LOG = logging.getLogger("app.web_auth")

NODE_TOKEN_INVALID_CODE = "NODE_TOKEN_INVALID"
NODE_TOKEN_INVALID_HINT = (
    "本地 token 已失效，请用 TRES 控制台重新签发或在节点侧重新 apply"
)
# 按节点（或 token 前缀）去重：进程内每个 key 只 WARNING 一次
_invalid_token_warned: set[str] = set()


@dataclass
class WebIdentity:
    email: str
    name: str | None
    role: str                 # admin | user
    principal_id: int
    credential_id: int
    assist_id: str | None = None
    phone_login: bool | None = None


@dataclass
class NodeIdentity:
    """Bearer node_token 鉴权成功后的节点身份。"""

    node_id: str
    display_name: str | None

    @property
    def actor(self) -> str:
        return f"node:{self.node_id}"


def _secret() -> bytes:
    # 1.2.7：不再使用代码内默认密钥；未配置时由 app.session_key 生成并落盘
    return get_session_secret().encode("utf-8")


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii")


def _b64d(text: str) -> bytes:
    return base64.urlsafe_b64decode(text.encode("ascii"))


def is_phone(request: Request) -> bool:
    # 仅用于选择界面和会话策略，UA 不作为身份凭据。
    ua = request.headers.get("user-agent", "")
    return bool(re.search(r"iPhone|iPod|Android.*(?:Mobile|MicroMessenger)", ua, re.I)
                and "windows" not in ua.lower())


def make_session(credential_id: int, *, hours=None, assist_id=None, phone_login=None) -> str:
    payload = {
        "cid": credential_id,
        "exp": int(time.time()) + (hours or settings.web_session_hours) * 3600,
    }
    if phone_login is not None:
        payload["phone"] = phone_login
    if assist_id:
        payload["assist"] = assist_id
    body = _b64e(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    sig = _b64e(hmac.new(_secret(), body.encode("ascii"), hashlib.sha256).digest())
    return f"{body}.{sig}"


def set_session_cookie(request, response, credential_id, hours, assist_id=None):
    response.set_cookie(
        SESSION_COOKIE, make_session(credential_id, hours=hours, assist_id=assist_id,
                                     phone_login=is_phone(request) and not assist_id),
        max_age=hours * 3600, httponly=True, secure=request.url.scheme == "https",
        samesite="lax", path="/",
    )


def read_session(token: str | None) -> dict | None:
    if not token:
        return None
    body, dot, sig = token.partition(".")
    if not dot:
        return None
    expected = _b64e(hmac.new(_secret(), body.encode("ascii"), hashlib.sha256).digest())
    if not hmac.compare_digest(sig, expected):
        return None
    try:
        data = json.loads(_b64d(body))
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict) or int(data.get("exp", 0)) < int(time.time()):
        return None
    return data


def contact_name(session: Session, email: str) -> str | None:
    c = session.get(Contact, email)
    return c.name if c and c.name else None


def session_identity(session: Session, data: dict | None) -> WebIdentity | None:
    if not data:
        return None
    assist_id = data.get("assist")
    if assist_id:
        grant = session.get(LoginAssist, assist_id)
        if (not grant or grant.state != "active" or grant.expires_at <= utcnow()
                or grant.credential_id != data.get("cid")):
            return None
    cred = session.get(Credential, data.get("cid"))
    if not cred or not cred.active:
        return None
    principal = session.get(Principal, cred.principal_id)
    if not principal or principal.status != "active":
        return None
    admin = cred.role == _ROLE_ADMIN or principal.is_admin
    return WebIdentity(email=principal.email, name=principal.name or contact_name(session, principal.email),
                       role=_ROLE_ADMIN if admin else _ROLE_USER, principal_id=principal.id,
                       credential_id=cred.id, assist_id=assist_id, phone_login=data.get("phone"))


def optional_identity(
    request: Request, session: Session = Depends(get_session)
) -> WebIdentity | None:
    """解析 cookie；无 / 无效 / 凭据已吊销 -> None（不抛错，供只读展示接口使用）。"""
    data = read_session(request.cookies.get(SESSION_COOKIE))
    identity = session_identity(session, data)
    if data and data.get("assist") and not identity and request.url.path != "/api/auth/logout":
        raise HTTPException(401, "临时登录已失效")
    return identity


def forbid_temporary(request: Request) -> None:
    """独立于角色限制长期凭据，也兼容不使用 Web 登录的节点申请接口。"""
    data = read_session(request.cookies.get(SESSION_COOKIE))
    if data and data.get("assist"):
        raise HTTPException(403, "临时登录不能管理长期 Token，请使用 Token 登录")


def require_login(identity: WebIdentity | None = Depends(optional_identity)) -> WebIdentity:
    if identity is None:
        raise HTTPException(status_code=401, detail="未登录")
    return identity


def require_admin(identity: WebIdentity = Depends(require_login)) -> WebIdentity:
    if identity.role != _ROLE_ADMIN:
        raise HTTPException(status_code=403, detail="仅管理员可用")
    return identity


def parse_bearer_token(authorization: str | None) -> str | None:
    """从 Authorization 头取出 Bearer 明文；缺失或非 Bearer → None。"""
    if not authorization or not authorization.lower().startswith("bearer "):
        return None
    token = authorization.split(" ", 1)[1].strip()
    return token or None


def resolve_node_token(session: Session, token: str | None):
    """按 wl_node.node_token_hash 校验节点 token；复用 wirelog._auth_node。

    返回 WireLogNode；token 缺失/无效/退役 → DomainError。
    """
    from app.domain import wirelog

    return wirelog._auth_node(session, token)


def optional_node(
    request: Request, session: Session = Depends(get_session)
) -> NodeIdentity | None:
    """解析 Authorization: Bearer <node_token>；无头 / 非法 / 退役 → None。"""
    token = parse_bearer_token(request.headers.get("authorization"))
    if not token:
        return None
    try:
        node = resolve_node_token(session, token)
    except DomainError:
        return None
    return NodeIdentity(node_id=node.node_id, display_name=node.display_name)


def _node_token_invalid_detail() -> dict:
    return {
        "code": NODE_TOKEN_INVALID_CODE,
        "hint": NODE_TOKEN_INVALID_HINT,
    }


def _warn_invalid_node_token_once(session: Session, token: str) -> None:
    """API 日志按节点去重警告一次（不泄露库内 / 明文 token）。"""
    prefix = token_prefix(token)
    node = (
        session.query(WireLogNode)
        .filter_by(token_prefix=prefix)
        .order_by(WireLogNode.last_heartbeat_at.desc())
        .first()
    )
    key = node.node_id if node is not None else f"prefix:{prefix}"
    if key in _invalid_token_warned:
        return
    _invalid_token_warned.add(key)
    if node is not None:
        _LOG.warning(
            "node token invalid (node_id=%s display=%s)：%s",
            node.node_id, node.display_name, NODE_TOKEN_INVALID_HINT,
        )
    else:
        _LOG.warning(
            "node token invalid (unknown prefix=%s…)：%s",
            prefix, NODE_TOKEN_INVALID_HINT,
        )


def _raise_node_auth_error(session: Session, token: str, err: DomainError) -> None:
    """非法 / 退役 node token → 401；非法时带 NODE_TOKEN_INVALID + hint。"""
    code = err.code or ""
    if "RETIRED" in code:
        raise HTTPException(status_code=401, detail={
            "code": code,
            "message": err.message,
            "hint": NODE_TOKEN_INVALID_HINT,
        })
    _warn_invalid_node_token_once(session, token)
    raise HTTPException(status_code=401, detail=_node_token_invalid_detail())


def require_node(
    request: Request, session: Session = Depends(get_session)
) -> NodeIdentity:
    """强制 node_token；缺失或非法 → 401。"""
    token = parse_bearer_token(request.headers.get("authorization"))
    if not token:
        raise HTTPException(status_code=401, detail="缺少 Bearer token")
    try:
        node = resolve_node_token(session, token)
    except DomainError as e:
        _raise_node_auth_error(session, token, e)
    return NodeIdentity(node_id=node.node_id, display_name=node.display_name)


def require_login_or_node(
    request: Request,
    session: Session = Depends(get_session),
    identity: WebIdentity | None = Depends(optional_identity),
) -> WebIdentity | NodeIdentity:
    """登录 cookie 或 node_token 二者其一；都没有 / token 非法 → 401。"""
    if identity is not None:
        return identity
    token = parse_bearer_token(request.headers.get("authorization"))
    if not token:
        raise HTTPException(status_code=401, detail="未登录")
    try:
        node = resolve_node_token(session, token)
    except DomainError as e:
        _raise_node_auth_error(session, token, e)
    return NodeIdentity(node_id=node.node_id, display_name=node.display_name)


def actor_of(identity: WebIdentity | NodeIdentity) -> str:
    """审计 actor：Web 用户用 email，节点用 node:<node_id>。"""
    if isinstance(identity, NodeIdentity):
        return identity.actor
    return identity.email
