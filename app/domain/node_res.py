"""节点资源占用视图与本地 detach（TRES 1.2.0）。

契约（评审修订 v2）：
- tcp-com 主源：WireLogPortBinding.allocated_*（非 _batch_lease_*）
- powercom 主源：powerres_lease.list_leases；key = "{power_dev}:CHn"
- detach 资源级；默认不 force_release 整设备 Lease
- resource_detached → 409 固定 body；审计 origin=node_local
"""
from __future__ import annotations

import re
from datetime import datetime

from sqlalchemy.orm import Session, joinedload

from app.domain import serial_ownership as ownership
from app.constants import LeaseState
from app.domain import audit, comres, device_acl, powerres_lease, wirelog
from app.domain.catalog import DomainError
from app.models import (
    Device,
    Lease,
    PowerResBinding,
    PowerResInventory,
    Principal,
    WireLogPortBinding,
)
from app.utils import utcnow

KIND_TCP_COM = "tcp-com"
KIND_POWERCOM = "powercom"
ALLOWED_KINDS = frozenset({KIND_TCP_COM, KIND_POWERCOM})

RESOURCE_STATUS_LIMIT = 200
CODE_RESOURCE_DETACHED = "resource_detached"
ORIGIN_NODE_LOCAL = "node_local"

_POWERCOM_KEY_RE = re.compile(r"^(?P<dev>.+):CH(?P<ch>\d+)$", re.IGNORECASE)


def powercom_key(power_dev: str, channel: int) -> str:
    return f"{power_dev}:CH{int(channel)}"


def parse_powercom_key(key: str) -> tuple[str, int]:
    raw = str(key or "").strip()
    m = _POWERCOM_KEY_RE.match(raw)
    if not m:
        raise DomainError(
            "NODE_RES_BAD_KEY",
            f"powercom key 须为 '{{power_dev}}:CHn'，收到: {key!r}",
            {"key": key},
        )
    return m.group("dev"), int(m.group("ch"))


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt is not None else None


def resource_detached_error(
    *,
    kind: str,
    key: str,
    message: str,
    detached_at: datetime | None,
) -> DomainError:
    return DomainError(
        CODE_RESOURCE_DETACHED,
        message,
        {
            "kind": kind,
            "key": key,
            "detached_at": _iso(detached_at),
        },
    )


def resource_detached_http_body(exc: DomainError) -> dict:
    """HTTP 409 固定 body（字段名一字不改）。"""
    detail = exc.detail or {}
    return {
        "error": CODE_RESOURCE_DETACHED,
        "kind": detail.get("kind"),
        "key": detail.get("key"),
        "message": exc.message,
        "detached_at": detail.get("detached_at"),
    }


def is_tcp_com_detached(binding: WireLogPortBinding | None) -> bool:
    return bool(binding is not None and getattr(binding, "detached_by_node", False))


def is_powercom_detached(inv: PowerResInventory | None) -> bool:
    return bool(inv is not None and getattr(inv, "detached_by_node", False))


def ensure_tcp_com_accessible(binding: WireLogPortBinding) -> None:
    if not is_tcp_com_detached(binding):
        return
    key = (binding.com_name or f"slot{binding.slot}" or "").strip() or f"slot{binding.slot}"
    raise resource_detached_error(
        kind=KIND_TCP_COM,
        key=key,
        message=(
            f"节点已本地收回该串口资源（原因："
            f"{(binding.detached_reason or '现场收回').strip() or '现场收回'}），"
            f"请重新协商或联系节点 owner"
        ),
        detached_at=binding.detached_at,
    )


def ensure_powercom_accessible(
    session: Session, node_id: str, power_dev: str, channel: int
) -> PowerResInventory | None:
    inv = (
        session.query(PowerResInventory).populate_existing().with_for_update()
        .filter_by(node_id=node_id, power_dev=power_dev, channel=int(channel))
        .one_or_none()
    )
    if not is_powercom_detached(inv):
        return inv
    key = powercom_key(power_dev, channel)
    raise resource_detached_error(
        kind=KIND_POWERCOM,
        key=key,
        message=(
            f"节点已本地收回该电源通道（原因："
            f"{(inv.detached_reason or '现场收回').strip() or '现场收回'}），"
            f"请重新协商或联系节点 owner"
        ),
        detached_at=inv.detached_at,
    )


