"""Batch snapshot for offline admission. Rebuilt under locks at grant time."""
from collections import defaultdict

from app import serial_tcp
from app.domain import device_acl, device_review, network_identity, powerres, serial, comres
from app.domain.comres_prune import node_effectively_online
from app.models import (DeviceSerialPort, EndpointUpdateWindow, PowerResBinding, PowerResInventory,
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
    updating = {n for n, in session.query(EndpointUpdateWindow.node_id).filter(
        EndpointUpdateWindow.expires_at > utcnow())}
    probing = {(n, c) for n, c in session.query(PortIdentity.node_id, PortIdentity.com).filter(
        PortIdentity.expires_at > utcnow())}
    for b in session.query(WireLogPortBinding).filter(WireLogPortBinding.bound_device_id.in_(controlled)):
        if (b.node_id in updating or (b.node_id, b.com_name) in probing or comres._is_allocated(b)
                or serial_tcp.holder_of(serial._dict_hold_key(dict(endpoint=b.endpoint, slot=b.slot)))):
            busy.add(b.bound_device_id)
    ports = {(p.device_id, p.slot): p for p in session.query(DeviceSerialPort).filter(
        DeviceSerialPort.device_id.in_(controlled))}
    busy.update(p.device_id for p in ports.values() if serial_tcp.holder_of(serial._hold_key(p)))
    actions = set()
    for action in session.query(SerialAction).filter_by(action_key="power_on", enabled=True).filter(
            SerialAction.port_id.in_([p.id for p in ports.values()])):
        try:
            serial_tcp.normalize_steps(action.steps)
        except (serial_tcp.SerialError, ValueError, TypeError):
            continue
        actions.add(action.port_id)
    from app.domain import powerreboot
    reboot = powerreboot.status()
    if reboot.get("running"):
        updating.add(reboot.get("node_id"))
    nodes = {n.node_id for n in session.query(WireLogNode) if node_effectively_online(n)}
    inventory = {(i.node_id, i.power_dev, i.channel): i for i in session.query(PowerResInventory)}
    disabled = {(p.device_id, p.slot) for p in bindings if not p.enabled}
    for p in bindings:
        d = selected[p.device_id]
        key = (p.device_id, p.slot)
        port = ports.get(key)
        inv = inventory.get((p.node_id, p.power_dev, p.channel))
        health = powerres.channel_health(inv)
        if (not p.enabled or key in disabled or p.device_id in busy or d.locked or device_review.pending(d)
                or not (d.status == "offline" or d.status == "available" and d.device_id in lost)
                or not device_acl.can_use_device(session, d, email, agent, bool(auth and auth.is_admin))
                or p.node_id not in nodes or p.node_id in updating or health not in ("ok", "stale_unknown")
                or inv.detached_by_node or not port or not port.enabled or port.role != "power"
                or port.id not in actions or port.transport != "tcp" or not p.endpoint
                or port.endpoint != p.endpoint or inv.endpoint != p.endpoint or port.channel != f"ch{p.channel}"
                or serial_tcp.holder_of(f"powerres:{p.node_id}:{p.power_dev}:{p.channel}")):
            continue
        channels[d.device_id][p.slot] = health
    return controlled, channels
