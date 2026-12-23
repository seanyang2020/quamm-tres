"""手机确认登录。二维码和六位码只能定位请求，兑换需要电脑单独持有的随机凭证。"""
import secrets
import os
import qrcode
from datetime import timedelta
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import web_auth
from app.api.comres_router import _client_ip
from app.db import get_session
from app.domain import audit, comres_apply
from app.domain.catalog import DomainError
from app.constants import QMFLASH_TOKEN_PREFIX
from app.models import LoginAssist
from app.utils import hash_token, utcnow


def _guard(request: Request, response: Response):
    response.headers["Cache-Control"] = "no-store"
    if request.headers.get("x-tres-assist") != "1" or request.headers.get("sec-fetch-site") == "cross-site":
        raise HTTPException(403, "请从 TRES 登录页操作")


router = APIRouter(prefix="/auth/assist", dependencies=[Depends(_guard)])


def phone(request: Request, user=Depends(web_auth.require_login)):
    if user.assist_id or user.phone_login is False or not web_auth.is_phone(request):
        raise HTTPException(403, "请用手机直接登录 TRES 后授权")
    return user


def _limit(key, limit):
    try:
        comres_apply.check_rate_limit("login-assist:" + key, limit=limit, window_s=60)
    except DomainError as exc:
        raise HTTPException(429, "操作过于频繁，请稍后重试") from exc


def _client(request):
    ua = request.headers.get("user-agent", "")
    system = next((name for name in ("Windows", "Macintosh", "Linux") if name in ua), "电脑")
    browser = next((name for key, name in (("Edg/", "Edge"), ("Firefox/", "Firefox"),
                    ("Chrome/", "Chrome"), ("Safari/", "Safari")) if key in ua), "浏览器")
    return f"{system} · {browser}"


class Browser(BaseModel):
    secret: str = Field(min_length=32, max_length=64)


class Scan(BaseModel):
    value: str = Field(pattern=r"^([0-9]{6}|[A-Za-z0-9_-]{43})$")


class Approval(BaseModel):
    id: str = Field(min_length=32, max_length=32)
    hours: Literal[1, 8, 720] = 1
    approve: bool


@router.post("/create")
def create(request: Request, db: Session = Depends(get_session)):
    return _create(request, db, _client(request))


QMFLASH = "QMFlash Windows"


@router.post("/qmflash/create")
def create_qmflash(request: Request, db: Session = Depends(get_session)):
    data = _create(request, db, QMFLASH)
    base = os.getenv("TRES_PUBLIC_BASE") or str(request.base_url)
    qr = qrcode.QRCode(border=4)
    qr.add_data(base.rstrip("/") + "/?assist=1#scan=" + data.pop("scan"))
    data["matrix"] = ["".join("1" if bit else "0" for bit in row) for row in qr.get_matrix()]
    return data


def _create(request, db, client):
    if web_auth.is_phone(request):
        raise HTTPException(403, "请在电脑登录页发起请求")
    address = (_client_ip(request) or "-")[:64]
    _limit("create:" + address, 15)
    for _ in range(4):
        now = utcnow()
        db.query(LoginAssist).filter(LoginAssist.expires_at <= now).delete()
        secret = secrets.token_urlsafe(32)
        scan = secrets.token_urlsafe(32)
        row = LoginAssist(id=secrets.token_hex(16), browser_hash=hash_token(secret),
                          scan_hash=hash_token(scan), code=f"{secrets.randbelow(1000000):06d}",
                          check_number=f"{secrets.randbelow(1000):03d}", client=client,
                          address=address, expires_at=now + timedelta(seconds=120))
        db.add(row)
        try:
            db.commit()
        except IntegrityError:  # 并发生成相同数字码
            db.rollback()
            continue
        return {"secret": secret, "scan": scan, "code": row.code, "check": row.check_number, "ttl": 120}
    raise HTTPException(503, "生成登录码失败，请重试")


def _pending(db):
    return db.query(LoginAssist).filter(LoginAssist.expires_at > utcnow())


def _change(query, **values):
    if query.update(values, synchronize_session=False) != 1:
        raise HTTPException(409, "此请求已处理或已过期，请刷新电脑登录码")