def clear_tcp_com_detached(binding: WireLogPortBinding) -> bool:
    """节点重新上报该 COM 时清除 detached 标记；返回是否发生变更。"""
    if not is_tcp_com_detached(binding):
        return False
    from sqlalchemy.orm import object_session
    session = object_session(binding)
    if session and binding.bound_device_id and (ownership.full(session, binding, binding.bound_device_id)
                                                or ownership.virtual(session, binding)):
        binding.detached_reason = "serial_capacity_or_owner_conflict"
        return False
    binding.detached_by_node = False
    binding.detached_at = None
    binding.detached_reason = None
    return True


def clear_powercom_detached(inv: PowerResInventory) -> bool:
    if not is_powercom_detached(inv):
        return False
    inv.detached_by_node = False
    inv.detached_at = None
    inv.detached_reason = None
    return True


def ensure_serial_port_accessible(session: Session, device_id: str, port) -> None:
    """串口动作入口：按 endpoint/com 命中本节点 binding，若已 detach → 409。"""
    endpoint = (getattr(port, "endpoint", None) or "").strip() or None
    com = (getattr(port, "port_name", None) or getattr(port, "channel", None) or "").strip() or None
    if getattr(port, "transport", None) == "tcp" and endpoint:
        from app import serial_tcp
        try:
            serial_tcp.parse_endpoint(endpoint)
        except serial_tcp.SerialConfigError as exc:
            raise DomainError("SERIAL_CONFIG", exc.message) from exc
        bindings = session.query(WireLogPortBinding).filter(
            ownership.matching_endpoints(session, WireLogPortBinding.endpoint, [endpoint])).populate_existing().all()
        source = port.wirelog_binding_id
        if port.health_state == "conflict" or (source and not any(b.id == source for b in bindings)):
            raise DomainError("SERIAL_CONFIGURATION_CONFLICT", "串口配置已隔离或来源已变化")
        for binding in bindings:
            ensure_tcp_com_accessible(binding)
            kind, owner, _, _ = ownership.port_owner(session, binding)
            if (kind in ("virtual", "conflict") or owner and owner != device_id
                    or not owner and (source or binding.manual_state)):
                raise DomainError("SERIAL_CONFIGURATION_CONFLICT", "当前串口归属与设备不一致")
        return
    q = session.query(WireLogPortBinding).filter(
        WireLogPortBinding.bound_device_id == device_id,
        WireLogPortBinding.detached_by_node.is_(True),
    )
    candidates = q.all()
    if not candidates:
        # 也查未绑定但 endpoint 命中的 detached 口（极少见）
        if endpoint:
            hit = (
                session.query(WireLogPortBinding)
                .filter(
                    ownership.matching_endpoints(session, WireLogPortBinding.endpoint, [endpoint]),
                    WireLogPortBinding.detached_by_node.is_(True),
                )
                .first()
            )
            if hit is not None:
                ensure_tcp_com_accessible(hit)
        return
    for b in candidates:
        if endpoint and ownership.endpoint_match(b.endpoint, endpoint):
            ensure_tcp_com_accessible(b)
            return
        if com and (b.com_name or "").strip() == com:
            ensure_tcp_com_accessible(b)
            return
    # 设备仅一路 detached 且动作未指定具体口时也拒绝（保守）
    if len(candidates) == 1 and not endpoint and not com:
        ensure_tcp_com_accessible(candidates[0])


def _holder_from_lease(lease: Lease | None) -> dict:
    if lease is None or lease.principal is None:
        return {"email": "", "name": ""}
    p: Principal = lease.principal
    return {"email": p.email or "", "name": (p.name or "")}


def _active_leases_by_device(session: Session, device_ids: list[str]) -> dict[str, Lease]:
    if not device_ids:
        return {}
    rows = (
        session.query(Lease)
        .options(joinedload(Lease.principal))
        .filter(Lease.device_id.in_(device_ids), Lease.state.in_(LeaseState.ACTIVE))
        .all()
    )
    return {r.device_id: r for r in rows}


def _devices_by_id(session: Session, device_ids: list[str]) -> dict[str, Device]:
    if not device_ids:
        return {}
    rows = session.query(Device).filter(Device.device_id.in_(device_ids)).all()
    return {d.device_id: d for d in rows}


