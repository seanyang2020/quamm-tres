"""Virtual wiring persists independently from the hardware lease."""
from datetime import timedelta
import json

from app.domain import serial_ownership as ownership
from app.constants import LeaseState
from app.domain import audit, device_acl
from app.domain.catalog import DomainError
from app.models import DebugDevice, DebugInvite, DebugLease
from app.utils import utcnow

LIFETIME = timedelta(hours=72)
MAX_EXTENSION = 7 * 24 * 60
BUSY = (*LeaseState.ACTIVE, "RELEASING")
IDLE = (LeaseState.RELEASED, LeaseState.EXPIRED, LeaseState.FORCED)
DENIED = "虚拟设备不存在或无权操作"


def _norm_str_list(values) -> list[str]:
    if not values:
        return []
    if isinstance(values, str):
        values = [values]
    out, seen = [], set()
    for value in values:
        item = str(value).strip()
        key = item.lower()
        if item and key not in seen:
            seen.add(key)
            out.append(item)
    return out


def allowed_emails(profile: DebugDevice) -> list[str]:
    return device_acl._load_list(profile.allowed_emails)


def allowed_agent_labels(profile: DebugDevice) -> list[str]:
    return device_acl._load_list(profile.allowed_agent_labels)


def serialize_acl(profile: DebugDevice) -> dict:
    return {
        "share_scope": profile.share_scope or device_acl.SHARE_SHARED,
        "allowed_emails": allowed_emails(profile),
        "allowed_agent_labels": allowed_agent_labels(profile),
    }


def viewer_agent_label(auth, *, web=False, agent_info=None) -> str | None:
    current = ""
    if auth is not None and getattr(auth, "credential", None) is not None:
        current = (auth.credential.agent_label or "").strip()
    if current:
        return current
    if web and auth is not None:
        email = getattr(auth, "email", None) or getattr(getattr(auth, "principal", None), "email", "")
        return f"WebUI/{email}" if email else None
    info = str(agent_info or "").strip()
    return info or None


def can_use(profile: DebugDevice, auth, agent_label: str | None = None) -> bool:
    if auth is None or profile is None:
        return False
    if getattr(auth, "is_admin", False):
        return True
    principal = getattr(auth, "principal", None)
    if principal is not None and profile.principal_id == principal.id:
        return True
    scope = profile.share_scope or device_acl.SHARE_SHARED
    if scope == device_acl.SHARE_SHARED:
        return True
    if scope == device_acl.SHARE_PRIVATE:
        return False
    email = getattr(auth, "email", None) or (principal.email if principal is not None else None)
    if email and email.strip().lower() in {e.lower() for e in allowed_emails(profile)}:
        return True
    label = (agent_label or "").strip()
    if not label and getattr(auth, "credential", None) is not None:
        label = (auth.credential.agent_label or "").strip()
    return bool(label and label in allowed_agent_labels(profile))


def apply_share(profile: DebugDevice, share_scope=None, emails=None, labels=None) -> None:
    scope = (share_scope or device_acl.SHARE_SHARED)
    if not isinstance(scope, str):
        raise DomainError("BAD_PARAM", f"非法共享模式：{share_scope}")
    scope = scope.strip() or device_acl.SHARE_SHARED
    if scope not in device_acl.SHARE_SCOPES:
        raise DomainError("BAD_PARAM", f"非法共享模式：{share_scope}")
    emails = _norm_str_list(emails)
    labels = _norm_str_list(labels)
    for email in emails:
        if "@" not in email:
            raise DomainError("BAD_PARAM", f"邮箱格式不正确：{email}")
    if scope in (device_acl.SHARE_SHARED, device_acl.SHARE_PRIVATE):
        emails, labels = [], []
    profile.share_scope = scope
    profile.allowed_emails = json.dumps(emails) if emails else None
    profile.allowed_agent_labels = json.dumps(labels) if labels else None


