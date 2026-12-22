"""TRES、DeskSerialHub 和 MCP 共用的反馈与建议。"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import secrets
from datetime import timedelta

from PIL import Image

from app.models import AgentFeedback, FeedbackEvidence, FeedbackTicket, WireLogNode
from app.utils import utcnow
from app.domain.catalog import DomainError

CATEGORIES = ("bug", "improvement", "question", "praise")
REVIEW_STATUSES = ("accepted", "rejected", "deferred")
_MAX_CONTENT = 4000


def submit_feedback(db, *, credential=None, category: str, content: str,
                    agent_label: str | None = None, logs: str = "", images=None,
                    credential_id=None) -> dict:
    cat = (category or "").strip().lower()
    if cat not in CATEGORIES:
        raise DomainError("INVALID_CATEGORY", f"category 须为 {', '.join(CATEGORIES)}")
    text = (content or "").strip()
    if not text:
        raise DomainError("EMPTY_CONTENT", "content 不能为空")
    if len(text) > _MAX_CONTENT:
        raise DomainError("CONTENT_TOO_LONG", f"content 不超过 {_MAX_CONTENT} 字")

    row = AgentFeedback(
        feedback_id="fb_" + secrets.token_hex(6),
        credential_id=credential_id or getattr(credential, "id", None),
        agent_label=(agent_label or getattr(credential, "agent_label", None)),
        category=cat,
        content=text,
        status="pending",
        created_at=utcnow(),
    )
    db.add(row)
    if logs or images:
        db.flush()
        db.add(FeedbackEvidence(feedback_id=row.feedback_id, logs=logs, images=json.dumps(images or [])))
    db.commit()
    return serialize(row)


def list_feedback(db, status: str | None = None) -> list[dict]:
    q = db.query(AgentFeedback, FeedbackEvidence.feedback_id).outerjoin(FeedbackEvidence)
    if status:
        q = q.filter(AgentFeedback.status == status)
    rows = q.order_by(AgentFeedback.created_at.desc()).all()
    return [dict(serialize(row), has_evidence=fid is not None) for row, fid in rows]


def review_feedback(db, feedback_id: str, status: str, admin_note: str | None = None) -> dict:
    st = (status or "").strip().lower()
    if st not in REVIEW_STATUSES:
        raise DomainError("INVALID_STATUS", f"status 须为 {', '.join(REVIEW_STATUSES)}")
    row = db.get(AgentFeedback, feedback_id)
    if row is None:
        raise DomainError("NOT_FOUND", "意见不存在")
    row.status = st
    note = (admin_note or "").strip()
    row.admin_note = note or None
    row.reviewed_at = utcnow()
    db.commit()
    return serialize(row)


def delete_feedback(db, feedback_id: str) -> dict:
    row = db.get(AgentFeedback, feedback_id)
    if row is None:
        raise DomainError("NOT_FOUND", "意见不存在")
    payload = {
        "feedback_id": row.feedback_id,
        "category": row.category,
        "agent_label": row.agent_label,
        "status": row.status,
    }
    db.query(FeedbackEvidence).filter_by(feedback_id=feedback_id).delete()
    db.delete(row)
    db.commit()
    return {"deleted": True, **payload}


def serialize(row: AgentFeedback) -> dict:
    return {
        "feedback_id": row.feedback_id,
        "credential_id": row.credential_id,
        "agent_label": row.agent_label,
        "category": row.category,
        "content": row.content,
        "status": row.status,
        "admin_note": row.admin_note,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "reviewed_at": row.reviewed_at.isoformat() if row.reviewed_at else None,
    }


def _approved_node(db, node_id):
    from app.domain import comres_apply

    node = db.get(WireLogNode, node_id)
    if node and node.status != "retired":
        auth = comres_apply.auth_rows_by_node(db).get(node_id)
        if comres_apply.resolve_node_auth(node, auth)[0] == "approved":
            return node
    raise DomainError("NODE_DENIED", "节点未获授权，请重新注册")


def issue_ticket(db, node_id):
    _approved_node(db, node_id)
    now = utcnow()
    db.query(FeedbackTicket).filter(FeedbackTicket.expires_at <= now).delete()
    token = secrets.token_urlsafe(32)
    db.add(FeedbackTicket(digest=hashlib.sha256(token.encode()).hexdigest(), node_id=node_id,
                          expires_at=now + timedelta(minutes=30)))
    db.commit()
    return {"ticket": token}


def consume_ticket(db, token):
    digest = hashlib.sha256(token.encode()).hexdigest()
    query = db.query(FeedbackTicket).filter(
        FeedbackTicket.digest == digest, FeedbackTicket.expires_at > utcnow())
    ticket = query.first()
    if not ticket or query.delete(synchronize_session=False) != 1:
        raise DomainError("INVALID_TICKET", "反馈入口已过期或已使用，请从 DeskSerialHub 重新打开")
    node = _approved_node(db, ticket.node_id)
    return f"DeskSerialHub · {(node.display_name or '节点')[:72]} ({node.node_id})"


def validate_images(images):
    total = 0
    for image in images:
        prefix, _, data = image.partition(",")
        formats = {"data:image/png;base64": "PNG", "data:image/jpeg;base64": "JPEG",
                   "data:image/webp;base64": "WEBP"}
        if prefix not in formats or len(data) > 4194304:
            raise DomainError("BAD_IMAGE", "请使用不超过 3 MB 的 PNG、JPEG 或 WebP 图片")
        try:
            raw = base64.b64decode(data, validate=True)
            total += len(raw)
            if total > 6 * 1024 * 1024:
                raise DomainError("TOO_LARGE", "截图合计不能超过 6 MB")
            with Image.open(io.BytesIO(raw), formats=[formats[prefix]]) as im:
                if im.width * im.height > 16000000 or getattr(im, "is_animated", False):
                    raise DomainError("BAD_IMAGE", "请使用 1600 万像素以内的静态截图")
                im.verify()
        except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
            raise DomainError("BAD_IMAGE", "图片损坏或格式不匹配，请重新选择") from exc