def _tcp_endpoint_port(binding: WireLogPortBinding) -> str:
    if binding.tcp_port is not None:
        return str(binding.tcp_port)
    ep = (binding.endpoint or "").strip()
    if ":" in ep:
        # tcp://host:port 或 host:port
        tail = ep.rsplit(":", 1)[-1]
        if tail.isdigit():
            return tail
    return ep or ""


def _bound_device_view(
    bound_device_id: str | None,
    device: Device | None,
    *,
    full: bool = True,
) -> dict:
    """绑定设备视图：未占用也暴露，供节点侧 apply 用。

    full=True（tcp-com）含 owner/ACL 全量；powercom 仅 bound + owner。
    """
    did = bound_device_id or None
    out = {
        "bound_device_id": did,
        "bound_display_name": (
            device.display_name if device is not None else None
        ),
        "device_owner": (device.owner if device is not None else None),
    }
    if not full:
        return out
    out["device_register_agent"] = (
        device.register_agent if device is not None else None
    )
    out["device_share_scope"] = (
        (device.share_scope or "shared") if device is not None else None
    )
    out["device_allowed_agent_labels"] = (
        device_acl.allowed_agent_labels(device) if device is not None else []
    )
    return out


def _tcp_com_item(
    binding: WireLogPortBinding,
    *,
    lease: Lease | None,
    device: Device | None,
    now,
) -> dict:
    occupied = comres._is_allocated(binding, now)
    holder = {"email": "", "name": ""}
    if occupied:
        holder = _holder_from_lease(lease)
        if not holder.get("email") and binding.allocated_by:
            by = str(binding.allocated_by)
            if not by.startswith("auto:"):
                holder = {"email": by, "name": ""}
    item = {
        "kind": KIND_TCP_COM,
        "key": (binding.com_name or f"slot{binding.slot}").strip(),
        "endpoint": _tcp_endpoint_port(binding),
        "occupied": bool(occupied),
        "lease_id": lease.lease_id if (occupied and lease is not None) else None,
        "holder": holder,
        # 旧字段：仅占用时非空，保持 deskserialhub 1.2.0+ 语义
        "device_id": binding.bound_device_id if occupied else None,
        "display_name": (
            (device.display_name if device is not None else None) if occupied else None
        ),
        "purpose": (lease.purpose if (occupied and lease is not None) else None),
        "expires_at": _iso(binding.allocated_expire) if occupied else None,
        "origin": (lease.origin if (occupied and lease is not None) else None),
        "health_state": binding.health_state,
        # 1.2.3：TRES→endpoint 可达性（未测为 null）
        "reach_ok": binding.reach_ok,
        "reach_error": binding.reach_error,
        "reach_checked_at": _iso(binding.reach_checked_at),
    }
    item.update(
        _bound_device_view(binding.bound_device_id, device, full=True)
    )
    return item


def _powercom_item(
    lease_row: dict,
    *,
    bound_device_id: str | None = None,
    device: Device | None = None,
) -> dict:
    power_dev = lease_row["power_dev"]
    channel = int(lease_row["channel"])
    holder_raw = str(lease_row.get("holder") or "")
    email, name = "", ""
    if holder_raw.startswith("web:"):
        email = holder_raw[4:]
    elif holder_raw.startswith("agent:"):
        email = holder_raw[6:]
    else:
        email = holder_raw
    origin = ORIGIN_NODE_LOCAL if "node_local" in (lease_row.get("reason") or "") else (
        "web" if holder_raw.startswith("web:") else "agent"
    )
    item = {
        "kind": KIND_POWERCOM,
        "key": powercom_key(power_dev, channel),
        "endpoint": power_dev,
        "occupied": True,
        "lease_id": lease_row.get("lease_id"),
        "holder": {"email": email, "name": name},
        "device_id": None,
        "display_name": None,
        "purpose": lease_row.get("reason"),
        "expires_at": lease_row.get("expire_at"),
        "origin": origin,
    }
    item.update(
        _bound_device_view(bound_device_id, device, full=False)
    )
    return item


