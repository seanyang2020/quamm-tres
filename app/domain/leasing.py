"""租约引擎（见 02 B 域、03 §4、05 §7 实现约定）。

- TTL + 主动续约 + 宽限期，不做高频心跳
- 释放 / 超期回收与"唤醒队首 offer"在同一事务内完成
- 活跃租约每台设备至多一条，由数据库部分唯一索引兜底防并发超发
"""
from __future__ import annotations

import json

import logging
from datetime import timedelta

from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.constants import (
    AGENT_CONTRACT_VERSION,
    DeviceStatus,
    HealthLevel,
    LeaseState,
    QueueState,
)
from app.config import settings
from app.domain import serial_ownership as ownership
from app.domain import audit, flash
from app.domain import device_acl, devicelock
from app.domain.probe import probe_device
from app.domain.catalog import DomainError
from app.domain.queueing import cancel, enqueue, find_head, position
from app.domain.notices import create_notice
from app.models import Device, Lease, Principal, ProductType, QueueEntry
from app.runtime_config import get_runtime_value
from app.security import AuthContext
from app.utils import new_lease_id, utcnow

logger = logging.getLogger("quamm-tres.leasing")


def _clean_agent_info(value) -> str | None:
    """调用方 Agent 自报身份（如 WorkBuddy/豆包，可带版本），截断到 128 字符。"""
    if value is None:
        return None
    text = str(value).strip()
    return text[:128] or None


def _ttl_minutes(session: Session, expected_minutes: int | None) -> int:
    lease_max = int(get_runtime_value(session, "lease_max_minutes"))
    lease_ttl = int(get_runtime_value(session, "lease_ttl_minutes"))
    if expected_minutes:
        return int(min(expected_minutes * 1.5, lease_max))
    return lease_ttl


def count_active_leases(session: Session, principal_id: int) -> int:
    from app.domain import debug
    return debug.active(session).filter_by(principal_id=principal_id).count() + (
        session.query(func.count(Lease.lease_id))
        .filter(Lease.principal_id == principal_id, Lease.state.in_(LeaseState.ACTIVE))
        .scalar()
        or 0
    )


def _serial_channels(session, lease):
    if not lease or lease.state != LeaseState.GRANTED:
        return []
    from app.domain import bundle
    try:
        return bundle.device_bundle(session, lease.device_id)["channels"]["serial"]
    except Exception:
        logger.exception("串口资源查询失败")
        return []


def _power_channels(session, lease, *, slots=None):
    """物理设备已启用电源通道（含绑定备注），供申请/票据结果使用。"""
    if not lease or lease.state != LeaseState.GRANTED:
        return []
    from app.domain import node_res, offline_power
    from app.models import PowerResBinding
    try:
        rows = (
            session.query(PowerResBinding)
            .filter(
                PowerResBinding.device_id == lease.device_id,
                PowerResBinding.enabled.is_(True),
            )
            .order_by(PowerResBinding.id)
            .all()
        )
        if lease.force_offline and slots is None:
            slots = offline_power.power_slots(session, rows).get(lease.device_id, {})
        return [
            dict(
                node_id=p.node_id,
                slot=p.slot,
                power_dev=p.power_dev,
                channel=p.channel,
                endpoint=p.endpoint,
                com=p.com,
                label=p.label,
                note=p.note,
                key=node_res.powercom_key(p.power_dev, p.channel),
                kind=node_res.KIND_POWERCOM,
                lease_id=lease.lease_id,
            )
            for p in rows if slots is None or p.slot in slots
        ]
    except Exception:
        logger.exception("电源资源查询失败")
        return []


def _lease_dict(lease: Lease, device: Device | None = None) -> dict:
    d = device or (lease.device if lease.device else None)
    return {
        "lease_id": lease.lease_id,
        "device_id": lease.device_id,
        "state": lease.state,
        "force_offline": bool(lease.force_offline),
        "adb_address": lease.adb_address,
        "expires_at": lease.expires_at.isoformat() if lease.expires_at else None,
        "ttl_minutes": lease.ttl_minutes,
        "purpose": lease.purpose,
        "granted_at": lease.granted_at.isoformat() if lease.granted_at else None,
        "agent_label": lease.credential.agent_label if lease.credential else None,
        "display_name": d.display_name if d else None,
        "origin": getattr(lease, "origin", None) or "agent",
        "serial_token_state": _serial_token_state(lease),
        "serial_release_pending": bool(getattr(lease, "serial_lifecycle_pending", None)),
    }


def _classify_target(session: Session, target: str) -> tuple[str, str]:
    """target 填 device_id 或机型 type_code（旧用法）。"""
    dev = session.get(Device, target)
    if dev is not None:
        return "device", target
    pt = session.get(ProductType, target)
    if pt is not None:
        return "product", target
    raise DomainError("UNKNOWN_TARGET", f"目标 {target} 既不是 device_id 也不是机型")


def _resolve_target(
    session: Session,
    target: str | None,
    product_type: str | None,
    device_id: str | None,
) -> tuple[str, str]:
    """v0.12：res_apply 两种方式二选一。

    - product_type：按机型池申请（product 队列，任意同机型 available 设备空闲即分配）
    - device_id：指定具体设备（兼容旧用法）
    - target：旧单参数用法（device_id 或 type_code），保留以不破坏历史客户端/验收
    """
    if product_type and device_id:
        raise DomainError("AMBIGUOUS_TARGET", "product_type 与 device_id 只能二选一")
    if product_type:
        pt = session.get(ProductType, product_type)
        if pt is None:
            raise DomainError("UNKNOWN_TARGET", f"机型 {product_type} 不存在于机型字典")
        return "product", product_type
    if device_id:
        dev = session.get(Device, device_id)
        if dev is None:
            raise DomainError("UNKNOWN_TARGET", f"设备 {device_id} 不存在")
        return "device", device_id
    if target:
        return _classify_target(session, target)
    raise DomainError(
        "MISSING_TARGET", "请提供 product_type（按机型）或 device_id（指定设备）"
    )


def _try_recover_for_apply(session: Session, device: Device,
                           principal: Principal, agent_label: str) -> None:
    """显式申请 pending 设备：重新探测，必要时敲门拉起 adbd；再据 ACL 裁决。"""
    # mock 设备无敲门能力，直接按就绪性处理
    if device.source != "real":
        return
    if not bool(get_runtime_value(session, "pending_auto_recover_enabled")):
        return

    # 唯一探测入口内挂接 knock；申请路径不冷却。
    from app.domain import device_recovery as recovery

    r1 = probe_device(
        device.ip, device.adb_port or 5555,
        timeout=settings.probe_timeout_seconds, source=device.source or "real",
        session=session, device_id=device.device_id,
        project_name=device.project_name,
        device_type=recovery.extract_device_type(device),
        device_status=device.status,
        use_knock_cooldown=False,
    )
    knock = (r1.extra or {}).get("knock")
    if knock:
        audit.record(
            session, actor=principal.email, action="apply_knock_recover",
            device_id=device.device_id, detail=knock,
        )

    if r1.reachable_l3:
        device.status = DeviceStatus.AVAILABLE
        device.health_level = r1.level
        device.consecutive_failures = 0
        device.last_seen_at = utcnow()
        device.last_probe_at = utcnow()
        probed_version = (r1.extra or {}).get("firmware_version")
        if probed_version:
            device.firmware_version = probed_version
        audit.record(
            session, actor=principal.email, action="apply_recover_ready",
            device_id=device.device_id, detail={"health": r1.level},
        )
        session.commit()
    else:
        raise DomainError(
            "DEVICE_NOT_READY",
            f"设备 {device.device_id} 已尝试重新探测与敲门但仍未就绪，请稍后重试或联系现场处理",
            {"device_id": device.device_id, "ip": device.ip,
             "retry": "稍后重新调用 res_apply", "suggestion": "仍失败则现场检查供电/网络"},
        )


