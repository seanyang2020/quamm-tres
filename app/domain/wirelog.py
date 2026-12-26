"""WireLog 域：日志机（serialhub）注册、心跳、配置、授权状态与 MAC 闭环。

对应 WIRELOG-DESIGN.md。与 domain/serial.py（经 tres-logs 操作被测设备串口）
是相邻但不同的域：本模块管理「日志机本身」。
"""
from __future__ import annotations

import hashlib
import hmac as hmac_mod
import json
import secrets
import time

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.domain import serial_ownership as ownership
from app.models import (
    Device,
    PowerResBinding,
    PowerResInventory,
    ProductType,
    WireLogAudit,
    WireLogClientApply,
    WireLogEnrollment,
    WireLogNode,
    WireLogPortBinding,
)
from app.secret_crypto import decrypt_secret, encrypt_secret
from app.utils import hash_token, new_id, new_device_id, new_token, token_prefix, utcnow
from app.domain.catalog import DomainError, _apply_share
from app.domain.device_naming import resolve_device_display_name
from app.domain.identity import board_sn
from app.constants import DeviceStatus, HealthLevel, RegisterChannel

HEARTBEAT_INTERVAL_S = 60
STALE_AFTER_S = 180
UBOOT_TOKEN_VAR = "wl_node_token"
UBOOT_ID_VAR = "wl_node_id"
UBOOT_HMAC_VAR = "wl_hmac_key"
# 局域网，时间窗取大（用户拍板）；单位秒
HMAC_WINDOW_S = 600


# ------------------------------------------------------------- 审计

def _audit(session, node_id, action, actor=None, result="ok", detail=None):
    session.add(WireLogAudit(
        node_id=node_id, action=action, actor=actor, result=result,
        detail=json.dumps(detail, ensure_ascii=False) if detail is not None else None,
        created_at=utcnow(),
    ))


# ------------------------------------------------------------- 发放（R-2）

def _find_node_by_adb_address(session, adb_address):
    """按最近一次发放记录的 adb 地址找节点（ADR-7 复用判断）。"""
    if not adb_address:
        return None
    rec = (session.query(WireLogEnrollment)
           .filter_by(adb_address=adb_address)
           .order_by(WireLogEnrollment.id.desc()).first())
    if rec is None:
        return None
    return session.get(WireLogNode, rec.node_id)


def _fw_setenv_cmds(plain, node_id, hmac_key):
    return [
        f"fw_setenv -l /tmp {UBOOT_TOKEN_VAR} {plain}",
        f"fw_setenv -l /tmp {UBOOT_ID_VAR} {node_id}",
        f"fw_setenv -l /tmp {UBOOT_HMAC_VAR} {hmac_key}",
    ]


def enroll(session, adb_address=None, operator=None, display_name=None,
           model_class="esl2_hk", reuse_existing=True, **_ignored):
    """生成 node_id + 明文 token，建节点与发放记录。

    .. deprecated:: t942
        管理面「发放新节点」已移除；请走 ``POST /api/comres/apply`` 客户端自助申请。
        本接口保留供板侧 / 旧脚本兼容，勿从新 UI 调用。

    明文 token 在返回值出现；库内存哈希 + Fernet 密文（节点详情可复制）。
    adb_address / fw_setenv 仅作旧 wirelog 采集机兼容。
    未知关键字参数被忽略，便于前后端字段演进。
    """
    now = utcnow()
    existing = (_find_node_by_adb_address(session, adb_address)
                if reuse_existing and adb_address else None)

    if existing is not None and existing.status != "retired":
        node = existing
        node_id = node.node_id
        plain = new_token()
        hmac_key = secrets.token_hex(16)
        node.node_token_hash = hash_token(plain)
        node.token_prefix = token_prefix(plain)
        node.token_cipher = encrypt_secret(plain)
        node.hmac_key = hmac_key
        if display_name:
            node.display_name = display_name
        if model_class:
            node.model_class = model_class
        reused = True
    else:
        node_id = new_id("wl", 8)
        plain = new_token()
        hmac_key = secrets.token_hex(16)
        node = WireLogNode(
            node_id=node_id,
            display_name=display_name or node_id,
            model_class=model_class,
            node_token_hash=hash_token(plain),
            token_prefix=token_prefix(plain),
            token_cipher=encrypt_secret(plain),
            hmac_key=hmac_key,
            status="enrolled",
            provisioned_at=now,
            created_at=now,
        )
        session.add(node)
        session.flush()  # 先落父行，满足 wl_enrollment 外键
        reused = False

    if reused:
        detail = "复用节点重发 token"
    elif adb_address:
        detail = "等待 adb fw_setenv 写入（兼容旧路径）"
    else:
        detail = "开放登记：token 直接下发到宿主"
    session.add(WireLogEnrollment(
        node_id=node_id, adb_address=adb_address or None, operator=operator,
        uboot_var=(UBOOT_TOKEN_VAR if adb_address else None),
        result=("pending" if adb_address else "ok"),
        detail=detail,
        created_at=now,
    ))
    _audit(session, node_id, "enroll", actor=operator,
           result=("pending" if adb_address else "ok"),
           detail={"reused": reused, "open_enroll": not bool(adb_address)})
    # t966：enroll 预置 token 同步写 approved apply 行（幂等）
    from app.domain import comres_apply
    comres_apply.ensure_enroll_apply(session, node, operator=operator)
    session.commit()
    return {
        "node_id": node_id,
        "node_token": plain,                 # 一次性明文
        "hmac_key": hmac_key,
        "reused": reused,
        # 兼容字段：老客户端仍可读；开放登记 UI 不再展示
        "fw_setenv": _fw_setenv_cmds(plain, node_id, hmac_key),
    }


def retire_node(session, node_id, actor=None):
    """软退役（幂等）。在线/在用节点也允许标记，后续心跳将被拒。"""
    node = session.get(WireLogNode, node_id)
    if node is None:
        raise DomainError("WL_NODE_NOT_FOUND", "日志机不存在")
    node.status = "retired"
    _audit(session, node_id, "retire", actor=actor)
    session.commit()
    return {"node_id": node_id, "status": "retired"}


def _node_fk_ref_tables(session, node_id: str) -> list[str]:
    """动态发现所有指向 wl_node.node_id 的外键表并计数。

    遍历 metadata 中全部表，凡外键目标为 wl_node.node_id 即 count 一次；
    返回非空表名列表（稳定排序）。以后新增引用表不会漏。
    """
    tables: list[str] = []
    meta = WireLogNode.__table__.metadata
    for table in sorted(meta.tables.values(), key=lambda t: t.name):
        hit = False
        for col in table.columns:
            if any(fk.target_fullname == "wl_node.node_id"
                   for fk in col.foreign_keys):
                if session.query(table).filter(col == node_id).count():
                    hit = True
                break
        if hit:
            tables.append(table.name)
    return tables


