"""Standalone debug devices. Physical ownership stays in COMRes and PowerRes."""

import logging
import time
import re
from app.serial_tcp import canonical_endpoint, parse_endpoint, SerialConfigError
import hashlib
import hmac
from app.domain import serial_ownership as ownership
from app.session_key import get_session_secret
import json
import secrets
from datetime import timedelta

from sqlalchemy import update, func
from app.constants import LeaseState
from app.domain import (
    audit,
    comres,
    comres_apply,
    debug_device,
    debug_binding,
    endpoint_update,
    lease_serial,
    node_res,
    powerres,
    powerres_lease,
)
from app.domain.catalog import DomainError
from app.domain.comres_prune import node_effectively_online
from app.models import (
    Credential,
    DebugDevice,
    DebugInvite,
    Principal,
    DebugLease,
    DeviceSerialPort,
    PowerResBinding,
    PowerResInventory,
    PowerResLease,
    WireLogNode,
    WireLogPortBinding,
)
from app.runtime_config import get_runtime_value
from app.utils import new_id, utcnow

SERIAL = node_res.KIND_TCP_COM
POWER = node_res.KIND_POWERCOM


def new_debug_device_id():
    """DBG- + 10 位十六进制 = 14 字符，与普通设备 dev_ + 10 位等长，可直接用于申请。"""
    return new_id("DBG-", 5)


def new_debug_lease_id():
    """DL- + 9 位十六进制 = 12 字符，与普通租约 L- + 10 位等长。"""
    return new_id("DL-", 5)[:-1]


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def require(ok, message, code="DEBUG_CONFLICT"):
    if not ok:
        raise DomainError(code, message)


def _resource(node, row):
    if isinstance(row, WireLogPortBinding):
        item = dict(
            kind=SERIAL,
            key=row.com_name,
            slot=row.slot,
            tcp_port=row.tcp_port,
            source=dict(node_id=node.node_id, node_ip=node.ip, slot=row.slot),
            baud=row.baud,
            com=row.com_name,
            capabilities=lease_serial.capabilities(node, row.com_name, row.endpoint),
        )
        if item["capabilities"]:
            item["capabilities"]["tools"].append("res_debug_read")
        control = lease_serial._control(node, row.com_name, row.endpoint)
        fingerprint = control[0] if control else None
    else:
        item = dict(
            kind=POWER,
            key=node_res.powercom_key(row.power_dev, row.channel),
            power_dev=row.power_dev,
            channel=row.channel,
            label=row.name,
            com=row.com,
        )
        fingerprint = row.driver
    item.update(
        node_id=node.node_id,
        node_name=node.display_name,
        node_ip=node.ip,
        endpoint=row.endpoint,
    )
    # A stale selection must not follow a changed adapter, slot or TCP endpoint.
    identity = [
        node.node_id,
        item["kind"],
        row.id,
        item["key"],
        "tcp://" + canonical_endpoint(row.endpoint),
        item.get("slot"),
        item.get("tcp_port"),
        item.get("com"),
        fingerprint,
    ]
    item["resource_id"] = digest(json.dumps(identity))[:32]
    if item["kind"] == SERIAL and fingerprint:
        # A publication can get a new database row on endpoint restart. Only
        # persisted profiles may match across that change, never raw requests.
        item["reuse_key"] = digest(json.dumps(identity[:2] + identity[3:]))[:32]
        # Keep an additional collision check for a renumbered adapter. This
        # marker is never sufficient to grant a lease or silently move wiring.
        ports = control[1].get("ports", {})
        if isinstance(ports, dict) and sum(isinstance(v, dict) and v.get("port_sn") == fingerprint
                                           for v in ports.values()) == 1:
            item["adapter_key"] = digest(json.dumps([node.node_id, fingerprint]))[:32]
    return item


def _inventory(session, nodes=None, owner=None):
    auth_map = comres_apply.auth_status_by_node(session)
    q = session.query(WireLogNode).filter_by(status="online")
    if nodes is not None:
        q = q.filter(WireLogNode.node_id.in_(nodes))
    live = {
        n.node_id: n
        for n in q
        if isinstance(n.caps_json, dict)
        and n.caps_json.get("debug_guard") == 1
        and node_effectively_online(n)
        and comres_apply.is_node_pool_authorized(n.node_id, auth_map)
    }
    if not live:
        return {}
    manual = {
        canonical_endpoint(ep)
        for (ep,) in session.query(DeviceSerialPort.endpoint).filter(
            DeviceSerialPort.enabled.is_(True),
            DeviceSerialPort.endpoint.isnot(None),
            func.lower(func.trim(func.coalesce(DeviceSerialPort.role, ""))) != "power",
        )
    }
    power_rows = (
        session.query(PowerResInventory)
        .filter(PowerResInventory.node_id.in_(live))
        .all()
    )
    relay_coms = {
        (b.node_id, b.com.strip().casefold())
        for b in power_rows
        if b.com and b.registered
    }
    relay_endpoints = {canonical_endpoint(b.endpoint) for b in power_rows if b.registered}
    result = {}
    for b in session.query(WireLogPortBinding).filter(
        WireLogPortBinding.node_id.in_(live)
    ):
        if (
            not b.com_name
            or not b.endpoint
            or not b.tcp_port
            or canonical_endpoint(b.endpoint) in manual
            or canonical_endpoint(b.endpoint) in relay_endpoints
            or (b.node_id, b.com_name.strip().casefold()) in relay_coms
            or b.bound_device_id
            or b.detached_by_node
            or not comres._is_online_binding(b)
            or b.health_state == "no_listen"
            or b.reach_ok is False
            or (b.link_state or "").lower() in ("down", "failed", "offline", "error")
            or (comres._allocation_marker_active(b) and b.allocated_by != owner)
        ):
            continue
        item = _resource(live[b.node_id], b)
        if not item["capabilities"]:
            continue
        result[item["resource_id"]] = (item, b)
    bound = {
        (b.node_id, b.power_dev, b.channel)
        for b in session.query(PowerResBinding).filter(
            PowerResBinding.node_id.in_(live)
        )
    }
    held = {
        (lease.node_id, lease.power_dev, lease.channel)
        for lease in session.query(PowerResLease).filter(
            PowerResLease.node_id.in_(live),
            PowerResLease.state == "active",
            PowerResLease.expire_at > utcnow(),
        )
        if lease.holder != owner
    }
    unavailable = bound | held
    for b in power_rows:
        if (
            not b.endpoint
            or canonical_endpoint(b.endpoint) in manual
            or not b.registered
            or b.detached_by_node
            or (b.node_id, b.power_dev, b.channel) in unavailable
            or powerres._channel_disabled_reason(session, b, None)
        ):
            continue
        item = _resource(live[b.node_id], b)
        result[item["resource_id"]] = (item, b)
    return result


def _ids(rows):
    return [r["resource_id"] for r in rows]


