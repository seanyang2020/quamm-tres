"""网卡与设备身份。仅使用同一次采集的网卡集合，IP 不作为合并依据。"""
from __future__ import annotations

import ipaddress
import json

from sqlalchemy import update

from app import serial_tcp
from app.domain import serial_ownership as ownership
from app.constants import DeviceStatus, LeaseState
from app.domain import audit
from app.domain.catalog import DomainError
from app.domain.identity import board_sn, is_usable_mac, mac_match_key
from app.models import (
    Device, DeviceMacAlias, DeviceSerialPort, FlashJob, Lease, PowerResBinding,
    PowerResLease, QueueEntry, WireLogPortBinding,
)
from app.utils import utcnow

INACTIVE = (DeviceStatus.IGNORED, DeviceStatus.RETIRED)


def display_mac(key):
    return ":".join(key[i:i+2] for i in range(0, 12, 2))


def local(key):
    return bool(int(key[:2], 16) & 2)


def interfaces(fp):
    rows = fp.get("net") if isinstance(fp, dict) else None
    result = {}
    if not isinstance(rows, list):
        return result
    for row in rows[:32]:
        if not isinstance(row, dict):
            continue
        mac = row.get("mac")
        key = mac_match_key(mac)
        iface = str(row.get("iface") or "")[:64]
        if not key or not is_usable_mac(mac) or int(key[:2], 16) & 1 or iface == "lo":
            continue
        try:
            addr = ipaddress.IPv4Address(str(row.get("ip") or ""))
            ip = None if addr.is_loopback or addr.is_unspecified or addr.is_multicast else str(addr)
        except ValueError:
            ip = None
        result[key] = dict(mac=display_mac(key), iface=iface, ip=ip, local=local(key),
                           up=row.get("up") is not False)
    return result


def management_ip(ip):
    # 常见热点网关只用于显示，不能据此自动指派 ADB；手动配置的地址保持不动。
    try:
        addr = ipaddress.IPv4Address(str(ip))
    except ValueError:
        return False
    if addr.is_unspecified or addr.is_loopback or addr.is_multicast or addr.is_link_local:
        return False
    return not (addr.packed[:2] == bytes((192, 168)) and addr.packed[-1] == 1)


def select_network(port, primary=None):
    """兼容旧端的 wlan 优先级。只改本次匹配用的副本。"""
    fp = port.get("fingerprint")
    nics = interfaces(fp)
    if not nics:
        return
    ordered = sorted(nics.items(), key=lambda pair: (
        pair[0] != primary, pair[1]["local"], not pair[1]["iface"].startswith(("eth", "lan"))))
    ident = dict(fp["identity"]) if isinstance(fp.get("identity"), dict) else {}
    if not ident.get("mac") or mac_match_key(ident["mac"]) in nics:
        nic = ordered[0][1]
        ident.update(mac=nic["mac"], mac_iface=nic["iface"])
        port["mac"] = nic["mac"]
    chosen = next((v for _, v in ordered if v["up"] and management_ip(v["ip"])), None)
    if chosen:
        ident.update(ip=chosen["ip"], ip_iface=chosen["iface"])
        port["ip"] = chosen["ip"]
    elif not management_ip(ident.get("ip") or port.get("ip")):
        ident.update(ip="", ip_iface="")
        port["ip"] = port["shell_ip"] = ""
    port["fingerprint"] = {**fp, "identity": ident}


def active_ids(session):
    busy = {i for i, in session.query(Lease.device_id).filter(Lease.state.in_(LeaseState.ACTIVE))}
    busy.update(i for i, in session.query(FlashJob.device_id).filter(
        FlashJob.status.in_(("QUEUED", "RUNNING", "WAITING_AGENT"))))
    busy.update(i for i, in session.query(PowerResBinding.device_id).join(PowerResLease,
        (PowerResBinding.node_id == PowerResLease.node_id) &
        (PowerResBinding.channel == PowerResLease.channel) &
        (PowerResBinding.power_dev == PowerResLease.power_dev)).filter(
            PowerResLease.state == "active", PowerResLease.expire_at > utcnow()))
    return busy


def protected_bindings(session, bindings, busy):
    """有重复记录时，正式设备在租也要保护挂在串口占位记录下的资源。"""
    if not busy:
        return set()
    from app.domain.comres import _parse_fingerprint_json
    macs = {mac_match_key(m) for m, in session.query(Device.mac).filter(Device.device_id.in_(busy))}
    macs.update(k for k, in session.query(DeviceMacAlias.mac_key).filter(DeviceMacAlias.device_id.in_(busy)))
    return {b.id for b in bindings if b.bound_device_id in busy or (
        b.fingerprint_json and macs.intersection(interfaces(_parse_fingerprint_json(b.fingerprint_json))))}