def _probe_pending_for_apply(
    session: Session, target_type: str, target_code: str,
    *, actor: str, limit: int = 8,
) -> int:
    """v0.28：申请时若没有可用设备、只有 pending 设备，立即探测一次。

    用户口径：无设备可用且只剩待检设备时，申请动作本身触发一次探测，探通就
    直接转 available 参与本次分配，不用等下一轮巡检。
    返回转正台数。
    """
    q = session.query(Device).filter(
        Device.status == DeviceStatus.PENDING,
        Device.locked != True,  # noqa: E712
        Device.ip.isnot(None),
    )
    if target_type == "device":
        q = q.filter(Device.device_id == target_code)
    else:
        q = q.filter(Device.model_class == target_code)
    rows = q.order_by(Device.created_at.asc()).limit(limit).all()
    if not rows:
        return 0

    promoted = 0
    for d in rows:
        # 探测后端按设备自身 source 分流（mock 测试设备仍走 mock）
        result = probe_device(
            d.ip, d.adb_port or 5555,
            timeout=settings.probe_timeout_seconds, source=d.source,
        )
        d.last_probe_at = utcnow()
        probed_version = (result.extra or {}).get("firmware_version")
        if probed_version:
            d.firmware_version = probed_version
        if result.reachable_l3:
            d.health_level = HealthLevel.L3
            d.consecutive_failures = 0
            d.last_seen_at = utcnow()
            d.status = DeviceStatus.AVAILABLE
            promoted += 1
            audit.record(
                session, actor=actor, action="apply_pending_probe",
                device_id=d.device_id, detail={"promoted": True, "level": result.level},
            )
        else:
            d.health_level = result.level
            d.consecutive_failures = (d.consecutive_failures or 0) + 1
            audit.record(
                session, actor=actor, action="apply_pending_probe",
                device_id=d.device_id, detail={"promoted": False, "level": result.level},
            )
    session.commit()
    return promoted


def _device_caps(device, product=None) -> dict:
    """设备能力画像：优先探测实测的 eng_config，回退 ProductType 声明。"""
    eng = {}
    raw = getattr(device, "eng_config", None)
    if raw:
        try:
            eng = (json.loads(raw) or {}).get("eng_config") or {}
        except (ValueError, TypeError):
            eng = {}
    caps = {
        "lcd": eng.get("has_lcd"),
        "touch": eng.get("has_touch"),
        "wifi": eng.get("cfg_has_wifi"),
        "ethernet": eng.get("has_ethernet"),
        "wifi_chip": eng.get("wifi_chip"),
        "hw_version": eng.get("hw_version"),
        "product": eng.get("product"),
    }
    # 无实测指纹的老固件：退回机型声明（has_screen）与运行时 wifi 探测结果
    if caps["lcd"] is None and product is not None:
        caps["lcd"] = bool(product.has_screen)
    if caps["wifi"] is None:
        hw = getattr(device, "has_wifi", None)
        caps["wifi"] = None if hw is None else bool(hw)
    return caps


def _device_matches_require(device, product, require: dict) -> tuple[bool, str | None]:
    """按能力条件匹配设备；返回 (是否匹配, 不匹配原因)。

    require 支持的键：screen / lcd / touch / wifi / ethernet（bool）、
    wifi_chip（字符串，大小写不敏感）、hw_version_min（整数下限）。
    能力未知（老固件无 eng_config）时不排除，避免把可用池清空。
    """
    if not require:
        return True, None
    caps = _device_caps(device, product)
    for key in ("screen", "lcd", "touch", "wifi", "ethernet"):
        want = require.get(key)
        if want is None:
            continue
        cap_key = "lcd" if key in ("screen", "lcd") else key
        have = caps.get(cap_key)
        if have is None:
            continue
        if bool(have) != bool(want):
            return False, f"{key}={have}(需 {want})"
    chip = require.get("wifi_chip")
    if chip:
        have_chip = caps.get("wifi_chip")
        if have_chip and str(have_chip).strip().lower() != str(chip).strip().lower():
            return False, f"wifi_chip={have_chip}(需 {chip})"
    hw_min = require.get("hw_version_min")
    if hw_min not in (None, "", 0):
        try:
            have_hw = int(str(caps.get("hw_version") or "").strip())
            if have_hw < int(str(hw_min).strip()):
                return False, f"hw_version={have_hw}(需 >= {hw_min})"
        except (TypeError, ValueError):
            pass
    return True, None


def _find_available(
    session: Session,
    target_type: str,
    target_code: str,
    product: ProductType | None = None,
    *,
    email: str | None = None,
    agent_label: str | None = None,
    is_admin: bool = False,
    require: dict | None = None,
    offline=False,
) -> tuple[Device | None, bool, dict | None]:
    """按可用池口径找设备，并做 v0.14 固件版本门禁。

    返回 (device, had_candidates, verdict)：
    - device 为 None 且 had_candidates=False：本来就没有可申请设备（走排队）
    - device 为 None 且 had_candidates=True：有设备但版本全不满足（NO_COMPATIBLE_DEVICE）
    - verdict 为命中的版本判定（UNKNOWN_VERSION / PATCH_BEHIND / OK）
    """
    from app.domain.serial_link import can_apply
    # 与 res_list_devices / dashboard 同一口径：available 且可申请。
    # suspect（L1/L2）默认不可申请，只有 allow_apply_when_suspect=True 才放行；
    # L0 无论开关如何都不进候选。
    claimable_levels = [HealthLevel.L3]
    if get_runtime_value(session, "allow_apply_when_suspect"):
        claimable_levels += [HealthLevel.L1, HealthLevel.L2]
    q = session.query(Device).filter(
        Device.status == DeviceStatus.AVAILABLE,
        Device.health_level.in_(claimable_levels),
        Device.locked != True,  # noqa: E712  v0.27 手动锁定的设备不进候选池
    )
    if offline and target_type == "device":
        q = session.query(Device).filter(Device.status.in_(("offline", "available")), Device.locked.is_(False))
    if target_type == "device":
        q = q.filter(Device.device_id == target_code)
    else:
        q = q.filter(Device.model_class == target_code)
    candidates = q.order_by(Device.created_at.asc()).all()
    # v0.26：按共享范围过滤无权访问的设备
    candidates = [
        d for d in candidates
        if device_acl.can_use_device(session, d, email, agent_label, is_admin)
    ]
    # v0.54.35：重复登记闸（第二道，与 _public_device 展示口径并行）——
    # 同 ADB 地址/MAC 存在其它非 retired 设备的，不进分配候选池。
    from app.domain import consistency as _consistency
    from app.domain.device_review import pending
    candidates = [
        d for d in candidates
        if not pending(d) and (offline or can_apply(session, d)) and not _consistency.find_adb_duplicate_ids(session, d)
    ]
    if not candidates:
        return None, False, None
    if require:
        matched, rejected = [], {}
        for d in candidates:
            model = product or (session.get(ProductType, d.model_class) if d.model_class else None)
            ok, why = _device_matches_require(d, model, require)
            if ok:
                matched.append(d)
            else:
                rejected[d.device_id] = why
        if not matched:
            return None, True, {
                "state": "REQUIRE_MISS",
                "require_miss": True,
                "require": require,
                "rejected": rejected,
                "reason": "；".join(f"{k}: {v}" for k, v in list(rejected.items())[:4]),
            }
        candidates = matched

    last_verdict: dict | None = None
    for device in candidates:
        gate_product = product
        if gate_product is None and device.model_class:
            gate_product = session.get(ProductType, device.model_class)
        if gate_product is None:
            return device, True, None
        verdict = flash.evaluate_version(
            device.firmware_version,
            gate_product.required_major,
            gate_product.required_minor,
            gate_product.required_patch,
        )
        last_verdict = verdict
        # X/Y 不满足直接跳过这台，继续找下一台同型设备
        if verdict["state"] in ("INCOMPATIBLE", "UPGRADE_REQUIRED"):
            continue
        return device, True, verdict
    return None, True, last_verdict


def _queue_ready(session, device):
    from app.domain import serial_link
    from app.domain.device_review import pending
    device = serial_link.lock_device(session, device.device_id)
    if not device or pending(device) or device.locked or serial_link._has_active_lease(session, device.device_id):
        return False
    if not serial_link.can_apply(session, device) or not serial_link.permits_offline_recovery(session, device):
        device.status = DeviceStatus.OFFLINE
        device.health_level = HealthLevel.L0
        return False
    return True