def _select(inventory, ids, *, creating=True):
    require(
        isinstance(ids, list)
        and 1 <= len(ids) <= ownership.MAX_DEBUG_RESOURCES
        and all(isinstance(i, str) for i in ids)
        and len(set(ids)) == len(ids),
        "请选择不重复的资源",
        "BAD_PARAM",
    )
    require(
        all(i in inventory for i in ids), "资源已占用、绑定、离线或发生变化，请刷新"
    )
    selected = [inventory[i] for i in ids]
    if creating:
        require(sum(r["kind"] == SERIAL for r, _ in selected) <= ownership.MAX_SERIAL_PORTS,
                "最多三路串口", "BAD_PARAM")
        require(
            len({r["node_id"] for r, _ in selected}) <= 2,
            "最多选择两个节点",
            "BAD_PARAM",
        )
    require(
        sum(r["kind"] == POWER for r, _ in selected) <= powerres.MAX_POWER_CHANNELS,
        "最多三路 PowerCom",
        "BAD_PARAM",
    )
    require(
        len({canonical_endpoint(r["endpoint"]) for r, _ in selected}) == len(ids), "同一地址不可重复申请"
    )
    return selected


def _send_guard(session, lease, release=False, *, force_target=None, pending=None):
    groups = {}
    confirmed = True
    for row in lease.resources:
        groups.setdefault(row["node_id"], []).append(row)
    # Check other nodes before touching an explicitly selected idle connection.
    if force_target:
        nid = force_target["node_id"]
        groups[nid] = groups.pop(nid)
    for nid, resources in groups.items():
        node = session.get(WireLogNode, nid)
        if release:
            if pending is not None and nid not in pending:
                continue
            if resources[0].get("release_pending") is False:
                continue
            try:
                if not node:
                    confirmed = False
                else:
                    reply = lease_serial._post(
                        node, dict(op="release", lease_id=lease.lease_id),
                        timeout=lease_serial.timeout_for("release"),
                    )
                    if reply.get("released") is False or reply.get("ok") is False:
                        confirmed = False
                    elif pending is not None:
                        pending.discard(nid)
            except DomainError as exc:
                confirmed = False
                logging.getLogger(__name__).warning(
                    "debug release deferred lease=%s node=%s code=%s",
                    lease.lease_id, nid, getattr(exc, "code", ""),
                )
            continue
        items = []
        for row in resources:
            try:
                _, port = parse_endpoint(row["endpoint"])
            except SerialConfigError:
                port = None
            require(port, "资源监听地址无效")
            item = dict(kind=row["kind"], key=row["key"], port=port)
            if row["kind"] == SERIAL:
                ctrl = lease_serial._control(node, row["key"], row["endpoint"])
                require(ctrl, "该串口无受保护的端侧控制能力")
                item["sn"] = ctrl[0]
            else:
                item.update(
                    power_dev=row["power_dev"],
                    channel=row["channel"],
                    access=row["access"],
                    com=row.get("com"),
                )
            items.append(item)
        extra = {}
        if force_target and force_target["node_id"] == nid:
            extra["force_tcp_com"] = force_target["key"]
        # Include ambiguous failures (e.g. lost replies), but never wait for a
        # release on a node which explicitly refused the first guard.
        first_attempt = pending is not None and nid not in pending
        if first_attempt:
            pending.add(nid)
        try:
            response = lease_serial._post(
                node,
                dict(
                    op="debug_guard",
                    lease_id=lease.lease_id,
                    ttl_s=lease_serial._ttl(lease),
                    items=items,
                    active=lease.state == LeaseState.GRANTED,
                    **extra,
                ),
                timeout=6,
            )
        except lease_serial.GuardRejected:
            if first_attempt:
                pending.discard(nid)
            raise
        except DomainError as exc:
            # Give the caller an exact retry target, derived from the locked
            # resource snapshot, never an identifier supplied by the endpoint.
            if exc.code == "PORT_BUSY":
                for row in resources:
                    if row["kind"] == SERIAL and row["key"] == exc.detail.get("key"):
                        exc.detail["resource_id"] = row["resource_id"]
                        break
            raise
        require(
            response.get("protected") is True,
            "端侧未确认独占保护，请升级 DeskSerialHub",
        )

    return confirmed


def _defer(session, lease, final_state, pending):
    # Keep both allocation markers until all endpoints acknowledge release.
    lease.state = "RELEASING"
    lease.handoff_hash = lease.handoff_until = None
    since = lease.resources[0].get("release_since") or utcnow().isoformat() + "Z"
    lease.resources = [dict(r, release_state=final_state, release_since=since,
                            release_pending=r["node_id"] in pending) for r in lease.resources]
    session.flush()


def _start(session, lease, selected, actor, profile=None, *, force_target=None, reserve_after=False,
           share_settings=None):
    session.add(lease)
    guarding = False
    pending = set()
    try:
        debug_binding.replace(session, lease.device_id, lease.resources, reuse=profile is not None)
        _extend_rows(session, lease, selected, True)
        _event(
            session,
            lease,
            actor,
            "reserve" if lease.state == LeaseState.RESERVED else "apply",
        )
        session.flush()
        guarding = True
        if force_target:
            audit.record(session, actor=actor, action="debug_force_idle_tcp",
                         lease_id=lease.lease_id,
                         detail={"resource_id": force_target["resource_id"],
                                 "node_id": force_target["node_id"], "com": force_target["key"]})
        try:
            _send_guard(session, lease, force_target=force_target, pending=pending)
        except DomainError as exc:
            # A desktop session may still be closing just after release.
            # Never replay a disconnect or retry active sessions.
            if (force_target or exc.code != "PORT_BUSY"
                    or exc.detail.get("busy_reason") not in ("closing", "holder")):
                raise
            time.sleep(0.4)
            _send_guard(session, lease, pending=pending)
        if reserve_after:
            # 1.2.62 accepts disconnect only on an authenticated initial grant.
            # Downgrade in this transaction, without returning any control handle.
            lease.state = LeaseState.RESERVED
            lease.principal_id = lease.credential_id = 0
            lease.origin = "invite"
            _send_guard(session, lease, pending=pending)
            _event(session, lease, actor, "reserve")
        if profile is not None:
            profile.lease_id = lease.lease_id
            profile.resources = lease.resources
        elif lease.state == LeaseState.GRANTED:
            debug_device.remember(session, lease, **(share_settings or {}))
        session.commit()
    except Exception:
        if not guarding:
            session.rollback()
        elif not session.is_active:
            session.rollback()
            _send_guard(session, lease, release=True, pending=pending)
        elif _send_guard(session, lease, release=True, pending=pending):
            session.rollback()
        else:
            _defer(session, lease, LeaseState.RELEASED, pending)
            if profile is not None:
                profile.lease_id = lease.lease_id
            session.commit()
        raise


def _summary(invite, lease):
    return dict(
        device_id=lease.device_id,
        name=invite.name,
        request_id=lease.resources[0].get("request_id"),
        state=lease.state,
        resources=lease.resources,
        purpose=lease.purpose,
        recipient=invite.recipient,
        extended=invite.extended,
        expires_at=lease.expires_at.isoformat() + "Z",
        remaining_seconds=max(0, int(lease_serial._ttl(lease))),
    )


def _text(payload, key, limit, required=False):
    value = payload.get(key, "")
    require(
        isinstance(value, str)
        and len(value.strip()) <= limit
        and (not required or value.strip()),
        f"{key} 必须为{'非空' if required else ''}文本，最长 {limit} 字符",
        "BAD_PARAM",
    )
    return value.strip()


