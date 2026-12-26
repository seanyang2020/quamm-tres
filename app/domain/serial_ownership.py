"""Shared transaction boundary for physical and virtual wiring mutations."""
from functools import wraps

from sqlalchemy import text, update
from app.serial_tcp import canonical_endpoint
from app.models import (DebugResourceBinding, DeviceSerialPort, PortIdentity, SerialAction,
                        WireLogNode, WireLogPortBinding as Port)

MAX_SERIAL_PORTS = 3
MAX_DEBUG_RESOURCES = 19


def normalize(value):
    return "".join((value or "").split()).upper()


def port_name(value):
    # Linux tty names are case-sensitive. Only canonicalize Windows COM names on disk.
    key = normalize(value)
    return key if key.startswith("COM") and key[3:].isdigit() else value.strip()


def lock(session):
    # Take this before profile/node locks, including when there is no port yet.
    # PostgreSQL transaction locks are automatically released on rollback.
    with session.no_autoflush:
        if session.get_bind().dialect.name == "sqlite":
            session.execute(update(WireLogNode).where(WireLogNode.node_id == "")
                            .values(node_id=WireLogNode.node_id).execution_options(synchronize_session=False))
        else:
            session.execute(text("SELECT pg_advisory_xact_lock(1279, 1)"))


def serialized(fn):
    @wraps(fn)
    def run(session, *args, **kwargs):
        lock(session)
        session.flush()
        for obj in list(session.identity_map.values()):
            if isinstance(obj, (Port, PortIdentity, DebugResourceBinding)):
                session.expire(obj)
        return fn(session, *args, **kwargs)
    return run


def guard_holders(fn):
    """Serialize in-process holder admission with the final idle check and commit."""
    @wraps(fn)
    def run(session, *args, **kwargs):
        from app import serial_tcp
        lock(session)
        with serial_tcp.holder_guard():
            return fn(session, *args, **kwargs)
    return run


def lock_nodes(session, nodes):
    lock(session)
    for model, order in ((WireLogNode, WireLogNode.node_id), (Port, Port.slot)):
        session.query(model).filter(model.node_id.in_(nodes)).order_by(
            model.node_id, order).with_for_update().populate_existing().all()


def guard_name(session, port, name):
    """Joining slot and COM aliases must never join two existing owners."""
    from app.domain.catalog import DomainError
    if not name or normalize(name) == normalize(port.com_name):
        return
    current = virtual(session, port)
    incoming = [v for v in session.query(DebugResourceBinding).filter_by(
        node_id=port.node_id, resource_kind="tcp-com")
        if normalize(v.resource_identity["key"]) == normalize(name)]
    if (incoming and (current or port.bound_device_id)) or (current and port.com_name):
        raise DomainError("WL_PORT_CONFLICT", "COM 与原串口归属冲突，请核实接线")


def touch_virtual(session, row):
    # An unbound → virtual → unbound cycle must invalidate old confirmations.
    if row["kind"] == "tcp-com":
        for port in session.query(Port).filter_by(node_id=row["node_id"]):
            if normalize(row["key"]) in aliases(port):
                port.ownership_version = (port.ownership_version or 0) + 1


def port_owner(session, b):
    from app.domain.debug_binding import ids
    bindings = virtual(session, b)
    owners = [did for v in bindings for did in ids(v)]
    physical = [p.bound_device_id for p in [b, *peers(session, b)] if p.bound_device_id]
    conflicts = physical + owners if len(physical + owners) > 1 or physical and not b.bound_device_id else []
    kind = "conflict" if conflicts else "physical" if physical else "virtual" if owners else "none"
    return kind, b.bound_device_id or next(iter(owners), None), conflicts, bindings


def aliases(b):
    return {normalize(b.com_name), f"SLOT{b.slot}"} - {""}


def virtual(session, b):
    return [v for v in session.query(DebugResourceBinding).filter_by(
        node_id=b.node_id, resource_kind="tcp-com")
        if normalize(v.resource_identity["key"]) in aliases(b)]


def peers(session, b):
    return [p for p in session.query(Port).filter_by(node_id=b.node_id)
            if p.id != b.id and aliases(p) & aliases(b)]


def resources(session, did):
    return session.query(Port).filter_by(bound_device_id=did, detached_by_node=False).order_by(Port.id).all()


def full(session, b, did):
    session.flush()
    return len([p for p in resources(session, did) if p.id != b.id]) >= MAX_SERIAL_PORTS