def delete_node(session, node_id, actor=None):
    """硬删 retired 节点：级联清除其全部绑定/审计/发放/申请引用后删除节点。

    wl_client_apply 行保留（便于追溯 client_id/token_prefix/first_seen_at），
    仅清空 issued_node_id 与 token_cipher；后续同 client_id 再申请可重新签发。
    """
    node = session.get(WireLogNode, node_id)
    if node is None:
        raise DomainError("WL_NODE_NOT_FOUND", "日志机不存在")
    if node.status != "retired":
        raise DomainError("WL_NOT_RETIRED", "仅 retired 节点可硬删，请先退役")
    from app.domain.resource_removal import clean_node
    extra = clean_node(session, node_id, actor)
    # 先清所有引用，再删节点
    applies_n = (
        session.query(WireLogClientApply)
        .filter_by(issued_node_id=node_id)
        .update(
            {
                WireLogClientApply.issued_node_id: None,
                WireLogClientApply.token_cipher: None,
            },
            synchronize_session=False,
        )
    )
    counts = {
        "bindings": session.query(WireLogPortBinding)
                    .filter_by(node_id=node_id).delete(synchronize_session=False),
        "audits": session.query(WireLogAudit)
                  .filter_by(node_id=node_id).delete(synchronize_session=False),
        "enrollments": session.query(WireLogEnrollment)
                      .filter_by(node_id=node_id).delete(synchronize_session=False),
        "applies": applies_n,
        "power_bindings": session.query(PowerResBinding)
                          .filter_by(node_id=node_id)
                          .delete(synchronize_session=False),
        "power_inventory": session.query(PowerResInventory)
                            .filter_by(node_id=node_id)
                            .delete(synchronize_session=False),
    }
    # 防漏网：真正删除前用动态发现再算一次仍有引用的表，
    # 有非空直接报冲突并列出真实表名，不等 IntegrityError 再猜。
    counts.update(extra)
    remaining = _node_fk_ref_tables(session, node_id)
    if remaining:
        session.rollback()
        raise DomainError(
            "WL_DELETE_CONFLICT",
            "删除冲突，仍有引用 " + "、".join(remaining),
            {"tables": remaining},
        )
    try:
        session.delete(node)
        session.commit()
    except IntegrityError:
        session.rollback()
        remaining = _node_fk_ref_tables(session, node_id)
        raise DomainError(
            "WL_DELETE_CONFLICT",
            "删除冲突，仍有引用 " + "、".join(remaining),
            {"tables": remaining},
        )
    return {"node_id": node_id, "deleted": True, "cascade": counts}


def purge_node(session, node_id, actor=None):
    """一键「退役并删除」：未 retired 先补 retire（幂等，写审计），再硬删。

    已 retired 的节点直接走 delete_node，不再补 retire 审计。
    级联与动态外键校验复用 delete_node。
    """
    node = session.get(WireLogNode, node_id)
    if node is None:
        raise DomainError("WL_NODE_NOT_FOUND", "日志机不存在")
    was_retired = node.status == "retired"
    if not was_retired:
        node.status = "retired"
        _audit(session, node_id, "retire", actor=actor)
        session.flush()
    deleted = delete_node(session, node_id, actor=actor)
    return {
        "node_id": node_id,
        "retired": not was_retired,
        "deleted": True,
        "cascade": deleted["cascade"],
    }


def uart_register(session, node_id, slot, actor=None,
                  position_code=None, owner=None):
    """经 WireLog 串口全量探测并注册/更新设备（ADR-8/9）。

    门槛：MAC 与 SN 二选一。命中已有设备（按 MAC/SN 锚定）则更新并绑定，
    否则新建，register_channel=wirelog_uart。
    """
    from app.domain.prober_uart import UartProber

    node = session.get(WireLogNode, node_id)
    if node is None:
        raise DomainError("WL_NODE_NOT_FOUND", "日志机不存在")
    caps = node.caps_json if isinstance(node.caps_json, dict) else {}
    rport = int(caps.get("raw_tcp_port") or 9001)
    token = caps.get("local_token") or ""
    res = UartProber().probe(node.ip, rport, token=token, full=True)
    res.sn = board_sn(res.sn)
    if not res.reachable_l3 or (res.mac is None and res.sn is None):
        raise DomainError("WL_UART_NO_IDENTITY",
                          "uart 未取到 MAC/SN，无法注册",
                          {"extra": res.extra})
    ownership.lock_nodes(session, [node_id])
    shell_ip = (res.extra or {}).get("shell_ip")
    now = utcnow()

    existing = None
    if res.mac:
        existing = _device_by_usable_mac(session, res.mac)
    if existing is None and res.sn:
        existing = session.query(Device).filter_by(sn=res.sn).first()

    if existing is not None:
        from app.domain import network_identity
        device = existing
        if device.device_id in network_identity.active_ids(session):
            raise DomainError("DEVICE_IN_USE", "设备在用，不能改绑")
        if res.sn and device.sn and res.sn != device.sn:
            raise DomainError("IDENTITY_CONFLICT", "MAC 与 SN 指向不同设备")
        if res.mac and not device.mac:
            device.mac = res.mac
        if res.sn:
            device.sn = res.sn
        if network_identity.management_ip(shell_ip) and (not device.ip or res.mac == device.mac):
            device.ip = shell_ip
        matched = "existing"
    else:
        device = Device(
            device_id=new_device_id(),
            display_name=f"uart-{res.sn or res.mac}",
            mac=res.mac, sn=res.sn,
            position_code=position_code, owner=owner or actor or "system",
            status=DeviceStatus.PENDING, health_level=HealthLevel.L3,
            registered_by=actor,
            register_channel=RegisterChannel.WIRELOG_UART,
            source="real", ip=shell_ip,
            last_seen_at=now, created_at=now,
        )
        session.add(device)
        session.flush()
        matched = "new"

    binding = _get_or_create_binding(session, node_id, int(slot))
    ownership.require_free(session, binding, device.device_id)
    binding.auto_device_id = binding.bound_device_id = device.device_id
    binding.shell_reachable = True
    if res.mac:
        binding.shell_mac = res.mac
    if shell_ip:
        binding.shell_ip = shell_ip
    binding.last_checked_at = now
    _audit(session, node_id, "uart_register", actor=actor,
           detail={"device": device.device_id, "matched": matched})
    session.commit()
    return {"device_id": device.device_id, "matched": matched,
            "mac": res.mac, "sn": res.sn, "shell_ip": shell_ip}


def _get_or_create_binding(session, node_id, slot):
    binding = (session.query(WireLogPortBinding)
               .filter_by(node_id=node_id, slot=slot).one_or_none())
    if binding is None:
        binding = WireLogPortBinding(node_id=node_id, slot=slot)
        session.add(binding)
    return binding


