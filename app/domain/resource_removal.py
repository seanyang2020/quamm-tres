"""管理端清理失效资源。按节点 ID 隔离，同步、占用检查和删除共用事务。"""
from app import serial_tcp
from app.domain.serial_ownership import serialized
from app.domain import audit, comres, network_identity, node_res, powerreboot, powerres, serial
from app.domain.catalog import DomainError
from app.models import (DebugResourceBinding, DeviceSerialPort, PortIdentity, PowerResBinding,
                        PowerResChangeLog, PowerResInventory, PowerResLease, PowerResNodeCap,
                        RemovedPowerDevice, WireLogPortBinding)
from app.utils import utcnow


def busy(reason):
    raise DomainError("RESOURCE_BUSY", reason)


def guard(session, node_id, power_dev=None):
    """调用方已持有节点同步锁。返回可清理的绑定及其受管电源端口。"""
    now = utcnow()
    leases = session.query(PowerResLease).filter_by(node_id=node_id, state="active")
    bindings = session.query(PowerResBinding).filter_by(node_id=node_id)
    inventory = session.query(PowerResInventory).filter_by(node_id=node_id)
    if power_dev is not None:
        leases = leases.filter_by(power_dev=power_dev)
        bindings = bindings.filter_by(power_dev=power_dev)
        inventory = inventory.filter_by(power_dev=power_dev)
    if leases.filter(PowerResLease.expire_at > now).first():
        busy("仍有电源租约，请先释放")
    reboot = powerreboot.status()
    if reboot.get("running") and reboot.get("node_id") == node_id:
        busy("节点正在执行上下电任务")
    for row in session.query(DebugResourceBinding).filter_by(node_id=node_id):
        if power_dev is None or (row.resource_kind == node_res.KIND_POWERCOM and
                node_res.parse_powercom_key(row.resource_identity["key"])[0].casefold() == power_dev.casefold()):
            busy(f"资源绑定在虚拟设备 {row.device_id}，请先修改接线")
    bindings = bindings.all()
    ids = {b.device_id for b in bindings}
    for b in [*inventory.all(), *bindings]:
        if serial_tcp.holder_of(f"powerres:{node_id}:{b.power_dev}:{b.channel}"):
            busy("电源通道正在使用")
    if power_dev is None:
        for b in session.query(WireLogPortBinding).filter_by(node_id=node_id):
            if comres._is_allocated(b) or (b.endpoint and serial_tcp.holder_of(
                    serial._dict_hold_key({"endpoint": b.endpoint, "slot": b.slot}))):
                busy("串口正在使用")
            if b.bound_device_id:
                ids.add(b.bound_device_id)
        if session.query(PortIdentity).filter_by(node_id=node_id).filter(PortIdentity.expires_at > now).first():
            busy("串口探测进行中")
    if ids.intersection(network_identity.active_ids(session)):
        busy("关联设备在租或正在刷机")
    ports = []
    for b in bindings:
        port = session.query(DeviceSerialPort).filter_by(device_id=b.device_id, slot=b.slot).first()
        if not port or (port.role or "").strip().lower() != "power":
            continue
        # A disabled history row may share its slot with a different live channel.
        if session.query(PowerResBinding).filter_by(
                device_id=b.device_id, slot=b.slot, enabled=True).filter(
                PowerResBinding.id != b.id).first():
            continue
        if serial_tcp.holder_of(serial._hold_key(port)):
            busy("关联电源端口正在使用")
        ports.append(port)
    return bindings, ports


@serialized
def remove_absent(session, node_id, power_dev, expected, actor):
    powerres._require_node(session, node_id)
    powerres._lock_sync_cap(session, node_id)
    rows = session.query(PowerResInventory).filter_by(node_id=node_id, power_dev=power_dev).order_by(
        PowerResInventory.channel).populate_existing().all()
    if not rows:
        raise DomainError("POWERRES_NOT_FOUND", "插线板已移除，请刷新")
    if any(r.device_state != "absent" for r in rows):
        busy("只允许删除全部通道明确缺失的插线板，请刷新后核实")
    bindings, ports = guard(session, node_id, power_dev)
    bound = {b.channel: b.device_id for b in bindings}
    snapshot = [dict(channel=r.channel, com=r.com, endpoint=r.endpoint,
                     device_id=bound.get(r.channel)) for r in rows]
    if expected != snapshot or set(bound).difference(r.channel for r in rows):
        busy("通道或绑定已变化，请刷新后重新确认")
    for port in ports:
        port.enabled = False
    for b in bindings:
        session.delete(b)
        powerres.record_change_event(session, node_id, power_dev, b.channel, "binding", "delete")
    for r in rows:
        session.delete(r)
        powerres.record_change_event(session, node_id, power_dev, r.channel, "remove")
    session.merge(RemovedPowerDevice(node_id=node_id, power_dev=power_dev, removed_at=utcnow()))
    audit.record(session, actor, "power_device_removed", detail={
        "node_id": node_id, "power_dev": power_dev, "channels": snapshot})
    session.commit()
    return {"deleted": len(rows), "unbound": len(bindings)}


@serialized
def clean_node(session, node_id, actor):
    powerres._lock_sync_cap(session, node_id)
    bindings, ports = guard(session, node_id)
    for port in ports:
        port.enabled = False
    for lease in session.query(PowerResLease).filter_by(node_id=node_id):
        audit.record(session, actor or "system", "power_lease_archived", lease_id=lease.lease_id,
                     detail={col.name: str(getattr(lease, col.name)) for col in lease.__table__.columns})
    counts = {}
    for model in (PowerResLease, PowerResChangeLog, PowerResNodeCap, PortIdentity, RemovedPowerDevice):
        counts[model.__tablename__] = session.query(model).filter_by(node_id=node_id).delete(
            synchronize_session=False)
    audit.record(session, actor or "system", "endpoint_removed", detail={
        "node_id": node_id, "cleared": counts,
        "power_bindings": [[b.power_dev, b.channel, b.device_id] for b in bindings]})
    return counts
