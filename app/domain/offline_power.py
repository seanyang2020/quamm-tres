"""Batch snapshot for offline admission. Rebuilt under locks at grant time."""
from collections import defaultdict

from app import serial_tcp
from app.domain.serial_ownership import endpoint_match
from app.domain import device_acl, device_review, network_identity, powerres, serial, comres
from app.domain.comres_prune import node_effectively_online
from app.models import (PowerResLease, DeviceSerialPort, EndpointUpdateWindow, PowerResBinding, PowerResInventory,
                        QueueEntry, SerialAction, WireLogNode, WireLogPortBinding, PortIdentity)
from app.utils import utcnow


def snapshot(session, devices, *, auth=None, email=None, agent=None, lost=(), discovery=True):
    selected = {d.device_id: d for d in devices}
    channels = defaultdict(dict)
    bindings = session.query(PowerResBinding).filter(PowerResBinding.device_id.in_(selected)).all()
    controlled = {p.device_id for p in bindings if p.enabled}
    if not controlled:
        return controlled, channels
    if auth:
        from app.domain.leasing import count_active_leases
        if not auth.is_admin and count_active_leases(session, auth.principal.id) >= auth.principal.quota:
            return controlled, channels
        email = auth.principal.email
        agent = agent or getattr(auth.credential, "agent_label", None)
    from app.domain import flash
    from app.models import ProductType
    products = {p.type_code: p for p in session.query(ProductType).filter(
        ProductType.type_code.in_({d.model_class for d in devices if d.model_class}))}
    busy = network_identity.active_ids(session)
    for d in devices:
        product = products.get(d.model_class)
        if discovery and product and flash.evaluate_version(d.firmware_version, product.required_major,
                                              product.required_minor, product.required_patch)["state"] in (
                "INCOMPATIBLE", "UPGRADE_REQUIRED"):
            busy.add(d.device_id)
    busy.update(q for q, in session.query(QueueEntry.target_code).filter(
        QueueEntry.target_type == "device", QueueEntry.state.in_(("QUEUED", "OFFERED"))))
    updating = _updating_nodes(session)
    probing = {(n, c) for n, c in session.query(PortIdentity.node_id, PortIdentity.com).filter(
        PortIdentity.expires_at > utcnow())}
    for b in session.query(WireLogPortBinding).filter(WireLogPortBinding.bound_device_id.in_(controlled)):
        if (b.node_id in updating or (b.node_id, b.com_name) in probing or comres._is_allocated(b)
                or serial_tcp.holder_of(serial._dict_hold_key(dict(endpoint=b.endpoint, slot=b.slot)))):
            busy.add(b.bound_device_id)
    eligible = {
        d.device_id for d in devices
        if d.device_id in controlled and d.device_id not in busy and not d.locked
        and not device_review.pending(d)
        and (d.status == "offline" or d.status == "available" and d.device_id in lost)
        and device_acl.can_use_device(session, d, email, agent, bool(auth and auth.is_admin))
    }
    return controlled, power_slots(session, [p for p in bindings if p.device_id in eligible], updating)


def _updating_nodes(session):
    return {n for n, in session.query(EndpointUpdateWindow.node_id).filter(
        EndpointUpdateWindow.expires_at > utcnow())}


def power_slots(session, bindings, updating=None, *, channel_only=False):
    """申请前和已授予租约共用通道检查，不根据设备能力卡的颜色筛选。"""
    channels = defaultdict(dict)
    controlled = {p.device_id for p in bindings}
    if not controlled:
        return channels
    if updating is None:
        updating = _updating_nodes(session)
    ports = {(p.device_id, p.slot): p for p in session.query(DeviceSerialPort).filter(
        DeviceSerialPort.device_id.in_(controlled))}
    # 卡片只看本通道，租用仍要求整机串口空闲。
    held = {key for key, port in ports.items() if serial_tcp.holder_of(serial._hold_key(port))}
    busy = set() if channel_only else {did for did, _ in held}
    by_id = {p.id: p for p in ports.values()}
    actions = set()
    for action in session.query(SerialAction).filter_by(action_key="power_on", enabled=True).filter(
            SerialAction.port_id.in_(list(by_id))):
        try:
            port = by_id[action.port_id]
            serial_tcp.parse_endpoint(port.endpoint)
            steps = serial_tcp.normalize_steps(action.steps)
            if not all(serial_tcp.encode_data(step["data"], step["encoding"] or port.encoding_default or "hex")
                       for step in steps):
                continue
        except (serial_tcp.SerialError, ValueError, TypeError):
            continue
        actions.add(action.port_id)
    from app.domain import powerreboot
    reboot = powerreboot.status()
    if reboot.get("running"):
        updating.add(reboot.get("node_id"))
    node_ids = {p.node_id for p in bindings}
    nodes = {n.node_id for n in session.query(WireLogNode).filter(WireLogNode.node_id.in_(node_ids))
             if node_effectively_online(n)}
    inventory = {(i.node_id, i.power_dev, i.channel): i for i in session.query(PowerResInventory).filter(
        PowerResInventory.node_id.in_(nodes))}
    leased = {(l.node_id, l.power_dev, l.channel) for l in session.query(PowerResLease).filter(
        PowerResLease.node_id.in_(nodes), PowerResLease.state == "active", PowerResLease.expire_at > utcnow())}
    disabled = {(p.device_id, p.slot) for p in bindings if not p.enabled}
    for p in bindings:
        key = (p.device_id, p.slot)
        port = ports.get(key)
        inv = inventory.get((p.node_id, p.power_dev, p.channel))
        health = powerres.power_on_health(inv)
        if (not p.enabled or key in disabled or key in held or p.device_id in busy
                or (p.node_id, p.power_dev, p.channel) in leased
                or p.node_id not in nodes or p.node_id in updating or health is None
                or not port or not port.enabled or port.role != "power"
                or port.id not in actions or port.transport != "tcp" or not p.endpoint
                or not endpoint_match(port.endpoint, p.endpoint) or not endpoint_match(inv.endpoint, p.endpoint)
                or port.channel != f"ch{p.channel}"
                or serial_tcp.holder_of(f"powerres:{p.node_id}:{p.power_dev}:{p.channel}")):
            continue
        channels[p.device_id][p.slot] = health
    return channels
