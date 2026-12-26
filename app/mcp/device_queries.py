"""MCP 查询投影。仅组装响应，不修改租约或持久化的通道快照。"""

from collections import defaultdict
from datetime import datetime
import logging
from math import ceil

from app.constants import DeviceStatus, LeaseState
from app.domain import bundle, capabilities, comres, debug, debug_device, leasing, node_res
from app.domain.catalog import DomainError
from app.models import AuditEvent, Credential, DebugLease, Device, Lease, PowerResBinding
from app.utils import utcnow


def _common(row, virtual, now, *, catalog):
    row.setdefault("force_offline", False)
    if catalog:
        row.setdefault("power_controlled", False)
        row.setdefault("force_claimable", False)
    row["device_type"] = "virtual" if virtual else "physical"
    row.setdefault("display_name", row.get("name"))
    row.setdefault("name", row["display_name"])
    row.setdefault("adb_address", None)
    for field in (
        "lease_id",
        "state",
        "origin",
        "agent_label",
        "purpose",
        "granted_at",
        "expires_at",
        "ttl_minutes",
        "device_expires_at",
        "owns_device",
        "product",
        "instructions",
        "health_level",
        "position_code",
        "serial_token_state",
        "serial_release_pending",
    ):
        row.setdefault(field, None)
    if row.get("serial_token_state") is None:
        row["serial_token_state"] = "not_applicable"
    if row.get("serial_release_pending") is None:
        row["serial_release_pending"] = False
    if catalog:
        row.setdefault("can_apply", row["claimable"])
        for field in (
            "source",
            "project_name",
            "last_seen_at",
            "last_probe_at",
            "last_probe_error",
            "status_reason",
            "share_scope",
            "locked",
            "holder_email",
            "serial_status_reason",
            "serial_openable",
            "serial_ports",
            "simulated",
            "config",
            "duplicate_of",
            "os_kind",
            "os_version",
            "firmware_version",
            "fw_family_key",
            "fw_family_label",
            "firmware_display",
            "claimable_reason",
            "owned",
            "recommended_action",
        ):
            row.setdefault(field, None)
        for field in ("expires_at", "state", "origin"):
            row["lease_" + field] = row[field] if row["lease_id"] else None
    expires = row["expires_at"]
    row["remaining_seconds"] = (
        max(0, int((datetime.fromisoformat(expires) - now).total_seconds())) if expires else None
    )
    for field, kind in (("serial_channels", debug.SERIAL), ("power_channels", debug.POWER)):
        channels = []
        for original in row.get(field, []):
            item = dict(original)
            source = dict(item.get("source") or {})
            for key in ("node_id", "node_ip", "slot"):
                source.setdefault(key, item.get(key))
                item.setdefault(key, source[key])
            item["source"] = source
            item.setdefault("kind", kind)
            item.setdefault("lease_id", row["lease_id"])
            if kind == debug.SERIAL:
                item.setdefault("channel", "serial")
                item.setdefault("capabilities", {})
            channels.append(item)
        row[field] = channels
    row["channel_counts"] = dict(
        adb=int(bool(row["adb_address"])),
        serial=len(row["serial_channels"]),
        power=len(row["power_channels"]),
    )
    return row


