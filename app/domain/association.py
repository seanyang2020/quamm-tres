"""人工串口接线。实测指纹、资产资料和操作证据独立保存。"""
import hashlib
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
    return _matches(session, {key} if key else set(), board_sn(sn))


def _matches(session, keys, sn):
    if not (keys or sn):
        return []
    owners = {did for did, in session.query(DeviceMacAlias.device_id)
              .filter(DeviceMacAlias.mac_key.in_(keys))} if keys else set()
    return [d for d in session.query(Device).filter(Device.status.notin_(net.INACTIVE))
            if mac_match_key(d.mac) in keys or d.device_id in owners or (sn and sn == d.sn)]


def inspect_port(session, b, target, active):
    from app.domain import comres
    rec = session.get(PortIdentity, (b.node_id, b.com_name)) if b.com_name else None
    obs = json.loads(rec.observed or "{}") if rec else {}
    ident = obs.get("identity") if isinstance(obs.get("identity"), dict) else {}
    mac, sn = ident.get("mac") or b.shell_mac, board_sn(ident.get("sn"))
    old = session.get(Device, b.bound_device_id) if b.bound_device_id else None
    from app.domain import serial_link
    cards = net.interfaces(obs)
    keys = set(cards)
    if is_usable_mac(mac):
        keys.add(mac_match_key(mac))
    ips = {v["ip"] for v in cards.values() if v["up"] and net.management_ip(v["ip"])}
    ip = ident.get("ip") or b.shell_ip
    if net.management_ip(ip):
        ips.add(ip)
    hits = _matches(session, keys, sn)
    config = serial_link._json_obj(target.eng_config) or {}
    verified = set(config.get("adb_verified_macs") or []) if serial_link.adb_verified_recently(target) else set()
    known = {mac_match_key(target.mac)} if is_usable_mac(target.mac) else set()
    known.update(k for k, in session.query(DeviceMacAlias.mac_key).filter_by(device_id=target.device_id))
    stable = {k for k in keys if not net.local(k) and not int(k[:2], 16) & 1}
    evidence = []
    if sn and sn == board_sn(target.sn):
        evidence.append("板卡 SN 一致")
    if known & stable:
        evidence.append("网卡 MAC 一致")
    if verified & stable:
        evidence.append("近期 ADB 实测 MAC 一致")
    strong = bool(evidence)
    if target.ip in ips:
        evidence.append("IP 一致" if strong else "仅地址相同，需核实")
    if keys and not stable:
        evidence.append("本地管理地址，不能单独确认身份")
    if ident.get("sn") and not sn:
        evidence.append("已忽略通用 SN")
    system = obs.get("system") if isinstance(obs.get("system"), dict) else {}
    model = str(system.get("model") or "")[:128]
    if model and model in (target.product_model, target.model_class):
        evidence.append("型号一致")
    origin = config.get("comres_origin") or {}
    same_wire = bool(rec and rec.usb and isinstance(origin, dict) and
                     (b.node_id, b.com_name, rec.usb) == (origin.get("node_id"), origin.get("com_name"), origin.get("usb_serial")))
    if same_wire:
        evidence.append("历史接线一致")
    if rec and rec.reason == "review":
        evidence.append("人工矫正待复核")
    reason = "请核实接线" if evidence else "未匹配，请核实接线"
    if len(hits) > 1:
        reason = "身份冲突，命中多个设备"
    elif hits:
        reason = ("匹配 " if stable or sn else "同址记录 ") + hits[0].device_id
    mismatch = bool((sn and board_sn(target.sn) and sn != target.sn)
            or (keys and known and not keys.intersection(known | verified))
            or (stable and verified and not stable.intersection(verified)))
    if mismatch:
        reason += "，实测身份与目标不一致"
    conflict = bool(mismatch or len(hits) > 1 or (hits and target not in hits))
    level = ("conflict" if conflict else "verified" if strong else
             "candidate" if same_wire or target.ip in ips or keys & known else "unknown")
    revision = hashlib.sha256(json.dumps(
        [b.endpoint, b.bound_device_id, sn, sorted(keys), sorted(ips), model,
         cards, target.device_id, target.sn, target.ip, target.adb_port, sorted(known),
         sorted(verified), level, rec.reason if rec else None,
         sorted(d.device_id for d in hits)], ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    key = debug_binding.key(dict(node_id=b.node_id, kind=node_res.KIND_TCP_COM,
                                 key=b.com_name or f"slot{b.slot}"))
    busy = bool(comres._is_allocated(b) or b.bound_device_id in active or target.device_id in active
                or any(d.device_id in active for d in hits)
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
                conflict=conflict, match_level=level, evidence=evidence, ips=sorted(ips),
                model=model, interfaces=list(cards.values()), revision=revision,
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
    if expected and "expected_revision" in expected and expected["expected_revision"] != info["revision"]:
        raise DomainError("WL_PORT_CONFLICT", "实测身份或目标资料已变化，请刷新后核实")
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