def _annotate(selected, payload):
    labels = payload.get("labels", {})
    roles = payload.get("roles", {})
    ids = {r["resource_id"] for r, _ in selected}
    for values in (labels, roles):
        require(
            isinstance(values, dict) and set(values) <= ids,
            "无效的通道设置",
            "BAD_PARAM",
        )
    request_id = _text(payload, "request_id", 64)
    require(
        not request_id or re.fullmatch(r"[A-Za-z0-9_-]{8,64}", request_id),
        "无效请求编号",
        "BAD_PARAM",
    )
    for row, _ in selected:
        rid = row["resource_id"]
        is_power = row["kind"] == POWER
        label = _text(labels, rid, 80)
        if request_id:
            row["request_id"] = request_id
        if is_power:
            row["controller_name"] = row.get("label")
        row["note"] = label
        row["label"] = label or row["key"]
        role = _text(roles, rid, 40) or ("custom" if is_power else "uart_console")
        if is_power:
            require(
                role
                in (
                    "main_power",
                    "download_mode",
                    "board_id",
                    "reset",
                    "boot_select",
                    "custom",
                ),
                "无效通道用途",
                "BAD_PARAM",
            )
            hint = label + " " + (row.get("controller_name") or "")
            if "板号" in hint or "boardid" in re.sub(r"[\s_-]", "", hint.lower()):
                role = "board_id"
            row["access"] = (
                "read_only"
                if role == "board_id"
                else ("control" if role == "main_power" else "confirm_required")
            )
        row.update(
            role=role,
            instructions=_text(payload, "instructions", 1024),
            product=_text(payload, "product", 80),
        )


def _describe(selected, payload):
    _annotate(selected, payload)
    rows = [r for r, _ in selected]
    nodes = {r["node_id"] for r in rows}
    serial = [r["key"] for r in rows if r["kind"] == SERIAL]
    power = len(rows) - len(serial)
    prefix = (
        (rows[0].get("node_name") or rows[0]["node_id"])[:36]
        if len(nodes) == 1
        else f"{len(nodes)} 节点"
    )
    parts = [prefix]
    if serial:
        parts.append(serial[0] if len(serial) == 1 else f"{len(serial)} 路串口")
    if power:
        parts.append(f"{power} 路电源")
    name = _text(payload, "name", 80) or (
        " · ".join(parts)[:70] + " · " + rows[0]["resource_id"][:5]
    )
    for row in rows:
        row["device_name"] = name
    return name


@ownership.serialized
def _create(session, node, payload):
    nid = node.node_id
    purpose = _text(payload, "purpose", 256)
    recipient = _text(payload, "recipient", 256).lower()
    if recipient:
        require(
            session.query(Principal)
            .filter(
                func.lower(Principal.email) == recipient, Principal.status == "active"
            )
            .first(),
            "指定账号不存在或未启用",
            "BAD_PARAM",
        )
    minutes = payload.get("claim_timeout", 30)
    require(
        type(minutes) is int and 1 <= minutes <= 30,
        "认领时间须为 1 至 30 分钟",
        "BAD_PARAM",
    )
    endpoint_update.require_available(session, nid)
    session.expire_all()
    inv = _inventory(session, [nid])
    debug_binding.check_unavailable(session, inv, payload.get("resource_ids"))
    selected = _select(inv, payload.get("resource_ids"))
    debug_binding.lookup(session, [r for r, _ in selected])
    name = _describe(selected, payload)
    require(
        not session.query(DebugInvite).filter_by(node_id=nid, name=name).first(),
        "该节点已有同名临时设备",
    )
    now = utcnow()
    code = secrets.token_urlsafe(24)
    lease = DebugLease(
        lease_id=new_debug_lease_id(),
        device_id=new_debug_device_id(),
        principal_id=0,
        credential_id=0,
        origin="node",
        purpose=purpose or name,
        state=LeaseState.RESERVED,
        resources=[r for r, _ in selected],
        created_at=now,
        last_heartbeat_at=now,
        expires_at=now + timedelta(minutes=minutes),
        handoff_hash=digest(code),
    )
    invite = DebugInvite(
        device_id=lease.device_id,
        lease_id=lease.lease_id,
        node_id=nid,
        name=name,
        recipient=recipient or None,
    )
    session.add(invite)
    _start(session, lease, selected, nid)
    return dict(_summary(invite, lease), claim_code=code)


def node_catalog(session, token, payload=None):
    node = comres._auth_and_resolve_node(session, token, None)
    groups = session.query(DebugInvite).filter_by(node_id=node.node_id)
    if payload is None:
        inv = _inventory(session, [node.node_id])
        pool = debug_binding.snapshot(session, inv, node_id=node.node_id)
        return dict(
            resources=pool["available_resources"], **pool,
            devices=[
                _summary(d, lease)
                for d, lease in groups.add_entity(DebugLease)
                .join(DebugLease, DebugLease.lease_id == DebugInvite.lease_id)
                .filter(
                    DebugLease.expires_at > utcnow(),
                    DebugLease.state.in_(LeaseState.ACTIVE),
                )
            ],
        )
    operation = payload.get("operation", "create")
    if operation == "create":
        return _create(session, node, payload)
    did = _text(payload, "device_id", 32, True)
    invite = groups.filter_by(device_id=did).first()
    require(invite, "设备不存在或不属于当前节点", "NOT_FOUND")
    lease = _locked(session, invite.lease_id)
    require(
        lease.state in LeaseState.ACTIVE and lease.expires_at > utcnow(), "设备已失效"
    )
    if operation == "revoke":
        require(payload.get("confirm") is True, "紧急回收必须确认", "CONFIRM_REQUIRED")
        reason = _text(payload, "reason", 256, True)
        audit.record(
            session,
            actor=node.node_id,
            action="debug_emergency",
            lease_id=lease.lease_id,
            detail={"reason": reason},
        )
        _close(session, lease, node.node_id, LeaseState.FORCED)
        result = dict(device_id=did, state=lease.state)
    else:
        require(lease.origin != "invite", "请由配置所有者在 Web 管理邀请", "FORBIDDEN")
        require(lease.state == LeaseState.RESERVED, "设备已认领，不能修改待认领信息")
        session.refresh(invite)
        if operation == "cancel":
            _close(session, lease, node.node_id, LeaseState.RELEASED)
            result = dict(device_id=did, state=lease.state)
        elif operation == "rotate":
            code = secrets.token_urlsafe(24)
            lease.handoff_hash = digest(code)
            result = dict(_summary(invite, lease), claim_code=code)
        elif operation == "extend":
            limit = lease.created_at + timedelta(minutes=30)
            require(not invite.extended and lease.expires_at < limit, "认领窗口最多 30 分钟")
            invite.extended = True
            _renew_group(session, lease, limit)
            result = _summary(invite, lease)
        else:
            raise DomainError("BAD_PARAM", "未知管理操作")
    _event(session, lease, node.node_id, operation)
    session.commit()
    return result


def _quota(session, auth):
    from app.domain import leasing

    session.query(Principal.id).filter_by(id=auth.principal.id).with_for_update().one()
    require(
        auth.is_admin
        or leasing.count_active_leases(session, auth.principal.id)
        < auth.principal.quota,
        "已达到租约配额",
        "QUOTA_EXCEEDED",
    )


def _renew_group(session, lease, expiry):
    _lock_nodes(session, lease.resources)
    require(lease.expires_at > utcnow(), "调试租约已过期", "LEASE_EXPIRED")
    inv = _inventory(session, {r["node_id"] for r in lease.resources}, _owner(lease))
    selected = _select(inv, _ids(lease.resources), creating=False)
    lease.expires_at = expiry
    lease.last_heartbeat_at = utcnow()
    _extend_rows(session, lease, selected)
    _send_guard(session, lease)