@ownership.serialized
def reconcile_identity(session, node_id, slot, observed, actor=None):
    """全量探测后按 MAC/SN 锚定身份，处理 IP 漂移与物理串口换位（ADR-9）。

    observed: dict(mac, sn, ip, reachable)。
    """
    binding = _get_or_create_binding(session, node_id, int(slot))
    now = utcnow()
    binding.shell_reachable = bool(observed.get("reachable"))
    binding.last_checked_at = now
    device_id = binding.bound_device_id
    if ownership.protected(session, binding):
        binding.probe_json = json.dumps({"identity": observed})
        if binding.com_name:
            from app.models import PortIdentity
            rec = session.get(PortIdentity, (node_id, binding.com_name))
            if rec:
                rec.observed = binding.probe_json
        binding.shell_mac = observed.get("mac")
        from app.domain import association, network_identity
        device = session.get(Device, device_id) if device_id else None
        session.flush()
        info = association.inspect_port(session, binding, device, network_identity.active_ids(session)) if device else {}
        session.commit()
        if not device_id:
            return {"action": "unbound", "reason": "reserved wiring"}
        verified = info.get("match_level") == "verified" and not info.get("owner_conflicts")
        return {"action": "kept" if verified else "conflict", "reason": info.get("reason", "reserved wiring")}
    if device_id is None:
        if observed.get("mac"):
            binding.shell_mac = observed["mac"]
        if observed.get("ip"):
            binding.shell_ip = observed["ip"]
        session.commit()
        return {"action": "unbound", "reason": "no anchored device"}

    device = session.get(Device, device_id)
    if device is None:
        binding.bound_device_id = None
        session.commit()
        return {"action": "freed", "reason": "anchored device missing"}

    mac = observed.get("mac")
    sn = board_sn(observed.get("sn"))
    ip = observed.get("ip")
    from app.domain import network_identity
    from app.domain.identity import mac_match_key
    if device.device_id in network_identity.active_ids(session):
        session.commit()
        return {"action": "kept", "reason": "in use"}
    owner = _device_by_usable_mac(session, mac)
    same_mac = owner is not None and owner.device_id == device.device_id
    same_sn = sn and device.sn == sn
    if (same_mac and sn and device.sn and sn != device.sn) or (same_sn and owner and not same_mac):
        session.commit()
        return {"action": "conflict", "reason": "MAC/SN conflict"}

    # MAC 与 SN 都对不上 → 物理串口换位，该路转自由串口
    if not same_mac and not same_sn:
        binding.bound_device_id = None
        binding.shell_mac = None
        binding.shell_ip = None
        _audit(session, node_id, "port_freed", actor=actor,
               detail={"slot": slot, "old_device": device_id,
                       "observed_mac": mac})
        session.commit()
        return {"action": "freed", "reason": "identity changed"}

    if mac and not same_mac:
        device.mac = mac
    if sn and not same_sn:
        device.sn = sn
    binding.shell_mac = mac or binding.shell_mac
    alias = same_mac and mac_match_key(mac) != mac_match_key(device.mac)
    if ip and device.ip != ip and not alias and network_identity.management_ip(ip):
        old_ip = device.ip
        device.ip = ip
        binding.shell_ip = ip
        _audit(session, node_id, "ip_drift", actor=actor,
               detail={"device": device_id, "old_ip": old_ip, "new_ip": ip})
    elif ip:
        binding.shell_ip = ip
    session.commit()
    return {"action": "anchored", "device_id": device_id}


def _completeness(device):
    fields = ("mac", "sn", "ip", "model_class", "display_name",
              "position_code", "owner", "android_version", "build_fingerprint")
    return sum(1 for f in fields if getattr(device, f, None))


def merge_mac_conflicts(session, actor=None):
    """同 MAC 多设备归并：按是否有活动租约决定删/留（ADR-9）。"""
    from app.models import Lease, LeaseState
    from app.domain.patrol import _has_active_lease

    merged = []
    rows = session.query(Device).filter(Device.mac.isnot(None)).all()
    groups = {}
    for d in rows:
        groups.setdefault(d.mac, []).append(d)
    for mac, devices in groups.items():
        if len(devices) < 2:
            continue
        occupied = [d for d in devices if _has_active_lease(session, d.device_id)]
        if occupied:
            keep = occupied[0]
            drop = [d for d in devices if d.device_id != keep.device_id]
        else:
            devices_sorted = sorted(devices, key=_completeness, reverse=True)
            keep = devices_sorted[0]
            drop = devices_sorted[1:]
        for d in drop:
            (session.query(WireLogPortBinding)
             .filter_by(bound_device_id=d.device_id)
             .update({"bound_device_id": None}, synchronize_session=False))
            _audit(session, None, "mac_merge", actor=actor,
                   detail={"mac": mac, "kept": keep.device_id,
                           "dropped": d.device_id,
                           "reason": "occupied" if occupied else "less_complete"})
            session.delete(d)
        merged.append({"mac": mac, "kept": keep.device_id,
                       "dropped": [d.device_id for d in drop]})
    session.commit()
    return {"merged": merged}


def mark_enroll_result(session, node_id, result, detail=None):
    rec = (session.query(WireLogEnrollment)
           .filter_by(node_id=node_id).order_by(WireLogEnrollment.id.desc()).first())
    if rec:
        rec.result = result
        if detail:
            rec.detail = detail
    _audit(session, node_id, "enroll_result", result=result, detail={"detail": detail})
    session.commit()


# ------------------------------------------------------------- 鉴权

def _auth_node(session, token):
    if not token:
        raise DomainError("WL_UNAUTHORIZED", "缺少 node token")
    node = (session.query(WireLogNode)
            .filter_by(node_token_hash=hash_token(token)).one_or_none())
    if node is None:
        raise DomainError("WL_UNAUTHORIZED", "node token 无效")
    if node.status == "retired":
        raise DomainError("WL_NODE_RETIRED", "日志机已退役")
    return node


# ------------------------------------------------------------- 反向签名（ADR-6）

def sign_response(session, token, nonce, data):
    """对返回节点的 body 做 HMAC-SHA256，签名串: ts|nonce|body。

    返回 (compact_body, headers)；设备侧用 wlhmac 校验时间窗与签名。
    """
    node = _auth_node(session, token)
    if not node.hmac_key:
        raise DomainError("WL_NO_HMAC_KEY", "节点未配置 hmac key")
    ts = str(int(time.time()))
    body = json.dumps(data, separators=(",", ":"), ensure_ascii=False)
    msg = f"{ts}|{nonce}|{body}".encode("utf-8")
    key_bytes = bytes.fromhex(node.hmac_key)  # 与设备 wlhmac 的 hex 解码一致
    sig = hmac_mod.new(key_bytes, msg, hashlib.sha256).hexdigest()
    return body, {"X-WL-Ts": ts, "X-WL-Nonce": nonce, "X-WL-Sig": sig}


def _upsert_binding(session, node, port):
    slot = int(port.get("slot", 0))
    binding = (session.query(WireLogPortBinding)
               .filter_by(node_id=node.node_id, slot=slot).one_or_none())
    if binding is None:
        binding = WireLogPortBinding(node_id=node.node_id, slot=slot)
        session.add(binding)
    binding.tty_name = port.get("tty")
    binding.baud = int(port.get("baud", 115200))
    # 去抖：节点在线时单次串口探测失败不立即降级（串口读失败≠shell 宕机），
    # 保留上一次成功状态；节点离线（心跳超时）时状态机另行判定。
    new_reachable = bool(port.get("shell_reachable", False))
    if not new_reachable and binding.shell_reachable and node.status == "online":
        pass
    else:
        binding.shell_reachable = new_reachable
    if port.get("shell_mac"):
        binding.shell_mac = port["shell_mac"]
    if port.get("shell_ip"):
        binding.shell_ip = port["shell_ip"]
    # v0.32：TCP COM 资源接入。endpoint 是客户端直连地址，com 是宿主侧物理口名，
    # probe 是宿主自检快照（能否打开 / 多久收到回包 / 读到的标识）。
    # endpoint 可为空串（契约：取不到就传空串、禁止补造）；键存在才更新，避免
    # 心跳增量未带该字段时误清旧值。
    if "endpoint" in port:
        ep = str(port.get("endpoint") or "").strip()
        binding.endpoint = ep or None
    com = port.get("com") or port.get("port_name") or port.get("com_name")
    if com:
        normalized = ownership.port_name(str(com))
        if any(p.slot != slot and ownership.normalize(p.com_name) == ownership.normalize(normalized)
               for p in session.query(WireLogPortBinding).filter_by(node_id=node.node_id)):
            raise DomainError("WL_PORT_CONFLICT", "COM 已存在于其他路")
        ownership.guard_name(session, binding, normalized)
        binding.com_name = normalized
    if port.get("health_state"):
        binding.health_state = str(port["health_state"])
    if port.get("probe") is not None:
        binding.probe_json = json.dumps(port["probe"], ensure_ascii=False)[:8000]
    binding.last_checked_at = utcnow()
    session.flush()
    return binding