def remember(session, lease, share_scope=None, allowed_emails=None, allowed_agent_labels=None):
    """Called inside a successful grant transaction, never for reservations."""
    invite = session.get(DebugInvite, lease.device_id)
    profile = DebugDevice(
        device_id=lease.device_id, principal_id=lease.principal_id, lease_id=lease.lease_id,
        node_id=invite.node_id if invite else None, expires_at=utcnow() + LIFETIME,
        purpose=lease.purpose, resources=lease.resources,
    )
    apply_share(profile, share_scope, allowed_emails, allowed_agent_labels)
    session.add(profile)
    return profile


def describe(profile):
    from app.domain.debug import SERIAL, POWER
    rows = profile.resources
    return dict(device_id=profile.device_id, name=rows[0].get("device_name") or "未命名虚拟设备",
                purpose=profile.purpose, product=rows[0].get("product", ""),
                instructions=rows[0].get("instructions", ""),
                source="node" if profile.node_id else "tres",
                device_expires_at=profile.expires_at.isoformat() + "Z",
                serial_channels=[r for r in rows if r["kind"] == SERIAL],
                power_channels=[r for r in rows if r["kind"] == POWER],
                **serialize_acl(profile))


def idle(session, auth, node_id, agent_label=None):
    label = agent_label if agent_label is not None else viewer_agent_label(auth)
    seen = set()
    for profile in session.query(DebugDevice).join(
        DebugLease, DebugLease.lease_id == DebugDevice.lease_id
    ).filter(DebugDevice.expires_at > utcnow(), DebugLease.state.in_(IDLE)):
        if profile.device_id in seen or not can_use(profile, auth, label):
            continue
        if not node_id or any(r["node_id"] == node_id for r in profile.resources):
            seen.add(profile.device_id)
            owns = profile.principal_id == auth.principal.id
            yield dict(describe(profile), owned=owns, owns_device=owns, state="IDLE")


def locked(session, auth, did, *, allow_admin=False, access=False, agent_label=None):
    from app.domain.debug import require, _locked
    require(isinstance(did, str) and did.startswith("DBG-"), "虚拟设备 ID 无效", "BAD_PARAM")
    query = session.query(DebugDevice).filter_by(device_id=did)
    found = query.first()
    if access:
        require(found and can_use(found, auth, agent_label), DENIED, "FORBIDDEN")
    elif not (allow_admin and auth.is_admin):
        require(found and found.principal_id == auth.principal.id, DENIED, "FORBIDDEN")
    else:
        require(found, DENIED, "FORBIDDEN")
    lease = _locked(session, found.lease_id)
    profile_q = session.query(DebugDevice).filter_by(device_id=did, lease_id=lease.lease_id)
    if not access and not (allow_admin and auth.is_admin):
        profile_q = profile_q.filter_by(principal_id=auth.principal.id)
    profile = profile_q.populate_existing().with_for_update().first()
    require(profile and profile.expires_at > utcnow(), "设备已过期或租约已变化，请刷新")
    if access:
        require(can_use(profile, auth, agent_label), DENIED, "FORBIDDEN")
    return profile, lease


_EDIT_FIELDS = {
    "name", "purpose", "instructions", "product", "labels", "roles", "resource_ids", "confirm",
    "share_scope", "allowed_emails", "allowed_agent_labels",
}
_SHARE_FIELDS = {"share_scope", "allowed_emails", "allowed_agent_labels"}


def _saved_match(profile_rows, row):
    for original in profile_rows:
        if original["resource_id"] == row["resource_id"]:
            return original
        if original.get("reuse_key") and original.get("reuse_key") == row.get("reuse_key"):
            return original
    return None


def _live_id(inventory, rid, profile_rows):
    if rid in inventory:
        return rid
    original = next((row for row in profile_rows if row["resource_id"] == rid), None)
    reuse = original.get("reuse_key") if original else None
    if reuse:
        for live_id, (row, _) in inventory.items():
            if row.get("reuse_key") == reuse:
                return live_id
    return rid


def _remap_ids(inventory, ids, profile_rows):
    return [_live_id(inventory, rid, profile_rows) for rid in ids]