def _offer_to(session: Session, device: Device, entry: QueueEntry) -> Lease | None:
    if not _queue_ready(session, device):
        return None
    session.refresh(entry)
    if entry.state != QueueState.QUEUED:
        return None
    now = utcnow()
    ttl = int(get_runtime_value(session, "lease_ttl_minutes"))
    offer_window = int(get_runtime_value(session, "offer_window_seconds"))
    from app.domain.endpoint_update import require_device_available
    require_device_available(session, device.device_id)
    lease = Lease(
        lease_id=new_lease_id(),
        device_id=device.device_id,
        principal_id=entry.principal_id,
        credential_id=entry.credential_id,
        purpose=entry.purpose,
        ttl_minutes=ttl,
        state=LeaseState.RESERVED,
        expires_at=now + timedelta(seconds=offer_window),
        adb_address=device.adb_address,
        created_at=now,
        last_heartbeat_at=now,
    )
    session.add(lease)
    session.flush()
    entry.state = QueueState.OFFERED
    entry.offered_at = now
    entry.offer_expires_at = now + timedelta(seconds=offer_window)
    entry.lease_id = lease.lease_id
    device.status = DeviceStatus.OCCUPIED
    audit.record(
        session, actor=entry.principal.email if entry.principal else "system",
        action="offer", device_id=device.device_id, lease_id=lease.lease_id,
        detail={"ticket_id": entry.entry_id},
    )
    return lease


def _wake_queue(session: Session, device: Device) -> None:
    """设备空闲后，只向队首发 offer；无人排队则转 available。"""
    ownership.lock(session)
    session.flush()
    session.refresh(device)
    head = find_head(session, "device", device.device_id)
    if head is None and device.model_class:
        head = find_head(session, "product", device.model_class)
    if head is not None:
        _offer_to(session, device, head)
    elif _queue_ready(session, device):
        device.status = DeviceStatus.AVAILABLE


def _serial_token_state(lease: Lease | None, res: dict | None = None) -> str:
    from app.domain import serial_token

    if res:
        if res.get("granted"):
            return "ok"
        if res.get("pending"):
            return "pending"
        if res.get("failed"):
            return "failed"
        return "not_applicable"
    return serial_token.public_token_state(getattr(lease, "serial_grant", None) if lease else None)


def _provision_serial_token(session: Session, lease: Lease, device: Device | None,
                             actor: str) -> dict | None:
    """v0.30：签发租约级串口派生票（best-effort，失败标 pending/failed 交 worker 重试）。

    串口签发绝不能拖垮申请本身：任何异常都吞掉，申请仍成功。
    """
    lease_id = lease.lease_id
    try:
        from app.domain import serial_token

        return serial_token.provision(session, lease, device, actor=actor, want_plain=True)
    except Exception:  # noqa: BLE001
        logger.warning("serial token provision failed for %s", lease_id, exc_info=True)
        try:
            session.rollback()
        except Exception:  # noqa: BLE001
            pass
        try:
            from app.domain import serial_token

            row = session.get(Lease, lease_id)
            if row is not None:
                serial_token._set_grant(row, serial_token.GRANT_FAILED, {"reason": "provision_exception"})
                session.commit()
        except Exception:  # noqa: BLE001
            logger.warning("serial token failed-state persist failed for %s", lease_id)
        return {"granted": False, "failed": True, "label": f"lease:{lease_id}"}


def _serial_access_public(res: dict) -> dict:
    """收敛成给 agent 的公开字段（只含派生票，绝不含主 token）。"""
    nodes = res.get("nodes") or {}
    return {
        "token_type": "derived",
        "token": res.get("token"),
        "label": res.get("label"),
        "exp_ms": res.get("exp_ms"),
        "ports": sorted({s for v in nodes.values() for s in v.get("slots", [])}),
        "access": [
            {
                "node_id": nid,
                "raw_tcp": v.get("raw_tcp"),
                "mcp_url": v.get("mcp_url"),
                "slots": v.get("slots", []),
            }
            for nid, v in nodes.items()
        ],
        "login_hint": "raw TCP：连上收到 login: 后发 <token> + 换行(LF)；MCP：Authorization: Bearer <token>",
        "note": (
            "受限票：只读 + 本路串口读写，管理面工具被拒；租约释放/回收后立即失效。"
            "丢失可调 res_serial_token 重取（重取会作废旧票）。"
        ),
    }


def _reclaim(session: Session, lease: Lease, new_state: str, end_reason: str, actor: str) -> None:
    from app.domain import lease_serial
    from app.domain.serial_link import lock_device
    device = lock_device(session, lease.device_id)
    session.refresh(lease)
    if lease.state not in LeaseState.ACTIVE:
        return
    lease_serial.lifecycle(session, lease, "release")
    lease.state = new_state
    lease.released_at = utcnow()
    lease.end_reason = end_reason
    audit.record(
        session, actor=actor, action=end_reason,
        device_id=lease.device_id, lease_id=lease.lease_id,
    )
    if device is not None:
        if device.status == DeviceStatus.PENDING_REMOVAL:
            device.status = DeviceStatus.RETIRED
            device.retired_at = utcnow()
        elif lease.force_offline and not _recovered(session, device, lease):
            device.status = DeviceStatus.OFFLINE
            device.health_level = HealthLevel.L0
        else:
            _wake_queue(session, device)
    # 物理闸门：服务端兜底删设备锁并断开 ADB（best-effort，不依赖 Agent 自觉）
    addr = lease.adb_address or (device.adb_address if device is not None else None)
    if addr and devicelock.physical_gate_enabled:
        try:
            devicelock.remove_lock(addr, expected_lease_id=lease.lease_id)
            devicelock.disconnect(addr)
        except Exception:  # noqa: BLE001
            logger.warning("device lock cleanup failed for %s (%s)", addr, lease.lease_id)

    # v0.24 换用户/释放时清空该设备全部截图（best-effort，与 devicelock 清理同级别）。
    # commit=False：删除/审计挂在外层事务上，由释放主流程统一 commit；任何异常只记警告，
    # 绝不影响释放主流程（老库/缺表/磁盘异常都不会让 release 失败）。
    try:
        if bool(get_runtime_value(session, "screenshot_cleanup_on_release")):
            from app import screenshot_lifecycle

            screenshot_lifecycle.delete_device_screenshots(
                session, lease.device_id, actor=actor, reason="release", commit=False
            )
    except Exception:  # noqa: BLE001
        logger.warning(
            "screenshot cleanup on release failed for %s (%s)",
            lease.device_id, lease.lease_id,
        )

    # v0.30：撤销该租约的串口派生票（按 label 即时生效）。同样 best-effort：
    # 撤销失败还有 exp_ms 过期兜底，绝不阻塞回收主流程。
    try:
        from app.domain import serial_token

        serial_token.revoke(session, lease, actor=actor, reason=end_reason)
    except Exception:  # noqa: BLE001
        logger.error("serial token revoke failed for %s (%s)", lease.lease_id, lease.device_id)


class _GrantRace(DomainError):
    """Ordinary MCP applications may enqueue after losing the device lock."""


def _grant_if_free(
    session: Session,
    *,
    device: Device,
    principal: Principal,
    credential_id: int,
    purpose: str | None,
    ttl: int,
    agent_info: str | None = None,
    origin: str = "agent",
    force_offline: bool = False,
) -> Lease:
    """设备空闲时签发 GRANTED 租约；调用方负责 commit / IntegrityError 回退。"""
    ownership.lock(session)
    principal = session.query(Principal).filter_by(id=principal.id).with_for_update().populate_existing().one()
    if not principal.is_admin and count_active_leases(session, principal.id) >= principal.quota:
        raise DomainError("QUOTA_EXCEEDED", "已达配额")
    now = utcnow()
    origin_norm = (origin or "agent").strip()[:16] or "agent"
    from app.domain.endpoint_update import require_device_available
    require_device_available(session, device.device_id)
    admitted_status = device.status
    session.flush()
    session.refresh(device, with_for_update=True)
    from app.domain.serial_link import can_apply
    if not force_offline and device.status == DeviceStatus.OCCUPIED:
        raise _GrantRace("DEVICE_BUSY", "设备刚被申请")
    if not force_offline and (device.status != admitted_status or device.locked or not can_apply(session, device)):
        raise DomainError("DEVICE_BUSY", "设备就绪状态已变化，请刷新")
    lease = Lease(
        force_offline=force_offline,
        lease_id=new_lease_id(),
        device_id=device.device_id,
        principal_id=principal.id,
        credential_id=credential_id,
        purpose=purpose,
        ttl_minutes=ttl,
        state=LeaseState.GRANTED,
        granted_at=now,
        expires_at=now + timedelta(minutes=ttl),
        adb_address=device.adb_address,
        created_at=now,
        last_heartbeat_at=now,
        origin=origin_norm,
    )
    device.status = DeviceStatus.OCCUPIED
    if agent_info:
        device.register_agent = agent_info
    session.add(lease)
    audit.record(
        session,
        actor=principal.email,
        action="apply",
        device_id=device.device_id,
        lease_id=lease.lease_id,
        detail={"purpose": purpose, "force_offline": force_offline},
    )
    return lease