@router.post("/scan")
def scan(form: Scan, request: Request, user=Depends(phone), db: Session = Depends(get_session)):
    _limit(f"phone:{user.principal_id}", 6)
    _limit("scan:" + str(_client_ip(request)), 30)
    query = _pending(db).filter_by(state="waiting")
    if len(form.value) == 6:
        query = query.filter_by(code=form.value)
    else:
        query = query.filter_by(scan_hash=hash_token(form.value))
    row = query.first()
    if not row:
        raise HTTPException(404, "登录码无效、已扫描或已过期，请刷新后重试")
    _change(query.filter_by(id=row.id), state="scanned", credential_id=user.credential_id, code=None)
    db.commit()
    return {"id": row.id, "client": row.client, "address": row.address, "check": row.check_number,
            "ttl": max(0, int((row.expires_at - utcnow()).total_seconds()))}


@router.post("/confirm")
def confirm(form: Approval, user=Depends(phone), db: Session = Depends(get_session)):
    query = _pending(db).filter_by(id=form.id, credential_id=user.credential_id, state="scanned")
    if form.hours == 720:
        query = query.filter_by(client=QMFLASH)
    state = "approved" if form.approve else "denied"
    _change(query, state=state, hours=form.hours)
    audit.record(db, user.email, "login_assist_" + state, detail={"id": form.id, "hours": form.hours})
    db.commit()
    return {"state": state}


def _browser(db, form):
    return _pending(db).filter_by(browser_hash=hash_token(form.secret))


@router.post("/status")
def status(form: Browser, db: Session = Depends(get_session)):
    row = _browser(db, form).first()
    return {"state": row.state if row else "expired"}


@router.post("/cancel")
def cancel(form: Browser, db: Session = Depends(get_session)):
    _change(_browser(db, form).filter(LoginAssist.state.in_(("waiting", "scanned", "approved"))),
            state="cancelled", code=None)
    db.commit()
    return {"ok": True}


@router.post("/exchange")
def exchange(form: Browser, request: Request, response: Response, db: Session = Depends(get_session)):
    query = _browser(db, form).filter_by(state="approved").filter(LoginAssist.client != QMFLASH)
    row = query.first()
    if not row:
        raise HTTPException(409, "未确认或登录码已失效")
    user = web_auth.session_identity(db, {"cid": row.credential_id})
    if not user:
        raise HTTPException(403, "授权账号已失效")
    expires = utcnow() + timedelta(hours=row.hours)
    _change(query, state="active", expires_at=expires)
    audit.record(db, user.email, "login_assist_exchange",
                 detail={"id": row.id, "address": row.address, "client": row.client, "hours": row.hours})
    web_auth.set_session_cookie(request, response, row.credential_id, row.hours, row.id)
    db.commit()
    return {"ok": True}


@router.post("/qmflash/exchange")
def exchange_qmflash(form: Browser, db: Session = Depends(get_session)):
    query = _browser(db, form).filter_by(state="approved", client=QMFLASH)
    row = query.first()
    if not row:
        raise HTTPException(409, "未确认或授权已失效")
    user = web_auth.session_identity(db, {"cid": row.credential_id})
    if not user:
        raise HTTPException(403, "授权账号已失效")
    token = QMFLASH_TOKEN_PREFIX + secrets.token_urlsafe(32)
    _change(query, state="active", expires_at=utcnow() + timedelta(hours=row.hours),
            browser_hash=hash_token(token))
    audit.record(db, user.email, "qmflash_exchange", detail={"id": row.id, "hours": row.hours})
    db.commit()
    return {"token": token, "hours": row.hours}


@router.get("/sessions")
def sessions(user=Depends(phone), db: Session = Depends(get_session)):
    rows = _pending(db).filter_by(credential_id=user.credential_id, state="active")
    return [{"id": r.id, "client": r.client, "address": r.address,
             "expires": r.expires_at.isoformat() + "Z"} for r in rows]


@router.post("/sessions/{grant_id}/revoke")
def revoke(grant_id: str, user=Depends(phone), db: Session = Depends(get_session)):
    _change(_pending(db).filter_by(id=grant_id, credential_id=user.credential_id, state="active"),
            state="revoked")
    audit.record(db, user.email, "login_assist_revoke", detail={"id": grant_id})
    db.commit()
    return {"ok": True}