# ------------------------------------------------------------- 注册/心跳


@ownership.serialized
def register(session, token, payload):
    node = _auth_node(session, token)
    ownership.lock_nodes(session, [node.node_id])
    now = utcnow()
    node.ip = payload.get("ip")
    node.sw_version = payload.get("sw_version")
    node.caps_json = payload.get("caps")
    node.last_heartbeat_at = now
    node.status = "online"
    for port in payload.get("ports", []):
        binding = _upsert_binding(session, node, port)
        _maybe_auto_bind(session, binding, port)
    _audit(session, node.node_id, "register", actor=node.ip,
           detail={"ports": len(payload.get("ports", []))})
    session.commit()
    return {
        "node_id": node.node_id,
        "heartbeat_interval_s": HEARTBEAT_INTERVAL_S,
        "config": node.config_json or {},
    }


@ownership.serialized
def heartbeat(session, token, payload):
    node = _auth_node(session, token)
    ownership.lock_nodes(session, [node.node_id])
    node.last_heartbeat_at = utcnow()
    node.status = "online"
    if payload.get("ip"):
        node.ip = payload["ip"]
    for port in payload.get("ports", []):
        binding = _upsert_binding(session, node, port)
        _maybe_auto_bind(session, binding, port)
    session.commit()
    return {
        "node_id": node.node_id,
        "config": node.config_json or {},
    }


def report_event(session, token, event):
    node = _auth_node(session, token)
    _audit(session, node.node_id, event.get("action", "event"),
           actor=node.ip, result=event.get("result"), detail=event)
    session.commit()
    return {"ok": True}


# ------------------------------------------------------------- MAC 闭环（R-3）

def _device_by_usable_mac(session, mac: str | None):
    """按归一化可用 MAC 命中非 retired 设备；占位 MAC 不绑。"""
    from app.domain.identity import is_usable_mac, mac_match_key
    if not is_usable_mac(mac):
        return None
    want = mac_match_key(mac)
    for cand in (
        session.query(Device)
        .filter(Device.mac.isnot(None), Device.status != DeviceStatus.RETIRED)
        .all()
    ):
        if is_usable_mac(cand.mac) and mac_match_key(cand.mac) == want:
            return cand
    from app.models import DeviceMacAlias
    return (session.query(Device).join(DeviceMacAlias)
            .filter(DeviceMacAlias.mac_key == want,
                    Device.status.notin_([DeviceStatus.RETIRED, DeviceStatus.IGNORED])).first())


def _maybe_auto_bind(session, binding, port):
    """shell 实测 MAC 命中 device.mac 则建立绑定（未命中不动，待人工）。

    归一化比较；排除 retired 与占位 MAC。
    """
    mac = (port.get("shell_mac") or "").strip().lower()
    if not mac or binding.bound_device_id:
        return
    from app.domain import association, network_identity
    hits = association.matches(session, mac, None)
    if len(hits) == 1:
        device = hits[0]
        info = association.inspect_port(session, binding, device, network_identity.active_ids(session))
        if ownership.protected(session, binding) or not info["can_bind"] or info["conflict"]:
            return
        binding.bound_device_id = device.device_id
        binding.auto_device_id = device.device_id
        binding.health_state = "ok"
        _audit(session, binding.node_id, "auto_bind",
               detail={"slot": binding.slot, "device": device.device_id})


@ownership.serialized
@ownership.guard_holders
def bind_port(session, node_id, slot, device_id=None, actor=None, confirm=False, *, expected=None, unbind=False):
    binding = (session.query(WireLogPortBinding)
               .filter_by(node_id=node_id, slot=int(slot)).one_or_none())
    if binding is None:
        raise DomainError("WL_BINDING_NOT_FOUND", f"路 {slot} 不存在")
    from app.domain import comres
    if (binding.allocated_by or "").startswith("debug:") and comres._is_allocated(binding):
        raise DomainError("PORT_BUSY", "调试租约占用中，不能改绑")
    from app.domain import association
    from app.domain.serial_link import reconcile_devices
    if device_id is None:
        if unbind or expected is not None or not binding.shell_mac:
            raise DomainError("WL_NO_MAC", "缺少目标设备或 MAC")
        hits = association.matches(session, binding.shell_mac, None)
        if len(hits) != 1:
            raise DomainError("WL_DEVICE_NOT_FOUND", "MAC 未唯一匹配到注册设备")
        device_id = hits[0].device_id
    if not isinstance(device_id, str) or session.get(Device, device_id) is None:
        raise DomainError("WL_DEVICE_NOT_FOUND", "目标设备不存在")
    evidence = association.guard(session, binding, device_id, expected, confirm, unbind)
    if unbind:
        device_id = None
    old = binding.bound_device_id
    ownership.mark(session, binding, device_id)
    reconcile_devices(session, [old, device_id])
    _audit(session, node_id, "bind_port", actor=actor,
           detail={"slot": slot, "device": device_id, "previous": old, "force": False, "evidence": evidence})
    session.commit()
    return {"node_id": node_id, "slot": slot, "device_id": device_id}


def _get_binding_or_raise(session, node_id, slot):
    binding = (session.query(WireLogPortBinding)
               .filter_by(node_id=node_id, slot=int(slot)).one_or_none())
    if binding is None:
        raise DomainError("WL_BINDING_NOT_FOUND", f"路 {slot} 不存在")
    return binding


# ------------------------------------------------------------- 配置下发

def set_config(session, node_id, config, actor=None):
    node = session.get(WireLogNode, node_id)
    if node is None:
        raise DomainError("WL_NODE_NOT_FOUND", "日志机不存在")
    node.config_json = config
    _audit(session, node_id, "set_config", actor=actor, detail=config)
    session.commit()
    return {"node_id": node_id, "config": node.config_json}


# ------------------------------------------------------------- 查询

def _config_dict(node) -> dict:
    cfg = getattr(node, "config_json", None)
    return dict(cfg) if isinstance(cfg, dict) else {}