def ensure_web_admin_lease(
    session: Session,
    auth: AuthContext,
    device_id: str,
    *,
    ttl_minutes: int | None = None,
    purpose: str = "web-admin-auto",
) -> dict | None:
    """Web admin 自动短租：非 admin 返回 None；admin 走 web_apply（幂等 / 不抢占）。

    DEVICE_BUSY / ACCESS_DENIED / DEVICE_LOCKED / QUOTA_EXCEEDED 等 DomainError 向上抛。
    返回 web_apply 结果 dict（含 state=GRANTED 与 lease.lease_id）。
    """
    if not auth.is_admin:
        return None
    if ttl_minutes is None:
        ttl_minutes = int(
            getattr(settings, "web_admin_auto_lease_ttl_minutes", 30) or 30
        )
    return web_apply(
        session,
        auth,
        device_id,
        ttl_minutes=ttl_minutes,
        purpose=purpose,
        origin="web_admin",
    )


def _recovered(session, device, lease):
    from app.domain import serial_link
    return (device.health_level == HealthLevel.L3
            and serial_link.recovery_verified(session, device, lease))


def _existing(lease):
    if lease.state == LeaseState.RESERVED:
        raise DomainError("OFFER_PENDING", "请先确认排队邀请")
    if lease.state != LeaseState.GRANTED or not lease.expires_at or lease.expires_at <= utcnow():
        raise DomainError("LEASE_EXPIRING", "租约已到期或处于宽限期，请续约")


@ownership.guard_holders
def _force_apply(session, auth, did, agent, ttl, purpose, origin, require=None):
    from app.domain import endpoint_update, network_identity, offline_power, serial_link
    if not isinstance(did, str) or not did.strip() or did.strip().upper().startswith("DBG-"):
        raise DomainError("BAD_PARAM", "离线申请仅支持显式实体设备 ID")
    principal = auth.principal
    principal = session.query(Principal).filter_by(id=principal.id).with_for_update().populate_existing().one()
    d = session.query(Device).filter_by(device_id=did).with_for_update().populate_existing().first()
    if not d or not device_acl.can_use_device(session, d, principal.email, agent, auth.is_admin):
        raise DomainError("ACCESS_DENIED", "设备不存在或无权申请")
    existing = (session.query(Lease).populate_existing()
                .filter(Lease.device_id == did, Lease.state.in_(LeaseState.ACTIVE)).first())
    if existing:
        if existing.principal_id != principal.id:
            raise DomainError("DEVICE_BUSY", "设备在租")
        _existing(existing)
        return dict(state="GRANTED", lease=_lease_dict(existing, d), serial_channels=_serial_channels(session, existing),
                    power_channels=_power_channels(session, existing))
    if not auth.is_admin and count_active_leases(session, principal.id) >= principal.quota:
        raise DomainError("QUOTA_EXCEEDED", "已达配额")
    from app.domain import consistency, device_review
    if consistency.find_adb_duplicate_ids(session, d):
        raise DomainError("DEVICE_ADB_CONFLICT", "存在重复登记")
    if device_review.pending(d):
        raise DomainError("DEVICE_PENDING_REVIEW", "串口发现的设备尚未确认品类")
    if d.locked:
        raise DomainError("DEVICE_LOCKED", "设备已锁定")
    if d.status not in ("offline", "available"):
        raise DomainError("DEVICE_NOT_READY", "设备状态不允许申请")
    endpoint_update.require_device_available(session, did)
    network_identity.lock_idle(session, {did})
    offline = d.status == "offline" or not serial_link.can_apply(session, d)
    slots = None
    if offline:
        _, valid = offline_power.snapshot(session, [d], auth=auth, agent=agent, lost={did}, discovery=False)
        slots = valid.get(did)
        if not slots:
            raise DomainError("OFFLINE_FORCE_UNSUPPORTED", "没有可执行上电动作的空闲电源通道")
    elif d.health_level != HealthLevel.L3:
        raise DomainError("DEVICE_NOT_READY", "设备未就绪")
    device, _, verdict = _find_available(session, "device", did, email=principal.email, agent_label=agent,
                                        is_admin=auth.is_admin, require=require, offline=offline)
    if not device:
        raise DomainError("NO_MATCHING_DEVICE" if (verdict or {}).get("require_miss") else "NO_COMPATIBLE_DEVICE",
                          "审核、重复登记、能力或固件校验未通过", verdict)
    try:
        lease = _grant_if_free(session, device=d, principal=principal, credential_id=auth.credential.id,
                               purpose=purpose, ttl=ttl, agent_info=agent, origin=origin, force_offline=offline)
        session.commit()
    except IntegrityError as exc:
        session.rollback()
        raise DomainError("DEVICE_BUSY", "设备被并发申请") from exc
    result = dict(state="GRANTED", lease=_lease_dict(lease, d), serial_channels=_serial_channels(session, lease),
                  power_channels=_power_channels(session, lease, slots=slots),
                  heartbeat=dict(tool="res_heartbeat", required=bool(get_runtime_value(session, "heartbeat_required")),
                                 interval_minutes=get_runtime_value(session, "heartbeat_interval_minutes")))
    if slots:
        slot = min(slots, key=lambda k: (slots[k] != "ok", k))
        result["power_hint"] = (("电源状态陈旧，请核实。 " if slots[slot] == "stale_unknown" else "") +
            f'res_serial_action(device_id="{did}", lease_id="{lease.lease_id}", action_key="power_on", slot={slot})')
    return result


def _offline_power_target(session, device):
    from app.domain import serial_link
    return device is not None and (
        device.status == DeviceStatus.OFFLINE or
        (device.status == DeviceStatus.AVAILABLE and not serial_link.can_apply(session, device))
    )


