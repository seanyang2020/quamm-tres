"""DeskSerialHub control through TRES. A passive TCP binding never grants control."""
from __future__ import annotations

from collections import Counter
import base64
import logging

import httpx

from app.constants import LeaseState
from app.domain import audit, comres, comres_apply, serial_link
from app.domain.comres_prune import node_effectively_online
from app.models import AuditEvent, Lease, WireLogNode
from app.domain.catalog import DomainError
from app.utils import utcnow

log = logging.getLogger(__name__)
PROTOCOLS = ("xmodem", "xmodem1k", "ymodem", "zmodem")
MAX_FILE = 32 << 20
OPERATIONS = ("status", "open", "close", "reopen", "get_params", "set_params",
              "restore_params", "write", "flush", "modem_send", "modem_recv",
              "modem_status", "modem_cancel", "modem_download")


def _control(node, com, endpoint):
    if not node or not endpoint or not isinstance(node.caps_json, dict):
        return None
    cap = node.caps_json.get("serial_control")
    if not isinstance(cap, dict) or cap.get("version") != 1:
        return None
    if not serial_link._hub_token(node) or not serial_link._hub_base(node):
        return None
    ports = cap.get("ports")
    port = ports.get(com) if isinstance(ports, dict) else None
    if not isinstance(port, dict) or port.get("endpoint") != endpoint:
        return None
    if not isinstance(port.get("port_sn"), str) or not port["port_sn"]:
        return None
    return port["port_sn"], cap


def capabilities(node, com, endpoint):
    control = _control(node, com, endpoint)
    if not control:
        return {}
    _, cap = control
    protocols = cap.get("protocols")
    supported = [p for p in PROTOCOLS if isinstance(protocols, list) and p in protocols]
    return {
        "provider": "deskserialhub", "version": 1,
        "force_close": True, "live_baudrate": True, "lease_restore": True,
        "modem": {"protocols": supported, "max_bytes": MAX_FILE, "directions": ["send", "recv"]},
        "tools": ["res_serial_" + op for op in OPERATIONS if supported or not op.startswith("modem_")]
                 + (["res_serial_stream"] if cap.get("stream") == "qms2" else []),
    }


def _guard_error(node, payload, detail, code):
    # Only echo resource keys that TRES sent and reasons it understands.
    reasons = {
        "probe": "串口正在自检，请稍后重试",
        "writing": "串口仍有数据待写入",
        "tcp": "串口已有 TCP 连接，请先断开连接",
        "holder": "串口有其他会话，请在端侧核对占用者",
        "manual_probe": "端侧正在手动探测，请等待结束",
        "terminal": "端侧终端占用，请由使用者关闭",
        "local_api": "端侧本地 API 占用，请由调用方释放",
        "tcp_idle": "普通 TCP 连接已空闲至少 5 秒，确认后可断开",
        "tcp_active": "TCP 连接近期有收发，不能强制断开",
        "stream": "QMS2 下载通道占用中",
        "session": "本租约已打开串口，请先正常关闭再申请下载通道",
        "modem": "Modem 文件传输占用中",
        "lease": "其他租约占用中",
        "closing": "串口正在关闭，请稍后重试",
    }
    errors = {
        "PORT_BUSY": "串口正在使用",
        "DEBUG_BUSY": "资源已被其他调试设备占用",
        "PORT_CHANGED": "串口已变化，请刷新",
        "POWER_BUSY": "电源通道忙，请稍后重试",
        "POWER_NOT_AVAILABLE": "电源通道不可用，请检查共享和连接",
    }
    items = payload.get("items") or [dict(kind="tcp-com", key=payload["com"])]
    if isinstance(code, str) and code in errors:
        match = next((i for i in items if i["key"] == detail.get("key")), None)
        if not match and code == "PORT_BUSY" and not detail.get("key"):
            ports = [i for i in items if i["kind"] == "tcp-com"]
            match = ports[0] if len(ports) == 1 else None
        key = match["key"] if match else ""
        reason = str(detail.get("reason", ""))
        message = (
            reasons.get(reason, errors[code]) if code == "PORT_BUSY" else errors[code]
        )
        source = " · ".join(filter(None, [node.display_name or node.node_id, key]))
        info = dict(node_id=node.node_id, key=key)
        if code == "PORT_BUSY" and reason in reasons and match:
            info.update(busy_reason=reason, force_allowed=reason == "tcp_idle")
        raise DomainError(code, f"{source}：{message}", info)


