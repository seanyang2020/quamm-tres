"""端侧主动矫正与短时串口探测，节点只能确认本机唯一匹配的共享设备。"""
from datetime import timedelta
import ipaddress
import json
import secrets

from sqlalchemy.exc import IntegrityError

from app import serial_tcp
from app.domain import serial_ownership as ownership
from app.domain import audit, endpoint_update, network_identity as net, serial
from app.domain.catalog import DomainError
from app.domain.identity import board_sn, is_usable_mac, mac_match_key
from app.models import Device, DeviceSerialPort, DeviceMacAlias, PortIdentity, WireLogNode, WireLogPortBinding
from app.utils import utcnow, new_device_id


def reject(msg):
    raise DomainError("PORT_IDENTITY_CONFLICT", msg)


def snapshot(fp):
    if not isinstance(fp, dict):
        return {}
    return {k: fp[k] for k in ("identity", "net", "system", "collected_at", "verdict", "source") if k in fp}


def observe(session, b, p):
    """保留观测依据。桥或板卡变化时隔离，不把旧身份发给新设备。"""
    usb = str(p.get("usb_serial") or "").strip()
    key = (b.node_id, b.com_name)
    rec = session.get(PortIdentity, key)
    if not rec:
        rec = PortIdentity(node_id=b.node_id, com=b.com_name)
        session.add(rec)
    if rec.usb != usb:
        rec.observed = None
    rec.usb = usb
    fp = snapshot(p.get("fingerprint"))
    if fp or p.get("identity_state") in ("unknown", "fresh") or b.manual_state:
        # Diagnostic evidence only. Never use the previous sample for matching.
        previous = json.loads(rec.observed or "{}")
        if not fp and previous:
            fp = {"last_observed": previous.get("last_observed") or previous}
        rec.observed = json.dumps(fp, ensure_ascii=False)
    if rec.reason in ("manual_binding", "manual_detach") and not b.manual_state:
        b.manual_state = rec.reason
    if b.manual_state or ownership.virtual(session, b):
        p["_decision"] = "manual" if b.manual_state else "virtual_device"
        return True
    if b.bound_device_id and b.allocated_by != "auto:corrected":
        if rec.correction:
            rec.reason = "manual_binding"
        return False
    if rec.reason == "manual_detach" and not b.bound_device_id:
        p["_decision"] = "manual"
        return True
    if not rec.correction:
        return False
    data = json.loads(rec.correction)
    ident = fp.get("identity") if isinstance(fp.get("identity"), dict) else {}
    original = data["anchor"]
    sn = board_sn(ident.get("sn"))
    mac = mac_match_key(ident.get("mac"))
    conflict = (not usb or usb != data["usb"] or
                (sn and board_sn(original.get("sn")) and sn != board_sn(original["sn"])) or
                (mac and original.get("mac") and mac != original["mac"]))
    if b.bound_device_id and b.bound_device_id != rec.device_id:
        rec.reason = "manual_binding"
        return False
    if conflict or rec.reason == "review":
        if rec.reason != "review":
            audit.record(session, b.node_id, "correction_review", rec.device_id, detail={"com": b.com_name})
        rec.reason = "review"
        if b.bound_device_id == rec.device_id and b.allocated_by == "auto:corrected":
            b.bound_device_id = b.auto_device_id = b.allocated_by = b.allocated_at = b.allocated_expire = None
        p["_decision"] = "network_conflict"
        return True
    from app.domain.comres import _mark_allocated, _other_binding_for_device, _tombstoned_port
    d = session.get(Device, rec.device_id)
    if (not d or d.status in net.INACTIVE or d.locked or _tombstoned_port(session, b.node_id, usb, b.com_name)
            or _other_binding_for_device(session, rec.device_id, b.id)):
        p["_decision"] = "network_conflict"
        return True
    if not b.bound_device_id and rec.device_id in net.active_ids(session):
        p["_decision"] = "in_use"
        return True
    b.bound_device_id = rec.device_id
    _mark_allocated(b, "auto:corrected")
    p["_decision"] = "corrected"
    return True