def web_apply(
    session: Session,
    auth: AuthContext,
    device_id: str,
    *,
    ttl_minutes: int = 5,
    purpose: str | None = None,
    origin: str = "web",
    force_offline: bool = False,
    require: dict | None = None,
) -> dict:
    """Web 人工短租：他人持有 → DEVICE_BUSY(409) 且不建 QueueEntry；TTL 严格夹 max。

    与 agent ``apply`` 不同：忙设备不入队；TTL 不做 1.5× 放大；
    agent_label 仅在为空时写 WebUI/ 前缀（不覆写已有 agent 身份）。
    """
    principal = auth.principal
    if auth.credential is None:
        raise DomainError("UNAUTHORIZED", "Web 申请需要有效凭据会话")
    credential_id = auth.credential.id

    agent_info = _clean_agent_info(f"WebUI/{principal.email}") or f"WebUI/{principal.email}"
    # 已有非空 label（含真 agent）一律不改；仅空才写 WebUI/<email>
    if not (auth.credential.agent_label or "").strip():
        auth.credential.agent_label = agent_info
    # ACL 裁决仍用 WebUI/ 前缀身份（与看板展示的 agent_label 解耦）
    acl_agent = (auth.credential.agent_label or "").strip() or agent_info

    device = session.get(Device, device_id)
    if force_offline or _offline_power_target(session, device):
        ttl = max(1, min(int(ttl_minutes), int(get_runtime_value(session, "lease_max_minutes"))))
        return _force_apply(session, auth, device_id, acl_agent, ttl, purpose, origin, require)
    if device is None:
        raise DomainError("NOT_FOUND", f"设备 {device_id} 不存在")

    # 幂等：自己已持有该设备活跃租约 → 直接返回
    existing = (
        session.query(Lease)
        .filter(
            Lease.principal_id == principal.id,
            Lease.device_id == device_id,
            Lease.state.in_(LeaseState.ACTIVE),
        )
        .first()
    )
    if existing is not None:
        _existing(existing)
        return {"state": "GRANTED", "lease": _lease_dict(existing, device)}

    # 他人持有 → 409，绝不建 QueueEntry
    other = (
        session.query(Lease)
        .filter(Lease.device_id == device_id, Lease.state.in_(LeaseState.ACTIVE))
        .first()
    )
    if other is not None:
        holder = other.principal.email if other.principal else None
        raise DomainError(
            "DEVICE_BUSY",
            f"设备 {device_id} 已被 {holder or '他人'} 租用",
            {
                "holder": holder,
                "expires_at": other.expires_at.isoformat() if other.expires_at else None,
                "lease_id": other.lease_id,
            },
        )

    if not device_acl.can_use_device(
        session, device, principal.email, acl_agent, auth.is_admin
    ):
        raise DomainError(
            "ACCESS_DENIED",
            f"设备 {device.device_id} 当前为 "
            f"{device.share_scope or 'shared'} 模式，你不在允许名单内，无法申请",
            device_acl.serialize_acl(device),
        )
    if bool(device.locked):
        raise DomainError(
            "DEVICE_LOCKED",
            f"设备 {device.device_id} 已被手动锁定，暂不参与分配，"
            "请联系设备注册人或管理员解锁",
            {
                "device_id": device.device_id,
                "locked_by": device.locked_by,
                "reason": device.locked_reason,
            },
        )

    # 配额：admin 豁免；自己已持有的幂等分支已提前返回
    active = count_active_leases(session, principal.id)
    if not auth.is_admin and active >= principal.quota:
        raise DomainError(
            "QUOTA_EXCEEDED",
            f"已占用 {active}/{principal.quota} 台，达到配额上限",
            {"active": active, "quota": principal.quota},
        )

    from app.domain.serial_link import can_apply
    from app.domain.device_review import pending
    if pending(device):
        raise DomainError("DEVICE_PENDING_REVIEW", "串口发现的设备尚未确认品类")
    if require:
        model = session.get(ProductType, device.model_class) if device.model_class else None
        if not _device_matches_require(device, model, require)[0]:
            raise DomainError("NO_MATCHING_DEVICE", "设备能力不符合申请要求")
    if not can_apply(session, device):
        raise DomainError("DEVICE_NOT_READY", "无有效串口链路")
    if not (
        device.status == DeviceStatus.AVAILABLE
        and device.health_level == HealthLevel.L3
    ):
        _try_recover_for_apply(session, device, principal, acl_agent)
        session.refresh(device)
        if not (
            device.status == DeviceStatus.AVAILABLE
            and device.health_level == HealthLevel.L3
        ):
            raise DomainError(
                "DEVICE_NOT_READY",
                f"设备 {device_id} 当前不可申请（status={device.status}, "
                f"health={device.health_level}）",
                {"device_id": device_id, "status": device.status,
                 "health_level": device.health_level},
            )

    lease_max = int(get_runtime_value(session, "lease_max_minutes"))
    try:
        ttl_raw = int(ttl_minutes)
    except (TypeError, ValueError) as e:
        raise DomainError("BAD_TTL", f"ttl_minutes 非法: {ttl_minutes!r}") from e
    # 严格 TTL：min(请求, max)，不做 1.5×
    ttl = max(1, min(ttl_raw, lease_max))
    origin_norm = (origin or "web").strip()[:16] or "web"

    try:
        lease = _grant_if_free(
            session,
            device=device,
            principal=principal,
            credential_id=credential_id,
            purpose=purpose,
            ttl=ttl,
            agent_info=acl_agent,
            origin=origin_norm,
        )
        session.commit()
        return {"state": "GRANTED", "lease": _lease_dict(lease, device)}
    except IntegrityError:
        session.rollback()
        raced = (
            session.query(Lease)
            .filter(Lease.device_id == device_id, Lease.state.in_(LeaseState.ACTIVE))
            .first()
        )
        holder = raced.principal.email if (raced and raced.principal) else None
        raise DomainError(
            "DEVICE_BUSY",
            f"设备 {device_id} 刚被 {holder or '他人'} 租用",
            {
                "holder": holder,
                "expires_at": raced.expires_at.isoformat() if (raced and raced.expires_at) else None,
                "lease_id": raced.lease_id if raced else None,
            },
        )