def remember(session, device, nics, *, manual=False):
    primary = mac_match_key(device.mac)
    if primary not in nics or (local(primary) and not manual and not board_sn(device.sn)):
        return
    for key, nic in nics.items():
        if key == primary or (not manual and (local(key) or not nic["iface"].startswith(("eth", "lan", "wlan")))):
            continue
        if not session.get(DeviceMacAlias, key):
            session.add(DeviceMacAlias(mac_key=key, device_id=device.device_id, iface=nic["iface"],
                                       source="admin" if manual else "observed", created_at=utcnow()))


def _observations(session):
    from app.domain.comres import _parse_fingerprint_json
    for b in session.query(WireLogPortBinding).filter(WireLogPortBinding.fingerprint_json.isnot(None)):
        fp = _parse_fingerprint_json(b.fingerprint_json) or {}
        nics = interfaces(fp)
        if nics:
            ident = fp.get("identity")
            yield b, nics, ident.get("sn") if isinstance(ident, dict) else None


def detail(session, device):
    primary = mac_match_key(device.mac)
    known = {a.mac_key: a for a in session.query(DeviceMacAlias).filter_by(device_id=device.device_id)}
    rows = {}
    peers = set()
    for b, nics, sn in _observations(session):
        if b.bound_device_id != device.device_id and primary not in nics:
            continue
        if board_sn(sn) and board_sn(device.sn) and sn != device.sn:
            continue
        rows.update(nics)
        if primary in nics and len(nics) > 1:
            peers.update(nics)
    for key, a in known.items():
        rows.setdefault(key, dict(mac=display_mac(key), iface=a.iface, ip=None, local=local(key)))
    if primary:
        rows.setdefault(primary, dict(mac=device.mac, iface="", ip=device.ip, local=local(primary)))
    from app.domain.catalog import _eng_config_dict
    config = _eng_config_dict(device)
    wired = config.get("wired_observation") if isinstance(config, dict) else None
    if isinstance(wired, dict) and (key := mac_match_key(wired.get("mac"))):
        rows[key] = dict(mac=display_mac(key), iface="eth0", ip=wired.get("ip"), local=True, wired=True)
    candidates = []
    if peers:
        for d in session.query(Device).filter(Device.status.notin_(INACTIVE), Device.device_id != device.device_id):
            if mac_match_key(d.mac) in peers:
                candidates.append(dict(device_id=d.device_id, name=d.display_name, mac=d.mac, ip=d.ip,
                                       status=d.status, placeholder=placeholder(d)))
    manual = config.get("manual_identity") if isinstance(config, dict) else None
    return dict(manual=manual.get("fields") if isinstance(manual, dict) else None,
                interfaces=[dict(**v, primary=k == primary, confirmed=k == primary or k in known)
                            for k, v in rows.items()], candidates=candidates, placeholder=placeholder(device))


def placeholder(d):
    return d.source == "serial" and (d.display_name or "").startswith("comres-")


def reject(message):
    raise DomainError("NETWORK_IDENTITY_CONFLICT", message)


def lock_idle(session, ids, *, lock=True):
    from app.domain import comres, powerreboot, serial
    if lock and session.get_bind().dialect.name == "sqlite":
        session.execute(update(Device).where(Device.device_id.in_(ids)).values(device_id=Device.device_id)
                        .execution_options(synchronize_session=False))
    query = session.query(Device).filter(Device.device_id.in_(ids)).order_by(Device.device_id)
    if lock:
        query = query.with_for_update().populate_existing()
    devices = {d.device_id: d for d in query}
    if ids & active_ids(session) or session.query(QueueEntry).filter(
            QueueEntry.target_type == "device", QueueEntry.target_code.in_(ids),
            QueueEntry.state.in_(("QUEUED", "OFFERED"))).first():
        reject("设备在租或存在排队、刷机、电源任务")
    if set(devices) != ids or any(d.status not in ("available", "pending", "offline")
                                  or d.locked for d in devices.values()):
        reject("设备不存在、已锁定或状态不允许修改")
    for b in session.query(WireLogPortBinding).filter(WireLogPortBinding.bound_device_id.in_(ids)):
        if comres._is_allocated(b) or serial_tcp.holder_of(serial._dict_hold_key({"endpoint": b.endpoint, "slot": b.slot})):
            reject("串口正在使用")
    for p in session.query(DeviceSerialPort).filter(DeviceSerialPort.device_id.in_(ids)):
        if serial_tcp.holder_of(serial._hold_key(p)):
            reject("有串口任务正在执行")
    reboot = powerreboot.status()
    for p in session.query(PowerResBinding).filter(PowerResBinding.device_id.in_(ids)):
        if serial_tcp.holder_of(f"powerres:{p.node_id}:{p.power_dev}:{p.channel}") or (
                reboot.get("running") and reboot.get("node_id") == p.node_id):
            reject("电源正在使用")
    return devices


