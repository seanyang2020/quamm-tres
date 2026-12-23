"""Personal debug configurations never reserve hardware on their own."""
from datetime import timedelta

from app.constants import LeaseState
from app.models import DebugDevice, DebugInvite, DebugLease
from app.utils import utcnow
from app.domain import audit

LIFETIME = timedelta(hours=72)
MAX_EXTENSION = 7 * 24 * 60
BUSY = (*LeaseState.ACTIVE, "RELEASING")
IDLE = (LeaseState.RELEASED, LeaseState.EXPIRED, LeaseState.FORCED)


def remember(session, lease):
    """Called inside a successful grant transaction, never for reservations."""
    invite = session.get(DebugInvite, lease.device_id)
    profile = DebugDevice(
        device_id=lease.device_id, principal_id=lease.principal_id, lease_id=lease.lease_id,
        node_id=invite.node_id if invite else None, expires_at=utcnow() + LIFETIME,
        purpose=lease.purpose, resources=lease.resources,
    )
    session.add(profile)
    return profile


def describe(profile):
    from app.domain.debug import SERIAL, POWER
    rows = profile.resources
    return dict(device_id=profile.device_id, name=rows[0]["device_name"],
                purpose=profile.purpose, product=rows[0].get("product", ""),
                instructions=rows[0].get("instructions", ""),
                source="node" if profile.node_id else "tres",
                device_expires_at=profile.expires_at.isoformat() + "Z",
                serial_channels=[r for r in rows if r["kind"] == SERIAL],
                power_channels=[r for r in rows if r["kind"] == POWER])


def idle(session, auth, node_id):
    for profile in session.query(DebugDevice).join(
        DebugLease, DebugLease.lease_id == DebugDevice.lease_id
    ).filter(DebugDevice.principal_id == auth.principal.id, DebugDevice.expires_at > utcnow(),
             DebugLease.state.in_(IDLE)):
        if not node_id or any(r["node_id"] == node_id for r in profile.resources):
            yield dict(describe(profile), owned=True, owns_device=True, state="IDLE")


def resource_signature(rows):
    """Resource order and request IDs are incidental. Channel semantics are not."""
    fields = ("node_id", "kind", "key", "role", "access", "note", "product", "instructions")
    return sorted((r.get("reuse_key") or r["resource_id"], *(r.get(k) or "" for k in fields))
                  for r in rows)


def reusable(session, auth, rows, purpose):
    # Only direct TRES profiles participate. A node publication may carry
    # additional ownership restrictions and must be requested by device ID.
    candidates = (session.query(DebugDevice)
        .join(DebugLease, DebugLease.lease_id == DebugDevice.lease_id)
        .filter(DebugDevice.principal_id == auth.principal.id, DebugDevice.node_id.is_(None),
                DebugDevice.expires_at > utcnow(), DebugLease.state.in_(IDLE),
                ~DebugDevice.device_id.in_(session.query(DebugInvite.device_id)))
        .order_by(DebugLease.created_at.desc(), DebugDevice.device_id))
    signature = resource_signature(rows)
    for candidate in candidates:
        if candidate.purpose != purpose or resource_signature(candidate.resources) != signature:
            continue
        profile, previous = locked(session, auth, candidate.device_id)
        if (previous.state in IDLE and profile.purpose == purpose
                and resource_signature(profile.resources) == signature):
            return profile
    return None


def locked(session, auth, did):
    from app.domain.debug import require, _locked
    require(isinstance(did, str) and did.startswith("DBG-"), "虚拟设备 ID 无效", "BAD_PARAM")
    row = session.query(DebugDevice.lease_id).filter_by(
        device_id=did, principal_id=auth.principal.id).first()
    require(row, "虚拟设备不存在或无权操作", "FORBIDDEN")
    lease = _locked(session, row[0])
    profile = session.query(DebugDevice).filter_by(device_id=did, principal_id=auth.principal.id,
        lease_id=lease.lease_id).populate_existing().with_for_update().first()
    require(profile and profile.expires_at > utcnow(), "设备已过期或租约已变化，请刷新")
    return profile, lease


def manage(session, auth, device_id, action, minutes=None, **fields):
    from app.domain.debug import require, _text, _ids
    profile, lease = locked(session, auth, device_id)
    require(lease.state != "RELEASING", "设备正在释放，请稍后再试")
    if action == "delete":
        require(lease.state not in BUSY, "请先释放使用租约")
        session.delete(profile)
    elif action == "extend":
        require(type(minutes) is int and 1 <= minutes <= MAX_EXTENSION,
                "存续期每次可追加 1 至 10080 分钟", "BAD_PARAM")
        require(profile.expires_at.year < 9999, "存续期已达上限", "BAD_PARAM")
        profile.expires_at += timedelta(minutes=minutes)
    elif action == "edit":
        require(lease.state not in BUSY or lease.principal_id == auth.principal.id,
                "请先取消邀请或等待借用结束")
        require(fields and set(fields) <= {"name", "purpose", "instructions", "product", "labels"},
                "仅可编辑名称、用途、产品、说明和通道备注", "BAD_PARAM")
        labels = fields.get("labels", {})
        require(isinstance(labels, dict) and set(labels) <= set(_ids(profile.resources)),
                "通道已变更，请刷新", "BAD_PARAM")
        changes = {}
        for key, limit in (("name", 80), ("instructions", 1024), ("product", 80)):
            if key in fields:
                changes["device_name" if key == "name" else key] = _text(fields, key, limit, key == "name")
        rows = []
        for original in profile.resources:
            row = dict(original, **changes)
            rid = row["resource_id"]
            if rid in labels:
                row["note"] = _text(labels, rid, 80)
                row["label"] = row["note"] or row["key"]
            rows.append(row)
        if "purpose" in fields:
            profile.purpose = _text(fields, "purpose", 256)
        profile.resources = rows
        if lease.state == LeaseState.GRANTED:
            lease.resources, lease.purpose = rows, profile.purpose
            invite = session.get(DebugInvite, device_id)
            if invite:
                invite.name = rows[0]["device_name"]
    else:
        require(False, "未知设备操作", "BAD_PARAM")
    result = dict(ok=True, device_id=device_id, device_expires_at=profile.expires_at.isoformat() + "Z")
    audit.record(session, auth.email, "debug_device_" + action, lease_id=lease.lease_id,
                 detail={"device_id": device_id, "minutes": minutes, "fields": sorted(fields)})
    session.commit()
    return result