def _powercom_idle_item(
    inv: PowerResInventory,
    *,
    bound_device_id: str | None = None,
    device: Device | None = None,
) -> dict:
    item = {
        "kind": KIND_POWERCOM,
        "key": powercom_key(inv.power_dev, inv.channel),
        "endpoint": inv.power_dev,
        "occupied": False,
        "lease_id": None,
        "holder": {"email": "", "name": ""},
        "device_id": None,
        "display_name": None,
        "purpose": None,
        "expires_at": None,
        "origin": None,
    }
    item.update(
        _bound_device_view(bound_device_id, device, full=False)
    )
    return item


def resource_status(
    session: Session,
    token: str,
    node_id: str | None = None,
) -> dict:
    """GET /api/node-res/resource-status：按 node 聚合占用。"""
    node = comres._auth_and_resolve_node(session, token, node_id)
    nid = node.node_id
    now = utcnow()

    bindings = (
        session.query(WireLogPortBinding)
        .filter_by(node_id=nid)
        .order_by(WireLogPortBinding.slot.asc())
        .all()
    )
    # 跳过无串口名且无 endpoint 的空壳
    bindings = [
        b for b in bindings
        if (b.com_name or b.endpoint or b.com_key)
    ]

    power_bindings = (
        session.query(PowerResBinding)
        .filter_by(node_id=nid)
        .all()
    )
    power_bind_by_ch: dict[tuple[str, int], PowerResBinding] = {
        (b.power_dev, int(b.channel)): b for b in power_bindings
    }

    device_ids = [b.bound_device_id for b in bindings if b.bound_device_id]
    device_ids.extend(b.device_id for b in power_bindings if b.device_id)
    # 保序去重，一次批量查 Device（含 owner / ACL 字段）
    device_ids = list(dict.fromkeys(device_ids))
    leases = _active_leases_by_device(session, device_ids)
    devices = _devices_by_id(session, device_ids)

    from app.models import DebugLease
    debug_ids = {b.allocated_by[6:] for b in bindings if (b.allocated_by or "").startswith("debug:")}
    power_leases = powerres_lease.list_leases(session, nid)
    debug_ids.update(row["holder"][6:] for row in power_leases if (row.get("holder") or "").startswith("debug:"))
    debug_leases = {l.lease_id: l for l in session.query(DebugLease).filter(
        DebugLease.lease_id.in_(debug_ids))} if debug_ids else {}

    def add_resource(item, owner):
        if item["occupied"] and (owner or "").startswith("debug:"):
            dl = debug_leases.get(owner[6:])
            if dl:
                item.update(lease_id=dl.lease_id, device_id=dl.device_id, origin=dl.origin,
                            purpose=dl.purpose, expires_at=_iso(dl.expires_at))
        resources.append(item)

    resources: list[dict] = []
    for b in bindings:
        lease = leases.get(b.bound_device_id) if b.bound_device_id else None
        device = devices.get(b.bound_device_id) if b.bound_device_id else None
        add_resource(_tcp_com_item(b, lease=lease, device=device, now=now), b.allocated_by)

    leased_items: dict[str, dict] = {}
    for row in power_leases:
        pb = power_bind_by_ch.get((row["power_dev"], int(row["channel"])))
        bound_id = pb.device_id if pb is not None else None
        device = devices.get(bound_id) if bound_id else None
        item = _powercom_item(row, bound_device_id=bound_id, device=device)
        leased_items[item["key"]] = item
        add_resource(item, row.get("holder"))

    # 未占用的电源通道也进清单（与 counts.total 对齐）
    inv_rows = (
        session.query(PowerResInventory)
        .filter_by(node_id=nid)
        .order_by(PowerResInventory.power_dev.asc(), PowerResInventory.channel.asc())
        .all()
    )
    for inv in inv_rows:
        k = powercom_key(inv.power_dev, inv.channel)
        item = leased_items.get(k)
        if item is None:
            pb = power_bind_by_ch.get((inv.power_dev, int(inv.channel)))
            bound_id = pb.device_id if pb is not None else None
            device = devices.get(bound_id) if bound_id else None
            item = _powercom_idle_item(inv, bound_device_id=bound_id, device=device)
            resources.append(item)
        # 复用 powerres/sync 的设备探测快照，不读取继电器，也不推断 TCP 可达性。
        item.update(device_state=inv.device_state, last_probe_at_ms=inv.probe_at,
                    error_code=inv.error_code)

    occupied_n = sum(1 for r in resources if r.get("occupied"))
    total = len(resources)
    truncated = total > RESOURCE_STATUS_LIMIT
    if truncated:
        resources = resources[:RESOURCE_STATUS_LIMIT]

    return {
        "node_id": nid,
        "updated_at": _iso(now),
        "resources": resources,
        "counts": {"total": total, "occupied": occupied_n},
        "truncated": truncated,
    }