class GuardRejected(DomainError):
    """DeskSerialHub refused a new guard before executing the operation."""


def _post(node, payload, timeout=12):
    base = serial_link._hub_base(node)
    token = serial_link._hub_token(node)
    if not token or not base:
        raise DomainError("SERIAL_UNSUPPORTED", "节点没有控制接口")
    try:
        r = httpx.post(base + "/api/v1/lease-serial", json=payload,
                       headers={"Authorization": "Bearer " + token},
                       timeout=timeout, follow_redirects=False, trust_env=False)
        data = r.json()
    except (ValueError, httpx.HTTPError) as exc:
        raise DomainError("SERIAL_UNREACHABLE", "端侧无有效响应，请检查状态后再操作") from exc
    if not isinstance(data, dict):
        raise DomainError("SERIAL_BAD_RESPONSE", "端侧响应格式错误")
    if not r.is_success:
        detail = data.get("detail", data)
        code = detail.get("code") if isinstance(detail, dict) else None
        if payload.get("op") == "debug_guard" and (
            (r.status_code == 401 and code == "NODE_REQUIRED")
            or (r.status_code == 403 and code == "NOT_SHARING")
        ):
            message = ("端侧节点凭据不匹配，请升级 DeskSerialHub 并核对 TRES 地址"
                       if r.status_code == 401 else "端侧未开启共享")
            raise GuardRejected(code, message)
        if isinstance(detail, dict) and (payload.get("op") == "debug_guard" or (code == "PORT_BUSY" and payload.get("com"))):
            _guard_error(node, payload, detail, code)
        raise DomainError(code or "SERIAL_REJECTED", f"端侧拒绝操作 (HTTP {r.status_code})")
    if (payload.get("op") == "release" and payload.get("lease_id", "").startswith("DL-")
            and data.get("released") is not True):
        raise DomainError("RELEASE_UNCONFIRMED", "端侧未确认释放")
    return data


def _ttl(lease):
    return (lease.expires_at - utcnow()).total_seconds() if lease.expires_at else 0