def confirm_alias(session, did, mac, actor):
    from app.domain import comres
    device = lock_idle(session, {did})[did]
    key, primary = mac_match_key(mac), mac_match_key(device.mac)
    if not key or not primary or key == primary or session.get(DeviceMacAlias, key):
        reject("请选择尚未确认的其他网卡")
    if any(mac_match_key(m) == key for m, in session.query(Device.mac)) or comres._tombstoned_identity(session, mac=mac):
        reject("该网卡已有归属或已被忽略")
    for b, cards, sn in _observations(session):
        if (b.bound_device_id == did and b.health_state not in ("offline", "superseded")
                and key in cards and primary in cards and (not sn or sn == device.sn)):
            remember(session, device, {primary: cards[primary], key: cards[key]}, manual=True)
            audit.record(session, actor, "device_confirm_mac", did, detail={"mac": cards[key]["mac"]})
            session.commit()
            return {"ok": True, "device_id": did}
    reject("本次观测缺乏同一设备的网卡证据")


def set_primary(session, did, mac, actor):
    d = lock_idle(session, {did})[did]
    key, old = mac_match_key(mac), mac_match_key(d.mac)
    if not key or not old or key == old:
        reject("请选择其他有效网卡")
    a = session.get(DeviceMacAlias, key)
    if not a or a.device_id != did:
        reject("只能选择已确认的网卡")
    if any(mac_match_key(m) == key for m, in session.query(Device.mac)):
        reject("地址已被其他设备占用")
    before = d.mac
    session.delete(a)
    session.add(DeviceMacAlias(mac_key=old, device_id=did, iface=next(
        (r["iface"] for r in detail(session, d)["interfaces"] if r["primary"]), ""),
        source="admin", created_at=utcnow()))
    d.mac = display_mac(key)
    audit.record(session, actor, "device_primary_mac", did, detail={"old": before, "mac": d.mac})
    session.commit()
    return {"ok": True, "device_id": did}


@ownership.serialized
def merge(session, target, source, actor):
    from app.domain import comres
    if not source or target == source:
        reject("请指定独立的重复记录")
    devices = lock_idle(session, {target, source})
    keep, drop = devices[target], devices[source]
    if not placeholder(drop) or drop.asset_tag or (drop.sn and drop.sn != keep.sn):
        reject("仅允许合并无独立资产号、无序列号冲突的串口占位记录")
    keys = {mac_match_key(d.mac) for d in (keep, drop)}
    if None in keys or len(keys) != 2:
        reject("缺少独立 MAC")
    proof = next((nics for b, nics, sn in _observations(session)
                  if b.bound_device_id in devices and keys <= nics.keys()
                  and b.health_state not in ("offline", "superseded")
                  and (not sn or sn == keep.sn)), None)
    if not proof:
        reject("缺少同次探测到两张网卡的证据")
    if any(mac_match_key(m) in proof for m, in session.query(Device.mac).filter(~Device.device_id.in_(devices))):
        reject("还涉及其他设备，请核实")
    if session.query(DeviceMacAlias).filter(DeviceMacAlias.mac_key.in_(proof),
                                            ~DeviceMacAlias.device_id.in_(devices)).first():
        reject("另有网卡别名冲突")
    return _transfer(session, keep, drop, actor, proof, keys)