def _config_http_port(cfg: dict) -> int | None:
    raw = cfg.get("http_port")
    if raw is None or raw == "":
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _console_url_effective(node, cfg: dict | None = None) -> str:
    """优先客户端上报的 console_url；否则用 advertise_host|ip + http_port 拼接。"""
    cfg = cfg if cfg is not None else _config_dict(node)
    reported = str(cfg.get("console_url") or "").strip()
    if reported:
        return reported
    host = str(cfg.get("advertise_host") or "").strip() or (node.ip or "")
    host = str(host).strip()
    http_port = _config_http_port(cfg)
    if not host or http_port is None:
        return ""
    return f"http://{host}:{http_port}/"


def _registered_location(node) -> str | None:
    """deskserialhub 0.4.61+ 物理登记位置（config_json.location）。"""
    cfg = _config_dict(node)
    raw = cfg.get("location")
    if raw is None:
        return None
    text = str(raw).strip()
    return text[:64] if text else None


def _node_location(node) -> dict:
    """节点详情顶层 location（deskserialhub 0.4.55+ 外部视角）。

    0.4.61+：``location`` 键为物理登记位置字符串；其余为接入视角字段。
    """
    cfg = _config_dict(node)
    tcp_base = cfg.get("tcp_base_port")
    tcp_count = cfg.get("tcp_port_count")
    try:
        tcp_base = int(tcp_base) if tcp_base is not None and tcp_base != "" else None
    except (TypeError, ValueError):
        tcp_base = None
    try:
        tcp_count = int(tcp_count) if tcp_count is not None and tcp_count != "" else None
    except (TypeError, ValueError):
        tcp_count = None
    platform = cfg.get("platform")
    if isinstance(platform, str):
        platform = platform.strip() or None
    else:
        platform = None
    return {
        # 物理登记位置字符串（无则 None；旧客户端未上报）
        "location": _registered_location(node),
        "machine_name": node.display_name,
        "ip": node.ip,
        "advertise_host": (str(cfg["advertise_host"]).strip()
                           if cfg.get("advertise_host") else None),
        "console_url": (str(cfg["console_url"]).strip()
                        if cfg.get("console_url") else None),
        "console_url_effective": _console_url_effective(node, cfg),
        "tcp_base_port": tcp_base,
        "tcp_port_count": tcp_count,
        "platform": platform,
        "reported_at": (node.last_heartbeat_at.isoformat()
                        if node.last_heartbeat_at else None),
    }


def list_nodes(session):
    from app.domain import comres_apply
    apply_rows = comres_apply.auth_rows_by_node(session)
    nodes = session.query(WireLogNode).all()
    return [_node_brief(session, n, apply_rows=apply_rows) for n in nodes]


def _plain_node_token(node: WireLogNode) -> str | None:
    """从节点密文还原明文 token（管理面复制用）。"""
    if not getattr(node, "token_cipher", None):
        return None
    try:
        return decrypt_secret(node.token_cipher)
    except ValueError:
        return None


def get_node(session, node_id, *, include_token=True):
    from app.domain import comres_apply
    node = session.get(WireLogNode, node_id)
    if node is None:
        raise DomainError("WL_NODE_NOT_FOUND", "日志机不存在")
    apply_rows = comres_apply.auth_rows_by_node(session)
    bindings = (session.query(WireLogPortBinding)
                .filter_by(node_id=node_id).all())
    plain = _plain_node_token(node) if include_token else None
    # 兼容：apply 签发但节点尚未回填 cipher 时从申请表取
    if include_token and plain is None:
        from app.models import WireLogClientApply
        row = (
            session.query(WireLogClientApply)
            .filter_by(issued_node_id=node_id, status="approved")
            .order_by(WireLogClientApply.approved_at.desc())
            .first()
        )
        if row and row.token_cipher:
            try:
                plain = decrypt_secret(row.token_cipher)
                if plain and not node.token_cipher:
                    node.token_cipher = row.token_cipher
                    session.commit()
            except ValueError:
                plain = None
    return {
        **_node_brief(session, node, apply_rows=apply_rows),
        "node_token": plain,  # 管理面复制；无密文时为 null
        "node_token_masked": (
            f"{node.token_prefix}…" if node.token_prefix else None
        ),
        "caps": public_caps(node),
        "config": node.config_json,
        "location": _node_location(node),
        "ports": [_port_occupancy_fields(b) | _port_fingerprint_fields(b) | {
            "slot": b.slot, "tty": b.tty_name, "baud": b.baud,
            "endpoint": b.endpoint, "com_name": b.com_name,
            "tcp_port": b.tcp_port, "node_ip": node.ip,
            "probe": _json_or_none(b.probe_json),
            "shell_reachable": b.shell_reachable, "shell_mac": b.shell_mac,
            "shell_ip": b.shell_ip, "bound_device_id": b.bound_device_id,
            "bound_device": _device_summary(session, b.bound_device_id),
            "health_state": b.health_state,
            "last_checked_at": (b.last_checked_at.isoformat()
                                if b.last_checked_at else None),
            "reach_ok": b.reach_ok, "reach_error": b.reach_error,
            "reach_checked_at": (b.reach_checked_at.isoformat()
                                 if b.reach_checked_at else None),
        } for b in bindings],
    }


def _port_occupancy_fields(binding) -> dict:
    """F6：节点详情端口项补 allocated / bound / allocated_by。"""
    from app.domain import comres
    view = comres._port_allocated_view(binding)
    return {
        "allocated": view["allocated"],
        "bound": view["bound"],
        "allocated_by": view["allocated_by"],
        "allocated_expire": view["allocated_expire"],
    }


def _port_fingerprint_fields(binding) -> dict:
    """节点详情端口项补 fingerprint / fp_verdict（t981）。"""
    fp = _json_or_none(binding.fingerprint_json)
    if not isinstance(fp, dict):
        fp = None
    return {
        "fingerprint": fp,
        "fp_verdict": fp.get("verdict") if isinstance(fp, dict) else None,
    }


def _device_summary(session, device_id):
    if not device_id:
        return None
    d = session.get(Device, device_id)
    if d is None:
        return None
    return {
        "device_id": d.device_id, "name": d.display_name,
        "status": d.status, "health_level": d.health_level,
        "mac": d.mac, "ip": d.ip, "sn": d.sn,
    }


def public_caps(node) -> dict:
    """对外展示用的 caps：**剥掉 local_token（主 token）**。

    主 token 是本机管理通道凭据（TRES 用它写派生票），任何 agent/Web 用户都不该拿到；
    只暴露「有没有配」这一位布尔，方便排障区分"未上报"和"上报了空值"。
    """
    caps = node.caps_json if isinstance(node.caps_json, dict) else {}
    if isinstance(node.caps_json, str):
        import json as _json
        try:
            parsed = _json.loads(node.caps_json)
            caps = parsed if isinstance(parsed, dict) else {}
        except (ValueError, TypeError):
            caps = {}
    safe = {k: v for k, v in caps.items() if k != "local_token"}
    safe["local_token_present"] = bool(str(caps.get("local_token") or "").strip())
    return safe


def node_display_client_version(node) -> str | None:
    """节点展示用客户端版本：优先 ``client_app_version``，缺失回退 ``sw_version``。"""
    app_ver = getattr(node, "client_app_version", None)
    if app_ver is not None and str(app_ver).strip():
        return str(app_ver).strip()
    sw = getattr(node, "sw_version", None)
    if sw is not None and str(sw).strip():
        return str(sw).strip()
    return None