def apply(
    session: Session,
    auth: AuthContext,
    target: str | None = None,
    *,
    product_type: str | None = None,
    device_id: str | None = None,
    purpose: str | None = None,
    expected_minutes: int | None = None,
    priority: int = 0,
    agent_info: str | None = None,
    require: dict | None = None,
    force_offline: bool = False,
) -> dict:
    principal = auth.principal
    credential_id = auth.credential.id

    # v0.18 硬门禁：申请必须自报 Agent 身份（如 WorkBuddy/豆包，可带版本），缺失直接拒绝。
    agent_info = _clean_agent_info(agent_info)
    if not agent_info:
        raise DomainError(
            "AGENT_INFO_REQUIRED",
            "申请设备必须带 agent_info（调用方 Agent 名称/版本），请升级接入客户端后重试",
            {"required_field": "agent_info", "agent_contract_version": AGENT_CONTRACT_VERSION},
        )
    # 回写到凭据，看板/凭据页可识别该 token 用的是哪个 Agent。
    auth.credential.agent_label = agent_info

    if force_offline:
        if target is not None or product_type is not None:
            raise DomainError("BAD_PARAM", "离线申请仅支持 device_id")
        return _force_apply(session, auth, device_id, agent_info, _ttl_minutes(session, expected_minutes),
                            purpose, "agent", require)
    target_type, target_code = _resolve_target(session, target, product_type, device_id)

    # 幂等兜底：同一人对同一目标已有活跃租约则直接返回（02 R-B10）
    if target_type == "device":
        existing = (
            session.query(Lease)
            .filter(
                Lease.principal_id == principal.id,
                Lease.device_id == target_code,
                Lease.state.in_(LeaseState.ACTIVE),
            )
            .first()
        )
        if existing is not None:
            _existing(existing)
            return {"state": "GRANTED", "lease": _lease_dict(existing),
                    "serial_channels": _serial_channels(session, existing),
                    "power_channels": _power_channels(session, existing)}

    # v0.54.13：admin 在 seed 里 quota=0（不占普通用户配额），租约入口必须对 admin 豁免，
    # 否则管理员无法申请设备做验证，被 QUOTA_EXCEEDED 0/0 挡住。
    active = count_active_leases(session, principal.id)
    if not auth.is_admin and active >= principal.quota:
        raise DomainError(
            "QUOTA_EXCEEDED",
            f"已占用 {active}/{principal.quota} 台，达到配额上限",
            {"active": active, "quota": principal.quota},
        )

    # v0.26：指定设备先做 ACL 裁决；若处于 pending/未就绪，再重新探测 + 敲门拉起，不直接拒绝。
    if target_type == "device":
        target_device = session.get(Device, target_code)
        if target_device is not None:
            if not device_acl.can_use_device(
                session, target_device, principal.email, agent_info, auth.is_admin
            ):
                raise DomainError(
                    "ACCESS_DENIED",
                    f"设备 {target_device.device_id} 当前为 "
                    f"{target_device.share_scope or 'shared'} 模式，你不在允许名单内，无法申请",
                    device_acl.serialize_acl(target_device),
                )
            if bool(target_device.locked):
                raise DomainError(
                    "DEVICE_LOCKED",
                    f"设备 {target_device.device_id} 已被手动锁定，暂不参与分配，"
                    "请联系设备注册人或管理员解锁",
                    {
                        "device_id": target_device.device_id,
                        "locked_by": target_device.locked_by,
                        "reason": target_device.locked_reason,
                    },
                )
            # v0.54.35：指定设备申请也不放过重复登记（同 ADB 地址/MAC 有其它记录）
            from app.domain import consistency as _consistency
            dup_ids = _consistency.find_adb_duplicate_ids(session, target_device)
            if dup_ids:
                raise DomainError(
                    "DEVICE_ADB_CONFLICT",
                    f"设备 {target_device.device_id} 与 {dup_ids[0]} 存在重复登记"
                    "（相同 ADB 地址/MAC），请先由管理员合并后再申请",
                    {"device_id": target_device.device_id, "duplicate_of": dup_ids[0]},
                )
            from app.domain.device_review import pending
            if pending(target_device):
                raise DomainError("DEVICE_PENDING_REVIEW", "串口发现的设备尚未确认品类")
            if (device_id and target is None and product_type is None
                    and _offline_power_target(session, target_device)):
                return _force_apply(session, auth, device_id, agent_info, _ttl_minutes(session, expected_minutes),
                                    purpose, "agent", require)
            if not (
                target_device.status == DeviceStatus.AVAILABLE
                and target_device.health_level == HealthLevel.L3
            ):
                _try_recover_for_apply(session, target_device, principal, agent_info)

    gate_product = (
        session.get(ProductType, target_code) if target_type == "product" else None
    )
    device, had_candidates, verdict = _find_available(
        session, target_type, target_code, gate_product,
        email=principal.email, agent_label=agent_info, is_admin=auth.is_admin,
        require=require,
    )
    if device is None and not had_candidates:
        # v0.28：没有可用设备时，若还有待检设备就先现场探一次，探通即参与本次分配
        promoted = _probe_pending_for_apply(
            session, target_type, target_code, actor=principal.email
        )
        if promoted:
            device, had_candidates, verdict = _find_available(
                session, target_type, target_code, gate_product,
                email=principal.email, agent_label=agent_info, is_admin=auth.is_admin,
                require=require,
            )
    if device is None and had_candidates:
        if (verdict or {}).get("require_miss"):
            raise DomainError(
                "NO_MATCHING_DEVICE",
                f"{target_code} 没有满足能力要求的可用设备："
                f"{(verdict or {}).get('reason') or '不匹配'}",
                {
                    "target_code": target_code,
                    "require": (verdict or {}).get("require"),
                    "rejected": (verdict or {}).get("rejected"),
                },
            )
        # 有可用设备但固件版本全部不满足：不排队，明确报无兼容设备
        reason = (verdict or {}).get("reason") or "固件版本不满足要求"
        raise DomainError(
            "NO_COMPATIBLE_DEVICE",
            f"{target_code} 当前可用设备固件版本均不满足要求：{reason}",
            {
                "target_type": target_type,
                "target_code": target_code,
                "state": (verdict or {}).get("state"),
                "recommendation": (verdict or {}).get("recommendation"),
            },
        )
    if device is not None:
        ttl = _ttl_minutes(session, expected_minutes)
        now = utcnow()
        try:
            lease = _grant_if_free(
                session,
                device=device,
                principal=principal,
                credential_id=credential_id,
                purpose=purpose,
                ttl=ttl,
                agent_info=agent_info,
                origin="agent",
            )
            session.commit()
            # v0.30：租约级串口派生票（best-effort；写不进日志机则标 pending，worker 重试）
            serial_access = _provision_serial_token(session, lease, device, principal.email)
            lease_dict = _lease_dict(lease, device)
            token_state = _serial_token_state(lease, serial_access)
            lease_dict["serial_token_state"] = token_state
            result = {
                "state": "GRANTED",
                "lease": lease_dict,
                "renew_hint": "长任务请到期前调 res_renew 续约",
                "agent_contract_version": AGENT_CONTRACT_VERSION,
                "heartbeat": {
                    "tool": "res_heartbeat",
                    "how_to": (
                        "每 interval_minutes 内调用一次 res_heartbeat(lease_id, agent_info)，"
                        "超时未心跳将被强制回收。"
                        "租约实际有效期取 min(TTL, interval+grace)，不心跳会被提前回收；"
                        "只是续期请用 res_renew（同样算一次心跳）"
                    ),
                    "required": bool(get_runtime_value(session, "heartbeat_required")),
                    "interval_minutes": int(get_runtime_value(session, "heartbeat_interval_minutes")),
                    "miss_grace_minutes": int(get_runtime_value(session, "heartbeat_miss_grace_minutes")),
                    "ttl_minutes": int(get_runtime_value(session, "lease_ttl_minutes")),
                    "effective_deadline_rule": (
                        "min(ttl_minutes, heartbeat_interval_minutes + heartbeat_miss_grace_minutes)"
                    ),
                    "next_heartbeat_by": (
                        now + timedelta(
                            minutes=int(get_runtime_value(session, "heartbeat_interval_minutes"))
                        )
                    ).isoformat(),
                },
                "device_lock_path": settings.device_lock_path,
            }
            if serial_access and serial_access.get("granted"):
                result["serial_access"] = _serial_access_public(serial_access)
                result["serial_hint"] = (
                    "串口已开通：用 serial_access.token 直连日志机（MCP Bearer / raw TCP login）。"
                    "丢了再调 res_serial_token(lease_id) 重取。"
                )
            result["serial_token_state"] = token_state
            result["serial_channels"] = _serial_channels(session, lease)
            result["power_channels"] = _power_channels(session, lease)
            # v0.14：版本门禁只拦 X/Y；未知版本放行但警告，patch 落后仅提示
            state = (verdict or {}).get("state")
            if state == "UNKNOWN_VERSION":
                result["firmware_warning"] = "UNKNOWN_VERSION"
                result["firmware_hint"] = (verdict or {}).get("recommendation", "")
            elif state == "PATCH_BEHIND":
                result["firmware_hint"] = (verdict or {}).get("recommendation", "")
            return result
        except (IntegrityError, _GrantRace):
            # 并发下这台设备已被别人抢先（数据库唯一索引兜底）
            session.rollback()
            # 落回排队分支
            device = None

    # 无空闲 -> 排队
    ownership.lock(session)
    if device_id and target is None and product_type is None:
        # The link may have gone down between candidate selection and admission.
        current = session.get(Device, device_id, populate_existing=True)
        if _offline_power_target(session, current):
            return _force_apply(session, auth, device_id, agent_info, _ttl_minutes(session, expected_minutes),
                                purpose, "agent", require)
    entry = enqueue(session, principal, credential_id, target_type, target_code, purpose, priority)
    pos = position(session, entry)
    session.commit()
    return {
        "state": "QUEUED",
        "ticket_id": entry.entry_id,
        "position": pos,
        "target_type": target_type,
        "target_code": target_code,
        "target": target_code,
        "poll_hint": "调 res_ticket(ticket_id) 查询位次；资源释放时会向你发 offer（60 秒确认窗口）",
    }


def renew(session: Session, auth: AuthContext, lease_id: str, extra_minutes: int = 30) -> dict:
    """续约：延长 expires_at，并刷新 last_heartbeat_at（视同一次心跳）。

    与 heartbeat 一致：宽限期内恢复 GRANTED；expires_at 受 lease_max 绝对上限约束。
    审计 action 仍记 renew（不记 heartbeat）。
    """
    if lease_id.startswith("DL-"):
        from app.domain import debug
        return debug.extend(session, auth, lease_id, extra_minutes)
    lease = session.get(Lease, lease_id)
    if lease is None:
        raise DomainError("NOT_FOUND", f"lease {lease_id} not found")
    if lease.principal_id != auth.principal.id and not auth.is_admin:
        raise DomainError("FORBIDDEN", "只能续约自己的租约")
    if lease.state not in LeaseState.ACTIVE:
        raise DomainError("INVALID_STATE", f"租约状态 {lease.state} 不可续约")

    now = utcnow()
    lease.last_heartbeat_at = now  # 续约视同一次心跳，避免 heartbeat_scan 误杀
    base = max(lease.expires_at, now) if lease.expires_at else now
    lease_max = int(get_runtime_value(session, "lease_max_minutes"))
    new_expiry = min(base + timedelta(minutes=extra_minutes), now + timedelta(minutes=lease_max))
    lease.expires_at = new_expiry
    lease.state = LeaseState.GRANTED  # 宽限期内续约恢复 ACTIVE
    audit.record(session, actor=auth.email, action="renew", device_id=lease.device_id, lease_id=lease_id)
    session.commit()
    from app.domain import lease_serial
    lease_serial.lifecycle(session, lease, "extend")
    return {"lease_id": lease_id, "state": lease.state, "expires_at": lease.expires_at.isoformat()}