def read_adb_macs(ip, port):
    """仅在管理员请求核实时读取内核网卡地址。禁止从串口或历史快照填充此证据。"""
    from app.domain import prober_real
    if not management_ip(ip) or not 1 <= port <= 65535:
        reject("ADB 地址无效")
    address = f"{ip}:{port}"
    rc, output = prober_real._run(["connect", address], 5)
    if rc or not any(line.lower().startswith(("connected to ", "already connected to ")) for line in output.splitlines()):
        reject("无法连接设备核实网卡")
    rc, output = prober_real._run(
        ["-s", address, "shell", "cat /sys/class/net/*/address"], 5)
    if rc or not any(is_usable_mac(line.strip()) for line in output.splitlines()):
        # 精简 shell 可能不展开通配符。
        outputs = []
        for iface in ("eth0", "wlan0"):
            rc, value = prober_real._run(["-s", address, "shell", f"cat /sys/class/net/{iface}/address"], 5)
            if not rc:
                outputs.append(value)
        output = "\n".join(outputs)
    return {mac_match_key(line.strip()) for line in output.splitlines() if is_usable_mac(line.strip())}


def _unregistered_origin(session, drop, key):
    """端侧可能已经取消共享。仅核实历史自动建档证据，不恢复端口。"""
    from app.domain import comres
    from app.domain.serial_link import _json_obj
    from app.models import WireLogAudit
    origin = (_json_obj(drop.eng_config) or {}).get("comres_origin") or {}
    node, com = origin.get("node_id"), origin.get("com_name")
    if (not node or not com or comres._tombstoned_port(
            session, node, origin.get("usb_serial"), com)
            or session.query(WireLogPortBinding).filter_by(node_id=node, com_name=com).first()):
        reject("来源端口缺失、已忽略或接线已变化")
    events = session.query(WireLogAudit).filter_by(node_id=node, action="comres_device_register",
        result="ok").filter(WireLogAudit.detail.contains(drop.device_id)).order_by(WireLogAudit.id)
    for event in events.limit(5):
        info = _json_obj(event.detail) or {}
        if (info.get("basis") == "created" and info.get("device_id") == drop.device_id
                and info.get("com") == com and info.get("ip") == drop.ip
                and mac_match_key(info.get("mac")) == key):
            return (None, node, com)
    reject("原始串口注册记录无法核实")


def _check_pair(session, target, source):
    from app.domain import device_review
    from app.domain.serial_link import _json_obj
    from app.models import PortIdentity
    devices = lock_idle(session, {target, source})
    keep, drop = devices[target], devices[source]
    if (not placeholder(drop) or not device_review.pending(drop) or drop.asset_tag
            or not keep.model_class or keep.source != "real" or keep.register_channel == "comres_tcp"
            or (keep.sn and drop.sn and keep.sn != drop.sn)
            or (drop.project_name and keep.project_name and drop.project_name != keep.project_name)
            or any((_json_obj(d.eng_config) or {}).get("manual_identity") for d in devices.values())
            or session.query(PortIdentity).filter(PortIdentity.device_id.in_(devices),
                                                  PortIdentity.correction.isnot(None)).first()):
        reject("只允许将未分类的串口占位合并到同一设备的正式档案，请核实身份和人工校正")
    if (not keep.ip or keep.ip != drop.ip or (keep.adb_port or 5555) != (drop.adb_port or 5555)
            or session.query(Device).filter(Device.ip == keep.ip, Device.status.notin_(INACTIVE),
                                           ~Device.device_id.in_(devices)).first()):
        reject("ADB 地址不一致或还涉及其他设备")
    key = mac_match_key(drop.mac)
    if (not key or not is_usable_mac(drop.mac) or local(key) or int(key[:2], 16) & 1
            or (keep.mac and mac_match_key(keep.mac) != key)
            or session.query(DeviceMacAlias).filter(DeviceMacAlias.mac_key == key,
                                                    DeviceMacAlias.device_id != source).first()):
        reject("板卡 MAC 缺失、冲突或为本地地址")
    bindings = session.query(WireLogPortBinding).filter(WireLogPortBinding.bound_device_id.in_(devices)).all()
    from app.domain import comres
    if len(bindings) > 1 or any(
            b.bound_device_id != source or not comres._automatic_relation(b) or b.detached_by_node
            or mac_match_key(b.shell_mac) != key or b.shell_ip != keep.ip for b in bindings):
        reject("缺少唯一的自动串口绑定，或接线身份不一致")
    if bindings:
        b = bindings[0]
        origin = (b.id, b.node_id, b.com_name)
    else:
        origin = _unregistered_origin(session, drop, key)
    if comres._tombstoned_identity(session, mac=drop.mac, sn=drop.sn):
        reject("设备在忽略名单中")
    return keep, drop, (keep.ip, keep.adb_port or 5555, key, *origin,
                        keep.sn, drop.sn, keep.model_class)