def _node_brief(session, node, auth_map=None, apply_rows=None):
    """节点摘要；auth_status/auth_source 统一口径（apply / token / none）。

    status 为 online/stale 时按心跳年龄只读覆盖为 stale（不写库）。
    """
    from app.domain import comres_apply
    from app.domain import comres_prune

    apply_row = apply_rows.get(node.node_id) if apply_rows is not None else None
    auth_status, auth_source = comres_apply.resolve_node_auth(node, apply_row)
    # 兼容旧调用：仅传 auth_map（status 字符串）时按 apply 覆盖
    if apply_row is None and auth_map is not None and node.node_id in auth_map:
        auth_status = auth_map[node.node_id] or "none"
        auth_source = "apply" if auth_status != "none" else "none"

    now = utcnow()
    hb_interval = comres_prune.node_heartbeat_interval_s(node)
    hb_timeout = comres_prune.node_stale_timeout_s(node)
    hb_age = None
    status = node.status
    if node.last_heartbeat_at is not None:
        hb_age = int((now - node.last_heartbeat_at).total_seconds())
        if (status or "") in ("online", "stale") and hb_age > hb_timeout:
            status = "stale"

    cfg = _config_dict(node)
    advertise_host = cfg.get("advertise_host")
    advertise_host = str(advertise_host).strip() if advertise_host else None
    console_url = cfg.get("console_url")
    console_url = str(console_url).strip() if console_url else None
    return {
        "node_id": node.node_id, "display_name": node.display_name,
        "model_class": node.model_class, "status": status,
        "ip": node.ip, "sw_version": node.sw_version,
        "client_app_version": node.client_app_version,
        # 1.2.4：列表/详情展示优先 client_app_version，缺失回退 sw_version
        "display_client_version": node_display_client_version(node),
        "app_channel": node.client_app_channel,
        "app_build": node.client_app_build,
        "version_too_old": int(getattr(node, "version_too_old", 0) or 0),
        "token_prefix": node.token_prefix,
        "auth_status": auth_status,
        "auth_source": auth_source,
        "last_heartbeat_at": node.last_heartbeat_at.isoformat()
        if node.last_heartbeat_at else None,
        "heartbeat_age_s": hb_age,
        "heartbeat_interval_s": hb_interval,
        "heartbeat_timeout_s": hb_timeout,
        # deskserialhub 0.4.55+：列表列直接渲染用
        "advertise_host": advertise_host or None,
        "console_url": console_url or None,
        "http_port": _config_http_port(cfg),
        "console_url_effective": _console_url_effective(node, cfg),
        # deskserialhub 0.4.61+：物理登记位置（列表「位置」列）
        "location": _registered_location(node),
    }


def device_bindings(session, device_id):
    """返回某设备当前经 WireLog 绑定的全部串口（join 节点信息，不加表）。"""
    rows = (session.query(WireLogPortBinding)
            .filter_by(bound_device_id=device_id).all())
    out = []
    for b in rows:
        node = session.get(WireLogNode, b.node_id)
        endpoint = b.endpoint or ""
        tcp_port = None
        if endpoint and ":" in endpoint:
            try:
                tcp_port = int(endpoint.rsplit(":", 1)[1])
            except ValueError:
                tcp_port = None
        out.append({
            "node_id": b.node_id,
            "node_display": node.display_name if node else None,
            "node_status": node.status if node else None,
            "node_ip": node.ip if node else None,
            "slot": b.slot, "tty": b.tty_name, "baud": b.baud,
            "com_name": b.com_name or b.tty_name,
            "endpoint": endpoint, "tcp_port": tcp_port,
            "shell_reachable": b.shell_reachable,
            "shell_mac": b.shell_mac, "shell_ip": b.shell_ip,
            "health_state": b.health_state,
            "last_checked_at": (b.last_checked_at.isoformat()
                                if b.last_checked_at else None),
        })
    return out


def audit_tail(session, node_id=None, limit=50):
    q = session.query(WireLogAudit)
    if node_id:
        q = q.filter_by(node_id=node_id)
    rows = q.order_by(WireLogAudit.id.desc()).limit(int(limit)).all()
    return [
        {"id": r.id, "node_id": r.node_id, "action": r.action,
         "actor": r.actor, "result": r.result, "detail": r.detail,
         "created_at": r.created_at.isoformat() if r.created_at else None}
        for r in reversed(rows)
    ]


def refresh_status(session):
    """按心跳时间把超时节点标 stale（可由巡检周期调用）。

    契约 §2.5：距 last_heartbeat_at > 180s → stale；offline 仅由节点上报或人工置位，
    不得因一次心跳超时直接 offline。
    """
    now = utcnow()
    for node in session.query(WireLogNode).filter(
            WireLogNode.status.in_(("online", "stale"))):
        if not node.last_heartbeat_at:
            continue
        age = (now - node.last_heartbeat_at).total_seconds()
        if age > STALE_AFTER_S:
            node.status = "stale"
    session.commit()


# ---------------------------------------------------- v0.32 TCP COM 资源接入

def provision_host(session, display_name=None, model_class=None,
                   operator=None, note=None, **_ignored):
    """开放登记：给串口宿主签发接入凭据（不需要 adb / fw_setenv）。

    .. deprecated:: t942
        管理面入口已移除；请走 ``POST /api/comres/apply``。接口保留兼容测试/脚本。

    明文 token 在返回值出现；库内存哈希 + Fernet 密文。未知关键字参数忽略。
    """
    now = utcnow()
    node_id = new_id("wl", 8)
    plain = new_token()
    node = WireLogNode(
        node_id=node_id,
        display_name=display_name or node_id,
        model_class=model_class,
        node_token_hash=hash_token(plain),
        token_prefix=token_prefix(plain),
        token_cipher=encrypt_secret(plain),
        hmac_key=secrets.token_hex(16),
        status="enrolled",
        provisioned_at=now,
        created_at=now,
    )
    session.add(node)
    session.flush()  # 先落父行，满足 wl_enrollment 外键
    session.add(WireLogEnrollment(
        node_id=node_id, operator=operator, uboot_var=None, result="ok",
        detail=note or "PC 串口宿主：token 直接下发到本地配置", created_at=now,
    ))
    _audit(session, node_id, "provision_host", actor=operator,
           detail={"model_class": model_class, "note": note})
    session.commit()
    return {
        "node_id": node_id,
        "node_token": plain,                       # 一次性明文
        "hmac_key": node.hmac_key,
        "register_url": "/api/wirelog/register",
        "heartbeat_url": "/api/wirelog/heartbeat",
        "heartbeat_interval_s": HEARTBEAT_INTERVAL_S,
    }


def _json_or_none(raw):
    if raw is None:
        return None
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        return raw


def _fp_net_all_down(net) -> bool:
    """net 段所有网卡 DOWN 或 MAC 全 00:00:00:00:00:00 → 残留假指纹（按 L2 处理）。"""
    nics = [n for n in (net or []) if isinstance(n, dict)]
    if not nics:
        return False
    zero = {"", "00:00:00:00:00:00", "ff:ff:ff:ff:ff:ff"}
    all_down = all(not n.get("up") for n in nics)
    all_zero = all(str(n.get("mac") or "").strip().lower() in zero for n in nics)
    return all_down or all_zero