def validate(fields):
    if not isinstance(fields, dict):
        reject("矫正内容无效")
    allowed = dict(name=128, sn=128, mac=32, iface=32, ip=45, os=64, uname=512, model=128, note=512)
    result = {}
    for k, v in fields.items():
        if k not in allowed or not isinstance(v, str) or len(v) > allowed[k] or not v.isprintable():
            reject("字段格式或长度错误")
        if v.strip():
            result[k] = v.strip()
    if not any(result.get(k) for k in ("name", "model", "sn", "mac", "uname")):
        reject("请填写设备名称、型号、板卡 SN、MAC 或 uname")
    if "mac" in result:
        key = mac_match_key(result["mac"])
        if not key or int(key[:2], 16) & 1 or len(set(bytes.fromhex(key))) == 1:
            reject("MAC 无效")
        result["mac"] = net.display_mac(key)
    if "ip" in result:
        try:
            ipaddress.IPv4Address(result["ip"])
        except ValueError:
            reject("IP 无效")
    return result


@ownership.serialized
def handle(session, node_id, body):
    from app.domain import comres, comres_apply, node_res
    com = ownership.port_name(str(body.get("com") or ""))
    usb = str(body.get("usb") or "").strip()
    action = body.get("action")
    endpoint_update.require_available(session, node_id)
    rec = session.get(PortIdentity, (node_id, com))
    if action == "finish":
        if rec and rec.ticket and rec.ticket == body.get("ticket"):
            rec.ticket = rec.expires_at = None
            session.commit()
        return {"ok": True}
    node = session.get(WireLogNode, node_id)
    b = session.query(WireLogPortBinding).filter_by(node_id=node_id, com_name=com).one_or_none()
    if not node or comres_apply.resolve_node_auth(
            node, comres_apply.auth_rows_by_node(session).get(node_id))[0] != "approved":
        reject("节点未授权")
    if b and node_res.is_tcp_com_detached(b):
        reject("串口已收回，请重新勾选共享并等待注册")
    if not b or node.status != "online":
        reject("请先共享串口并等待注册")
    if not rec or not usb or rec.usb != usb:
        reject("接线未确认，请等待下一次注册或心跳")
    if action == "status":
        return {"correction": json.loads(rec.correction)["fields"] if rec.correction else {},
                "reason": rec.reason, "device_id": b.bound_device_id,
                "binding": ("unbound" if not b.bound_device_id else
                            "corrected" if b.allocated_by == "auto:corrected" else
                            "automatic" if comres._automatic_relation(b) else "manual")}
    if (comres._is_allocated(b) or (rec.expires_at and rec.expires_at > utcnow())
            or serial_tcp.holder_of(serial._dict_hold_key({"endpoint": b.endpoint, "slot": b.slot}))):
        reject("串口使用中")
    ids = net.observed_devices(session, b)
    links = session.query(DeviceSerialPort.device_id).filter_by(endpoint=b.endpoint)
    if action == "probe":
        # Only inactive historical wiring is excluded. Binding, holders and
        # current observed devices still participate in the lease check.
        links = links.filter(DeviceSerialPort.enabled.is_(True))
    declared = {did for did, in links} if b.endpoint else set()
    ids.update(declared)
    if rec.device_id:
        ids.add(rec.device_id)
    if ids:
        net.lock_idle(session, ids)
    if action == "probe":
        rec.ticket = secrets.token_hex(16)
        rec.expires_at = utcnow() + timedelta(seconds=130)
        result = {"ticket": rec.ticket}
        session.commit()
        return result
    if action in ("preview", "associate") and (ownership.virtual(session, b) or b.manual_state == "manual_detach"):
        reject("串口已有固定归属或人工解绑")
    if action in ("preview", "associate"):
        from app.domain import association, wirelog
        fields = validate(body.get("fields"))
        sn, mac = fields.get("sn"), fields.get("mac")
        if sn and (sn in (usb, usb.split(":")[-1]) or not board_sn(sn)):
            reject("请移除串口桥或通用 SN，改用板卡 MAC")
        hits = association.matches(session, mac, sn)
        if not hits and action == "preview":
            return {"candidate": None}
        if len(hits) != 1:
            reject("身份冲突或匹配已变化，请由管理员在 TRES 设备页指定串口")
        d = hits[0]
        if (d.share_scope != "shared" or not node.ip or node.ip != d.ip or declared
                or (b.bound_device_id and b.bound_device_id != d.device_id)
                or comres._tombstoned_port(session, node_id, usb, com)
                or comres._other_binding_for_device(session, d.device_id, b.id)):
            reject("请由管理员在 TRES 设备页确认关联或改绑")
        if action == "preview":
            info = association.inspect_port(session, b, d, net.active_ids(session))
            if info["busy"]:
                reject("目标设备或串口正在使用")
            return {"candidate": {"device_id": d.device_id, "name": d.display_name,
                                   "bound": b.bound_device_id, "ip": d.ip, "port": d.adb_port,
                                   "revision": info["revision"], "conflict": info["conflict"]}}
        if body.get("confirm") is not True or body.get("target") != d.device_id:
            reject("请先核实并确认目标设备")
        expected = {"expected_device_id": body.get("previous"), "expected_usb": usb, "expected_com": com}
        if "revision" in body:
            expected["expected_revision"] = body["revision"]
        return wirelog.bind_port(session, node_id, b.slot, d.device_id, node_id, confirm=True,
                                 expected=expected)
    if ownership.virtual(session, b) or b.manual_state:
        reject("串口已有固定归属或人工解绑")
    if action not in ("save", "clear"):
        reject("未知操作")
    promote = action == "save" and b.allocated_by == "auto:provisional" and not rec.correction
    if declared or (not promote and b.bound_device_id and (
            b.bound_device_id != rec.device_id or b.allocated_by != "auto:corrected")):
        reject("已有设备绑定，不能覆盖，请在 TRES 核实")
    old = json.loads(rec.correction) if rec.correction else {}
    if old and old["usb"] != usb and action != "clear":
        reject("串口桥已更换，请先核实并清除旧矫正")
    did = b.bound_device_id if promote else rec.device_id
    if action == "clear":
        if not did:
            if rec.reason == "manual_detach":
                rec.reason = None
                session.commit()
            return {"ok": True}
        d = session.get(Device, did)
        if not d or d.status != "pending" or comres._other_binding_for_device(session, did, b.id):
            reject("设备已转正或迁移，请在 TRES 管理")
        config = json.loads(d.eng_config or "{}")
        config.pop("manual_identity", None)
        d.eng_config = json.dumps(config, ensure_ascii=False)
        d.sn = d.mac = None
        d.status = "retired"
        if b.bound_device_id == did:
            b.bound_device_id = b.auto_device_id = b.allocated_by = b.allocated_at = b.allocated_expire = None
        rec.correction = rec.device_id = rec.reason = None
    else:
        fields = validate(body.get("fields"))
        sn, mac = fields.get("sn"), fields.get("mac")
        if (sn and (not board_sn(sn) or sn in (usb, usb.split(":")[-1]))) or comres._tombstoned_identity(session, mac, sn) or comres._tombstoned_port(session, node_id, usb, com):
            reject("串口桥 SN 或已忽略的设备不能登记")
        if sn or is_usable_mac(mac):
            alias = session.get(DeviceMacAlias, mac_match_key(mac)) if is_usable_mac(mac) else None
            if (alias and alias.device_id != did) or any(other != did and (
                    (sn and sn == s) or (is_usable_mac(mac) and mac_match_key(mac) == mac_match_key(m)))
                    for other, s, m in session.query(Device.device_id, Device.sn, Device.mac)):
                reject("SN 或 MAC 已登记，请先核实，不能覆盖")
        d = session.get(Device, did) if did else None
        if did and (not d or d.status != "pending" or comres._other_binding_for_device(session, did, b.id)):
            reject("设备已转正或迁移，请在 TRES 管理")
        if not d:
            d = Device(device_id=new_device_id(), source="serial", status="pending", health_level="L0",
                       owner="system", registered_by=node_id, register_channel="comres_tcp",
                       created_at=utcnow(), last_seen_at=utcnow())
            session.add(d)
        did = d.device_id
        d.display_name = fields.get("name") or fields.get("model") or sn or mac or com
        d.sn, d.mac = sn, mac if is_usable_mac(mac) else None
        evidence = json.loads(rec.observed or "{}")
        seen = evidence.get("identity") if isinstance(evidence.get("identity"), dict) else {}
        anchor = dict(sn=board_sn(seen.get("sn")) or sn, mac=mac_match_key(seen.get("mac") or mac))
        info = dict(fields=fields, usb=usb, anchor=anchor)
        config = json.loads(d.eng_config or "{}")
        config.pop("provisional", None)
        config.update(manual_identity=info, comres_origin=dict(node_id=node_id, com_name=com, usb_serial=usb))
        d.eng_config = json.dumps(config, ensure_ascii=False)
        rec.correction, rec.device_id, rec.reason = json.dumps(info), did, "corrected"
        b.bound_device_id = did
        comres._mark_allocated(b, "auto:corrected")
    audit.record(session, node_id, "fingerprint_" + action, did,
                 detail={"com": com, "previous": old, "observed": json.loads(rec.observed or "{}"),
                         "fields": fields if action == "save" else {}})
    try:
        session.commit()
    except IntegrityError:
        session.rollback()
        reject("设备身份冲突，请刷新后重试")
    return {"ok": True, "device_id": did}