@ownership.serialized
def merge_adb(session, target, source, actor):
    """独立读板卡后重新加锁验证，网络 I/O 不占用数据库写锁。"""
    if not source or source == target:
        reject("请选择独立的重复记录")
    _, _, before = _check_pair(session, target, source)
    session.rollback()
    macs = read_adb_macs(*before[:2])
    ownership.lock(session)
    keep, drop, now = _check_pair(session, target, source)
    if before != now or now[2] not in macs:
        reject("实时 ADB 网卡未匹配串口 MAC，或核实期间设备发生变化")
    return _transfer(session, keep, drop, actor, {now[2]: {"mac": drop.mac}}, {now[2]}, adb=now[3:6])


def _transfer(session, keep, drop, actor, proof, keys, adb=None):
    from app.domain import comres, powerres
    target, source = keep.device_id, drop.device_id
    bindings = session.query(WireLogPortBinding).filter(WireLogPortBinding.bound_device_id.in_((target, source))).all()
    if len(bindings) > 1 or any(not comres._automatic_relation(b) for b in bindings):
        reject("存在多个串口绑定或人工绑定，请先核实")
    if any(comres._tombstoned_identity(session, mac=proof[key]["mac"]) for key in keys):
        reject("网卡已加入忽略名单")
    history = {"source": source, "mac": drop.mac, "ip": drop.ip, "target": target}
    if adb:
        history.update(basis="live_adb_mac", com=adb[2], node_id=adb[1], binding_moved=bool(bindings))
        sn = drop.sn
        drop.mac = drop.sn = None
        session.flush()  # release unique keys before assigning them to the retained row
        keep.mac = history["mac"]
        keep.sn = keep.sn or sn
    for b in bindings:
        ownership.require_free(session, b, target)
        b.bound_device_id = b.auto_device_id = target
        b.shell_mac, b.shell_ip = keep.mac, keep.ip
    slots = {s for s, in session.query(DeviceSerialPort.slot).filter_by(device_id=target)}
    ports = {p.slot: p for p in session.query(DeviceSerialPort).filter_by(device_id=source)}
    if slots.intersection(ports):
        reject("串口槽位冲突，未执行合并")
    powers = session.query(PowerResBinding).filter_by(device_id=source).all()
    if len(powers) + session.query(PowerResBinding).filter_by(device_id=target).count() > 3:
        reject("合并后电源超过三路")
    for power in powers:
        port = ports.get(power.slot)
        if not port or port.role != "power" or not ownership.endpoint_match(port.endpoint, power.endpoint):
            reject("电源槽位与端口配置不一致")
    for port in ports.values():
        port.device_id = target
    for power in powers:
        power.device_id = target
        power.updated_at = utcnow()
        powerres.record_change_event(session, power.node_id, power.power_dev, power.channel, "binding", "create")
    for a in session.query(DeviceMacAlias).filter_by(device_id=source):
        a.device_id = target
    if not adb:
        remember(session, keep, {key: proof[key] for key in keys}, manual=True)
    drop.status, drop.retired_at = DeviceStatus.RETIRED, utcnow()
    drop.mac = drop.ip = drop.sn = None
    audit.record(session, actor, "device_merge", target, detail=history)
    audit.record(session, actor, "device_merged_into", source, detail=history)
    session.commit()
    return {"ok": True, **history}


def observed_devices(session, binding):
    """仅用于保护。一个端口命中多个 ID 时，全部纳入维护窗口互斥。"""
    from app.domain.comres import _parse_fingerprint_json
    fp = _parse_fingerprint_json(binding.fingerprint_json) or {}
    keys = set(interfaces(fp))
    ids = {binding.bound_device_id} if binding.bound_device_id else set()
    if keys:
        ids.update(did for did, mac in session.query(Device.device_id, Device.mac)
                   .filter(Device.status.notin_(INACTIVE)) if mac_match_key(mac) in keys)
        ids.update(did for did, in session.query(DeviceMacAlias.device_id)
                   .filter(DeviceMacAlias.mac_key.in_(keys)))
    return ids


def observed_nodes(session, did):
    device = session.get(Device, did)
    if not device:
        return set()
    keys = {mac_match_key(device.mac)}
    keys.update(k for k, in session.query(DeviceMacAlias.mac_key).filter_by(device_id=did))
    return {b.node_id for b, cards, _ in _observations(session) if keys.intersection(cards)}