def list_serial_resources(session, node_id=None):
    """串口资源清单：宿主 → 各路串口 → 是否已绑定设备。"""
    q = session.query(WireLogPortBinding)
    if node_id:
        q = q.filter(WireLogPortBinding.node_id == node_id)
    rows = q.order_by(WireLogPortBinding.node_id, WireLogPortBinding.slot).all()
    nodes = {n.node_id: n for n in session.query(WireLogNode).all()}
    out = []
    for r in rows:
        node = nodes.get(r.node_id)
        dev = session.get(Device, r.bound_device_id) if r.bound_device_id else None
        out.append({
            "node_id": r.node_id,
            "node_name": node.display_name if node else None,
            "node_status": node.status if node else None,
            "node_ip": node.ip if node else None,
            "slot": r.slot,
            "endpoint": r.endpoint,
            "com_name": r.com_name,
            "tty_name": r.tty_name,
            "baud": r.baud,
            "shell_reachable": r.shell_reachable,
            "shell_ip": r.shell_ip,
            "shell_mac": r.shell_mac,
            "health_state": r.health_state,
            "last_checked_at": (r.last_checked_at.isoformat()
                                if r.last_checked_at else None),
            "bound_device_id": r.bound_device_id,
            "bound_device": (None if dev is None else {
                "device_id": dev.device_id,
                "display_name": dev.display_name,
                "model_class": dev.model_class,
                "status": dev.status,
                "health_level": dev.health_level,
                "source": dev.source,
            }),
            "probe": _json_or_none(r.probe_json),
        })
    return out


@ownership.serialized
def create_device_from_binding(session, node_id, slot, owner=None,
                               display_name=None, position_code=None,
                               actor=None, model_class=None,
                               mac=None, sn=None, ip=None,
                               share_scope=None, allowed_emails=None,
                               allowed_agent_labels=None):
    """把一路串口落地成一台「以串口为主通道」的设备（ADB 可后补）。

    统一身份：优先写回串口指纹里的 MAC / SN / IP，使这台设备之后用 IP/ADB
    添加时能按同一身份命中，不会重复建机；若该 MAC/SN/IP 已属于现有设备，
    则只把这路串口挂到它名下（返回 ``result=existing``），不新建。

    这类设备靠 tcp com 探测判活（宿主每轮上报 shell_reachable）；
    补了 ADB 地址后由巡检优先走 ADB，ADB 不通再回落到串口。
    """
    binding = _get_binding_or_raise(session, node_id, slot)
    if binding.bound_device_id:
        dev = session.get(Device, binding.bound_device_id)
        if dev is not None and dev.status != DeviceStatus.RETIRED:
            raise DomainError(
                "WL_SLOT_ALREADY_BOUND",
                f"路 {slot} 已绑定设备 {binding.bound_device_id}",
            )

    probe = _json_or_none(binding.probe_json) or {}
    ident = probe.get("identity") or {}
    system = probe.get("system") or {}
    fp_mac = str(ident.get("mac") or "").strip().lower() or None
    fp_sn = str(ident.get("sn") or "").strip() or None
    fp_ip = str(ident.get("ip") or "").strip() or None
    # 不用 shell_mac 兜底：那是宿主本机网卡，会把宿主 MAC 写成设备 MAC。
    use_mac = str(mac or "").strip().lower() or fp_mac
    use_sn = board_sn(sn) or board_sn(fp_sn)
    use_ip = str(ip or "").strip() or fp_ip or binding.shell_ip

    # 机型：显式传入选；否则用指纹 project（板端常是 framex/qm10xd），
    # 只有命中机型字典才落库，避免把探测型号当 type_code。
    mc = str(model_class or "").strip() or None
    if mc is None:
        project = str(system.get("project") or "").strip().lower()
        mc = project if project and session.get(ProductType, project) is not None else None
    if mc is not None and session.get(ProductType, mc) is None:
        raise DomainError("UNKNOWN_MODEL", f"机型 {mc} 不在机型字典中")

    # 未达 L3 不允许添加（含“身份命中已有设备、只挂串口”路径）。
    node = session.get(WireLogNode, node_id)
    reachable = (node is not None and node.status == "online"
                 and (bool(binding.shell_reachable)
                      or (binding.health_state or "").lower() in ("online", "probed")))
    if not reachable:
        raise DomainError("SERIAL_NOT_L3",
                          "串口未达到 L3（节点不在线或串口不可达），请先手动探测")
    # 自动探测（COMRes 上报）与手动探测的 ok 指纹均可建机；只要 identity 有
    # mac/sn/ip 任一即可。verdict=partial（半截指纹）或 net 段显示所有网卡
    # DOWN / MAC 全 0 的残留假指纹不算有效身份，按 L2 拒绝。
    if probe.get("verdict") == "partial" or _fp_net_all_down(probe.get("net")):
        raise DomainError("SERIAL_NOT_L3",
                          "串口指纹为 partial/网卡全 DOWN 的残留假指纹，请先手动探测核验")
    if not any((use_mac, use_sn, use_ip)):
        raise DomainError("SERIAL_NOT_L3",
                          "串口未取到 MAC/SN/IP，无法达到 L3；请先手动探测或补身份")

    # 同一台设备：按 MAC → SN → IP 命中非 retired 现有记录就只挂串口，不重复建机。
    # MAC 与 identity.mac_match_key 对齐（去冒号/横线/空白 → 12 位 hex），
    # 占位 MAC 不作匹配键；非 retired 未命中时再复用唯一 retired。
    from app.domain.comres import _reuse_retired_by_identity
    from app.domain.identity import is_usable_mac, mac_match_key
    existing = _device_by_usable_mac(session, use_mac)
    if existing and use_sn and existing.sn and existing.sn != use_sn:
        raise DomainError("IDENTITY_CONFLICT", "网卡与设备 SN 不一致")
    if existing is None and use_sn:
        existing = (session.query(Device)
                    .filter(Device.sn == use_sn,
                            Device.status != DeviceStatus.RETIRED).first())
    from app.domain.network_identity import management_ip
    if existing is None and use_ip and management_ip(use_ip) and not (use_sn or is_usable_mac(use_mac)):
        existing = (session.query(Device)
                    .filter(Device.ip == use_ip,
                            Device.status != DeviceStatus.RETIRED).first())
    if existing is None:
        existing = _reuse_retired_by_identity(
            session, mac=use_mac, sn=use_sn, ip=None if use_sn or is_usable_mac(use_mac) else use_ip,
        )

    now = utcnow()
    if existing is not None:
        # v0.54.37：人工串口登记命中忽略名单 → 清 tombstone 并复活 ignored 记录
        # （人工入口不拦；心跳自动建档路径不走本函数）
        from app.domain.catalog import _clear_tombstones_for_device
        _clear_tombstones_for_device(session, existing, actor or "manual-enroll")
        ownership.require_free(session, binding, existing.device_id)
        ownership.mark(session, binding, existing.device_id)
        if existing.ip is None and use_ip:
            existing.ip = use_ip
        # MAC 单向：空/占位 + 可用 probe 才写
        if (not existing.mac or not is_usable_mac(existing.mac)) and is_usable_mac(use_mac):
            existing.mac = use_mac
        if existing.sn is None and use_sn:
            existing.sn = use_sn
        if existing.model_class is None and mc:
            existing.model_class = mc
        _audit(session, node_id, "bind_serial_to_existing", actor=actor,
               detail={"slot": slot, "device": existing.device_id,
                       "matched_mac": use_mac, "matched_ip": use_ip})
        session.commit()
        return {"result": "existing", "device_id": existing.device_id,
                "node_id": node_id, "slot": slot,
                "display_name": existing.display_name,
                "identity": {"mac": existing.mac, "sn": existing.sn,
                             "ip": existing.ip}}

    # INSERT 前再防撞一次（含 retired）：同 mac/sn 已被占用则复用，避免唯一索引 500
    collided = _reuse_retired_by_identity(
        session, mac=use_mac, sn=use_sn, ip=None,
    )
    if collided is not None:
        ownership.require_free(session, binding, collided.device_id)
        ownership.mark(session, binding, collided.device_id)
        if collided.ip is None and use_ip:
            collided.ip = use_ip
        if collided.model_class is None and mc:
            collided.model_class = mc
        _audit(session, node_id, "bind_serial_to_existing", actor=actor,
               detail={"slot": slot, "device": collided.device_id,
                       "matched_mac": use_mac, "matched_ip": use_ip,
                       "basis": "collision_reuse_retired"})
        session.commit()
        return {"result": "existing", "device_id": collided.device_id,
                "node_id": node_id, "slot": slot,
                "display_name": collided.display_name,
                "identity": {"mac": collided.mac, "sn": collided.sn,
                             "ip": collided.ip}}

    # v0.54.8（#8436）：串口建机默认名同样优先机型展示名，COM@node 仅兜底。
    product_display = None
    if mc:
        pt_row = session.get(ProductType, mc)
        if pt_row is not None:
            product_display = (pt_row.display_name or "").strip() or None
    name, _name_source = resolve_device_display_name(
        explicit_display_name=display_name,
        product_display_name=product_display,
        model_class=mc,
        position_code=position_code,
        fallback=(
            f"{binding.com_name or binding.tty_name or ('slot' + str(slot))}@{node_id}"
        ),
    )
    device = Device(
        device_id=new_device_id(),
        display_name=name,
        model_class=mc,
        owner=owner or actor or "system",
        position_code=position_code,
        mac=use_mac,
        sn=use_sn,
        ip=use_ip,
        adb_port=5555,
        status=DeviceStatus.AVAILABLE if reachable else DeviceStatus.PENDING,
        health_level=HealthLevel.L3 if reachable else HealthLevel.L0,
        last_seen_at=now if reachable else None,
        registered_by=actor,
        register_channel=RegisterChannel.SERIAL_HOST,
        source="serial",
        created_at=now,
    )
    session.add(device)
    _apply_share(device, share_scope, allowed_emails, allowed_agent_labels)
    session.flush()
    ownership.require_free(session, binding, device.device_id)
    ownership.mark(session, binding, device.device_id)
    _audit(session, node_id, "create_device_from_serial", actor=actor,
           detail={"slot": slot, "device": device.device_id,
                   "endpoint": binding.endpoint, "com": binding.com_name,
                   "mac": use_mac, "sn": use_sn, "ip": use_ip})
    session.commit()
    return {"result": "created", "device_id": device.device_id,
            "node_id": node_id, "slot": slot, "display_name": name,
            "source": "serial",
            "identity": {"mac": use_mac, "sn": use_sn, "ip": use_ip}}