def invoke(session, auth, lease_id, slot, node_id, op, **args):
    debug_lease = lease_id.startswith("DL-")
    if debug_lease:
        from app.domain import debug
        lease, binding, node = debug.serial_target(session, auth, lease_id, slot, node_id)
    else:
        lease = session.get(Lease, lease_id)
        if not lease or lease.principal_id != auth.principal.id or (
                lease.credential_id is not None and lease.credential_id != auth.credential.id):
            raise DomainError("FORBIDDEN", "仅限申请本租约的凭据")
        if lease.state != LeaseState.GRANTED or _ttl(lease) <= 0:
            raise DomainError("LEASE_EXPIRED", "需要有效的已授予租约")
        rows = [(b, n) for b, n in serial_link.links(session, lease.device_id)
                if b.slot == slot and (node_id is None or b.node_id == node_id)]
        if len(rows) != 1:
            raise DomainError("SERIAL_TARGET", "未找到唯一的绑定串口，请指定 node_id 和 slot")
        binding, node = rows[0]
    control = _control(node, binding.com_name, binding.endpoint)
    if not control or (op != "stream" and op not in OPERATIONS and not (debug_lease and op == "debug_read")):
        raise DomainError("SERIAL_UNSUPPORTED", "该端口未注册 DeskSerialHub 控制能力")
    if not node_effectively_online(node) or not comres._is_online_binding(binding):
        raise DomainError("SERIAL_OFFLINE", "端侧节点或串口离线")
    if not comres_apply.is_node_pool_authorized(node.node_id, comres_apply.auth_status_by_node(session)):
        raise DomainError("FORBIDDEN", "当前节点未获授权")
    if not debug_lease and comres._is_allocated(binding):
        raise DomainError("PORT_BUSY", "该串口有独立分配")
    if op == "stream" and binding.endpoint != args.pop("endpoint"):
        raise DomainError("PORT_CHANGED", "串口地址已变化")
    if op == "stream":
        from app.domain import debug
        selected = args.pop("resource_id", None)
        if selected is not None and selected != debug._resource(node, binding)["resource_id"]:
            raise DomainError("PORT_CHANGED", "所选工位或串口已变化，请刷新列表")
    sn, cap = control
    if op == "stream" and cap.get("stream") != "qms2":
        raise DomainError("SERIAL_UNSUPPORTED", "请升级 DeskSerialHub 并重新注册")
    if op in ("modem_send", "modem_recv"):
        protocol = args.get("protocol")
        if protocol not in PROTOCOLS or protocol not in (cap.get("protocols") or []):
            raise DomainError("BAD_PROTOCOL", "不支持该 Modem 协议")
        name = args.get("name", "file.bin")
        if not name or len(name) > 180 or any(c in name for c in "/\\\r\n\0"):
            raise DomainError("BAD_FILENAME", "仅允许文件名")
    if op == "write":
        try:
            data, encoding = args.pop("data"), args.pop("encoding")
            if encoding == "hex":
                raw = bytes.fromhex(data)
            elif encoding == "base64":
                raw = base64.b64decode(data, validate=True)
            elif encoding == "text":
                raw = data.encode()
            else:
                raise ValueError
            if not 0 < len(raw) <= 65536:
                raise ValueError
            args["b64"] = base64.b64encode(raw).decode()
        except (ValueError, TypeError) as exc:
            raise DomainError("BAD_DATA", "支持 text、hex 或 base64，单次 1 至 65536 字节") from exc
    if op == "modem_send" and len(args["b64"]) > 4 * ((MAX_FILE + 2) // 3):
        raise DomainError("BAD_SIZE", "文件超过 32 MiB")
    payload = dict(args, op=op, lease_id=lease_id, ttl_s=_ttl(lease),
                   com=binding.com_name, port_sn=sn, tcp_port=binding.tcp_port)
    if op in ("close", "reopen") and args.get("force") is True:
        # Legacy nodes can close unrelated holders. Never send them force.
        status = _post(node, dict(payload, op="status", force=False))
        if status.get("force_allowed") is not True or status.get("busy_reason") != "tcp_idle":
            raise DomainError("PORT_BUSY", "未确认空闲 TCP 连接，请查询串口状态或升级端侧")
        payload["ttl_s"] = _ttl(lease)
        if payload["ttl_s"] <= 0:
            raise DomainError("LEASE_EXPIRED", "租约已过期")
    if op not in ("status", "get_params", "modem_status", "modem_download"):
        # Register the cleanup target even if the response to a successful operation is lost.
        audit.record(session, actor=auth.email, action="lease_serial", lease_id=lease_id,
                     device_id=lease.device_id, detail={"node_id": node.node_id, "slot": slot, "op": op, "force": args.get("force") is True})
        session.commit()
    return _post(node, payload, timeout=90 if op == "modem_send" else 12)


def lifecycle(session, lease, op):
    """Only notify nodes actually used, including ports detached during the lease."""
    try:
        events = session.query(AuditEvent.detail).filter_by(
            device_id=lease.device_id, lease_id=lease.lease_id, action="lease_serial")
        nodes = {d["node_id"] for (d,) in events if isinstance(d, dict) and d.get("node_id")}
        for nid in nodes:
            node = session.get(WireLogNode, nid)
            if node:
                try:
                    _post(node, {"lease_id": lease.lease_id, "op": op, "ttl_s": _ttl(lease)}, timeout=4)
                except DomainError:
                    log.warning("serial %s unreachable for %s, endpoint TTL applies", op, nid)
    except Exception:
        log.exception("serial lease cleanup unavailable")

def targets(session, auth, include_catalog=False):
    """List only selectable serial resources. No port opens, leases or node secrets."""
    from app.domain import debug

    rows = []
    authorized = comres_apply.auth_status_by_node(session)

    def add(item, state, extra=None):
        if item["kind"] != debug.SERIAL or not (item.get("endpoint") or "").startswith("tcp://"):
            return
        if "res_serial_stream" not in item.get("capabilities", {}).get("tools", []):
            return
        row = {key: item.get(key) for key in (
            "node_id", "node_name", "com", "endpoint", "resource_id", "baud"
        )} | {"state": state}
        if extra:
            row.update(extra)
        rows.append(row)

    for lease in session.query(Lease).filter_by(principal_id=auth.principal.id, state=LeaseState.GRANTED):
        if _ttl(lease) <= 0 or lease.credential_id not in (None, auth.credential.id):
            continue
        for binding, node in serial_link.links(session, lease.device_id):
            if (node and node_effectively_online(node) and comres._is_online_binding(binding)
                    and not comres._is_allocated(binding)
                    and comres_apply.is_node_pool_authorized(node.node_id, authorized)):
                add(debug._resource(node, binding), "owned")
    for lease in debug.active(session).filter_by(principal_id=auth.principal.id,
                                                credential_id=auth.credential.id, state=LeaseState.GRANTED):
        if _ttl(lease) <= 0:
            continue
        for channel in lease.resources:
            if channel["kind"] != debug.SERIAL:
                continue
            try:
                item, _ = debug.resolve(session, lease, channel["resource_id"])
            except DomainError:
                continue  # A revoked or remapped UART is no longer a choice.
            add(item, "owned")
    pool = debug.debug_binding.snapshot(session, debug._inventory(session), auth)
    for item in pool["available_resources"]:
        add(item, "available")
    # Single-UART saved devices stay selectable. Multi-resource reuse needs a full credential.
    sizes = Counter(r.get("device_id") for r in pool["bound_resources"])
    scoped = bool(getattr(auth, "qmflash_scope", False))
    for item in pool["bound_resources"]:
        did = item.get("device_id")
        if not (item.get("can_apply") and did):
            continue
        size = sizes[did]
        if size == 1:
            add(item, "available")
        elif size > 1 and not scoped:
            extra = dict(device_id=did, recommended_action=dict(tool="res_apply", device_id=did))
            powers = _saved_power_channels(session, did)
            if powers:
                extra["power_channels"] = powers
            add(item, "available", extra)
    counts = Counter(r["endpoint"] for r in rows)
    result = {"ports": sorted((r for r in rows if counts[r["endpoint"]] == 1),
                            key=lambda r: (r["node_name"] or "", r["node_id"], r["com"]))}
    if include_catalog:
        result["stations"] = _stations(session, auth, authorized, result["ports"], counts)
    return result


def _stations(session, auth, authorized, ports, counts):
    """Display-only inventory. Blocked ports never expose endpoints or grant IDs."""
    from app.domain import debug
    from app.models import WireLogPortBinding, PowerResInventory, DebugLease
    mine = {debug._owner(lease): lease for lease in session.query(DebugLease).filter(
        DebugLease.principal_id == auth.principal.id,
        DebugLease.state.in_((*LeaseState.ACTIVE, "RELEASING")))}
    stations = {}
    usable = {(p["node_id"], p["com"]) for p in ports}
    for node in session.query(WireLogNode):
        if node.status == "retired" or not comres_apply.is_node_pool_authorized(node.node_id, authorized):
            continue
        stations[node.node_id] = dict(node_id=node.node_id, node_name=node.display_name,
            online=node.status == "online" and node_effectively_online(node), blocked=[])
    relays = {(r.node_id, r.com.casefold()) for r in session.query(PowerResInventory)
              if r.registered and r.com}
    bindings = session.query(WireLogPortBinding).filter(WireLogPortBinding.node_id.in_(stations.keys()))
    seen = set(usable)
    for b in bindings.order_by(WireLogPortBinding.id.desc()):
        station = stations[b.node_id]
        key = b.node_id, b.com_name
        if not b.com_name or key in seen or b.health_state == "superseded":
            continue
        seen.add(key)
        owned = mine.get(b.allocated_by)
        if owned and owned.state == "RELEASING":
            reason = "我的租约释放中，等待端侧确认"
        elif owned and owned.state == LeaseState.GRANTED and owned.credential_id != auth.credential.id:
            reason = "本账号其他凭据持有，请切换到申请时的凭据"
        elif not station["online"]:
            reason = "工位离线"
        elif (b.node_id, b.com_name.casefold()) in relays:
            reason = "电源控制口"
        elif not comres._is_online_binding(b) or b.detached_by_node or b.health_state == "no_listen":
            reason = "未共享或串口离线"
        elif b.reach_ok is False or (b.link_state or "").lower() in ("down", "failed", "offline", "error"):
            reason = "端口不可达"
        elif comres._is_allocated(b):
            reason = "已分配，请核对租约"
        elif comres._is_bound(b):
            reason = "已绑定，请先申请对应设备"
        elif counts[b.endpoint] > 1:
            reason = "TCP 地址冲突"
        elif "res_serial_stream" not in capabilities(session.get(WireLogNode, b.node_id),
                                                      b.com_name, b.endpoint).get("tools", []):
            reason = "端侧未提供高速直连"
        elif debug.debug_binding.serial_bound(session, b):
            reason = _virtual_bound_reason(session, auth, b)
        else:
            reason = "当前不可申请，请核对共享和租约"
        station["blocked"].append({"com": b.com_name, "reason": reason})
    return list(stations.values())


def _saved_power_channels(session, device_id):
    """Safe PowerCom fields from the saved profile. Purpose comes from stored role/label."""
    from app.domain import debug
    from app.models import DebugDevice

    profile = session.get(DebugDevice, device_id)
    if not profile:
        return []
    fields = ("resource_id", "node_id", "power_dev", "channel", "role", "label")
    return [{key: row.get(key) for key in fields}
            for row in profile.resources if row.get("kind") == debug.POWER]


def _virtual_bound_reason(session, auth, binding):
    """Non-leaking catalog reason for a UART saved on a virtual device."""
    from app.domain import debug, debug_binding
    from app.models import DebugDevice, DebugResourceBinding

    row = session.get(DebugResourceBinding, debug_binding.key(dict(
        node_id=binding.node_id, kind=debug.SERIAL, key=binding.com_name)))
    profile = session.get(DebugDevice, row.device_id) if row else None
    if (profile and profile.principal_id == auth.principal.id and len(profile.resources) > 1
            and getattr(auth, "qmflash_scope", False)):
        return "多资源设备需完整凭据整组申请"
    return "已绑定，请先申请对应设备"


def stream(session, auth, endpoint, resource_id=None):
    """Resolve only within active leases. invoke rechecks the exact credential and live binding."""
    from app.domain import debug

    matches = []
    for lease in session.query(Lease).filter_by(principal_id=auth.principal.id, state=LeaseState.GRANTED):
        if lease.credential_id is not None and lease.credential_id != auth.credential.id:
            continue
        for binding, node in serial_link.links(session, lease.device_id):
            if binding.endpoint == endpoint:
                matches.append((lease.lease_id, binding.slot, binding.node_id))
    for lease in debug.mine(session, auth):
        for channel in lease["serial_channels"]:
            if channel.get("endpoint") == endpoint:
                matches.append((lease["lease_id"], channel["slot"], channel["node_id"]))
    if not endpoint.startswith("tcp://") or len(matches) != 1:
        raise DomainError("SERIAL_TARGET", "地址必须唯一匹配当前凭据持有的串口租约")
    return invoke(session, auth, *matches[0], "stream", endpoint=endpoint, resource_id=resource_id)