def _find_tcp_binding(session: Session, node_id: str, key: str) -> WireLogPortBinding:
    raw = ownership.port_name(str(key or ""))
    if not raw:
        raise DomainError("NODE_RES_BAD_KEY", "tcp-com key 不能为空")
    binding = (
        session.query(WireLogPortBinding)
        .filter_by(node_id=node_id, com_name=raw)
        .one_or_none()
    )
    if binding is None and raw.lower().startswith("slot"):
        try:
            slot = int(raw[4:])
            binding = (
                session.query(WireLogPortBinding)
                .filter_by(node_id=node_id, slot=slot)
                .one_or_none()
            )
        except ValueError:
            binding = None
    if binding is None:
        raise DomainError(
            "NODE_RES_NOT_FOUND",
            f"节点 {node_id} 上未找到 tcp-com 资源: {raw}",
            {"kind": KIND_TCP_COM, "key": raw},
        )
    return binding


def _mark_tcp_detached(
    binding: WireLogPortBinding, *, reason: str | None, now: datetime
) -> None:
    binding.detached_by_node = True
    binding.detached_at = now
    binding.detached_reason = (str(reason).strip()[:256] if reason else None)


def _mark_power_detached(
    inv: PowerResInventory, *, reason: str | None, now: datetime
) -> None:
    inv.detached_by_node = True
    inv.detached_at = now
    inv.detached_reason = (str(reason).strip()[:256] if reason else None)


def _release_power_leases_node_local(
    session: Session,
    node_id: str,
    power_dev: str,
    channel: int,
    *,
    actor: str,
    reason: str | None,
) -> list[str]:
    """释放该通道全部 active powerres lease；审计 origin=node_local。"""
    from app.models import PowerResLease

    released_ids: list[str] = []
    leases = (
        session.query(PowerResLease)
        .filter_by(node_id=node_id, power_dev=power_dev, channel=int(channel))
        .filter(PowerResLease.state == powerres_lease.STATE_ACTIVE)
        .all()
    )
    now = utcnow()
    note = (str(reason).strip() if reason else "node detach")[:256]
    for lease in leases:
        lease.state = powerres_lease.STATE_RELEASED
        lease.reason = f"{ORIGIN_NODE_LOCAL}:{note}"[:256]
        lease.updated_at = now
        released_ids.append(lease.lease_id)
        audit.record(
            session,
            actor=actor,
            action="node_res_detach_powercom",
            detail={
                "origin": ORIGIN_NODE_LOCAL,
                "kind": KIND_POWERCOM,
                "key": powercom_key(power_dev, channel),
                "node_id": node_id,
                "power_dev": power_dev,
                "channel": channel,
                "lease_id": lease.lease_id,
                "prev_holder": lease.holder,
                "reason": note,
            },
            lease_id=lease.lease_id,
        )
        powerres_lease._record_lease_event(session, lease, "forced_release")
    return released_ids


def _maybe_force_device_lease(
    session: Session,
    binding: WireLogPortBinding,
    *,
    actor: str,
    reason: str | None,
    force_device: bool,
) -> list[str]:
    """force_device=true 时才 force_release 整设备 Lease；否则绝不碰。"""
    if not force_device:
        return []
    device_id = binding.bound_device_id
    if not device_id:
        return []
    lease = (
        session.query(Lease)
        .filter(Lease.device_id == device_id, Lease.state.in_(LeaseState.ACTIVE))
        .one_or_none()
    )
    if lease is None:
        return []
    from app.domain import leasing

    note = (
        f"node_local force_device detach tcp-com="
        f"{binding.com_name or binding.slot}; reason={reason or ''}"
    )[:256]
    leasing._reclaim(
        session, lease, LeaseState.FORCED, "forced_by_node", actor=actor
    )
    audit.record(
        session,
        actor=actor,
        action="node_res_force_device_lease",
        device_id=device_id,
        lease_id=lease.lease_id,
        detail={
            "origin": ORIGIN_NODE_LOCAL,
            "force_device": True,
            "kind": KIND_TCP_COM,
            "key": binding.com_name,
            "node_id": binding.node_id,
            "reason": note,
        },
    )
    return [lease.lease_id]