def _remap_map(values, inventory, profile_rows):
    if not isinstance(values, dict):
        return values
    return {_live_id(inventory, rid, profile_rows): value for rid, value in values.items()}


def _inventory_for(session, profile):
    from app.domain.debug import _inventory
    nodes = [profile.node_id] if profile.node_id else None
    return _inventory(session, nodes)


def _select_rewire(session, profile, resource_ids):
    from app.domain.debug import require, _select, _lock_nodes
    inventory = _inventory_for(session, profile)
    if isinstance(resource_ids, list) and all(isinstance(i, str) for i in resource_ids):
        require(isinstance(resource_ids, list) and 1 <= len(resource_ids) <= 19
            and all(isinstance(r, str) for r in resource_ids), "无效资源列表", "BAD_PARAM")
    resource_ids = _remap_ids(inventory, resource_ids, profile.resources)
    first = _select(inventory, resource_ids)
    if profile.node_id:
        require(all(row["node_id"] == profile.node_id for row, _ in first),
                "节点创建的设备只能绑定该节点资源", "BAD_PARAM")
    lock_rows = [row for row, _ in first] + list(profile.resources)
    _lock_nodes(session, lock_rows)
    session.expire_all()
    return resource_ids


def _annotate_rewire(selected, profile, fields):
    from app.domain.debug import require, _text, _annotate, POWER
    labels_in = fields.get("labels", {})
    roles_in = fields.get("roles", {})
    ids = {row["resource_id"] for row, _ in selected}
    for values in (labels_in, roles_in):
        require(isinstance(values, dict) and set(values) <= ids, "无效的通道设置", "BAD_PARAM")
    labels, roles = {}, {}
    for row, _ in selected:
        rid = row["resource_id"]
        original = _saved_match(profile.resources, row)
        if rid in labels_in:
            labels[rid] = labels_in[rid]
        elif original:
            labels[rid] = original.get("note", "")
        if rid in roles_in:
            roles[rid] = roles_in[rid]
        elif original:
            roles[rid] = original.get("role") or ("custom" if row["kind"] == POWER else "uart_console")
    payload = dict(
        labels=labels, roles=roles,
        product=fields["product"] if "product" in fields else profile.resources[0].get("product", ""),
        instructions=fields["instructions"] if "instructions" in fields else profile.resources[0].get("instructions", ""),
    )
    _annotate(selected, payload)
    name = _text(fields, "name", 80, True) if "name" in fields else profile.resources[0]["device_name"]
    require(isinstance(name, str) and name.strip(), "name 必须为非空文本，最长 80 字符", "BAD_PARAM")
    for row, _ in selected:
        row["device_name"] = name
    return [row for row, _ in selected]