def heartbeat(
    session: Session, auth: AuthContext, lease_id: str,
    agent_info: str | None = None,
) -> dict:
    """Agent 显式确认仍在使用（v0.18）。心跳即续约：刷新 last_heartbeat_at 并顺延 TTL，
    受 lease_max 绝对上限约束；宽限期内心跳恢复 GRANTED。
    """
    if lease_id.startswith("DL-"):
        from app.domain import debug
        return debug.extend(session, auth, lease_id)
    lease = session.get(Lease, lease_id)
    if lease is None:
        raise DomainError("NOT_FOUND", f"lease {lease_id} not found")
    if lease.principal_id != auth.principal.id and not auth.is_admin:
        raise DomainError("FORBIDDEN", "只能对自己的租约发心跳")
    if lease.state not in LeaseState.ACTIVE:
        raise DomainError("INVALID_STATE", f"租约状态 {lease.state} 不可发心跳")

    now = utcnow()
    lease.last_heartbeat_at = now
    ttl = int(get_runtime_value(session, "lease_ttl_minutes"))
    lease_max = int(get_runtime_value(session, "lease_max_minutes"))
    interval = int(get_runtime_value(session, "heartbeat_interval_minutes"))
    new_expiry = min(
        max(lease.expires_at, now + timedelta(minutes=ttl)),
        now + timedelta(minutes=lease_max),
    )
    lease.expires_at = new_expiry
    lease.state = LeaseState.GRANTED
    if agent_info and auth.credential.agent_label != str(agent_info)[:128]:
        auth.credential.agent_label = str(agent_info)[:128]
    audit.record(
        session, actor=auth.email, action="heartbeat",
        device_id=lease.device_id, lease_id=lease_id,
    )
    session.commit()
    from app.domain import lease_serial
    lease_serial.lifecycle(session, lease, "extend")
    return {
        "lease_id": lease_id, "state": lease.state,
        "last_heartbeat_at": now.isoformat(),
        "expires_at": lease.expires_at.isoformat(),
        "ttl_minutes": ttl,
        "next_heartbeat_by": (now + timedelta(minutes=interval)).isoformat(),
    }


def release(session: Session, auth: AuthContext, lease_id: str, reason: str | None = None) -> dict:
    if lease_id.startswith("DL-"):
        from app.domain import debug
        return debug.release(session, auth, lease_id)
    lease = session.get(Lease, lease_id)
    if lease is None:
        raise DomainError("NOT_FOUND", f"lease {lease_id} not found")
    if lease.state not in LeaseState.ACTIVE:
        # 幂等：重复释放返回 ok（02 R-B9）
        return {"lease_id": lease_id, "state": lease.state, "ok": True, "idempotent": True}
    if lease.principal_id != auth.principal.id and not auth.is_admin:
        raise DomainError("FORBIDDEN", "只能释放自己的租约")

    _reclaim(session, lease, LeaseState.RELEASED, "released", actor=auth.email)
    session.commit()
    return {"lease_id": lease_id, "state": LeaseState.RELEASED, "ok": True, "reason": reason}


def force_release(session: Session, auth: AuthContext, lease_id: str, reason: str) -> dict:
    """管理员强制回收（02 E 域 R-E5：必须填原因 + 通知原 holder + 落审计）。"""
    if not auth.is_admin:
        raise DomainError("FORBIDDEN", "仅管理员可强制回收")
    if not reason:
        raise DomainError("MISSING_FIELD", "强制回收必须填写原因")
    lease = session.get(Lease, lease_id)
    if lease is None:
        raise DomainError("NOT_FOUND", f"lease {lease_id} not found")
    if lease.state not in LeaseState.ACTIVE:
        return {"lease_id": lease_id, "state": lease.state, "ok": True, "idempotent": True}
    _reclaim(session, lease, LeaseState.FORCED, "forced", actor=auth.email)
    if lease.principal:
        create_notice(
            session,
            "lease_forced",
            title="租约被强制回收",
            body=f"你的租约 {lease_id}（设备 {lease.device_id}）已被管理员强制回收。原因：{reason}",
            recipients=[lease.principal.email],
            device_id=lease.device_id,
            severity="warn",
        )
    session.commit()
    return {"lease_id": lease_id, "state": LeaseState.FORCED, "ok": True}


def force_release_credential_leases(
    session: Session, credential_id: int, actor: str, reason: str = "凭据已吊销"
) -> list[str]:
    """吊销凭据时级联强制回收其名下全部活跃租约（含物理锁清理 + 通知持有人）。

    由凭据吊销流程调用；非活跃租约不处理。返回被回收的 lease_id 列表。
    """
    leases = (
        session.query(Lease)
        .filter(Lease.credential_id == credential_id, Lease.state.in_(LeaseState.ACTIVE))
        .all()
    )
    released: list[str] = []
    from app.domain import debug
    for item in debug.active(session).filter_by(credential_id=credential_id).all():
        debug._close(session, item, actor, LeaseState.FORCED)
        released.append(item.lease_id)
    for lease in leases:
        holder_email = lease.principal.email if lease.principal else None
        _reclaim(session, lease, LeaseState.FORCED, "credential_revoked", actor=actor)
        if holder_email:
            create_notice(
                session,
                "lease_credential_revoked",
                title="凭据吊销，租约被强制回收",
                body=(
                    f"凭据已吊销，你的租约 {lease.lease_id}（设备 {lease.device_id}）被强制回收。"
                    f"原因：{reason}"
                ),
                recipients=[holder_email],
                device_id=lease.device_id,
                severity="warn",
            )
        released.append(lease.lease_id)
    return released


def my_leases(session: Session, auth: AuthContext) -> list[dict]:
    leases = (
        session.query(Lease)
        .filter(Lease.principal_id == auth.principal.id, Lease.state.in_(LeaseState.ACTIVE))
        .order_by(Lease.created_at)
        .all()
    )
    from app.domain import debug
    return [_lease_dict(l) for l in leases] + debug.mine(session, auth)


def ticket(session: Session, auth: AuthContext, ticket_id: str) -> dict:
    entry = session.query(QueueEntry).filter(QueueEntry.entry_id == ticket_id).first()
    if entry is None:
        raise DomainError("NOT_FOUND", f"ticket {ticket_id} not found")
    if entry.principal_id != auth.principal.id and not auth.is_admin:
        raise DomainError("FORBIDDEN", "只能查询自己的票据")

    now = utcnow()
    if entry.state == QueueState.OFFERED:
        if entry.offer_expires_at and entry.offer_expires_at > now:
            # 自动 confirm：RESERVED -> GRANTED（03 §4.3）
            lease = session.query(Lease).filter(Lease.lease_id == entry.lease_id).first()
            if lease is not None and lease.state == LeaseState.RESERVED:
                lease.state = LeaseState.GRANTED
                lease.granted_at = now
                lease.expires_at = now + timedelta(minutes=lease.ttl_minutes)
            entry.state = QueueState.GRANTED
            audit.record(session, actor=auth.email, action="confirm", device_id=lease.device_id if lease else None, lease_id=entry.lease_id)
            session.commit()
            return {"state": "GRANTED", "ticket_id": ticket_id, "serial_channels": _serial_channels(session, lease),
                "power_channels": _power_channels(session, lease),
                "lease": _lease_dict(lease) if lease else None}
        else:
            # offer 超时：取消并顺延下一位
            _handle_offer_timeout(session, entry)
            session.commit()
            return {"state": "CANCELLED", "ticket_id": ticket_id, "reason": "offer_timeout"}

    if entry.state == QueueState.QUEUED:
        return {"state": "QUEUED", "ticket_id": ticket_id, "position": position(session, entry)}
    if entry.state == QueueState.GRANTED:
        lease = session.query(Lease).filter(Lease.lease_id == entry.lease_id).first()
        return {"state": "GRANTED", "ticket_id": ticket_id, "serial_channels": _serial_channels(session, lease),
                "power_channels": _power_channels(session, lease),
                "lease": _lease_dict(lease) if lease else None}
    return {"state": entry.state, "ticket_id": ticket_id}