@ownership.serialized
def detach(
    session: Session,
    token: str,
    *,
    kind: str,
    key: str,
    reason: str | None = None,
    force: bool = False,  # noqa: ARG001 — 契约保留；占用与否均幂等 ok
    force_device: bool = False,
    node_id: str | None = None,
) -> dict:
    """POST /api/node-res/detach：资源级收回；幂等。"""
    node = comres._auth_and_resolve_node(session, token, node_id)
    nid = node.node_id
    ownership.lock_nodes(session, [nid])
    actor = f"node:{nid}"
    kind_n = str(kind or "").strip().lower()
    if kind_n not in ALLOWED_KINDS:
        raise DomainError(
            "NODE_RES_BAD_KIND",
            f"kind 须为 {sorted(ALLOWED_KINDS)}，收到: {kind!r}",
        )
    now = utcnow()
    released: list[str] = []

    if kind_n == KIND_TCP_COM:
        binding = _find_tcp_binding(session, nid, key)
        # 已 detached 且无 allocation → 幂等
        already = is_tcp_com_detached(binding) and not comres._allocation_marker_active(
            binding, now
        )
        if (binding.allocated_by or "").startswith("debug:") and comres._is_allocated(binding):
            raise DomainError("DEBUG_BUSY","请先整组回收调试设备")
        clear_detail = comres._clear_allocation(binding)
        _mark_tcp_detached(binding, reason=reason, now=now)
        if clear_detail.get("was_allocated_by"):
            released.append(f"alloc:{clear_detail['was_allocated_by']}")
        device_released = _maybe_force_device_lease(
            session, binding, actor=actor, reason=reason, force_device=force_device
        )
        released.extend(device_released)
        evt = audit.record(
            session,
            actor=actor,
            action="node_res_detach_tcp_com",
            device_id=binding.bound_device_id,
            detail={
                "origin": ORIGIN_NODE_LOCAL,
                "kind": KIND_TCP_COM,
                "key": binding.com_name or key,
                "node_id": nid,
                "slot": binding.slot,
                "reason": reason,
                "force": bool(force),
                "force_device": bool(force_device),
                "released": released,
                "allocation": clear_detail,
                "idempotent": already,
            },
        )
        session.flush()
        audit_id = str(getattr(evt, "event_id", None) or "")
        session.commit()
        return {
            "ok": True,
            "released_leases": released,
            "audit_id": audit_id or None,
        }

    # powercom
    power_dev, channel = parse_powercom_key(key)
    held=powerres_lease._active_lease(session,nid,power_dev,channel)
    if held and held.holder.startswith("debug:") and held.expire_at>now:
        raise DomainError("DEBUG_BUSY","请先整组回收调试设备")
    inv = (
        session.query(PowerResInventory)
        .filter_by(node_id=nid, power_dev=power_dev, channel=channel)
        .one_or_none()
    )
    if inv is None:
        # 无 inventory 时仍允许幂等 detach（只清 lease）
        inv = PowerResInventory(
            node_id=nid,
            power_dev=power_dev,
            channel=channel,
            updated_at=now,
            registered=False,
        )
        session.add(inv)
        session.flush()
    already = is_powercom_detached(inv)
    released = _release_power_leases_node_local(
        session, nid, power_dev, channel, actor=actor, reason=reason
    )
    _mark_power_detached(inv, reason=reason, now=now)
    evt = audit.record(
        session,
        actor=actor,
        action="node_res_detach_powercom",
        detail={
            "origin": ORIGIN_NODE_LOCAL,
            "kind": KIND_POWERCOM,
            "key": powercom_key(power_dev, channel),
            "node_id": nid,
            "power_dev": power_dev,
            "channel": channel,
            "reason": reason,
            "force": bool(force),
            "released": released,
            "idempotent": already and not released,
        },
    )
    session.flush()
    audit_id = str(getattr(evt, "event_id", None) or "")
    session.commit()
    return {
        "ok": True,
        "released_leases": released,
        "audit_id": audit_id or None,
    }
