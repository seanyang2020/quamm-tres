"""人工串口接线。实测指纹、资产资料和操作证据独立保存。"""
import json

from sqlalchemy import update

from app import serial_tcp
from app.domain import debug_binding, network_identity as net, node_res, serial
from app.domain.catalog import DomainError
from app.domain.identity import board_sn, is_usable_mac, mac_match_key
from app.models import (DebugResourceBinding, Device, DeviceMacAlias, DeviceSerialPort,
                        PortIdentity, WireLogNode, WireLogPortBinding as Port)
from app.utils import utcnow


def matches(session, mac, sn):
    key = mac_match_key(mac) if is_usable_mac(mac) else None
    sn = board_sn(sn)
    alias = session.get(DeviceMacAlias, key) if key else None
    if not (key or sn):
        return []
    return [d for d in session.query(Device).filter(Device.status.notin_(net.INACTIVE))
            if (key and key == mac_match_key(d.mac)) or (alias and alias.device_id == d.device_id)
            or (sn and sn == d.sn)]


def inspect_port(session, b, target, active):
    from app.domain import comres
    rec = session.get(PortIdentity, (b.node_id, b.com_name)) if b.com_name else None
    obs = json.loads(rec.observed or "{}") if rec else {}
    ident = obs.get("identity") if isinstance(obs.get("identity"), dict) else {}
    mac, sn = ident.get("mac") or b.shell_mac, board_sn(ident.get("sn"))
    old = session.get(Device, b.bound_device_id) if b.bound_device_id else None
    hits = matches(session, mac, sn)
    reason = "未匹配，请核实接线"
    if len(hits) > 1:
        reason = "身份冲突，命中多个设备"
    elif hits:
        reason = "匹配 " + hits[0].device_id
    mismatch = bool((sn and board_sn(target.sn) and sn != target.sn)
            or (is_usable_mac(mac) and is_usable_mac(target.mac)
                and mac_match_key(mac) != mac_match_key(target.mac)))
    if mismatch:
        reason += "，实测身份与目标不一致"
    key = debug_binding.key(dict(node_id=b.node_id, kind=node_res.KIND_TCP_COM,
                                 key=b.com_name or f"slot{b.slot}"))
    busy = bool(comres._is_allocated(b) or b.bound_device_id in active or target.device_id in active
                or (rec and rec.expires_at and rec.expires_at > utcnow())
                or session.get(DebugResourceBinding, key)
                or (b.endpoint and (serial_tcp.holder_of(serial._dict_hold_key(
                    {"endpoint": b.endpoint, "slot": b.slot})) or session.query(DeviceSerialPort)
                    .filter_by(endpoint=b.endpoint).filter(DeviceSerialPort.device_id != target.device_id).first())))
    node = session.get(WireLogNode, b.node_id)
    if rec and rec.reason == "manual_detach":
        reason += "，人工解绑，暂停自动匹配"
    return dict(node_id=b.node_id, node_name=node.display_name, slot=b.slot, com_name=b.com_name,
                endpoint=b.endpoint, bound_device_id=b.bound_device_id, bound_name=old.display_name if old else None,
                mac=mac, sn=sn, reason=reason, busy=busy,
                conflict=mismatch or len(hits) > 1 or bool(hits and target not in hits),
                detached=bool(rec and rec.reason == "manual_detach"), usb=rec.usb if rec else None)


def options(session, device_id):
    target = session.get(Device, device_id)
    if not target:
        raise DomainError("WL_DEVICE_NOT_FOUND", "设备不存在")
    active = net.active_ids(session)
    return {"items": [inspect_port(session, b, target, active) for b in session.query(Port)
                      if b.com_name and not node_res.is_tcp_com_detached(b)]}


def guard(session, b, device_id, expected, confirm, unbind):
    if session.get_bind().dialect.name == "sqlite":
        session.execute(update(Port).where(Port.id == b.id).values(slot=Port.slot))
    session.refresh(b, with_for_update=True)
    node_res.ensure_tcp_com_accessible(b)
    old = b.bound_device_id
    target = net.lock_idle(session, {device_id, old} - {None})[device_id]
    info = inspect_port(session, b, target, net.active_ids(session))
    if info["busy"]:
        raise DomainError("WL_PORT_CONFLICT", "串口正在使用或已有固定资源绑定")
    if expected is not None and (expected.get("expected_device_id", "") != old
                                 or (expected.get("expected_usb") or None) != (info["usb"] or None)
                                 or expected.get("expected_com", b.com_name) != b.com_name):
        raise DomainError("WL_PORT_CONFLICT", "接线或归属已变化，请刷新核实")
    if unbind and old != device_id:
        raise DomainError("WL_PORT_CONFLICT", "只能解除当前设备的串口")
    if confirm is not True and (expected is not None or unbind or (old and old != device_id)
                                or info["conflict"]):
        raise DomainError("WL_PORT_CONFLICT", f"原设备 {old}，{info['reason']}。核实后请显式确认")
    rec = session.get(PortIdentity, (b.node_id, b.com_name)) if b.com_name else None
    if not rec and b.com_name:
        rec = PortIdentity(node_id=b.node_id, com=b.com_name)
        session.add(rec)
    if rec and rec.correction:
        info["previous_correction"] = json.loads(rec.correction)
        rec.correction = rec.device_id = rec.reason = None
    if rec:
        rec.reason = "manual_detach" if unbind else "manual_binding"
    return info