def _web_claim_code(lease):
    # Bind this alternate code to the current node invitation, including rotations.
    message = f"debug-web-claim:v1:{lease.lease_id}:{lease.device_id}:{lease.handoff_hash}"
    return "web_" + hmac.new(get_session_secret().encode(), message.encode(), "sha256").hexdigest()


def _can_copy_invitation(auth, invite, lease, owner=False):
    return bool(
        invite and lease.state == LeaseState.RESERVED and lease.handoff_hash
        and lease.expires_at > utcnow()
        and (owner if lease.origin == "invite" else (auth.is_admin or invite.recipient == auth.principal.email.lower()))
    )


def copy_invitation(session, auth, device_id):
    denied = "接入信息无效、已过期或无权复制"
    invite = session.get(DebugInvite, device_id) if isinstance(device_id, str) else None
    require(invite, denied, "FORBIDDEN")
    lease = _locked(session, invite.lease_id)
    profile = session.get(DebugDevice, device_id)
    owner = profile and profile.principal_id == auth.principal.id and profile.lease_id == lease.lease_id
    require(_can_copy_invitation(auth, invite, lease, owner), denied, "FORBIDDEN")
    result = dict(device_id=device_id, claim_code=_web_claim_code(lease),
                  expires_at=lease.expires_at.isoformat() + "Z", targeted=bool(invite.recipient),
                  shared=lease.origin == "invite")
    _event(session, lease, auth.email, "copy_invitation")
    session.commit()
    return result


@ownership.serialized
def cancel_invitation(session, auth, device_id, lease_id):
    if auth.is_admin:
        require(isinstance(device_id, str) and isinstance(lease_id, str),
                "邀请已变化或已被认领，请刷新")
        lease = _locked(session, lease_id)
        require(lease.device_id == device_id and lease.state == LeaseState.RESERVED,
                "邀请已变化或已被认领，请刷新")
        _close(session, lease, auth.email, LeaseState.RELEASED)
        session.commit()
        return dict(ok=True, state=lease.state, lease_id=lease.lease_id)
    _, lease = debug_device.locked(session, auth, device_id)
    require(lease.lease_id == lease_id and lease.state == LeaseState.RESERVED
            and lease.origin == "invite", "邀请已变化或已被认领，请刷新")
    _close(session, lease, auth.email, LeaseState.RELEASED)
    session.commit()
    return dict(ok=True, state=lease.state, lease_id=lease.lease_id)


@ownership.serialized
def claim(session, auth, device_id, claim_code, agent_info="", minutes=None, web=False):
    from app.domain import leasing

    denied = "认领信息无效、已过期或无权认领"
    require(
        isinstance(device_id, str)
        and isinstance(claim_code, str)
        and 1 <= len(claim_code) <= 128,
        denied,
        "FORBIDDEN",
    )
    invite = session.get(DebugInvite, device_id)
    require(invite, denied, "FORBIDDEN")
    lease = _locked(session, invite.lease_id)
    require(
        lease.state == LeaseState.RESERVED
        and lease.expires_at > utcnow()
        and (not invite.recipient or invite.recipient == auth.principal.email.lower())
        and lease.handoff_hash
        and (
            secrets.compare_digest(lease.handoff_hash, digest(claim_code))
            or (claim_code.startswith("web_") and secrets.compare_digest(
                _web_claim_code(lease).encode(), claim_code.encode()
            ))
        ),
        denied,
        "FORBIDDEN",
    )
    require(
        web or isinstance(agent_info, str) and agent_info.strip(),
        "需要 agent_info",
        "BAD_PARAM",
    )
    require(
        minutes is None or type(minutes) is int and minutes > 0, "无效时长", "BAD_PARAM"
    )
    shared = lease.origin == "invite"
    if shared:
        profile = session.get(DebugDevice, device_id)
        require(profile and profile.lease_id == lease.lease_id and profile.expires_at > utcnow(),
                denied, "FORBIDDEN")
    _quota(session, auth)
    lease.principal_id = auth.principal.id
    lease.credential_id = auth.credential.id
    lease.origin = "web" if web else "agent"
    lease.state = LeaseState.GRANTED
    lease.handoff_hash = None
    ttl = leasing._ttl_minutes(session, minutes)
    if not web:
        auth.credential.agent_label = agent_info[:128]
    _renew_group(session, lease, utcnow() + timedelta(minutes=ttl))
    if not shared:
        debug_device.remember(session, lease)
    _event(session, lease, auth.email, "claim")
    session.commit()
    return grant(session, lease)


def _lease_trace(lease):
    rows = lease.resources or []
    nodes, seen, resources = [], set(), []
    for row in rows:
        nid = row.get("node_id")
        if nid and nid not in seen:
            seen.add(nid)
            nodes.append(dict(
                node_id=nid, node_name=row.get("node_name"), node_ip=row.get("node_ip"),
            ))
        item = dict(kind=row.get("kind"), key=row.get("key") or row.get("com"), node_id=nid)
        if row.get("kind") == POWER:
            item.update(power_dev=row.get("power_dev"), channel=row.get("channel"))
        resources.append(item)
    return dict(
        device_id=lease.device_id,
        device_name=(rows[0].get("device_name") if rows else None),
        origin=lease.origin,
        nodes=nodes,
        resources=resources,
    )


def force_release(session, auth, device_id, reason, confirm=False, *, expected_lease_id=None):
    require(auth.is_admin and confirm is True, "仅管理员确认后可回收", "FORBIDDEN")
    require(isinstance(reason, str) and reason.strip(), "请填写回收原因", "BAD_PARAM")
    if expected_lease_id is not None:
        require(
            isinstance(expected_lease_id, str) and expected_lease_id.startswith("DL-"),
            "无效调试租约编号",
            "BAD_PARAM",
        )
        if isinstance(device_id, str):
            row = session.query(DebugLease).filter(
                DebugLease.device_id == device_id, DebugLease.state.in_(debug_device.BUSY)
            ).first()
            if row is None:
                lease = session.get(DebugLease, expected_lease_id)
                require(lease and lease.device_id == device_id, "未找到设备", "NOT_FOUND")
                return force_lease(session, auth, lease.lease_id, reason)
            require(row.lease_id == expected_lease_id, "租约已变化，请刷新后再操作")
            return force_lease(session, auth, row.lease_id, reason)
        return force_lease(session, auth, expected_lease_id, reason)
    require(isinstance(device_id, str), "无效设备编号", "BAD_PARAM")
    row = session.query(DebugLease).filter(
        DebugLease.device_id == device_id, DebugLease.state.in_(debug_device.BUSY)
    ).first()
    require(row, "未找到设备", "NOT_FOUND")
    return force_lease(session, auth, row.lease_id, reason)