@ownership.serialized
def manage(session, auth, device_id, action, minutes=None, **fields):
    from app.domain.debug import require, _text, _ids, _select
    admin_manage = action in ("edit", "delete") and auth.is_admin
    profile, lease = locked(session, auth, device_id, allow_admin=admin_manage)
    require(lease.state != "RELEASING", "设备正在释放，请稍后再试")
    owner = profile.principal_id == auth.principal.id
    if action == "delete":
        require(owner or admin_manage, "虚拟设备不存在或无权操作", "FORBIDDEN")
        require(lease.state in IDLE, "请先结束租约或取消邀请")
        require(owner or fields.get("confirm") is True, "管理员删除他人配置需要确认", "CONFIRM_REQUIRED")
        require(not session.query(DebugLease.lease_id).filter(
            DebugLease.device_id == device_id, DebugLease.state.in_(BUSY)).first(),
            "此设备仍有未结束的租约")
        from app.domain import debug_binding
        debug_binding.drop(session, profile.device_id)
        session.delete(profile)
    elif action == "extend":
        require(owner, "虚拟设备不存在或无权操作", "FORBIDDEN")
        require(type(minutes) is int and 1 <= minutes <= MAX_EXTENSION,
                "存续期每次可追加 1 至 10080 分钟", "BAD_PARAM")
        require(profile.expires_at.year < 9999, "存续期已达上限", "BAD_PARAM")
        profile.expires_at += timedelta(minutes=minutes)
    elif action == "edit":
        require(fields and set(fields) <= _EDIT_FIELDS,
                "仅可编辑名称、用途、产品、说明、通道备注、角色、接线和共享设置", "BAD_PARAM")
        resource_ids = fields.get("resource_ids")
        rewire = resource_ids is not None
        if rewire:
            require(fields.get("confirm") is True, "变更接线必须确认", "CONFIRM_REQUIRED")
            require(lease.state in IDLE, "请先释放使用租约")
            require(owner or auth.is_admin, "虚拟设备不存在或无权操作", "FORBIDDEN")
            resource_ids = _select_rewire(session, profile, resource_ids)
            profile, lease = locked(session, auth, device_id, allow_admin=admin_manage)
            require(lease.state in IDLE, "请先释放使用租约")
            inventory = _inventory_for(session, profile)
            if isinstance(resource_ids, list) and all(isinstance(i, str) for i in resource_ids):
                resource_ids = _remap_ids(inventory, resource_ids, profile.resources)
            selected = _select(inventory, resource_ids)
            if profile.node_id:
                require(all(row["node_id"] == profile.node_id for row, _ in selected),
                        "节点创建的设备只能绑定该节点资源", "BAD_PARAM")
            fields = dict(fields,
                          labels=_remap_map(fields.get("labels", {}), inventory, profile.resources),
                          roles=_remap_map(fields.get("roles", {}), inventory, profile.resources))
            rows = _annotate_rewire(selected, profile, fields)
            if "purpose" in fields:
                profile.purpose = _text(fields, "purpose", 256)
            if _SHARE_FIELDS & set(fields):
                require(owner or auth.is_admin, DENIED, "FORBIDDEN")
                apply_share(
                    profile,
                    fields["share_scope"] if "share_scope" in fields else profile.share_scope,
                    fields["allowed_emails"] if "allowed_emails" in fields else allowed_emails(profile),
                    fields["allowed_agent_labels"] if "allowed_agent_labels" in fields else allowed_agent_labels(profile),
                )
            from app.domain import debug_binding
            debug_binding.replace(session, profile.device_id, rows)
            profile.resources = rows
        else:
            require(lease.state not in BUSY or lease.principal_id == auth.principal.id,
                    "请先取消邀请或等待借用结束")
            require(owner or (auth.is_admin and lease.state in IDLE),
                    "虚拟设备不存在或无权操作", "FORBIDDEN")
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
            require("roles" not in fields, "修改角色须提交完整接线并确认", "CONFIRM_REQUIRED")
            if "purpose" in fields:
                profile.purpose = _text(fields, "purpose", 256)
            if _SHARE_FIELDS & set(fields):
                require(owner or auth.is_admin, DENIED, "FORBIDDEN")
                apply_share(
                    profile,
                    fields["share_scope"] if "share_scope" in fields else profile.share_scope,
                    fields["allowed_emails"] if "allowed_emails" in fields else allowed_emails(profile),
                    fields["allowed_agent_labels"] if "allowed_agent_labels" in fields else allowed_agent_labels(profile),
                )
            profile.resources = rows
            if lease.state == LeaseState.GRANTED:
                lease.resources, lease.purpose = rows, profile.purpose
                invite = session.get(DebugInvite, device_id)
                if invite:
                    invite.name = rows[0]["device_name"]
    else:
        require(False, "未知设备操作", "BAD_PARAM")
    result = dict(ok=True, device_id=device_id, device_expires_at=profile.expires_at.isoformat() + "Z")
    detail = {"device_id": device_id, "minutes": minutes, "fields": sorted(fields)}
    if action == "delete":
        detail.update(owner_id=profile.principal_id, admin_override=not owner,
                      name=profile.resources[0]["device_name"],
                      channels=[dict(node_id=r["node_id"], key=r["key"]) for r in profile.resources])
    audit.record(session, auth.email, "debug_device_" + action, lease_id=lease.lease_id,
                 device_id=device_id, detail=detail)
    session.commit()
    return result
