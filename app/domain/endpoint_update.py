"""Serialize endpoint restart admission with device and channel allocation."""
from datetime import timedelta

from sqlalchemy import update

from app.constants import LeaseState
from app.models import (
    DeviceSerialPort, EndpointUpdateWindow, PortIdentity, FlashJob, Lease, PowerResBinding,
    PowerResInventory, PowerResLease,
    WireLogNode, WireLogPortBinding,
)
from app.utils import utcnow
from app.domain.serial_ownership import matching_endpoints

WINDOW_SECONDS = 180


def _locked_window(session, node_id):
    # Keep the node lock until the caller commits. SQLite ignores FOR UPDATE.
    if session.get_bind().dialect.name == "sqlite":
        session.execute(update(WireLogNode).where(WireLogNode.node_id == node_id)
                        .values(node_id=node_id).execution_options(synchronize_session=False))
    else:
        session.query(WireLogNode.node_id).filter_by(node_id=node_id).with_for_update().one()
    return (session.query(EndpointUpdateWindow).filter_by(node_id=node_id)
            .populate_existing().with_for_update().one_or_none())


def require_available(session, node_id):
    from app.domain.catalog import DomainError

    window = _locked_window(session, node_id)
    if window and window.expires_at > utcnow():
        raise DomainError("ENDPOINT_UPDATING", "串口节点正在更新，请稍后重试")


def require_device_available(session, device_id):
    serial = session.query(WireLogPortBinding.node_id).filter_by(bound_device_id=device_id)
    power = session.query(PowerResBinding.node_id).filter_by(device_id=device_id)
    # Older manually configured serial ports only store a TCP address.
    endpoints = session.query(DeviceSerialPort.endpoint).filter_by(device_id=device_id).filter(
        DeviceSerialPort.endpoint.isnot(None), DeviceSerialPort.endpoint != "")
    endpoints = [ep for ep, in endpoints]
    manual = [session.query(model.node_id).filter(matching_endpoints(session, model.endpoint, endpoints))
              for model in (WireLogPortBinding, PowerResInventory)]
    from app.domain.network_identity import observed_nodes
    nodes = {n for n, in serial.union(power, *manual).all()}
    for node_id in sorted(nodes | observed_nodes(session, device_id)):
        require_available(session, node_id)
        from app.domain.catalog import DomainError
        from app.domain.network_identity import observed_devices
        probing = (session.query(WireLogPortBinding).join(PortIdentity,
                (WireLogPortBinding.node_id == PortIdentity.node_id) &
                (WireLogPortBinding.com_name == PortIdentity.com))
                .filter(PortIdentity.node_id == node_id, PortIdentity.expires_at > utcnow()))
        if (probing.filter(matching_endpoints(session, WireLogPortBinding.endpoint, endpoints)).first()
                or any(device_id in observed_devices(session, b) for b in probing)):
            raise DomainError("ENDPOINT_UPDATING", "串口正在探测，请稍后重试")


def reserve(session, node_id):
    from app.domain.comres import _is_allocated

    window = _locked_window(session, node_id)
    now = utcnow()
    if window and window.expires_at > now:
        return False
    if session.query(PortIdentity).filter(PortIdentity.node_id == node_id, PortIdentity.expires_at > now).first():
        return False
    ports = (session.query(WireLogPortBinding).filter_by(node_id=node_id)
             .populate_existing().with_for_update().all())
    if any(_is_allocated(port, now) for port in ports):
        return False
    if (session.query(PowerResLease).filter_by(node_id=node_id, state="active")
            .filter(PowerResLease.expire_at > now).with_for_update().first()):
        return False
    from app.domain.network_identity import observed_devices
    devices = set()
    for port in ports:
        devices.update(observed_devices(session, port))
    devices.update(d for d, in session.query(PowerResBinding.device_id)
                   .filter_by(node_id=node_id).with_for_update().all())
    endpoints = {p.endpoint for p in ports if p.endpoint}
    endpoints.update(ep for ep, in session.query(PowerResInventory.endpoint)
                     .filter_by(node_id=node_id).with_for_update().all() if ep)
    if endpoints:
        devices.update(d for d, in session.query(DeviceSerialPort.device_id)
                       .filter(matching_endpoints(session, DeviceSerialPort.endpoint, endpoints)).with_for_update().all())
    if devices:
        if (session.query(Lease).filter(Lease.device_id.in_(devices),
                Lease.state.in_(LeaseState.ACTIVE)).with_for_update().first()):
            return False
        if (session.query(FlashJob).filter(FlashJob.device_id.in_(devices),
                FlashJob.status.in_(("QUEUED", "RUNNING", "WAITING_AGENT")))
                .with_for_update().first()):
            return False
    if window is None:
        window = EndpointUpdateWindow(node_id=node_id)
        session.add(window)
    window.expires_at = utcnow() + timedelta(seconds=WINDOW_SECONDS)
    return True