@ownership.serialized
def force_lease(session, auth, lid, reason):
    """Retry exactly the selected lease, even if its device has since been reused."""
    require(auth.is_admin, "仅管理员可回收", "FORBIDDEN")
    require(isinstance(reason, str) and reason.strip(), "请填写回收原因", "BAD_PARAM")
    lease = _locked(session, lid)
    trace = _lease_trace(lease)
    if lease.state in debug_device.IDLE:
        audit.record(
            session,
            actor=auth.email,
            action="debug_emergency",
            device_id=lease.device_id,
            lease_id=lease.lease_id,
            detail=dict(reason=reason[:256], idempotent=True, result_state=lease.state, **trace),
        )
        session.commit()
        return dict(ok=True, state=lease.state, idempotent=True, lease_id=lease.lease_id)
    require(lease.state in debug_device.BUSY, "租约状态已变化")
    retry = lease.state == "RELEASING"
    from_state = lease.state
    target = lease.resources[0]["release_state"] if retry else LeaseState.FORCED
    _close(session, lease, auth.email, target)
    ok = lease.state != "RELEASING"
    detail = dict(
        reason=reason[:256], from_state=from_state, result_state=lease.state, ok=ok, **trace,
    )
    if not ok:
        detail.update(error="endpoint_unconfirmed", release_pending=True)
    audit.record(
        session,
        actor=auth.email,
        action="debug_release_retry" if retry else "debug_emergency",
        device_id=lease.device_id,
        lease_id=lease.lease_id,
        detail=detail,
    )
    session.commit()
    return dict(ok=ok, state=lease.state, lease_id=lease.lease_id)


def active(session):
    return session.query(DebugLease).filter(DebugLease.state.in_(LeaseState.ACTIVE))


def view(lease):
    from sqlalchemy.orm import object_session
    session = object_session(lease)
    profile = session.get(DebugDevice, lease.device_id) if session and lease.state == LeaseState.GRANTED else None
    rows = [dict(r, lease_id=lease.lease_id) for r in lease.resources]
    return dict(
        device_id=lease.device_id,
        lease_id=lease.lease_id,
        state=lease.state,
        origin=lease.origin,
        purpose=lease.purpose,
        expires_at=lease.expires_at.isoformat(),
        model_class="debug",
        owns_device=bool(profile and profile.principal_id == lease.principal_id),
        device_expires_at=profile.expires_at.isoformat() + "Z" if profile else None,
        name=rows[0].get("device_name") or "未命名虚拟设备",
        instructions=rows[0].get("instructions", ""),
        product=rows[0].get("product", ""),
        adb_address=None,
        serial_channels=[r for r in rows if r["kind"] == SERIAL],
        power_channels=[r for r in rows if r["kind"] == POWER],
        serial_token_state="not_applicable",
        serial_release_pending=any(r.get("release_pending") for r in rows),
        **(debug_device.serialize_acl(profile) if profile else dict(
            share_scope="shared", allowed_emails=[], allowed_agent_labels=[],
        )),
    )


def mine(session, auth):
    return [
        view(lease)
        for lease in active(session).filter_by(principal_id=auth.principal.id)
    ]


def catalog(session, auth, node_id=None, *, management=False, web=False):
    agent_label = debug_device.viewer_agent_label(auth, web=web or management)
    inv = _inventory(session, [node_id] if node_id else None)
    pool = debug_binding.snapshot(session, inv, auth, node_id, management, agent_label=agent_label)
    result = dict(
        **pool, resources=pool["available_resources"],
        devices=list(debug_device.idle(session, auth, node_id, agent_label=agent_label)),
        leases=mine(session, auth)
    )
    reusable = {r["device_id"] for r in pool["bound_resources"] if r["can_apply"]}
    for device in result["devices"]:
        device["can_apply"] = device["device_id"] in reusable
        if device["can_apply"]:
            device["recommended_action"] = dict(tool="res_apply", device_id=device["device_id"])
    if management:
        result["cards"] = []
        result["heartbeat_seconds"] = (
            max(1, int(get_runtime_value(session, "heartbeat_interval_minutes"))) * 60
            if get_runtime_value(session, "heartbeat_required")
            else 0
        )
        if auth.is_admin:
            result["managed"] = []
        pairs = (
            session.query(DebugLease, DebugInvite)
            .outerjoin(DebugInvite, DebugInvite.lease_id == DebugLease.lease_id)
            .filter(
                DebugLease.state.in_([*LeaseState.ACTIVE, "RELEASING"]),
                DebugLease.expires_at > utcnow(),
            )
            .order_by(DebugLease.created_at.desc())
        )
        for lease, invite in pairs:
            mine_lease = lease.principal_id == auth.principal.id
            profile = session.get(DebugDevice, lease.device_id)
            owns_device = bool(profile and profile.principal_id == auth.principal.id)
            recipient = (
                invite
                and invite.recipient
                and invite.recipient == auth.principal.email.lower()
            )
            if not (mine_lease or owns_device or recipient or auth.is_admin):
                # A locally created, untargeted invitation has no TRES owner yet.
                # Show occupancy only. Do not expose the real ID, labels or resources.
                if (
                    invite
                    and lease.origin != "invite"
                    and not invite.recipient
                    and lease.state == LeaseState.RESERVED
                ):
                    result["cards"].append(
                        dict(
                            device_id=digest(lease.device_id)[:12],
                            name="本机创建的虚拟设备",
                            owned=False,
                            masked=True,
                            source="node",
                            state=lease.state,
                            remaining_seconds=max(0, int(lease_serial._ttl(lease))),
                            serial_channels=[],
                            power_channels=[],
                        )
                    )
                continue
            card = view(lease)
            card.update(
                owned=mine_lease,
                owns_device=owns_device,
                shared=bool(profile and lease.principal_id != profile.principal_id),
                source="node" if invite and invite.node_id else "tres",
                can_copy_invitation=_can_copy_invitation(auth, invite, lease, owns_device),
                can_cancel_invitation=owns_device and lease.origin == "invite" and lease.state == LeaseState.RESERVED,
                remaining_seconds=max(0, int(lease_serial._ttl(lease))),
                request_id=lease.resources[0].get("request_id") if mine_lease else None,
            )
            if profile:
                card["device_expires_at"] = profile.expires_at.isoformat() + "Z"
                card.update(debug_device.serialize_acl(profile))
            card["can_release_reservation"] = bool(
                auth.is_admin and lease.state == LeaseState.RESERVED
            )
            if not mine_lease:
                if not auth.is_admin and not card["can_cancel_invitation"]:
                    card.pop("lease_id", None)
                for row in card["serial_channels"] + card["power_channels"]:
                    row.pop("lease_id", None)
                    row.pop("request_id", None)
            result["cards"].append(card)
            if auth.is_admin and invite:
                result["managed"].append(
                    dict(
                        device_id=lease.device_id,
                        lease_id=lease.lease_id,
                        name=invite.name,
                        node_id=invite.node_id,
                        origin=lease.origin,
                        state=lease.state,
                        expires_at=lease.expires_at.isoformat() + "Z",
                    )
                )
        listed = {card.get("device_id") for card in result["cards"]}
        result["cards"].extend(device for device in result["devices"] if device["device_id"] not in listed)
        conflicts = {debug_binding.key(r) for r in pool["bound_resources"] if r["state"] == "CONFLICT"}
        for card in result["cards"]:
            if any(debug_binding.key(r) in conflicts for r in
                   card.get("serial_channels", []) + card.get("power_channels", []) if r.get("key")):
                card["binding_conflict"] = True
    return result


def _event(session, lease, actor, action):
    audit.record(
        session,
        actor=actor,
        action="debug_" + action,
        device_id=lease.device_id,
        lease_id=lease.lease_id,
        detail={
            "debug_device": lease.device_id,
            "resources": _ids(lease.resources),
            "origin": lease.origin,
            "state": lease.state,
        },
    )


def _lock_nodes(session, rows):
    for nid in sorted({r["node_id"] for r in rows}):
        endpoint_update.require_available(session, nid)