def protected(session, b):
    from app.domain.comres import _automatic_relation
    rec = session.get(PortIdentity, (b.node_id, b.com_name)) if b.com_name else None
    return bool((rec and rec.reason in ("manual_binding", "manual_detach")) or b.manual_state or b.detached_by_node or
            (b.bound_device_id and not _automatic_relation(b)) or virtual(session, b)
            or any(p.bound_device_id or virtual(session, p) for p in peers(session, b)))


def require_free(session, b, did):
    from app.domain.catalog import DomainError
    from app.domain import comres, network_identity
    from app import serial_tcp
    from app.domain import serial
    holder = serial_tcp.holder_of(serial._dict_hold_key(dict(endpoint=b.endpoint, slot=b.slot)))
    if holder or comres._is_allocated(b) or protected(session, b) or full(session, b, did):
        raise DomainError("WL_PORT_CONFLICT", "串口已保留、收回或目标已满三路")
    network_identity.lock_idle(session, {b.bound_device_id, did} - {None})


def endpoint_match(left, right):
    return bool(left and right and canonical_endpoint(left) == canonical_endpoint(right))


def matching_endpoints(session, column, targets):
    # Parse historical spellings with the connection parser on both dialects.
    keys = {canonical_endpoint(ep) for ep in targets if ep}
    if not keys:
        return column.in_([])
    values = session.query(column).filter(column.isnot(None)).distinct()
    return column.in_([ep for ep, in values if canonical_endpoint(ep) in keys])


def configurations(session, b, did):
    if not b.endpoint:
        return []
    return session.query(DeviceSerialPort).filter(
        DeviceSerialPort.transport == "tcp",
        matching_endpoints(session, DeviceSerialPort.endpoint, [b.endpoint]),
        DeviceSerialPort.device_id != did).populate_existing().all()


def disposable(session, b, port):
    return (port.wirelog_binding_id == b.id and port.role != "power"
            and not session.query(SerialAction.id).filter_by(port_id=port.id).first())


def cleanup(session, b):
    if not b.bound_device_id:
        return
    ports = session.query(DeviceSerialPort).filter_by(
        device_id=b.bound_device_id, transport="tcp", wirelog_binding_id=b.id)
    for p in ports:
        if disposable(session, b, p):
            session.delete(p)
        else:
            quarantine(p)


def quarantine(port):
    port.enabled = False
    port.health_state = "conflict"
    port.health_error = "configuration_conflict：串口归属已变化，请核实接线后重新配置"


def derive_log(session, b, did):
    # Only a new, unambiguous log slot is managed by WireLog. Never adopt
    # a pre-existing manual configuration based on an endpoint coincidence.
    if not did or not b.endpoint or not 1 <= b.slot <= 16:
        return
    from app.models import PowerResBinding
    if session.query(PowerResBinding.id).filter_by(device_id=did, slot=b.slot).first():
        return
    ports = session.query(DeviceSerialPort).filter_by(device_id=did)
    if any(p.slot == b.slot or endpoint_match(p.endpoint, b.endpoint) for p in ports):
        return
    from app.utils import utcnow
    session.add(DeviceSerialPort(device_id=did, slot=b.slot, role="log", transport="tcp",
                                 endpoint=b.endpoint, baudrate=b.baud or 115200,
                                 wirelog_binding_id=b.id, created_at=utcnow()))


def detach_virtual(session, profile, binding):
    from app.domain import debug_binding
    from app.domain.catalog import DomainError
    rows = [r for r in profile.resources if debug_binding.key(r) != binding.resource_key]
    if not rows or len(rows) != len(profile.resources) - 1:
        raise DomainError("WL_PORT_CONFLICT", "虚拟资源配置不一致")
    profile.resources = rows
    # Remove exactly this mapping. Never sweep unrelated conflicts or historical leases.
    session.delete(binding)
    session.flush()


def mark(session, b, did):
    if did != b.bound_device_id:
        cleanup(session, b)
        session.flush()
        for port in configurations(session, b, did):
            quarantine(port)
        derive_log(session, b, did)
    b.manual_state = "manual_binding" if did else "manual_detach"
    b.auto_device_id = None
    b.bound_device_id = did
    if (b.allocated_by or "").startswith("auto:"):
        b.allocated_by = b.allocated_at = b.allocated_expire = None
    if b.com_name:
        rec = session.get(PortIdentity, (b.node_id, b.com_name))
        if not rec:
            rec = PortIdentity(node_id=b.node_id, com=b.com_name)
            session.add(rec)
        rec.correction = rec.device_id = None
        rec.reason = b.manual_state