def _handle_offer_timeout(session: Session, entry: QueueEntry) -> None:
    lease = session.query(Lease).filter(Lease.lease_id == entry.lease_id).first()
    if lease is not None and lease.state == LeaseState.RESERVED:
        lease.state = LeaseState.RELEASED
        lease.released_at = utcnow()
        lease.end_reason = "offer_timeout"
    entry.state = QueueState.CANCELLED
    if lease is not None:
        device = session.get(Device, lease.device_id)
        if device is not None and device.status != DeviceStatus.PENDING_REMOVAL:
            _wake_queue(session, device)


def ticket_cancel(session: Session, auth: AuthContext, ticket_id: str) -> dict:
    entry = session.query(QueueEntry).filter(QueueEntry.entry_id == ticket_id).first()
    if entry is None:
        raise DomainError("NOT_FOUND", f"ticket {ticket_id} not found")
    if entry.principal_id != auth.principal.id and not auth.is_admin:
        raise DomainError("FORBIDDEN", "只能取消自己的票据")
    if entry.state == QueueState.QUEUED:
        cancel(session, entry, "cancelled")
        session.commit()
    elif entry.state == QueueState.OFFERED:
        # 放弃 offer：必须同时释放 RESERVED 预留租约并唤醒设备。
        # 旧实现只对 QUEUED 生效，OFFERED 期间取消是「空操作」，设备会一直
        # 停在 occupied 等 offer 窗口超时（就是「点释放后设备不回池」的成因）。
        lease = session.query(Lease).filter(Lease.lease_id == entry.lease_id).first()
        entry.state = QueueState.CANCELLED
        entry.offer_expires_at = None
        if lease is not None and lease.state == LeaseState.RESERVED:
            # _reclaim 内部会 _wake_queue（无人排队则转 available）
            _reclaim(session, lease, LeaseState.RELEASED, "offer_declined", actor=auth.email)
        else:
            device = session.get(Device, lease.device_id) if lease is not None else None
            if device is not None and device.status != DeviceStatus.PENDING_REMOVAL:
                _wake_queue(session, device)
        session.commit()
    return {"ticket_id": ticket_id, "ok": True, "state": entry.state}


def orphan_scan(session: Session) -> int:
    """兜底自愈：设备处于 occupied 但已经没有任何有效占用 → 回 available。

    覆盖历史残留（进程重启、offer 取消/超时竞态、释放后队列残票等）：
    - 该设备没有任何 ACTIVE 租约（GRANTED/EXPIRING/RESERVED）；
    - 该设备（或它所属品类池）没有仍在窗口内的 OFFERED 票；
    - 健康级别为 L3（非 L3 交给巡检决定 pending/offline）。
    """
    now = utcnow()
    ownership.lock(session)
    session.flush()
    live_device_ids = {
        row[0]
        for row in session.query(Lease.device_id).filter(Lease.state.in_(LeaseState.ACTIVE)).all()
    }
    occupied = session.query(Device).populate_existing().filter(Device.status == DeviceStatus.OCCUPIED).all()
    fixed = 0
    for d in occupied:
        if d.device_id in live_device_ids:
            continue
        pending_offer = (
            session.query(QueueEntry)
            .filter(
                QueueEntry.target_type == "device",
                QueueEntry.target_code == d.device_id,
                QueueEntry.state == QueueState.OFFERED,
                QueueEntry.offer_expires_at.isnot(None),
                QueueEntry.offer_expires_at > now,
            )
            .count()
        )
        if pending_offer == 0 and d.model_class:
            pending_offer = (
                session.query(QueueEntry)
                .filter(
                    QueueEntry.target_type == "product",
                    QueueEntry.target_code == d.model_class,
                    QueueEntry.state == QueueState.OFFERED,
                    QueueEntry.offer_expires_at.isnot(None),
                    QueueEntry.offer_expires_at > now,
                )
                .count()
            )
        if pending_offer:
            continue
        from app.domain import serial_link
        last = (session.query(Lease).populate_existing().filter_by(device_id=d.device_id)
                .order_by(Lease.created_at.desc()).first())
        if ((last and last.force_offline and not _recovered(session, d, last))
                or not serial_link.can_apply(session, d)
                or not serial_link.permits_offline_recovery(session, d)):
            d.status = DeviceStatus.OFFLINE
            d.health_level = HealthLevel.L0
            fixed += 1
            continue
        if d.health_level != HealthLevel.L3:
            continue
        d.status = DeviceStatus.AVAILABLE
        fixed += 1
        audit.record(
            session, actor="system", action="orphan_recover", device_id=d.device_id,
            detail={"reason": "occupied without active lease"},
        )
    if fixed:
        session.commit()
    return fixed


def expire_scan(session: Session) -> dict:
    """租约到期扫描：GRANTED->EXPIRING（宽限开始），EXPIRING 超宽限->EXPIRED 强制回收。"""
    now = utcnow()
    expiring = (
        session.query(Lease)
        .filter(Lease.state == LeaseState.GRANTED, Lease.expires_at.isnot(None), Lease.expires_at <= now)
        .all()
    )
    for l in expiring:
        l.state = LeaseState.EXPIRING
        audit.record(session, actor="system", action="expiring", device_id=l.device_id, lease_id=l.lease_id)

    grace_minutes = int(get_runtime_value(session, "lease_grace_minutes"))
    grace_cutoff = now - timedelta(minutes=grace_minutes)
    expired = (
        session.query(Lease)
        .filter(Lease.state == LeaseState.EXPIRING, Lease.expires_at.isnot(None), Lease.expires_at <= grace_cutoff)
        .all()
    )
    for l in expired:
        _reclaim(session, l, LeaseState.EXPIRED, "expired", actor="system")
        if l.principal:
            create_notice(
                session,
                "lease_expired",
                title="租约超时回收",
                body=f"你的租约 {l.lease_id}（设备 {l.device_id}）已超时并强制回收。",
                recipients=[l.principal.email],
                device_id=l.device_id,
                severity="warn",
            )

    session.commit()
    return {"expiring": len(expiring), "expired": len(expired)}


def heartbeat_scan(session: Session) -> int:
    """心跳超时扫描（v0.18）：超过 interval+grace 未心跳的活跃租约强制回收。

    不依赖 Agent 自觉，由 worker 周期调用；heartbeat_required 关闭时跳过。
    """
    if not bool(get_runtime_value(session, "heartbeat_required")):
        return 0
    now = utcnow()
    interval = int(get_runtime_value(session, "heartbeat_interval_minutes"))
    grace = int(get_runtime_value(session, "heartbeat_miss_grace_minutes"))
    cutoff = now - timedelta(minutes=interval + grace)
    stale = (
        session.query(Lease)
        .filter(
            Lease.state.in_(LeaseState.ACTIVE),
            Lease.last_heartbeat_at.isnot(None),
            Lease.last_heartbeat_at <= cutoff,
        )
        .all()
    )
    for l in stale:
        _reclaim(session, l, LeaseState.EXPIRED, "heartbeat_lost", actor="system")
        if l.principal:
            create_notice(
                session,
                "lease_heartbeat_lost",
                title="心跳超时回收",
                body=f"你的租约 {l.lease_id}（设备 {l.device_id}）因超时未心跳被强制回收。",
                recipients=[l.principal.email],
                device_id=l.device_id,
                severity="warn",
            )
    session.commit()
    return len(stale)


def offer_timeout_scan(session: Session) -> int:
    """offer 确认窗口超时：取消队首、顺延下一位。"""
    now = utcnow()
    offered = (
        session.query(QueueEntry)
        .filter(QueueEntry.state == QueueState.OFFERED, QueueEntry.offer_expires_at.isnot(None), QueueEntry.offer_expires_at <= now)
        .all()
    )
    for entry in offered:
        _handle_offer_timeout(session, entry)
    session.commit()
    return len(offered)