def _owner(lease):
    return "debug:" + lease.lease_id


def _extend_rows(session, lease, selected, create=False):
    owner = _owner(lease)
    now = utcnow()
    for r, b in selected:
        if r["kind"] == SERIAL:
            require(create or b.allocated_by == owner, "串口已被收回")
            b.allocated_by = owner
            b.allocated_at = now
            b.allocated_expire = lease.expires_at
        else:
            held = powerres_lease._active_lease(
                session, b.node_id, b.power_dev, b.channel
            )
            if create:
                if held and held.expire_at <= now:
                    held.state = "expired"
                    session.flush()
                    held = None
                require(not held, "电源已占用")
                held = PowerResLease(
                    lease_id=secrets.token_hex(16),
                    node_id=b.node_id,
                    power_dev=b.power_dev,
                    channel=b.channel,
                    holder=owner,
                    created_at=now,
                    created_by=owner,
                    state="active",
                )
                session.add(held)
            require(held and held.holder == owner, "电源已被收回")
            held.expire_at = lease.expires_at
            held.ttl_sec = max(1, int((lease.expires_at - now).total_seconds()))
            held.updated_at = now
            powerres_lease._record_lease_event(
                session, held, "acquire" if create else "renew"
            )


@ownership.serialized
def apply(
    session,
    auth,
    resource_ids=None,
    device_id=None,
    purpose="",
    minutes=None,
    web=False,
    labels=None,
    roles=None,
    request_id="",
    force_tcp_resource_id=None,
    confirm=False,
    share=False,
    agent_info=None,
    share_scope=None,
    allowed_emails=None,
    allowed_agent_labels=None,
):
    from app.domain import leasing

    require(
        bool(resource_ids) != bool(device_id), "指定资源或虚拟设备，二选一", "BAD_PARAM"
    )
    require(
        minutes is None or type(minutes) is int and minutes > 0,
        "时长必须为正整数",
        "BAD_PARAM",
    )
    require(device_id is None or isinstance(device_id, str), "无效设备 ID", "BAD_PARAM")
    if share:
        require(web and device_id, "请选择已有的虚拟设备", "BAD_PARAM")
    if web:
        fallback = f"WebUI/{auth.principal.email}"
        if not (auth.credential.agent_label or "").strip():
            auth.credential.agent_label = fallback
        agent_label = (auth.credential.agent_label or "").strip() or fallback
    else:
        info = str(agent_info or "").strip()[:128]
        if info and not (auth.credential.agent_label or "").strip():
            auth.credential.agent_label = info
        agent_label = (auth.credential.agent_label or "").strip() or info or None
    share_settings = dict(
        share_scope=share_scope, allowed_emails=allowed_emails,
        allowed_agent_labels=allowed_agent_labels,
    )
    if not device_id and any(value is not None for value in share_settings.values()):
        from types import SimpleNamespace
        probe = SimpleNamespace()
        debug_device.apply_share(probe, share_scope, allowed_emails, allowed_agent_labels)
        share_settings = debug_device.serialize_acl(probe)
    profile = None
    if device_id:
        if share:
            profile, previous = debug_device.locked(session, auth, device_id, allow_admin=True)
            require(profile.principal_id == auth.principal.id or auth.is_admin,
                    "虚拟设备不存在或无权操作", "FORBIDDEN")
        else:
            profile, previous = debug_device.locked(
                session, auth, device_id, access=True, agent_label=agent_label)
        require(previous.state in debug_device.IDLE, "设备仍在使用或释放中")

    inventory = _inventory(session)
    if profile:
        by_key = {row["reuse_key"]: rid for rid, (row, _) in inventory.items() if row.get("reuse_key")}
        resource_ids = [by_key.get(row.get("reuse_key"), row["resource_id"]) for row in profile.resources]
    if not profile:
        debug_binding.check_unavailable(session, inventory, resource_ids)
    first = _select(inventory, resource_ids, creating=profile is None)
    if not profile:
        existing = debug_binding.lookup(session, [r for r, _ in first], auth, agent_label=agent_label)
        if existing:
            return apply(session, auth, device_id=existing, minutes=minutes, web=web,
                         purpose=purpose, force_tcp_resource_id=force_tcp_resource_id,
                         confirm=confirm, agent_info=agent_info)
    _lock_nodes(session, [r for r, _ in first])
    session.expire_all()
    refreshed = _inventory(session, {r["node_id"] for r, _ in first})
    if not profile:
        debug_binding.check_unavailable(session, refreshed, resource_ids)
    selected = _select(refreshed, resource_ids, creating=profile is None)
    force_target = None
    if force_tcp_resource_id is not None:
        force_target = next((row for row, _ in selected if row["kind"] == SERIAL
                             and row["resource_id"] == force_tcp_resource_id), None)
        require(confirm is True and force_target is not None,
                "需明确确认并指定本次申请中的一个串口资源", "BAD_PARAM")
    if share:
        # A reservation is not a usage lease. Bound outstanding invitations separately.
        pending = session.query(DebugDevice).join(
            DebugLease, DebugDevice.lease_id == DebugLease.lease_id
        ).filter(DebugDevice.principal_id == auth.principal.id,
                 DebugLease.state == LeaseState.RESERVED).count()
        require(auth.is_admin or pending < auth.principal.quota, "待认领邀请已达配额", "QUOTA_EXCEEDED")
    reserve_after = share and force_target is not None
    if not share or reserve_after:
        _quota(session, auth)
    if profile:
        require(profile.expires_at > utcnow(), "设备已过期")
        name = profile.resources[0]["device_name"]
        purpose = purpose or profile.purpose
        # Re-check current controller hints. A renamed Board ID must stay read-only.
        _annotate(selected, {
            "labels": {rid: r.get("note", "") for rid, r in zip(resource_ids, profile.resources)},
            "roles": {rid: r["role"] for rid, r in zip(resource_ids, profile.resources)},
            "product": profile.resources[0].get("product", ""),
            "instructions": profile.resources[0].get("instructions", ""),
        })
        for row, _ in selected:
            row["device_name"] = name
    else:
        name = _describe(selected, dict(labels={} if labels is None else labels,
                         roles={} if roles is None else roles, request_id=request_id))
    now = utcnow()
    ttl = (
        min(minutes or 30, int(get_runtime_value(session, "lease_max_minutes")))
        if web
        else leasing._ttl_minutes(session, minutes)
    )
    lid = new_debug_lease_id()
    lease = DebugLease(
        lease_id=lid,
        device_id=device_id or new_debug_device_id(),
        principal_id=0 if share else auth.principal.id,
        credential_id=0 if share else auth.credential.id,
        origin="invite" if share else ("web" if web else "agent"),
        handoff_hash=digest(secrets.token_urlsafe(32)) if share else None,
        purpose=str(purpose or name)[:256],
        state=LeaseState.RESERVED if share else LeaseState.GRANTED,
        resources=[r for r, _ in selected],
        created_at=now,
        last_heartbeat_at=now,
        expires_at=now + timedelta(minutes=ttl),
    )
    if share:
        lease.expires_at = min(profile.expires_at, now + timedelta(minutes=30))
    if profile and (profile.node_id or share):
        session.add(DebugInvite(device_id=device_id, lease_id=lid, node_id=profile.node_id or "", name=name))
    if reserve_after:
        lease.state = LeaseState.GRANTED
        lease.principal_id = auth.principal.id
        lease.credential_id = auth.credential.id
        lease.origin = "web"
    _start(session, lease, selected, auth.email, profile,
           force_target=force_target, reserve_after=reserve_after,
           share_settings=None if profile else share_settings)
    if share:
        return copy_invitation(session, auth, device_id)

    return grant(session, lease)