def _physical(session, rows, now, *, viewer=None):
    if not rows:
        return []
    ids = [r["device_id"] for r in rows]
    if viewer is not None:
        own = {
            lease.device_id: lease
            for lease in session.query(Lease).filter(
                Lease.device_id.in_(ids),
                Lease.principal_id == viewer,
                Lease.state.in_(LeaseState.ACTIVE),
            )
        }
        for row in rows:
            lease = own.get(row["device_id"])
            if lease:
                data = leasing._lease_dict(lease)
                for field in (
                    "lease_id",
                    "state",
                    "origin",
                    "agent_label",
                    "purpose",
                    "granted_at",
                    "expires_at",
                    "ttl_minutes",
                    "force_offline",
                    "serial_token_state",
                    "serial_release_pending",
                ):
                    row[field] = data[field]
                row["lease_is_mine"] = True
    power = defaultdict(list)
    for p in (
        session.query(PowerResBinding)
        .filter(PowerResBinding.device_id.in_(ids), PowerResBinding.enabled.is_(True))
        .order_by(PowerResBinding.id)
    ):
        power[p.device_id].append(
            dict(
                node_id=p.node_id,
                slot=p.slot,
                power_dev=p.power_dev,
                channel=p.channel,
                endpoint=p.endpoint,
                com=p.com,
                label=p.label,
                note=p.note,
                key=node_res.powercom_key(p.power_dev, p.channel),
            )
        )
    serial = {}
    if any("serial_channels" not in r for r in rows):
        serial = bundle.bound_serial_items(session, comres.list_resources(session, read_only=True))
    try:
        if capabilities.is_enabled(session) and any("capabilities_summary" not in r for r in rows):
            summaries = capabilities.build_summaries(session, ids)
            for row in rows:
                row.setdefault("capabilities_summary", summaries.get(row["device_id"]))
    except Exception:
        logging.getLogger(__name__).exception("能力摘要不可用，保留原始通道")
    for row in rows:
        did = row["device_id"]
        row["power_channels"] = power[did]
        if "serial_channels" not in row:
            row["serial_channels"] = [
                bundle._serial_channel(item, row.get("lease_id")) for item in serial.get(did, [])
            ]
        _common(row, False, now, catalog=viewer is not None)
        counts = row["channel_counts"]
        row.setdefault(
            "serial",
            dict(
                available=bool(counts["serial"]),
                slots=counts["serial"],
                log=bool(counts["serial"]),
                power=bool(counts["power"]),
                mode=False,
            ),
        )
    return rows


def _virtual_capabilities(row, now, detail):
    # 已租通道来自申请快照，未对硬件作在线探测。
    items = []
    for key, kind in (
        ("serial_channels", capabilities.KIND_SERIAL_IO),
        ("power_channels", capabilities.KIND_POWER),
    ):
        for ch in row[key]:
            items.append(
                dict(
                    id=ch["resource_id"],
                    kind=kind,
                    actions=[],
                    status="available" if row["claimable"] else "unknown",
                    binding=dict(endpoint=ch.get("endpoint"), bound_device_id=row["device_id"]),
                )
            )
    revision = capabilities._revision(items)
    summary = capabilities._summary_from_items(items)
    row["capabilities_summary"] = dict(summary, revision=revision)
    if detail:
        row["capabilities"] = dict(
            revision=revision, updated_at=now.isoformat(), items=items, summary=summary
        )
        row["capability_revision"] = revision


def _virtual(session, rows, now, *, detail=False, catalog=True):
    if not rows:
        return []
    enabled = capabilities.is_enabled(session)
    ids = [r["lease_id"] for r in rows if r.get("lease_id")]
    leases, claims = {}, {}
    if ids:
        leases = {
            lease.lease_id: (lease, label)
            for lease, label in session.query(DebugLease, Credential.agent_label)
            .outerjoin(Credential, Credential.id == DebugLease.credential_id)
            .filter(DebugLease.lease_id.in_(ids))
        }
        # 节点预留时间不计入认领后的使用时长。
        claims = dict(
            session.query(AuditEvent.lease_id, AuditEvent.created_at)
            .filter(AuditEvent.action == "debug_claim", AuditEvent.lease_id.in_(ids))
            .all()
        )
    for row in rows:
        lid = row.get("lease_id")
        if lid in leases:
            lease, row["agent_label"] = leases[lid]
            if lease.state != LeaseState.RESERVED:
                start = claims.get(lid, lease.created_at)
                row["granted_at"] = start.isoformat()
                row["ttl_minutes"] = max(0, ceil((lease.expires_at - start).total_seconds() / 60))
        can_apply = bool(row.get("can_apply")) and not lid
        row.update(
            model_class="debug",
            claimable=can_apply,
            lease_is_mine=bool(lid),
            status=DeviceStatus.OCCUPIED
            if lid
            else (DeviceStatus.AVAILABLE if can_apply else DeviceStatus.OFFLINE),
        )
        _common(row, True, now, catalog=catalog)
        if catalog:
            row.update(serial_ports=len(row["serial_channels"]),
                       share_scope=row.get("share_scope") or "shared", simulated=False)
        if enabled:
            _virtual_capabilities(row, now, detail)
        counts = row["channel_counts"]
        row["serial"] = dict(
            available=bool(counts["serial"]),
            slots=counts["serial"],
            log=bool(counts["serial"]),
            power=bool(counts["power"]),
            mode=False,
        )
    return rows


