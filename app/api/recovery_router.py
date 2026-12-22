from fastapi import APIRouter, Depends, Header, HTTPException, Response
from sqlalchemy.orm import Session

from app.db import get_session
from app.domain import recovery_kits as kits
from app.security import AuthError, resolve_token
from app.web_auth import parse_bearer_token

router = APIRouter(prefix="/recovery/kits")


@router.get("/{family}/{version}/download")
def download(
    family: str,
    version: str,
    authorization: str | None = Header(None),
    session: Session = Depends(get_session),
):
    try:
        resolve_token(session, parse_bearer_token(authorization) or "")
    except AuthError as exc:
        raise HTTPException(exc.status, exc.message) from exc
    if family not in kits.FAMILIES or version != kits.VERSION:
        raise HTTPException(404, "Unknown recovery kit")
    name = kits.metadata(family)["name"]
    return Response(
        kits.archive(family),
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="{name}"',
            "Cache-Control": "private, no-store",
        },
    )
