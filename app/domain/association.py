"""人工串口接线。实测指纹、资产资料和操作证据独立保存。"""
import hashlib
import json

from app import serial_tcp
from app.domain import debug_device, serial_ownership as ownership
from app.domain import debug_binding, network_identity as net, node_res, serial
from app.domain.catalog import DomainError
from app.domain.identity import board_sn, is_usable_mac, mac_match_key
from app.models import (DebugResourceBinding, DebugLease, DebugDevice, EndpointUpdateWindow, Device, DeviceMacAlias,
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
    if not rec and b.probe_json:
        from app.domain.serial_link import _json_obj
        obs = _json_obj(b.probe_json) or {}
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
        [serial_tcp.canonical_endpoint(b.endpoint), b.bound_device_id, sn, sorted(keys), sorted(ips), model,
         cards, target.device_id, target.sn, target.ip, target.adb_port, sorted(known),
         sorted(verified), level, rec.reason if rec else None,
         sorted(d.device_id for d in hits)], ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    owner_type, owner, conflicts, virtual = ownership.port_owner(session, b)
    owners = [did for v in virtual for did in debug_binding.ids(v)]
    profile = session.get(DebugDevice, owner) if owners else None
    reasons = []
    if comres._is_allocated(b) or any(d.device_id in active for d in hits):
        reasons.append("串口或命中设备在用")
    try:
        net.lock_idle(session, {target.device_id, b.bound_device_id} - {None}, lock=False)
    except DomainError as exc:
        reasons.append(str(exc))
    if rec and rec.expires_at and rec.expires_at > utcnow():
        reasons.append("串口探测中")
    if session.query(EndpointUpdateWindow).filter_by(node_id=b.node_id).filter(
            EndpointUpdateWindow.expires_at > utcnow()).first():
        reasons.append("节点更新中")
    if serial_tcp.holder_of(serial._dict_hold_key({"endpoint": b.endpoint, "slot": b.slot})):
        reasons.append("串口任务中")
    if owners and session.query(DebugLease).filter(DebugLease.device_id.in_(owners),
                                                  DebugLease.state.in_(debug_device.BUSY)).first():
        reasons.append("虚拟设备占用或释放中")
    configs = ownership.configurations(session, b, target.device_id)
    configuration = any(not ownership.disposable(session, b, p) for p in configs)
    if any(p.device_id in active for p in configs):
        reasons.append("同地址的串口配置仍在租用")
    if any(serial_tcp.holder_of(serial._hold_key(p)) for p in configs):
        reasons.append("历史配置仍有串口任务")
    if configuration:
        reason += "，存在独立配置或动作，换绑将保留并禁用冲突配置"
    if b.manual_state == "manual_binding" and not strong:
        conflict = True
        level = "conflict"
        reason += "，人工归属，身份待核实"
    target_ports = ownership.resources(session, target.device_id)
    full = len(target_ports) >= ownership.MAX_SERIAL_PORTS and b not in target_ports
    safe = not (reasons or conflicts or b.detached_by_node)
    last = bool(owners and (not profile or len(profile.resources) <= 1))
    if profile and any(v.conflicts and profile.device_id in debug_binding.ids(v)
                       for v in session.query(DebugResourceBinding)):
        safe = False
        reason += "，虚拟设备还有待处理的归属冲突"
    revision = hashlib.sha256(json.dumps([
        revision, b.node_id, b.slot, b.com_name, b.detached_by_node, b.ownership_version,
        b.manual_state, b.fingerprint_json, b.probe_json, rec.usb if rec else None, obs,
        owner_type, owner, conflicts, [(v.resource_key, v.updated_at) for v in virtual],
        profile.resources if profile else None,
        sorted((p.id, p.wirelog_binding_id, p.device_id, p.slot, p.enabled) for p in configs),
        [(p.id, p.ownership_version, p.com_name, p.slot) for p in target_ports]
    ], sort_keys=True, default=str).encode()).hexdigest()
    busy = bool(reasons or owners or conflicts or configuration)
    node = session.get(WireLogNode, b.node_id)
    if b.manual_state == "manual_detach" or rec and rec.reason == "manual_detach":
        reason += "，人工解绑，暂停自动匹配"
    return dict(node_id=b.node_id, node_name=node.display_name, node_ip=node.ip,
                node_status=node.status, slot=b.slot, com_name=b.com_name,
                endpoint=b.endpoint, bound_device_id=b.bound_device_id, bound_name=old.display_name if old else None,
                mac=mac, sn=sn, reason=reason, busy=busy,
                owner_type=owner_type, owner_device_id=owner, owner_conflicts=conflicts,
                runtime_busy=bool(reasons), busy_reasons=reasons, identity_conflict=conflict,
                configuration_conflict=configuration, replace_required=full,
                can_bind=bool(safe and not busy and not full and not conflict and owner in (None, target.device_id)),
                can_force_rebind=bool(safe and not last and len(target_ports) <= ownership.MAX_SERIAL_PORTS),
                last_resource=last, conflict=conflict, match_level=level, evidence=evidence, ips=sorted(ips),
                model=model, interfaces=list(cards.values()), revision=revision,
                detached=bool(b.manual_state == "manual_detach" or rec and rec.reason == "manual_detach"), usb=rec.usb if rec else None)


def options(session, device_id, node_id=None, q=None):
    target = session.get(Device, device_id)
    if not target:
        raise DomainError("WL_DEVICE_NOT_FOUND", "设备不存在")
    active = net.active_ids(session)
    ports = session.query(Port)
    if node_id:
        ports = ports.filter(Port.node_id == node_id)
    keyword = (q or "").strip().casefold()
    items = []
    for port in ports:
        if node_res.is_tcp_com_detached(port):
            continue
        item = inspect_port(session, port, target, active)
        if keyword:
            fields = ("node_id", "node_name", "node_ip", "slot", "com_name", "endpoint",
                      "bound_device_id", "bound_name", "owner_device_id", "owner_type",
                      "owner_conflicts", "mac", "sn", "usb", "reason")
            if not any(keyword in str(item[key]).casefold() for key in fields if item[key] is not None):
                continue
        items.append(item)
    return {"items": items}


def guard(session, b, device_id, expected, confirm, unbind):
    ownership.lock_nodes(session, [b.node_id])
    node_res.ensure_tcp_com_accessible(b)
    old = b.bound_device_id
    target = net.lock_idle(session, {device_id, old} - {None})[device_id]
    info = inspect_port(session, b, target, net.active_ids(session))
    if not unbind and (old not in (None, device_id) or (not old and info["identity_conflict"])
                       or (not old and info["replace_required"])):
        raise DomainError("WL_PORT_CONFLICT", "请使用管理员强制换绑")
    if info["busy"] and not (unbind and not info["runtime_busy"] and info["owner_type"] == "physical"):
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
                                or (info["conflict"] and old != device_id)):
        raise DomainError("WL_PORT_CONFLICT", f"原设备 {old}，{info['reason']}。核实后请显式确认")
    rec = session.get(PortIdentity, (b.node_id, b.com_name)) if b.com_name else None
    if rec and rec.correction:
        info["previous_correction"] = json.loads(rec.correction)
    return info