def grant(session, lease):
    data = view(lease)
    return dict(
        state=lease.state,
        lease=data,
        device_retention=dict(
            expires_at=data["device_expires_at"],
            renew_tool="res_debug_device_renew" if data["owns_device"] else None,
            max_extra_minutes=debug_device.MAX_EXTENSION,
            reuse_tool="res_apply" if data["owns_device"] else None,
        ),
        serial_channels=data["serial_channels"],
        power_channels=data["power_channels"],
        heartbeat=dict(
            tool="res_heartbeat",
            required=bool(get_runtime_value(session, "heartbeat_required")),
            miss_grace_minutes=int(
                get_runtime_value(session, "heartbeat_miss_grace_minutes")
            ),
            interval_minutes=int(
                get_runtime_value(session, "heartbeat_interval_minutes")
            ),
        ),
    )


def _locked(session, lid):
    if session.get_bind().dialect.name == "sqlite":
        session.execute(
            update(DebugLease)
            .where(DebugLease.lease_id == lid)
            .values(lease_id=lid)
            .execution_options(synchronize_session=False)
        )
    lease = (
        session.query(DebugLease)
        .filter_by(lease_id=lid)
        .populate_existing()
        .with_for_update()
        .first()
    )
    require(lease, "调试租约不存在", "NOT_FOUND")
    return lease


def _check(lease, auth, *, owner=False):
    require(
        lease.principal_id == auth.principal.id
        and (owner or lease.credential_id == auth.credential.id),
        "需要该调试租约的授权凭据",
        "FORBIDDEN",
    )


def _valid(lease):
    require(
        lease.state == LeaseState.GRANTED and lease.expires_at > utcnow(),
        "调试租约已过期",
        "LEASE_EXPIRED",
    )


def handoff(session, auth, lid, code=None):
    lease = _locked(session, lid)
    _check(lease, auth, owner=True)
    _valid(lease)
    require(lease.origin == "web", "仅可交接 Web 申请的租约")
    if code is None:
        token = secrets.token_urlsafe(24)
        lease.handoff_hash = digest(token)
        lease.handoff_until = min(lease.expires_at, utcnow() + timedelta(minutes=5))
        result = dict(code=token, expires_at=lease.handoff_until.isoformat())
    else:
        require(
            code
            and lease.handoff_until
            and lease.handoff_until > utcnow()
            and secrets.compare_digest(lease.handoff_hash, digest(code)),
            "交接码无效或过期",
            "FORBIDDEN",
        )
        lease.handoff_hash = lease.handoff_until = None
        lease.credential_id = auth.credential.id
        lease.origin = "agent"
        _renew_group(session, lease, lease.expires_at)
        result = grant(session, lease)
    _event(session, lease, auth.email, "handoff" if code is None else "accept")
    session.commit()
    return result


def control(session, auth, lid):
    lease = _locked(session, lid)
    _check(lease, auth)
    _valid(lease)
    return lease


def resolve(session, lease, resource_id):
    match = next((r for r in lease.resources if r["resource_id"] == resource_id), None)
    require(match, "资源不在调试租约内", "FORBIDDEN")
    row, b = _select(
        _inventory(session, [match["node_id"]], _owner(lease)), [resource_id]
    )[0]
    if row["kind"] == SERIAL:
        require(
            b.allocated_by == _owner(lease) and comres._is_allocated(b), "串口已被收回"
        )
    else:
        h = powerres_lease._active_lease(session, b.node_id, b.power_dev, b.channel)
        require(
            h and h.holder == _owner(lease) and h.expire_at > utcnow(), "电源已被收回"
        )
    return row, b


def serial_target(session, auth, lid, slot, node_id):
    lease = control(session, auth, lid)
    rows = [
        r
        for r in lease.resources
        if r["kind"] == SERIAL
        and r["slot"] == slot
        and (not node_id or r["node_id"] == node_id)
    ]
    require(len(rows) == 1, "请指定租约内唯一的 node_id 和 slot", "SERIAL_TARGET")
    r, b = resolve(session, lease, rows[0]["resource_id"])
    return lease, b, session.get(WireLogNode, r["node_id"])


def power(session, auth, lid, resource_id, action, confirm=False, hold_ms=None):
    lease = control(session, auth, lid)
    r, b = resolve(session, lease, resource_id)
    require(
        r["kind"] == POWER and (action == "power_query" or confirm is True),
        "指定电源，写操作须 confirm=true",
        "CONFIRM_REQUIRED",
    )
    require(action in powerres.CHANNEL_ACTIONS, "无效电源动作", "BAD_PARAM")
    _event(session, lease, auth.email, "power_" + action)
    source = next(row for row in lease.resources if row["resource_id"] == resource_id)
    require(
        action == "power_query" or source["access"] != "read_only",
        "该通道只读",
        "FORBIDDEN",
    )
    require(
        hold_ms is None or type(hold_ms) is int and 500 <= hold_ms <= 30000,
        "无效间隔",
        "BAD_PARAM",
    )
    result = lease_serial._post(
        session.get(WireLogNode, b.node_id),
        dict(
            op="debug_power",
            lease_id=lid,
            key=r["key"],
            action=action,
            confirm=confirm,
            hold_ms=hold_ms,
        ),
        timeout=12 + (hold_ms or 0) / 1000,
    )
    session.commit()
    return result