@ownership.serialized
@ownership.guard_holders
def detach_binding(session, node_id, slot, actor=None):
    """解绑：把该路串口从设备上摘下来（设备本体不删）。"""
    binding = _get_binding_or_raise(session, node_id, slot)
    old = binding.bound_device_id
    evidence = None
    if old:
        from app.domain import association
        from app.domain.serial_link import reconcile_devices
        evidence = association.guard(session, binding, old, None, True, True)
        ownership.mark(session, binding, None)
        reconcile_devices(session, [old])
    _audit(session, node_id, "detach_serial_slot", actor=actor,
           detail={"slot": slot, "detached_device_id": old, "force": False, "evidence": evidence})
    session.commit()
    return {"node_id": node_id, "slot": slot, "detached_device_id": old}


@ownership.serialized
@ownership.guard_holders
def force_bind(session, node_id, body, actor):
    from app.domain import association, endpoint_update, network_identity, serial_link
    from app.models import DebugDevice
    did, reason = body.get("device_id"), body.get("reason")
    replace = body.get("replace")
    if (body.get("force") is not True or body.get("confirm") is not True
            or not isinstance(reason, str) or not reason.strip() or not isinstance(did, str)
            or "expected_owner_device_id" not in body or type(body.get("slot")) is not int
            or replace is not None and (not isinstance(replace, dict)
                or type(replace.get("slot")) is not int or not isinstance(replace.get("node_id"), str))):
        raise DomainError("BAD_PARAM", "请确认归属、目标及操作原因")
    nodes = {node_id}
    if replace:
        nodes.add(replace["node_id"])
    ownership.lock_nodes(session, nodes)
    for nid in sorted(nodes):
        endpoint_update.require_available(session, nid)
    b = _get_binding_or_raise(session, node_id, body["slot"])
    old = b.bound_device_id
    virtual = ownership.virtual(session, b)
    profile = None
    if virtual:
        session.refresh(virtual[0], with_for_update=True)
        profile = (session.query(DebugDevice).filter_by(device_id=virtual[0].device_id)
                   .with_for_update().populate_existing().first())
    target = network_identity.lock_idle(session, {old, did} - {None})[did]
    for device in sorted({old, did} - {None}):
        endpoint_update.require_device_available(session, device)
    active = network_identity.active_ids(session)
    info = association.inspect_port(session, b, target, active)
    if any(body.get("expected_" + k) != info[k] for k in ("owner_type", "owner_device_id", "revision")):
        raise DomainError("WL_PORT_CONFLICT", "归属或证据已变化，请刷新")
    if info["last_resource"]:
        raise DomainError("DEBUG_LAST_RESOURCE", "不能移除虚拟设备最后一项资源")
    if not info["can_force_rebind"] or bool(replace) != info["replace_required"]:
        raise DomainError("WL_PORT_CONFLICT", "资源不可换绑或需选择替换端口")
    if replace:
        other = _get_binding_or_raise(session, replace["node_id"], replace["slot"])
        check = association.inspect_port(session, other, target, active)
        if (other.bound_device_id != did or not check["can_force_rebind"]
                or replace.get("expected_revision") != check["revision"]):
            raise DomainError("WL_PORT_CONFLICT", "替换端口已变化")
        ownership.mark(session, other, None)
    if profile:
        ownership.detach_virtual(session, profile, virtual[0])
    ownership.mark(session, b, did)
    session.flush()
    serial_link.reconcile_devices(session, [old, did])
    _audit(session, node_id, "force_bind", actor=actor, detail=dict(
        slot=b.slot, device=did, previous=info["owner_device_id"], force=True, reason=reason.strip(),
        revision=info["revision"], version=b.ownership_version, evidence=info, replace=replace))
    session.commit()
    return dict(node_id=node_id, slot=b.slot, device_id=did)