def my_leases(session, auth):
    now = utcnow()
    rows = leasing.my_leases(session, auth)
    physical = [r for r in rows if not r["device_id"].startswith("DBG-")]
    virtual = [r for r in rows if r["device_id"].startswith("DBG-")]
    if physical:
        devices = {
            d.device_id: d
            for d in session.query(Device).filter(
                Device.device_id.in_([r["device_id"] for r in physical])
            )
        }
        for row in physical:
            d = devices.get(row["device_id"])
            row.update(
                model_class=d.model_class if d else None,
                status=d.status if d else None,
                health_level=d.health_level if d else None,
                position_code=d.position_code if d else None,
                lease_is_mine=True,
                claimable=False,
            )
    return _physical(session, physical, now) + _virtual(session, virtual, now, catalog=False)


def _visible_virtual(session, auth, *, include_busy, device_id=None):
    # 没有本人空闲配置时无需构建全池资源目录。
    active = debug.mine(session, auth) if include_busy else []
    if device_id and any(r["device_id"] == device_id for r in active):
        return active
    if not any(
        device_id is None or d["device_id"] == device_id for d in debug_device.idle(session, auth, None)
    ):
        return active
    return active + debug.catalog(session, auth)["devices"]


def list_devices(
    session,
    auth,
    physical_list,
    *,
    device_type="all",
    model_class=None,
    status=None,
    limit=100,
    claimable_only=True, include_force_claimable=True,
):
    if device_type not in ("all", "physical", "virtual"):
        raise DomainError("BAD_PARAM", "device_type 必须为 all、physical 或 virtual")
    if limit <= 0:
        return []
    now = utcnow()
    rows = []
    if device_type != "virtual":
        rows = physical_list(
            session, model_class=model_class, status=status, limit=limit, claimable_only=claimable_only,
            auth=auth, include_force_claimable=include_force_claimable
        )
        _physical(session, rows, now, viewer=auth.principal.id)
    if device_type != "physical" and model_class in (None, "debug") and len(rows) < limit:
        candidates = _visible_virtual(session, auth, include_busy=not claimable_only)
        for row in _virtual(session, candidates, now):
            if (not status or row["status"] == status) and (not claimable_only or row["claimable"]):
                rows.append(row)
                if len(rows) >= limit:
                    break
    return rows


def device_info(session, auth, physical_info, device_id):
    now = utcnow()
    if not device_id.startswith("DBG-"):
        row = physical_info(session, device_id)
        # bundle 是 Web 共用视图，不能通过嵌套字段泄漏其他人的租约。
        lease = row.get("bundle", {}).get("lease")
        if (
            lease
            and not session.query(Lease)
            .filter_by(lease_id=lease["lease_id"], principal_id=auth.principal.id)
            .first()
        ):
            row["bundle"]["lease"] = None
            for channel in row["serial_channels"]:
                channel["lease_id"] = None
        return _physical(session, [row], now, viewer=auth.principal.id)[0]
    for row in _visible_virtual(session, auth, include_busy=True, device_id=device_id):
        if row["device_id"] == device_id:
            row["bundle"] = dict(
                device_id=device_id,
                complete=bool(row["serial_channels"]),
                lease={key: row.get(key) for key in ("lease_id", "state", "adb_address", "expires_at")}
                if row.get("lease_id")
                else None,
            )
            return _virtual(session, [row], now, detail=True)[0]
    raise DomainError("NOT_FOUND", f"device {device_id} not found")