@ownership.serialized
def device_power(session, auth, device_id, resource_id, action, confirm=False, hold_ms=None):
    """按虚拟设备 ID 操作电源能力：持有自身有效租约走调试保护通道，空闲态由所有者/管理员走 PowerRes 短租约操作。"""
    did = str(device_id or "").strip()
    require(did.startswith("DBG-"), "虚拟设备 ID 无效", "BAD_PARAM")
    snapshot = session.query(DebugDevice.resources).filter_by(device_id=did).scalar() or []
    ownership.lock_nodes(session, {r["node_id"] for r in snapshot})
    # Prelock the profile before locked() resolves and locks its current lease.
    profile = session.query(DebugDevice).filter_by(device_id=did).populate_existing().with_for_update().first()
    require(profile and profile.resources == snapshot, "设备资源已变化，请刷新", "FORBIDDEN")
    profile, lease = debug_device.locked(session, auth, did, allow_admin=True)
    row = next(
        (r for r in profile.resources if r.get("resource_id") == resource_id and r.get("kind") == POWER),
        None,
    )
    require(row, "资源不在虚拟设备内或不是电源通道", "FORBIDDEN")
    action = str(action or "")
    require(action in powerres.CHANNEL_ACTIONS, "无效电源动作", "BAD_PARAM")
    own_active = (
        lease.state == LeaseState.GRANTED
        and lease.expires_at > utcnow()
        and lease.principal_id == auth.principal.id
        and lease.credential_id == auth.credential.id
    )
    if own_active or action == "power_query":
        # Active power() re-locks and verifies the lease and resource itself.
        # Do not serialize all wiring while waiting for the controller.
        session.commit()
    if action == "power_query":
        if own_active:
            try:
                return power(session, auth, lease.lease_id, resource_id, action, False, hold_ms)
            except DomainError:
                # DeskSerialHub 未登记调试电源项时退回 PowerRes 只读查询
                pass
        out = powerres.channel_action(
            session, row["node_id"], row["power_dev"], row["channel"], "power_query",
            by=f"web:{auth.email}", refresh=True,
        )
        return dict(
            ok=out.get("result") == "ok",
            state=out.get("state"),
            result=out.get("result"),
            error=out.get("error") or out.get("message"),
            error_code=out.get("error_code"),
        )
    require(confirm is True, "电源写操作须 confirm=true", "CONFIRM_REQUIRED")
    if own_active:
        out = power(session, auth, lease.lease_id, resource_id, action, True, hold_ms)
        if isinstance(out, dict):
            out = dict(out)
            out.setdefault("lease_id", lease.lease_id)
        return out
    if lease.state not in debug_device.IDLE:
        raise DomainError("POWER_BUSY", "设备正在使用中，仅租约持有人可操作电源")
    require(
        profile.principal_id == auth.principal.id or auth.is_admin,
        "仅设备所有者或管理员可操作",
        "FORBIDDEN",
    )
    holder = f"web:{auth.email}"
    node_id, power_dev, channel = row["node_id"], row["power_dev"], row["channel"]
    powerres_lease.acquire(
        session, node_id, power_dev, channel, holder,
        ttl_sec=30, created_by=holder, reason=f"虚拟设备 {did} 电源操作", commit=False,
    )
    # Publish the reservation atomically, then release wiring locks before I/O.
    session.commit()
    try:
        out = powerres.channel_action(
            session, node_id, power_dev, channel, action,
            by=holder, hold_ms=hold_ms,
        )
    finally:
        try:
            powerres_lease.release(session, node_id, power_dev, channel, holder, reason="虚拟设备电源操作结束")
        except Exception:
            pass
    return dict(
        ok=out.get("result") == "ok",
        state=out.get("state"),
        result=out.get("result"),
        error=out.get("error") or out.get("message"),
        error_code=out.get("error_code"),
    )


def web_heartbeat(session, auth, lid):
    lease = _locked(session, lid)
    _check(lease, auth, owner=True)
    _valid(lease)
    require(lease.origin == "web", "已交接，停止网页心跳", "FORBIDDEN")
    lease.last_heartbeat_at = utcnow()
    session.commit()
    return dict(ok=True)


def rename(session, auth, lid, payload):
    lease = _locked(session, lid)
    _check(lease, auth, owner=True)
    _valid(lease)
    name = _text(payload, "name", 80, True)
    profile = session.get(DebugDevice, lease.device_id)
    require(not profile or profile.principal_id == auth.principal.id, "仅设备所有者可改名", "FORBIDDEN")
    lease.resources = [dict(r, device_name=name) for r in lease.resources]
    if profile:
        profile.resources = lease.resources
    invite = session.get(DebugInvite, lease.device_id)
    if invite:
        invite.name = name
    _event(session, lease, auth.email, "rename")
    session.commit()
    return dict(ok=True)


def _close(session, lease, actor, state):
    pending = {r["node_id"] for r in lease.resources if r.get("release_pending", True)}
    if not _send_guard(session, lease, release=True, pending=pending) and lease.expires_at > utcnow():
        _defer(session, lease, state, pending)
        return
    profile = session.get(DebugDevice, lease.device_id)
    # Returning a lease does not revoke the owner's reusable configuration.
    if not profile and lease.state == LeaseState.GRANTED and state != LeaseState.FORCED:
        profile = debug_device.remember(session, lease)
    if not profile:
        debug_binding.drop(session, lease.device_id)
    lease.state = state
    lease.handoff_until = lease.handoff_hash = None
    for b in session.query(WireLogPortBinding).filter_by(allocated_by=_owner(lease)):
        comres._clear_allocation(b)
    for h in session.query(PowerResLease).filter_by(
        holder=_owner(lease), state="active"
    ):
        h.state = "released"
        h.updated_at = utcnow()
        powerres_lease._record_lease_event(session, h, "release")
    _event(session, lease, actor, state.lower())
    invite = session.get(DebugInvite, lease.device_id)
    if invite:
        session.delete(invite)


@ownership.serialized
def release(session, auth, lid, web=False):
    lease = _locked(session, lid)
    _check(lease, auth, owner=web)
    if lease.state in LeaseState.ACTIVE:
        _close(session, lease, auth.email, LeaseState.RELEASED)
    session.commit()
    return dict(lease_id=lid, state=lease.state, ok=True)


def extend(session, auth, lid, extra=None, web=False):
    lease = _locked(session, lid)
    _check(lease, auth, owner=web)
    _valid(lease)
    require(
        extra is None or type(extra) is int and extra > 0,
        "续期必须为正整数",
        "BAD_PARAM",
    )

    now = utcnow()
    cap = now + timedelta(minutes=int(get_runtime_value(session, "lease_max_minutes")))
    ttl = int(get_runtime_value(session, "lease_ttl_minutes"))
    new = (
        lease.expires_at
        + timedelta(
            minutes=min(extra, int(get_runtime_value(session, "lease_max_minutes")))
        )
        if extra
        else max(lease.expires_at, now + timedelta(minutes=ttl))
    )
    _renew_group(session, lease, min(cap, new))

    _event(session, lease, auth.email, "renew" if extra else "heartbeat")
    session.commit()

    interval = int(get_runtime_value(session, "heartbeat_interval_minutes"))
    return dict(
        view(lease),
        last_heartbeat_at=now.isoformat(),
        ttl_minutes=ttl,
        next_heartbeat_by=(now + timedelta(minutes=interval)).isoformat(),
    )


@ownership.serialized
def sweep(session):
    now = utcnow()
    window = sum(
        int(get_runtime_value(session, k))
        for k in ("heartbeat_interval_minutes", "heartbeat_miss_grace_minutes")
    )
    required = get_runtime_value(session, "heartbeat_required")
    for (lid,) in session.query(DebugLease.lease_id).filter_by(state="RELEASING").all():
        lease = _locked(session, lid)
        if lease.state == "RELEASING":
            _close(session, lease, "system", lease.resources[0]["release_state"])
    for (lid,) in active(session).with_entities(DebugLease.lease_id).all():
        lease = _locked(session, lid)
        if lease.state == LeaseState.RESERVED:
            if lease.expires_at <= now:
                _close(session, lease, "system", LeaseState.EXPIRED)
            continue
        if lease.state == LeaseState.GRANTED and not session.get(DebugDevice, lease.device_id):
            debug_device.remember(session, lease)
            session.flush()
        cred = session.get(Credential, lease.credential_id)
        if lease.state in LeaseState.ACTIVE and (
            not cred
            or not cred.active
            or lease.expires_at <= now
            or required
            and lease.last_heartbeat_at <= now - timedelta(minutes=window)
        ):
            _close(session, lease, "system", LeaseState.EXPIRED)
    # Do not cancel a valid lease when its reusable configuration expires.
    session.flush()
    busy = session.query(DebugLease.lease_id).filter(DebugLease.state.in_(debug_device.BUSY))
    for expired in session.query(DebugDevice).filter(DebugDevice.expires_at <= now,
            ~DebugDevice.lease_id.in_(busy)).with_for_update():
        debug_binding.drop(session, expired.device_id)
        session.delete(expired)
    session.commit()
