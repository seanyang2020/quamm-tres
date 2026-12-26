"""资源目录与设备注册（见 10 B 域、04 身份识别）。

probe -> register 两段式，中间用 form_id 串起来（form 存内存，30 分钟有效）。
"""
from __future__ import annotations

import threading
from dataclasses import dataclass, field
from datetime import timedelta

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import settings
from app.domain import serial_link as link_status
from app.constants import (
    DeviceStatus,
    HealthLevel,
    LeaseState,
    ProbeSource,
    QueueState,
    RegisterChannel,
    is_claimable,
)
import json
import logging

from app.domain import audit, device_acl
from app.domain.device_naming import (
    SOURCE_EXPLICIT,
    resolve_device_display_name,
)
from app.domain.identity import (
    board_sn,
    comres_tombstone_keys,
    comres_port_tombstone_key,
    is_placeholder_mac,
    is_usable_mac,
    mac_match_key,
    match_device_by_identity,
)
from app.domain.notices import notify_device_unregistered
from app.domain.probe import probe_device
from app.models import (
    ComresDeviceTombstone,
    Device,
    DeviceSerialPort,
    FlashJob,
    Lease,
    PowerResBinding,
    ProductType,
    QueueEntry,
    SerialAction,
    SerialLogCursor,
    SerialState,
    WireLogNode,
    WireLogPortBinding,
)
from app.runtime_config import get_runtime_value
from app.utils import new_device_id, new_flash_id, new_form_id, utcnow

logger = logging.getLogger("quamm-res.catalog")

def _batch_serial_links(session: Session, device_ids: list[str]) -> dict:
    grouped = {did: [] for did in device_ids}
    if not grouped:
        return grouped
    rows = (session.query(WireLogPortBinding, WireLogNode)
            .outerjoin(WireLogNode, WireLogNode.node_id == WireLogPortBinding.node_id)
            .filter(WireLogPortBinding.bound_device_id.in_(device_ids))
            .order_by(WireLogPortBinding.slot).all())
    for binding, node in rows:
        if link_status.current_binding(binding):
            grouped[binding.bound_device_id].append((binding, node))
    return grouped


def _serial_lost(device, rows):
    return link_status.serial_required(device) and not any(
        link_status.binding_link_ok(b, n) for b, n in rows
    )


def _visible_status(device, lost):
    if lost and not device.locked and device.status == DeviceStatus.AVAILABLE:
        return DeviceStatus.OFFLINE
    return device.status


FORM_TTL_MINUTES = 30

# v0.12：四列都非空才算「完整」，缺任一即「信息不全」（不强制填全）。
COMPLETE_FIELDS = ("defconfig", "sdk_repo_cmd", "build_cmd", "image_path")
METADATA_FIELDS = (
    "defconfig", "sdk_repo_cmd", "build_cmd", "image_path", "notes",
    "flash_method", "feature_filter", "db_project_name",
)
# v0.23：芯片/浮点能力（不纳入「完整度」判定，允许信息不全，不阻塞注册）。
CHIP_FIELDS = ("chip_model", "float_abi", "has_fpu")
# v1.2.10：固件类型（机型级默认）
OS_KIND_FIELDS = ("os_kind", "version_pattern", "probe_profile")
# v1.2.11：固件品类（机型级）
FW_FAMILY_FIELDS = ("fw_family_key", "fw_family_label", "build_config")
_VALID_FLASH_METHODS = ("db", "image", "unsupported")


def normalize_db_project_name(value: str | None) -> str | None:
    """保存前探测归一化 db_project_name；空值保持 None。"""
    text = (str(value).strip() if value is not None else "") or ""
    if not text:
        return None
    from app import db_source

    try:
        norm = db_source.normalize_project_spec(text)
    except DomainError:
        return text
    return (norm.get("normalized") or text).strip() or None


def normalize_feature_filter(value) -> str | None:
    """feature_filter 存 JSON 数组文本；空 → None。"""
    import json as _json

    from app import db_source

    features = db_source.parse_feature_filter(value)
    if not features:
        return None
    return _json.dumps(features, ensure_ascii=False)


def normalize_flash_method(value: str | None, default: str = "db") -> str:
    method = (str(value).strip().lower() if value is not None else "") or default
    return method if method in _VALID_FLASH_METHODS else default

# 已知 ARM CPU part -> 主芯片型号（探测自动回填 chip_model 用，best-effort）。
_CPU_PART_MODELS = {
    "0xc07": "Cortex-A7",
    "0xc09": "Cortex-A9",
    "0xc0f": "Cortex-A15",
    "0xd03": "Cortex-A53",
    "0xd07": "Cortex-A57",
    "0xd08": "Cortex-A72",
}


def _persist_eng_config(device, result) -> None:
    """把探测到的工程配置指纹写进 device.eng_config（JSON 文本）。

    老固件无 build-info/config.gz 时 extra 里这两项为 None，此时不覆盖原值。
    """
    import json as _json

    extra = (result.extra or {})
    build_info = extra.get("build_info") or {}
    eng_config = extra.get("eng_config") or {}
    if not build_info and not eng_config:
        return
    from app.domain import serial_link
    payload = serial_link._json_obj(device.eng_config) or {}
    if build_info:
        payload["build_info"] = build_info
    if eng_config:
        payload["eng_config"] = eng_config
    device.eng_config = _json.dumps(payload, ensure_ascii=False, sort_keys=True)


def product_complete(pt: ProductType) -> bool:
    """工程配置/SDK 获取/编译命令/镜像路径四列都非空 = complete。"""
    return all((getattr(pt, f, None) or "").strip() for f in COMPLETE_FIELDS)


def _backfill_product_chip(session, type_code: str | None, extra: dict | None) -> None:
    """v0.23：注册时若探测读到了 /proc/cpuinfo，自动回填机型芯片/浮点字段。

    只补空/auto 值，不覆盖人工设定；探测不到（mock / L0）直接跳过，不阻塞注册。
    不在此单独 commit：由 device_register 末尾统一 commit。
    """
    features = (extra or {}).get("features")
    if not type_code or type_code == "unknown_model" or features is None:
        return
    pt = session.get(ProductType, type_code)
    if pt is None:
        return
    has_fpu = any(t.startswith("vfp") or t == "neon" for t in features.lower().split())
    if has_fpu and not getattr(pt, "has_fpu", False):
        pt.has_fpu = True                       # 只升级 True，不把默认 False 当「无 FPU」写回
    cur = (getattr(pt, "float_abi", None) or "auto").strip().lower()
    if cur not in ("hard", "soft"):
        pt.float_abi = "hard" if has_fpu else "soft"
    if not (getattr(pt, "chip_model", None) or "").strip():
        part = ((extra or {}).get("cpu_part") or "").lower()
        if part in _CPU_PART_MODELS:
            pt.chip_model = _CPU_PART_MODELS[part]


class DomainError(Exception):
    """领域错误，code 对客户端可见。"""

    def __init__(self, code: str, message: str, detail: dict | None = None):
        self.code = code
        self.message = message
        self.detail = detail or {}
        super().__init__(message)


def _resolve_probe_source(source: str | None) -> str:
    """集中解析/校验探测来源；生产禁止静默 mock。

    - None → settings.probe_backend
    - strip/lower 后必须属于 ProbeSource.ALL_SOURCES
    - mock 且 settings.allow_mock_probe=False → DomainError MOCK_PROBE_DISABLED
    """
    raw = settings.probe_backend if source is None else source
    value = str(raw).strip().lower()
    if value not in ProbeSource.ALL_SOURCES:
        raise DomainError(
            "INVALID_PROBE_SOURCE",
            f"非法探测来源：{value!r}，允许：{', '.join(sorted(ProbeSource.ALL_SOURCES))}",
            {"source": value},
        )
    if value == ProbeSource.MOCK and not settings.allow_mock_probe:
        raise DomainError(
            "MOCK_PROBE_DISABLED",
            "生产禁止 mock；真实设备请使用 real",
            {"source": value, "allow_mock_probe": False},
        )
    return value


@dataclass
class _RegistrationForm:
    form_id: str
    ip: str
    port: int
    probe: dict
    created_at: object
    expires_at: object
    hint_model: str | None = None
    hint_position: str | None = None
    agent_info: str | None = None
    flash: dict = field(default_factory=dict)


def _clean_agent_info(value) -> str | None:
    """调用方 Agent 自报身份（如 WorkBuddy/豆包），作为备注；截断到 128 字符。"""
    if value is None:
        return None
    text = str(value).strip()
    return text[:128] or None


class FormStore:
    """注册表单暂存（内存 + TTL）。单进程 MCP 下够用，未来可换表/Redis。"""

    def __init__(self, ttl_minutes: int = FORM_TTL_MINUTES):
        self._forms: dict[str, _RegistrationForm] = {}
        self._flash: dict[str, dict] = {}
        self._ttl = timedelta(minutes=ttl_minutes)
        self._lock = threading.Lock()

    def put(self, form: _RegistrationForm) -> None:
        with self._lock:
            self._forms[form.form_id] = form

    def get(self, form_id: str) -> _RegistrationForm | None:
        with self._lock:
            form = self._forms.get(form_id)
            if form is None:
                return None
            if form.expires_at <= utcnow():
                self._forms.pop(form_id, None)
                return None
            return form

    def put_flash(self, flash_id: str, data: dict) -> None:
        with self._lock:
            self._flash[flash_id] = data

    def get_flash(self, flash_id: str) -> dict | None:
        with self._lock:
            return self._flash.get(flash_id)


form_store = FormStore()


# ---------- 只读 ----------

def list_products(session: Session, keyword: str | None = None, only_available: bool = False) -> list[dict]:
    q = session.query(ProductType)
    if keyword:
        q = q.filter(
            (ProductType.type_code.ilike(f"%{keyword}%"))
            | (ProductType.display_name.ilike(f"%{keyword}%"))
        )
    products = q.order_by(ProductType.type_code).all()

    # 每个机型统计：总数 / 可用 / 占用 / leased / queued（量级小，Python 侧计数，跨库一致）
    devices = session.query(Device).filter(Device.status.notin_([DeviceStatus.RETIRED, DeviceStatus.IGNORED])).all()
    stats: dict[str, dict] = {
        p.type_code: {"total": 0, "available": 0, "occupied": 0, "leased": 0, "queued": 0}
        for p in products
    }
    from app.domain.device_review import pending as pending_review
    device_model = {d.device_id: d.model_class for d in devices}
    for d in devices:
        if d.model_class not in stats:
            stats[d.model_class] = {"total": 0, "available": 0, "occupied": 0, "leased": 0, "queued": 0}
        st = stats[d.model_class]
        st["total"] += 1
        if not pending_review(d) and not d.locked and link_status.can_apply(session, d) and is_claimable(
            d.status, d.health_level, get_runtime_value(session, "allow_apply_when_suspect")
        ):
            st["available"] += 1
        if d.status == DeviceStatus.OCCUPIED:
            st["occupied"] += 1

    # leased：该机型设备上处于活跃态的租约数（按机型池汇总）
    active_leases = (
        session.query(Lease).filter(Lease.state.in_(LeaseState.ACTIVE)).all()
    )
    for l in active_leases:
        model = device_model.get(l.device_id)
        if model in stats:
            stats[model]["leased"] += 1

    # queued：按机型排队（target_type=product）且仍 QUEUED 的人数
    product_queues = (
        session.query(QueueEntry)
        .filter(QueueEntry.target_type == "product", QueueEntry.state == QueueState.QUEUED)
        .all()
    )
    for e in product_queues:
        if e.target_code in stats:
            stats[e.target_code]["queued"] += 1

    result = []
    for p in products:
        st = stats.get(p.type_code, {"total": 0, "available": 0, "occupied": 0, "leased": 0, "queued": 0})
        if only_available and st["available"] <= 0:
            continue
        complete = product_complete(p)
        row = {
            "type_code": p.type_code,
            "display_name": p.display_name,
            "has_screen": p.has_screen,
            "has_led": p.has_led,
            "serial_count": p.serial_count,
            "adb_port": p.adb_port,
            "enabled": p.enabled,
            "total": st["total"],
            "available": st["available"],
            "occupied": st["occupied"],
            "leased": st["leased"],
            "queued": st["queued"],
            "complete": complete,
            "complete_label": "完整" if complete else "信息不全",
        }
        for f in METADATA_FIELDS:
            row[f] = getattr(p, f, None)
        for f in CHIP_FIELDS:
            row[f] = getattr(p, f, None)
        for f in OS_KIND_FIELDS:
            row[f] = getattr(p, f, None)
        # 派生展示：feature_filter 解析为 list，flash_method 缺省 db
        row["flash_method"] = normalize_flash_method(getattr(p, "flash_method", None))
        try:
            from app import db_source

            row["feature_filter"] = db_source.parse_feature_filter(
                getattr(p, "feature_filter", None)
            ) or None
        except Exception:
            row["feature_filter"] = getattr(p, "feature_filter", None)
        result.append(row)
    return result


def _eng_config_dict(d: Device) -> dict | None:
    """device.eng_config（JSON 文本）反序列化为 dict；空/坏数据返回 None。"""
    raw = getattr(d, "eng_config", None)
    if not raw:
        return None
    try:
        import json as _json

        return _json.loads(raw)
    except (ValueError, TypeError):
        return None


def _parse_probe_evidence(raw: str | None):
    """device.probe_evidence（JSON 数组文本）→ list；空/坏数据返回 None。"""
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return None
    return data if isinstance(data, list) else None


def _parse_build_config(raw: str | None):
    """device.build_config（JSON 文本）→ dict；已是 dict 则原样；坏数据 None。"""
    if raw is None:
        return None
    if isinstance(raw, dict):
        return raw
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return None
    return data if isinstance(data, dict) else None


def _batch_active_leases(session: Session) -> dict[str, dict]:
    """一次查出所有活跃租约扁平字段：device_id → {holder_email, lease_id, ...}。"""
    from app.models import Principal

    rows = (
        session.query(
            Lease.device_id,
            Lease.lease_id,
            Lease.state,
            Lease.expires_at,
            Lease.origin,
            Principal.email,
        )
        .join(Principal, Principal.id == Lease.principal_id)
        .filter(Lease.state.in_(LeaseState.ACTIVE))
        .all()
    )
    out: dict[str, dict] = {}
    for device_id, lease_id, state, expires_at, origin, email in rows:
        out[device_id] = {
            "holder_email": email,
            "lease_id": lease_id,
            "lease_expires_at": expires_at.isoformat() if expires_at else None,
            "lease_state": state,
            "lease_origin": origin or "agent",
        }
    return out


def _active_lease_for_device(session: Session, device_id: str) -> dict | None:
    from app.models import Principal

    row = (
        session.query(
            Lease.lease_id,
            Lease.state,
            Lease.expires_at,
            Lease.origin,
            Principal.email,
        )
        .join(Principal, Principal.id == Lease.principal_id)
        .filter(Lease.device_id == device_id, Lease.state.in_(LeaseState.ACTIVE))
        .first()
    )
    if row is None:
        return None
    lease_id, state, expires_at, origin, email = row
    return {
        "holder_email": email,
        "lease_id": lease_id,
        "lease_expires_at": expires_at.isoformat() if expires_at else None,
        "lease_state": state,
        "lease_origin": origin or "agent",
    }


def _public_device(
    d: Device,
    session: Session,
    for_agent: bool = True,
    holder_email: str | None = None,
    serial_rows: list | None = None,
    capabilities_summary: dict | None = None,
    lease_info: dict | None = None,
    viewer_email: str | None = None,
    baseline_index: dict | None = None,
    power_snapshot=None, duplicates=None,
) -> dict:
    """设备公开视图；for_agent=True 时脱敏（不给占用人身份，见 11 §7.5）。

    serial_rows: 预加载的绑定和节点，列表接口批量传入避免 N+1。
    capabilities_summary: 可选预计算能力摘要（由 build_summaries 批量生成）。
    lease_info: Web 视图活跃租约扁平字段（holder_email/lease_id/...）；detail 与 list 同源。
    viewer_email: 当前登录者，用于 lease_is_mine。
    baseline_index: v1.2.15 预加载的固件基线表，避免列表 N+1。
    """
    allow_suspect = bool(get_runtime_value(session, "allow_apply_when_suspect"))
    from app.domain import consistency

    if serial_rows is None:
        serial_rows = link_status.links(session, d.device_id)
    openable = any(link_status.binding_link_ok(b, n) for b, n in serial_rows)
    lost = link_status.serial_required(d) and not openable
    li = lease_info or {}
    # 兼容旧调用只传 holder_email
    resolved_holder = holder_email if holder_email is not None else li.get("holder_email")
    lease_id = li.get("lease_id")
    lease_expires_at = li.get("lease_expires_at")
    lease_state = li.get("lease_state")
    lease_origin = li.get("lease_origin")
    lease_is_mine = bool(
        resolved_holder and viewer_email and resolved_holder == viewer_email
    ) if (resolved_holder or viewer_email) else False

    data = {
        "device_id": d.device_id,
        "display_name": d.display_name,
        "model_class": d.model_class,
        "status": _visible_status(d, lost),
        "health_level": HealthLevel.L0 if lost else d.health_level,
        "claimable": bool(not d.locked and not lost)
        and is_claimable(d.status, d.health_level, allow_suspect),
        "adb_address": d.adb_address,
        "position_code": d.position_code,
        "project_name": d.project_name,
        "last_seen_at": d.last_seen_at.isoformat() if d.last_seen_at else None,
        "last_probe_at": d.last_probe_at.isoformat() if d.last_probe_at else None,
        "last_probe_error": d.last_probe_error or None,
        # t1661：前端区分 offline 原因（ok/node_offline/endpoint_unreachable/…）
        "status_reason": link_status.device_status_reason(session, d, serial_rows),
        "share_scope": d.share_scope or "shared",
        "locked": bool(d.locked),
        # Agent 视图脱敏：不暴露占用者 / 租约细节
        "holder_email": None if for_agent else resolved_holder,
        "lease_id": None if for_agent else lease_id,
        "lease_expires_at": None if for_agent else lease_expires_at,
        "lease_state": None if for_agent else lease_state,
        "lease_origin": None if for_agent else lease_origin,
        "lease_is_mine": False if for_agent else lease_is_mine,
        # 只读派生：设备中心「串口」按钮灰显用；不落库
        "serial_status_reason": link_status.serial_status_reason(session, d, serial_rows) if serial_rows else None,
        "serial_openable": openable,
        "serial_ports": len(serial_rows),
        # source / simulated：UI 与 AI 识别模拟设备；claimable 口径本 P0 不动
        "source": d.source,
        "simulated": bool(d.simulated),
    }
    if power_snapshot is None:
        from app.domain.offline_power import snapshot
        power_snapshot = snapshot(session, [d], email=viewer_email, lost={d.device_id} if lost else ())
    data.update(power_controlled=d.device_id in power_snapshot[0], force_claimable=d.device_id in power_snapshot[1])
    if capabilities_summary is not None:
        data["capabilities_summary"] = capabilities_summary
    # v0.31：工程配置指纹与一致性结论（Agent 视图也给精简版，便于申请前自查）
    data["config"] = consistency.check_device(
        session, d, baseline_index=baseline_index, duplicates=duplicates
    )
    # v0.54.35：重复登记闸——同 ADB 地址/MAC 存在其它非 retired 设备时不可申请。
    # 与 leasing._find_available 的过滤同口径（consistency.find_adb_duplicate_ids），
    # 展示与分配两道闸并行。
    dup_ids = data["config"].get("duplicate_ids") or []
    from app.domain import device_review
    if device_review.pending(d):
        data.update(claimable=False, claimable_reason="pending_review")
        if not for_agent:
            codes, basis, _ = device_review.suggest(session, d)
            data["review"] = dict(candidates=codes, basis=basis, created_at=d.created_at.isoformat(),
                                  duplicates=dup_ids)
    if dup_ids:
        data["force_claimable"] = False
        data["claimable"] = False
        data["duplicate_of"] = dup_ids[0]
        data["claimable_reason"] = "duplicate_adb"
    else:
        data["duplicate_of"] = None
    if not for_agent:
        data.update(
            {
                "owner": d.owner,
                "mac": d.mac,
                "sn": d.sn,
                "asset_tag": d.asset_tag,
                "registered_by": d.registered_by,
                "register_channel": d.register_channel,
                "register_agent": d.register_agent,
                "android_version": d.android_version,
                "build_fingerprint": d.build_fingerprint,
                "firmware_version": d.firmware_version,
                "board_dt": d.board_dt,
                "storage_type": d.storage_type,
                "has_wifi": d.has_wifi,
                "allowed_emails": device_acl.allowed_emails(d),
                "allowed_agent_labels": device_acl.allowed_agent_labels(d),
                "locked_by": d.locked_by,
                "locked_reason": d.locked_reason,
                # v0.54.10 (Redmine #8437): Web 视图返回真实 IP/端口，供编辑弹窗回填，避免空值回写
                "ip": d.ip,
                "adb_port": d.adb_port,
                "eng_config": _eng_config_dict(d),
                # v1.2.10 固件类型识别
                "os_kind": d.os_kind,
                "os_kind_source": d.os_kind_source,
                "os_version": d.os_version,
                "os_sdk": getattr(d, "os_sdk", None),
                "fw_build_id": d.fw_build_id,
                "fw_built_at": d.fw_built_at,
                "probe_confidence": int(d.probe_confidence or 0),
                "probe_evidence": _parse_probe_evidence(d.probe_evidence),
                # v1.2.11 固件品类身份
                "fw_family_key": getattr(d, "fw_family_key", None),
                "fw_family_label": getattr(d, "fw_family_label", None),
                "fw_build_key": getattr(d, "fw_build_key", None),
                "product_brand": getattr(d, "product_brand", None),
                "product_name": getattr(d, "product_name", None),
                "product_device": getattr(d, "product_device", None),
                "product_model": getattr(d, "product_model", None),
                "board_platform": getattr(d, "board_platform", None),
                "board_id": getattr(d, "board_id", None),
                "build_config": _parse_build_config(getattr(d, "build_config", None)),
            }
        )
    # 列表视图也需要固件列（agent 脱敏视图给精简字段）
    data["os_kind"] = d.os_kind
    data["os_version"] = d.os_version
    data["firmware_version"] = d.firmware_version
    data["fw_family_key"] = getattr(d, "fw_family_key", None)
    data["fw_family_label"] = getattr(d, "fw_family_label", None)
    from app.domain.firmware_family import format_firmware_display

    data["firmware_display"] = format_firmware_display(
        getattr(d, "fw_family_label", None),
        d.os_version or d.firmware_version or d.android_version,
        os_kind=d.os_kind,
    )
    return data


def list_devices(
    session: Session,
    model_class: str | None = None,
    status: str | None = None,
    limit: int = 100,
    for_agent: bool = True,
    claimable_only: bool = False,
    viewer_email: str | None = None,
    auth=None, include_force_claimable=False,
) -> list[dict]:
    q = session.query(Device)
    if model_class:
        q = q.filter(Device.model_class == model_class)
    if status:
        if status == DeviceStatus.OFFLINE:
            q = q.filter(Device.status.in_([DeviceStatus.OFFLINE, DeviceStatus.AVAILABLE]))
        else:
            q = q.filter(Device.status == status)
    else:
        # 默认不展示已注销（retired）/已忽略（ignored）设备；显式传 status 仍可查询
        q = q.filter(Device.status.notin_([DeviceStatus.RETIRED, DeviceStatus.IGNORED]))
    devices = q.order_by(Device.device_id).all()
    serial_map = _batch_serial_links(session, [d.device_id for d in devices])
    if status:
        devices = [d for d in devices if _visible_status(
            d, _serial_lost(d, serial_map[d.device_id])) == status]
    from app.domain.offline_power import snapshot
    from app.domain.consistency import duplicate_index
    duplicates = duplicate_index(session) if status != DeviceStatus.RETIRED else None
    power_snapshot = snapshot(session, devices, auth=auth, email=viewer_email,
                              lost={d.device_id for d in devices if _serial_lost(d, serial_map[d.device_id])})
    if claimable_only:
        # 只把"当前真正可申请"的设备返回给 Agent，避免拿到连不上的机器。
        # 与 _public_device 同口径：status/health/locked + 排除 ADB/MAC 重复登记（0.54.35 / 1.1.1）。
        allow_suspect = bool(get_runtime_value(session, "allow_apply_when_suspect"))
        dup_ids = duplicates or {}
        from app.domain.device_review import pending
        devices = [
            d for d in devices
            if not pending(d) and not d.locked and (
                is_claimable(d.status, d.health_level, allow_suspect) and not _serial_lost(d, serial_map[d.device_id])
                or include_force_claimable and d.device_id in power_snapshot[1])
            and d.device_id not in dup_ids
        ]
    devices = devices[:limit]
    lease_map: dict[str, dict] = {}
    if not for_agent:
        # Web 视图：活跃租约扁平字段（list/detail 同源，不再用 owner 代理）
        lease_map = _batch_active_leases(session)
    # v1.2.15：基线表一次查出，避免列表 N+1
    baseline_index = None
    try:
        from app.domain import baseline as _baseline

        baseline_index = _baseline.load_baseline_index(session)
    except Exception:  # noqa: BLE001
        baseline_index = None
    return [
        _public_device(
            d,
            session,
            for_agent=for_agent,
            holder_email=(lease_map.get(d.device_id) or {}).get("holder_email"),
            lease_info=lease_map.get(d.device_id),
            viewer_email=viewer_email,
            serial_rows=serial_map[d.device_id],
            power_snapshot=power_snapshot, duplicates=duplicates,
            baseline_index=baseline_index,
        )
        for d in devices
    ]


def list_positions(session: Session) -> list[dict]:
    """查询所有已注册设备的位置（含 IP/ADB 地址），按位置排序。

    位置为描述性文本（工位/会议室/机架机位等），不强制格式；
    未登记位置的设备排在最后，仍返回，便于补录。
    """
    devices = session.query(Device).all()
    rows = [
        {
            "device_id": d.device_id,
            "display_name": d.display_name,
            "model_class": d.model_class,
            "status": d.status,
            "health_level": d.health_level,
            "position_code": d.position_code,
            "owner": d.owner,
            "ip": d.ip,
            "adb_port": d.adb_port,
            "adb_address": d.adb_address,
        }
        for d in devices
    ]
    return sorted(rows, key=lambda r: (r["position_code"] is None, r["position_code"] or ""))


def device_info(
    session: Session,
    device_id: str,
    for_agent: bool = True,
    viewer_email: str | None = None,
) -> dict:
    d = session.get(Device, device_id)
    if d is None:
        raise DomainError("NOT_FOUND", f"device {device_id} not found")
    lease_info = None if for_agent else _active_lease_for_device(session, device_id)
    info = _public_device(
        d,
        session,
        for_agent=for_agent,
        holder_email=(lease_info or {}).get("holder_email"),
        lease_info=lease_info,
        viewer_email=viewer_email,
    )
    if (link_status._json_obj(d.eng_config) or {}).get("provisional"):
        info["identity_provisional"] = True
    if not for_agent and viewer_email:
        from app.domain import network_identity
        info["network_identity"] = network_identity.detail(session, d)
    return info


# ---------- v0.28：已注册设备手动探测（单体 / 批量待检·离线） ----------

def _has_active_lease(session: Session, device_id: str) -> bool:
    return (
        session.query(Lease)
        .filter(Lease.device_id == device_id, Lease.state.in_(LeaseState.ACTIVE))
        .first()
        is not None
    )


def _probe_error_text(result) -> str | None:
    """从 ProbeResult 取出可读失败原因；成功探测返回 None。"""
    if getattr(result, "reachable_l3", False):
        return None
    err = getattr(result, "error", None)
    if not err:
        err = (getattr(result, "extra", None) or {}).get("error")
    text = (err or "").strip()
    return text[:512] if text else None


def _apply_probe_result(
    device: Device, result, *, actor_email: str,
    session: Session | None = None, manual: bool = False,
) -> tuple[bool, bool]:
    """把一次探测结果写回设备；返回 (是否转正为 available, 是否降级为 offline)。

    manual=True 表示人工点「探测」触发，结果立即生效：探不到就把 available 直接
    置 offline（不等巡检失败阈值），但**有活跃租约的设备只更新健康度**，不动状态，
    避免破坏租约状态机。后台巡检仍走自己的阈值逻辑，不走这里。
    """
    if session is not None:
        target = (device.ip, device.adb_port, device.source)
        device = link_status.lock_device(session, device.device_id)
        if device is None or (device.ip, device.adb_port, device.source) != target:
            return False, False
    before_status = device.status
    device.last_probe_at = utcnow()
    probed_version = (result.extra or {}).get("firmware_version")
    if probed_version:
        device.firmware_version = probed_version
    # v0.31：注册/手动探测路径也回填工程名（此前只有巡检路径写，project_name 长期为空）
    probed_project = (result.extra or {}).get("project_name")
    if probed_project:
        device.project_name = probed_project
    _persist_eng_config(device, result)
    if device.source == "real":
        from app.domain import serial_link
        serial_link.record_adb_probe(device, device.last_probe_at if result.reachable_l3 else None, result)
    promoted = demoted = False
    allowed = before_status != DeviceStatus.OFFLINE or (
        session is not None and link_status.permits_offline_recovery(session, device))
    if result.reachable_l3 and not allowed:
        device.health_level = HealthLevel.L0
    elif result.reachable_l3:
        device.health_level = HealthLevel.L3
        device.consecutive_failures = 0
        device.last_seen_at = utcnow()
        device.last_probe_error = None  # 成功清空失败原因
        # 只有原本不可用、且没被锁定的设备才转正；occupied/维护中/锁定设备只更新健康度
        if (
            before_status in (DeviceStatus.PENDING, DeviceStatus.OFFLINE)
            and not bool(device.locked)
        ):
            device.status = DeviceStatus.AVAILABLE
            promoted = True
    else:
        device.health_level = result.level
        device.consecutive_failures = (device.consecutive_failures or 0) + 1
        device.last_probe_error = _probe_error_text(result)
        if manual and before_status == DeviceStatus.AVAILABLE:
            has_lease = _has_active_lease(session, device.device_id) if session is not None else False
            if not has_lease:
                device.status = DeviceStatus.OFFLINE
                demoted = True
    return promoted, demoted


def _db_config_for_os_probe(session: Session, d: Device) -> dict | None:
    """TRES 已有 config 指纹优先作为 family 权威源（供 probe_device_os）。"""
    try:
        from app.domain import consistency as _consistency

        cfg = _consistency.check_device(session, d)
        if cfg.get("state") != "fingerprinted":
            return None
        db_config = {
            "defconfig_short": cfg.get("defconfig_short"),
            "sha8": cfg.get("sha8"),
            "config_sha256": cfg.get("sha8"),
            "git": cfg.get("git"),
            "built_at": cfg.get("built_at"),
            "host": cfg.get("host"),
            "defconfig": cfg.get("defconfig"),
            "product_name": cfg.get("product_name") or d.project_name,
            "project": cfg.get("product_name") or d.project_name,
        }
        eng = _eng_config_dict(d) or {}
        bi = eng.get("build_info") or {}
        if bi:
            db_config["project"] = bi.get("project") or db_config.get("project")
            db_config["platform"] = bi.get("platform")
            db_config["config_sha256"] = bi.get("config_sha256") or db_config.get(
                "config_sha256"
            )
        return db_config
    except Exception:  # noqa: BLE001
        return None


def _run_device_os_probe(session: Session, d: Device) -> dict:
    """对已加载设备跑固件识别并写回 ORM（不 commit）。"""
    from app.domain.os_probe import apply_probe_to_device, probe_device_os

    pt = session.get(ProductType, d.model_class) if d.model_class else None
    result = probe_device_os(
        d.ip,
        d.adb_port or 5555,
        product_type=pt,
        db_config=_db_config_for_os_probe(session, d),
        db_fallback_version=d.os_version or d.firmware_version,
    )
    apply_probe_to_device(d, result)
    return result


def _firmware_summary(session: Session, d: Device, os_result: dict | None = None) -> dict:
    """探测合并返回体的 firmware 分项。"""
    from app.domain import consistency as _consistency

    cfg = _consistency.check_device(session, d)
    return {
        "os_kind": (os_result or {}).get("os_kind") or d.os_kind,
        "fw_family_label": (os_result or {}).get("fw_family_label") or d.fw_family_label,
        "os_version": (os_result or {}).get("os_version") or d.os_version,
        "config_state": cfg.get("state"),
    }


def _device_probe_serial_registered(
    session: Session, d: Device, *, actor_email: str,
) -> dict:
    """source=serial：优先 hub /api/ports 缓存（TTL 600s），过期才 probe-serial。"""
    from app.domain import serial_link, serial_probe

    binding = serial_link.primary_binding_for_device(session, d.device_id)
    if binding is None:
        raise DomainError("NO_BINDING", f"设备 {d.device_id} 没有串口绑定，无法探测")

    hub_port = serial_link.fetch_hub_port_for_binding(session, binding)
    if hub_port is not None and serial_link.hub_probe_is_fresh(hub_port):
        out = serial_link.apply_hub_probe_cache_to_device(
            session, d, binding, hub_port, actor_email=actor_email,
        )
        session.commit()
        return out

    # 缓存过期/无记录 → 走 probe-serial（直连 TCP COM）
    probe = serial_probe.probe_binding(
        session, binding.node_id, binding.slot, actor=actor_email,
    )
    level = str(probe.get("level") or "L0")
    reachable = level == HealthLevel.L3
    from app.domain.serial_link import binding_link_ok

    d = serial_link.lock_device(session, d.device_id)
    session.refresh(binding)
    if binding.bound_device_id != d.device_id:
        raise DomainError("NO_BINDING", "探测期间串口归属发生变化")
    node = session.get(WireLogNode, binding.node_id, populate_existing=True)
    link_ok = binding_link_ok(binding, node)
    allowed = d.status != DeviceStatus.OFFLINE or serial_link.permits_offline_recovery(session, d)
    before = d.status
    promoted, demoted = False, False
    d.last_probe_at = utcnow()
    if not allowed:
        d.health_level = HealthLevel.L0
        d.last_probe_error = "缺少有效的离线恢复证据"
    elif reachable:
        d.health_level = HealthLevel.L3
        d.consecutive_failures = 0
        d.last_seen_at = utcnow()
        d.last_probe_error = None
        if before in (DeviceStatus.PENDING, DeviceStatus.OFFLINE) and not bool(d.locked):
            d.status = (
                DeviceStatus.OCCUPIED
                if _has_active_lease(session, d.device_id)
                else DeviceStatus.AVAILABLE
            )
            promoted = True
        if probe.get("identity"):
            serial_link.apply_fingerprint_fields(
                d,
                {"identity": probe.get("identity"), "system": probe.get("system") or {}},
            )
    else:
        d.last_probe_error = f"serial_probe:{level}"[:512]
        if serial_link.adb_verified_recently(d):
            d.health_level = HealthLevel.L3
        elif link_ok:
            # 链路 ok：不因 probe 失败打 offline
            if (d.health_level or "") == HealthLevel.L0:
                d.health_level = HealthLevel.L3
            if before == DeviceStatus.OFFLINE:
                serial_link.recover_device_if_offline(
                    session, d.device_id, actor=actor_email, reason="probe_serial_link_ok",
                )
                promoted = d.status != DeviceStatus.OFFLINE
        else:
            d.health_level = HealthLevel.L0
            d.consecutive_failures = (d.consecutive_failures or 0) + 1
            if before == DeviceStatus.AVAILABLE and not _has_active_lease(session, d.device_id):
                d.status = DeviceStatus.OFFLINE
                demoted = True

    audit.record(
        session, actor=actor_email, action="device_probe", device_id=d.device_id,
        detail={
            "level": d.health_level, "promoted": promoted, "demoted": demoted,
            "source": d.source, "manual": True, "via": "probe_serial",
            "error": d.last_probe_error, "serial_level": level,
        },
    )
    session.commit()
    return {
        "device_id": d.device_id,
        "level": d.health_level,
        "status": d.status,
        "promoted": promoted,
        "demoted": demoted,
        "note": "串口主动探测（hub 缓存不可用或已过期）",
        "consecutive_failures": d.consecutive_failures,
        "last_probe_at": d.last_probe_at.isoformat() if d.last_probe_at else None,
        "last_probe_error": d.last_probe_error,
        "via": "probe_serial",
        "serial_probe": {
            "level": level,
            "identity": probe.get("identity"),
            "system": probe.get("system"),
        },
    }


def device_probe_registered(
    session: Session, device_id: str, *, actor_email: str, is_admin: bool = False,
) -> dict:
    """手动探测一台已注册设备（设备页「探测」按钮）。

    v0.54.28：任意已登录用户可探测任意非 retired 设备；``is_admin`` 保留兼容调用方，
    不再做注册人归属校验。审计仍记真实 ``actor_email``。

    v1.2.14：健康探测达 L3 且有 IP 时，同请求内继续识别固件身份；
    L0/L1/L2 不跑固件探测。固件超时/失败只记 last_probe_error 固件分项，
    不影响健康结果与状态流转。

    t1661：source=serial 先读 hub /api/ports 缓存（TTL 600s），新鲜则不占端口；
    过期/无记录才走 probe-serial。
    """
    import time

    _ = is_admin  # 兼容旧调用签名；探测不再按角色/注册人门禁
    d = session.get(Device, device_id)
    if d is None:
        raise DomainError("NOT_FOUND", f"device {device_id} not found")
    if d.status == DeviceStatus.RETIRED:
        raise DomainError("FORBIDDEN", f"设备 {device_id} 已注销，无法探测")

    if (d.source or "").lower() == "serial":
        return _device_probe_serial_registered(
            session, d, actor_email=actor_email,
        )

    if not d.ip:
        raise DomainError("NO_IP", f"设备 {device_id} 没有登记 IP，无法探测")

    from app.domain import device_recovery as recovery

    t0 = time.monotonic()
    health_timeout = settings.probe_timeout_seconds
    overall_budget = health_timeout * 2

    result = probe_device(
        d.ip, d.adb_port or 5555,
        timeout=health_timeout, source=d.source,
        session=session, device_id=d.device_id,
        project_name=d.project_name,
        device_type=recovery.extract_device_type(d),
        device_status=d.status,
        use_knock_cooldown=False,
    )
    knock_detail = (result.extra or {}).get("knock")
    if knock_detail:
        audit.record(
            session, actor=actor_email, action="pending_knock_recover",
            device_id=d.device_id, detail=knock_detail,
        )
    promoted, demoted = _apply_probe_result(
        d, result, actor_email=actor_email, session=session, manual=True
    )
    held_by_lease = (not demoted) and (not result.reachable_l3) and _has_active_lease(
        session, d.device_id
    )

    firmware = None
    os_result = None
    fw_error = None
    # 仅 L3 且有 IP 时同请求继续固件识别；整体不超过 probe_timeout * 2
    if result.level == HealthLevel.L3 and d.ip:
        remaining = overall_budget - (time.monotonic() - t0)
        if remaining <= 0:
            fw_error = "firmware_probe_timeout"
        else:
            try:
                os_result = _run_device_os_probe(session, d)
                firmware = _firmware_summary(session, d, os_result)
                audit.record(
                    session,
                    actor=actor_email,
                    action="device_probe_os",
                    device_id=d.device_id,
                    detail={
                        "os_kind": os_result.get("os_kind"),
                        "confidence": os_result.get("confidence"),
                        "source": os_result.get("source"),
                        "fw_family_key": os_result.get("fw_family_key"),
                        "binding": os_result.get("binding"),
                        "merged_with_health": True,
                    },
                )
            except Exception as exc:  # noqa: BLE001
                fw_error = f"firmware_probe_error: {exc}"
                logger.warning(
                    "device_probe_registered firmware probe failed for %s: %s",
                    d.device_id, exc,
                )
        if fw_error:
            # 固件分项失败不回滚健康结果；追加到 last_probe_error
            prev = (d.last_probe_error or "").strip()
            note_fw = f"firmware: {fw_error}"
            d.last_probe_error = f"{prev}; {note_fw}" if prev else note_fw

    audit.record(
        session, actor=actor_email, action="device_probe", device_id=d.device_id,
        detail={"level": result.level, "promoted": promoted, "demoted": demoted,
                "held_by_lease": held_by_lease, "source": d.source, "manual": True,
                "error": d.last_probe_error, "knock": knock_detail,
                "firmware": firmware, "firmware_error": fw_error},
    )
    session.commit()
    note = ""
    if held_by_lease:
        note = "该设备有活跃租约，探测失败只更新健康度，状态保持 " + str(d.status)
    out = {
        "device_id": d.device_id,
        "level": result.level,
        "status": d.status,
        "promoted": promoted,
        "demoted": demoted,
        "note": note,
        "consecutive_failures": d.consecutive_failures,
        "last_probe_at": d.last_probe_at.isoformat() if d.last_probe_at else None,
        "last_probe_error": d.last_probe_error,
        "knock": knock_detail,
    }
    if firmware is not None:
        out["firmware"] = firmware
    elif fw_error:
        out["firmware"] = None
        out["firmware_error"] = fw_error
    return out


def device_probe_os(
    session: Session, device_id: str, *, actor_email: str, is_admin: bool = False,
) -> dict:
    """识别设备固件类型 + 品类身份并回写；权限与手动探测一致（已登录即可）。"""
    _ = is_admin
    d = session.get(Device, device_id)
    if d is None:
        raise DomainError("NOT_FOUND", f"device {device_id} not found")
    if d.status == DeviceStatus.RETIRED:
        raise DomainError("FORBIDDEN", f"设备 {device_id} 已注销，无法探测")
    if not d.ip:
        raise DomainError("NO_IP", f"设备 {device_id} 没有登记 IP，无法探测固件类型")

    result = _run_device_os_probe(session, d)
    audit.record(
        session,
        actor=actor_email,
        action="device_probe_os",
        device_id=d.device_id,
        detail={
            "os_kind": result.get("os_kind"),
            "confidence": result.get("confidence"),
            "source": result.get("source"),
            "fw_family_key": result.get("fw_family_key"),
            "binding": result.get("binding"),
        },
    )
    session.commit()
    from app.domain import consistency as _consistency

    cfg = _consistency.check_device(session, d)
    return {
        "device_id": d.device_id,
        "os_kind": result.get("os_kind"),
        "confidence": result.get("confidence"),
        "evidence": result.get("evidence") or [],
        "os_version": result.get("os_version"),
        "fw_build_id": result.get("fw_build_id"),
        "fw_built_at": result.get("fw_built_at"),
        "firmware_version": result.get("firmware_version"),
        "firmware_display": result.get("firmware_display"),
        "source": result.get("source"),
        "android_version": result.get("android_version"),
        "os_kind_source": "probe",
        "fw_family_label": result.get("fw_family_label") or d.fw_family_label,
        "fw_build_key": result.get("fw_build_key") or d.fw_build_key,
        "config_state": cfg.get("state"),
        "identity": {
            "fw_family_key": result.get("fw_family_key"),
            "fw_family_label": result.get("fw_family_label"),
            "fw_build_key": result.get("fw_build_key"),
            "product_brand": result.get("product_brand"),
            "product_name": result.get("product_name"),
            "product_device": result.get("product_device"),
            "product_model": result.get("product_model"),
            "board_platform": result.get("board_platform"),
            "board_id": result.get("board_id"),
            "build_config": result.get("build_config"),
            "build_info": result.get("build_info"),
            "os_sdk": result.get("os_sdk"),
        },
        "binding": result.get("binding"),
    }


def list_firmware_families(session: Session) -> dict:
    """按 fw_family 聚合设备；附带跨 family 同版本黄标。"""
    from app.domain.firmware_family import flag_shared_version, group_families

    devices = (
        session.query(Device)
        .filter(Device.status.notin_([DeviceStatus.RETIRED, DeviceStatus.IGNORED]))
        .all()
    )
    # 附带 config.verdict 供直方图
    enriched = []
    for d in devices:
        try:
            from app.domain import consistency as _consistency

            cfg = _consistency.check_device(session, d)
        except Exception:  # noqa: BLE001
            cfg = None
        enriched.append(
            {
                "device_id": d.device_id,
                "fw_family_key": d.fw_family_key,
                "fw_family_label": d.fw_family_label,
                "os_kind": d.os_kind,
                "os_version": d.os_version,
                "firmware_version": d.firmware_version,
                "last_seen_at": d.last_seen_at,
                "last_probe_at": d.last_probe_at,
                "config": cfg,
            }
        )
    families = group_families(enriched)
    shared = flag_shared_version(enriched)
    return {"families": families, "shared_version_flags": shared, "total_devices": len(devices)}


def device_probe_batch(
    session: Session, *, statuses: list[str] | None = None,
    device_ids: list[str] | None = None, actor_email: str, limit: int = 20,
) -> dict:
    """批量探测（设备页「探测待检/离线」按钮）。并发 3 路，单次上限 20 台。"""
    q = session.query(Device).filter(Device.ip.isnot(None))
    if device_ids:
        q = q.filter(Device.device_id.in_(device_ids))
    elif statuses:
        q = q.filter(Device.status.in_(statuses))
    else:
        q = q.filter(Device.status.in_([DeviceStatus.PENDING, DeviceStatus.OFFLINE]))
    rows = q.order_by(Device.created_at.asc()).limit(max(1, min(limit, 20))).all()
    if not rows:
        return {"scanned": 0, "promoted": 0, "failed": 0, "results": []}

    from concurrent.futures import ThreadPoolExecutor

    # 线程内不碰 session：预解析 knock 判定与配置，经 kwargs 传入 probe_device。
    from app.domain import device_recovery as recovery

    targets = []
    for d in rows:
        dtype = recovery.extract_device_type(d)
        allow = recovery.should_knock_for(session, d, allow_wildcard=False)
        cfg = (
            recovery.resolve_knock_cfg(
                session, d.project_name, d.status,
                device_type=dtype, allow_wildcard=False,
            )
            if allow else None
        )
        targets.append((
            d.device_id, d.ip, d.adb_port or 5555, d.source,
            d.project_name, dtype, d.status, cfg,
        ))

    def run(item):
        device_id, ip, port, source, project_name, device_type, device_status, knock_cfg = item
        try:
            # 批量线程无 session：若需 knock，在线程内直接 knock_probe 再重探，
            # 避免跨线程使用 SQLAlchemy session。
            if knock_cfg is not None:
                first = probe_device(
                    ip, port, timeout=settings.probe_timeout_seconds, source=source,
                    knock=False,
                )
                if first.reachable_l3:
                    return device_id, first
                if recovery.tcp_open(ip, port):
                    return device_id, first
                if not recovery.ping_ok(ip):
                    return device_id, first
                kr = recovery.knock_probe(
                    ip,
                    str(knock_cfg["eventcode"]),
                    adb_port=port,
                    wait_timeout=int(knock_cfg["wait_timeout"]),
                    use_cooldown=False,
                )
                first.extra = {**(first.extra or {}), "knock": kr}
                if kr.get("adb_ready"):
                    second = probe_device(
                        ip, port, timeout=settings.probe_timeout_seconds,
                        source=source, knock=False,
                    )
                    second.extra = {**(second.extra or {}), "knock": kr}
                    return device_id, second
                rounds = kr.get("rounds_attempted") or 0
                suffix = f"敲门{rounds}轮仍未起: {kr.get('error') or '敲门未拉起 adbd'}"
                first.error = (
                    f"{first.error}; {suffix}" if first.error else suffix
                )[:512]
                return device_id, first
            return device_id, probe_device(
                ip, port, timeout=settings.probe_timeout_seconds, source=source,
                project_name=project_name, device_type=device_type,
                device_status=device_status,
                knock=False,
            )
        except Exception:  # noqa: BLE001
            return device_id, None

    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(run, targets))

    by_id = {d.device_id: d for d in rows}
    out = []
    promoted = demoted = failed = 0
    for device_id, result in results:
        d = by_id.get(device_id)
        if d is None:
            continue
        if result is None:
            failed += 1
            out.append({"device_id": device_id, "level": None, "status": d.status, "promoted": False})
            continue
        was_promoted, was_demoted = _apply_probe_result(
            d, result, actor_email=actor_email, session=session, manual=True
        )
        if was_promoted:
            promoted += 1
        if was_demoted:
            demoted += 1
        if not result.reachable_l3:
            failed += 1
        out.append({
            "device_id": device_id,
            "level": result.level,
            "status": d.status,
            "promoted": was_promoted,
            "demoted": was_demoted,
        })
    audit.record(
        session, actor=actor_email, action="device_probe_batch",
        detail={"scanned": len(rows), "promoted": promoted, "demoted": demoted,
                "failed": failed, "statuses": statuses or [],
                "device_ids": device_ids or []},
    )
    session.commit()
    return {"scanned": len(rows), "promoted": promoted, "demoted": demoted,
            "failed": failed, "results": out}


# ---------- 注册 ----------

def _match_existing(session: Session, probe: dict) -> Device | None:
    """强锚比对：委托 ``match_device_by_identity``（归一化 MAC、跳过占位、排除活体 retired）。

    唯一 retired 命中时返回该行（调用方须清 retired_at）；多命中不复活。
    """
    device, _matched_by = match_device_by_identity(session, probe)
    return device


def _adb_conflict_devices(
    session: Session, ip: str | None, adb_port: int | None, exclude_id: str | None = None
) -> list[Device]:
    """同 (ip, adb_port) 的其它非 retired 设备（应用层 ADB 地址唯一校验）。

    v0.54.32：不加 DB 唯一索引（存量已有重复行，迁移会失败），改为查询校验。
    """
    ip_n = (ip or "").strip()
    if not ip_n:
        return []
    q = session.query(Device).filter(
        Device.ip == ip_n,
        Device.adb_port == (adb_port or 5555),
        Device.status.notin_([DeviceStatus.RETIRED, DeviceStatus.IGNORED]),
    )
    if exclude_id:
        q = q.filter(Device.device_id != exclude_id)
    return q.order_by(Device.device_id).all()


def _identity_conflicts(probe: dict, other: Device) -> bool:
    """probe 与既有设备的强身份是否矛盾（可用 MAC 或 SN 归一化后不相等）。"""
    pm = probe.get("mac")
    om = other.mac
    if is_usable_mac(pm) and is_usable_mac(om) and mac_match_key(pm) != mac_match_key(om):
        return True
    ps = (probe.get("sn") or "").strip() or None
    osn = (other.sn or "").strip() or None
    if ps and osn and ps != osn:
        return True
    return False


def _conflict_error(
    session: Session, probe: dict, other: Device, extra: dict | None = None
) -> DomainError:
    detail = {
        "conflict_device_id": other.device_id,
        "conflict_display_name": other.display_name,
        "conflict_status": other.status,
        "conflict_adb_address": other.adb_address,
    }
    lease = _active_lease_for_device(session, other.device_id)
    if lease is not None:
        detail["lease_id"] = lease.get("lease_id")
        detail["lease_state"] = lease.get("lease_state")
    if extra:
        detail.update(extra)
    return DomainError(
        "DEVICE_ADB_CONFLICT",
        f"ADB 地址 {other.adb_address} 已被设备 {other.device_id}"
        f"（{other.display_name or '未命名'}，{other.status}）登记，"
        "拒绝重复登记；请先在管理端合并/注销重复设备",
        detail,
    )


def device_probe(
    session: Session,
    ip: str,
    port: int = 5555,
    hint_model: str | None = None,
    hint_position: str | None = None,
    source: str | None = None,
    agent_info: str | None = None,
    timeout: int | None = None,
) -> dict:
    # 入口闸门：禁止 mock 静默进入 form（生产 allow_mock_probe=False）。
    resolved_source = _resolve_probe_source(source)
    probe_timeout = timeout or settings.probe_timeout_seconds
    result = probe_device(
        ip, port or 5555, timeout=probe_timeout, source=resolved_source,
        session=session,
        allow_wildcard_knock=True,
        use_knock_cooldown=False,
    )
    probe = {
        "ip": ip,
        "adb_port": port,
        "source": resolved_source,
        "level": result.level,
        "mac": result.mac,
        "sn": board_sn(result.sn),
        "model": result.model,
        "android_version": result.android_version,
        "build_fingerprint": result.build_fingerprint,
        "asset_tag": result.asset_tag,
        "extra": result.extra or {},
    }

    # 同 IP 幂等：30 分钟内重复 probe 返回同一个 form
    now = utcnow()
    existing, matched_by = match_device_by_identity(session, probe)
    match = {"result": "new", "matched_device_id": None, "matched_by": None}
    if existing is not None:
        match = {
            "result": "existing",
            "matched_device_id": existing.device_id,
            "matched_by": matched_by,
        }

    form = _RegistrationForm(
        form_id=new_form_id(),
        ip=ip,
        port=port,
        probe=probe,
        created_at=now,
        expires_at=now + timedelta(minutes=FORM_TTL_MINUTES),
        hint_model=hint_model,
        hint_position=hint_position,
        agent_info=_clean_agent_info(agent_info),
    )
    form_store.put(form)

    hint_conflict = None
    if hint_model and result.model and hint_model != result.model:
        hint_conflict = f"探测机型 {result.model} 与提示 {hint_model} 不一致，以探测为准"

    need = ["position_code", "owner"]
    if result.reachable_l3:
        # L3 才提示点亮核对；无屏无灯机型跳过
        pass

    return {
        "form_id": form.form_id,
        "expires_at": form.expires_at.isoformat(),
        "probe": probe,
        "identity_match": match,
        "hint_conflict": hint_conflict,
        "need_from_human": need,
        "optional": ["flash_confirm"] if result.reachable_l3 else [],
        "next": "请让使用者提供位置编号（格式 302-R2-05）与维护责任人，然后调用 res_device_register 提交 form_id",
    }


def device_register(
    session: Session,
    form_id: str,
    position_code: str,
    owner: str,
    actor_email: str,
    model_class: str | None = None,
    note: str | None = None,
    agent_info: str | None = None,
    share_scope: str | None = None,
    allowed_emails: list[str] | None = None,
    allowed_agent_labels: list[str] | None = None,
    display_name: str | None = None,
) -> dict:
    form = form_store.get(form_id)
    if form is None:
        raise DomainError("FORM_EXPIRED", "表单已失效，请重新调用 res_device_probe")

    # 注册时显式自报优先；未给则回退 probe 阶段暂存的 Agent 身份。
    agent_info = _clean_agent_info(agent_info) or _clean_agent_info(
        getattr(form, "agent_info", None)
    )
    # v0.18 硬门禁：注册必须自报 Agent 身份，缺失直接拒绝。
    if not agent_info:
        raise DomainError(
            "AGENT_INFO_REQUIRED",
            "设备注册必须带 agent_info（调用方 Agent 名称/版本），请升级接入客户端后重试",
            {"required_field": "agent_info"},
        )

    if not position_code or not owner:
        missing = []
        if not position_code:
            missing.append("position_code")
        if not owner:
            missing.append("owner")
        raise DomainError("MISSING_FIELD", "缺少必填字段：" + ", ".join(missing), {"missing": missing})

    # 位置支持描述性表达（工位/会议室/机架机位等），仅做轻量规范化，不强制格式：
    # 去首尾空白、把内部连续空白折叠为单个空格。
    position_code = " ".join(position_code.split())
    owner = " ".join(owner.split())

    probe = {**form.probe, "sn": board_sn(form.probe.get("sn"))}
    form_source = _resolve_probe_source(probe.get("source"))

    # 机型字典校验（10 §3.1：不在字典里的 model_class 拒绝，或转 unknown_model）
    final_model = model_class or probe.get("model")
    if final_model:
        pt = session.get(ProductType, final_model)
        if pt is None:
            # 探测到的机型不在字典：不阻塞，标 unknown_model（能 adb 就能用，只是按机型筛不到）
            if model_class:
                raise DomainError("UNKNOWN_MODEL", f"机型 {model_class} 不在机型字典中；请先在「设置 → 设备类型」新增或派生该机型，再重新添加设备")
            final_model = "unknown_model"
    else:
        final_model = "unknown_model"

    # v0.54.8（#8436）：新建设备默认名优先用机型字典的可读展示名，
    # 不再把技术 type_code-position 当首选默认名。
    product_display = None
    if final_model != "unknown_model":
        pt_row = session.get(ProductType, final_model)
        if pt_row is not None:
            product_display = (pt_row.display_name or "").strip() or None

    # 身份强锚比对（MAC/SN/asset_tag）先算出来：
    # 重复注册同一台设备时，position_code 本来就属于它自己，不能按“位置重复”拒绝。
    existing = _match_existing(session, probe)

    # 位置允许重复：同一物理位置可以放多台设备（如一个工位/机架位上的多台样机），
    # 不再因 position_code 相同而拒绝注册；重复注册同一台设备仍由 _match_existing 更新。
    # 位置文本的空白校验与 trim 规范化已在上面完成。

    warnings: list[str] = []

    # v0.54.32：ADB 地址唯一校验。同 (ip, adb_port) 已有非 retired 设备时：
    # - 强身份冲突（可用 MAC/SN 归一化不相等）→ 409 拒绝，不新建；
    # - 对方有活跃租约且本次探测拿不到可用身份佐证同一台 → 409 拒绝
    #   （避免 DHCP 复用 IP 时把占用中的记录误改成另一台实物）；
    # - 其余（对方占位/空身份，或身份相等）→ 视为同一台，走更新分支。
    adb_matched = False
    probe_ip = (probe.get("ip") or "").strip()
    if existing is None and probe_ip:
        conflicts = _adb_conflict_devices(session, probe_ip, probe.get("adb_port", 5555))
        identity_conflict = None
        leased_conflict = None
        for c in conflicts:
            if _identity_conflicts(probe, c):
                identity_conflict = c
                break
            lease = _active_lease_for_device(session, c.device_id)
            if lease is not None and leased_conflict is None:
                leased_conflict = c
        if identity_conflict is not None:
            raise _conflict_error(session, probe, identity_conflict)
        if leased_conflict is not None and not (
            is_usable_mac(probe.get("mac")) or (probe.get("sn") or "").strip()
        ):
            raise _conflict_error(session, probe, leased_conflict)
        if conflicts:
            # 同一实物重复注册：不新建，改为更新命中设备
            existing = conflicts[0]
            warnings.append(
                "检测到相同 ADB 地址的已有设备 "
                f"{existing.device_id}，本次注册按更新处理（matched_by=adb），未新建"
            )
            adb_matched = True

    now = utcnow()
    # v0.54.37：人工登记命中忽略名单（tombstone）→ 自动清除并复活 ignored 设备。
    # 只拦自动建档，不拦任何人工登记；心跳自动路径不经过此处。
    reviving_ignored = existing is not None and existing.status == DeviceStatus.IGNORED
    if existing is not None:
        _clear_tombstones_for_device(session, existing, actor_email)
    if existing is not None:
        # 认定为已有设备：更新 IP/版本/位置，不新建（10 §4 结果 A）
        device = existing
        from app.domain import network_identity
        if (not device.ip or network_identity.management_ip(probe.get("ip"))) and (
                not device.mac or not probe.get("mac") or not device.ip
                or mac_match_key(probe["mac"]) == mac_match_key(device.mac)):
            device.ip = probe.get("ip") or device.ip
            device.adb_port = probe.get("adb_port") or device.adb_port
        # MAC 单向升级：库内占位/空 + probe 可用才写（不降级）
        probe_mac = probe.get("mac")
        if (not device.mac or is_placeholder_mac(device.mac)) and is_usable_mac(probe_mac):
            device.mac = probe_mac
        # SN 仅空值填充
        probe_sn = (probe.get("sn") or "").strip() or None
        if not device.sn and probe_sn:
            device.sn = probe_sn
        # 唯一 retired 复活：必须清 retired_at（status 下方按 L3/pending 统一写）
        if device.status == DeviceStatus.RETIRED or device.retired_at is not None:
            device.retired_at = None
        # 已挂串口的设备保持 source=serial：巡检会先试 ADB，失败回落串口。
        has_serial = (
            session.query(WireLogPortBinding)
            .filter(WireLogPortBinding.bound_device_id == device.device_id)
            .first()
        ) is not None
        if not has_serial:
            # 空值不覆盖既有真实 source；仅非空时更新
            if form_source:
                device.source = form_source
        device.android_version = probe.get("android_version") or device.android_version
        device.position_code = position_code
        device.owner = owner
        device.register_agent = agent_info
        if final_model != "unknown_model":
            device.model_class = final_model
        matched_as = "adb_existing" if adb_matched else "existing"
        # 已有设备：仅显式 display_name 非空时更新名称，空值/旧 note 不覆盖用户自定义名。
        explicit_name = (display_name or "").strip()[:128]
        if explicit_name:
            device.display_name = explicit_name
            name_source = SOURCE_EXPLICIT
        else:
            name_source = "kept"
        resolved_name = device.display_name
    else:
        # 新建：生产只落 real/serial；mock 仅 allow_mock_probe=True 的开发/测试可落
        if existing is None:
            if form_source == ProbeSource.MOCK:
                new_source = ProbeSource.MOCK  # 已通过 _resolve_probe_source 闸门
            elif form_source in ProbeSource.PRODUCTION_SOURCES:
                new_source = form_source
            else:
                raise DomainError(
                    "INVALID_PROBE_SOURCE",
                    f"新建设备 source 只能是 real/serial，拒绝 {form_source!r}",
                    {"source": form_source},
                )
            resolved_name, name_source = resolve_device_display_name(
                explicit_display_name=display_name,
                legacy_note=note,
                product_display_name=product_display,
                model_class=final_model,
                position_code=position_code,
            )
            new_mac = probe.get("mac") if is_usable_mac(probe.get("mac")) else None
            device = Device(
                device_id=new_device_id(),
                display_name=resolved_name,
                model_class=final_model if final_model != "unknown_model" else None,
                mac=new_mac,
                sn=probe.get("sn"),
                asset_tag=probe.get("asset_tag"),
                position_code=position_code,
                owner=owner,
                status=DeviceStatus.PENDING,
                health_level=probe.get("level", HealthLevel.L0),
                registered_by=actor_email,
                register_channel=RegisterChannel.MCP_AGENT,
                register_agent=agent_info,
                source=new_source,
                ip=probe.get("ip"),
                adb_port=probe.get("adb_port", 5555),
                android_version=probe.get("android_version"),
                build_fingerprint=probe.get("build_fingerprint"),
                last_seen_at=now if probe.get("level") == HealthLevel.L3 else None,
                created_at=now,
            )
            session.add(device)
            session.flush()
            matched_as = "new"

    if form_source == ProbeSource.REAL and probe.get("ip") and not reviving_ignored:
        from app.domain import serial_link
        verified = probe.get("level") == HealthLevel.L3
        serial_link.record_adb_probe(device, form.created_at if verified else None)
        if serial_link.adb_verified_recently(device):
            device.health_level = HealthLevel.L3

    # 重注册不能将租用中、维护中或待下架设备重新放入可用池。
    if reviving_ignored:
        # 人工恢复忽略记录后需重新巡检方可入池。
        device.status = DeviceStatus.PENDING
    elif device.status in (DeviceStatus.MAINTENANCE, DeviceStatus.PENDING_REMOVAL) or device.locked:
        pass
    elif existing is not None and _has_active_lease(session, device.device_id):
        device.status = DeviceStatus.OCCUPIED
    elif device.status == DeviceStatus.OFFLINE and not link_status.permits_offline_recovery(session, device):
        device.health_level = HealthLevel.L0
    elif device.health_level == HealthLevel.L3:
        device.status = DeviceStatus.AVAILABLE
        device.consecutive_failures = 0
        device.last_seen_at = now
    else:
        device.status = DeviceStatus.PENDING

    device.last_probe_at = now
    # v0.26：共享范围与允许名单（注册即可定）
    _apply_share(device, share_scope, allowed_emails, allowed_agent_labels)
    # v0.23：探测得到芯片/浮点信息时自动回填机型字典（best-effort，不阻塞注册）。
    _backfill_product_chip(session, final_model, probe.get("extra") or {})
    audit.record(
        session,
        actor=actor_email,
        action="register",
        device_id=device.device_id,
        detail={
            "matched_as": matched_as,
            "model_class": final_model,
            "level": device.health_level,
            "agent_info": agent_info,
            "source": form_source,
            "simulated": bool(device.simulated),
        },
    )
    session.commit()

    return {
        "device_id": device.device_id,
        "status": device.status,
        "matched_as": matched_as,
        "display_name": resolved_name,
        "display_name_source": name_source,
        "agent_info": agent_info,
        "warnings": warnings,
        "next": "设备已受理；可用 res_list_devices 查询。若为 L3 已入池，申请用 res_apply 指定 device_id 或机型",
    }


def device_flash(session: Session, form_id: str, duration_sec: int = 8) -> dict:
    form = form_store.get(form_id)
    if form is None:
        raise DomainError("FORM_EXPIRED", "表单已失效，请重新调用 res_device_probe")

    model_class = form.probe.get("model")
    has_screen = has_led = False
    if model_class:
        pt = session.get(ProductType, model_class)
        if pt is not None:
            has_screen = pt.has_screen
            has_led = pt.has_led

    import random

    confirm_code = f"{random.randint(0, 9999):04d}"
    if has_screen:
        how = "screen"
    elif has_led:
        how = "led"
    else:
        how = "none"
        confirm_code = ""

    flash_id = new_flash_id()
    form_store.put_flash(flash_id, {"confirm_code": confirm_code, "form_id": form_id, "attempts": 0})
    return {
        "flash_id": flash_id,
        "confirm_code": confirm_code,
        "how": how,
        "next": (
            f"请使用者确认设备上是否显示 {confirm_code} 并闪烁，确认后调用 res_device_confirm 回填该码"
            if how != "none"
            else "该机型无屏无灯，无法点亮核对，直接调用 res_device_register 提交"
        ),
    }


def device_confirm(flash_id: str, code: str) -> dict:
    rec = form_store.get_flash(flash_id)
    if rec is None:
        raise DomainError("NOT_FOUND", "flash_id 不存在")
    if rec["confirm_code"] == code:
        return {"verified": True, "confidence": "high"}
    rec["attempts"] += 1
    if rec["attempts"] >= 3:
        raise DomainError("NEED_ADMIN", "连续 3 次核对失败，需管理员介入")
    return {"verified": False, "confidence": "medium", "attempts_left": 3 - rec["attempts"]}


def device_unregister(session: Session, device_id: str, actor_email: str,
                      is_admin: bool = False, ignore_port: bool = False) -> dict:
    d = session.get(Device, device_id)
    if d is None:
        raise DomainError("NOT_FOUND", f"device {device_id} not found")

    # 权限：注册人或管理员（10 §1.6）
    if not is_admin and d.registered_by != actor_email:
        raise DomainError("FORBIDDEN", "只有注册人或管理员可以注销该设备")

    from app.models import Lease
    from app.constants import LeaseState

    active = (
        session.query(Lease)
        .filter(Lease.device_id == device_id, Lease.state.in_(LeaseState.ACTIVE))
        .first()
    )
    now = utcnow()
    if active is not None:
        # 有活动租约：标 pending_removal，挂待下架；租约结束后自动注销
        d.status = DeviceStatus.PENDING_REMOVAL
        audit.record(
            session, actor=actor_email, action="unregister_pending_removal",
            device_id=device_id, detail={"lease_id": active.lease_id},
        )
        session.commit()
        raise DomainError(
            "HAS_ACTIVE_LEASE",
            f"该设备有活动租约 {active.lease_id}，已标 pending_removal，租约结束后自动摘除",
            {"lease_id": active.lease_id},
        )

    # v0.54.37 / 1.0.1：COMRes 自动占位手动「忽略」→ status=ignored + 设备级
    # tombstone（mac/sn，跨端口生效）；端口级由 include_port=not ignore_port 控制。
    # 普通设备仍走真退役 retired（行为不变）。
    tombstone_written = False
    if (
        d.register_channel == RegisterChannel.COMRES_TCP
        and str(d.display_name or "").startswith("comres-")
    ):
        # 占位不占位置；释放串口绑定但保留 owner / registered_by 以便追溯
        d.position_code = None
        _release_serial_bindings_for_device(session, d.device_id)
        d.status = DeviceStatus.IGNORED
        d.retired_at = None
        # 设备身份优先：_write_comres_tombstones 必写 mac/sn；端口可选
        tombstone_written = _write_comres_tombstones(
            session, d, actor_email, include_port=not ignore_port)
        audit.record(
            session, actor=actor_email, action="unregister_ignored",
            device_id=d.device_id,
            detail={"reason": "user_removed", "tombstoned": tombstone_written},
        )
    else:
        _retire_device(session, d, actor_email)

    session.commit()
    return {
        "device_id": device_id,
        "status": DeviceStatus.IGNORED if tombstone_written or d.status == DeviceStatus.IGNORED else DeviceStatus.RETIRED,
        "tombstoned": tombstone_written,
    }


def device_purge(session: Session, device_id: str, actor_email: str,
                 is_admin: bool = False, keep_device_rule: bool = True) -> dict:
    """0.54.41 / 1.0.1：comres 占位设备「彻底移除」——物理删除设备行 + 运行数据。

    - 只允许自动占位（register_channel=comres_tcp 且 display_name 以 comres- 开头）；
      真实设备 / 有 active lease → 409 拒绝（PURGE_NOT_PLACEHOLDER / HAS_ACTIVE_LEASE）。
    - 默认同时写设备级（mac/sn）与端口级 tombstone，避免换口重生；
      ``keep_device_rule=False`` 时回退旧语义：只写端口规则并清掉设备级行。
    - 端口行不挂 device_id/display_name；设备级行可保留历史名称便于忽略名单展示。
    - 审计留档：action=comres_device_purged（detail 记 device_id/display_name/mac/sn/
      node/operator/port_keys/device_keys/released_bindings）。
    """
    from app.constants import LeaseState

    d = session.get(Device, device_id)
    if d is None:
        raise DomainError("NOT_FOUND", f"device {device_id} not found")
    if not is_admin:
        raise DomainError("FORBIDDEN", "只有管理员可以彻底移除占位设备")

    is_placeholder = (
        d.register_channel == RegisterChannel.COMRES_TCP
        and str(d.display_name or "").startswith("comres-")
    )
    if not is_placeholder:
        raise DomainError(
            "PURGE_NOT_PLACEHOLDER",
            f"设备 {device_id} 不是 comres 自动占位设备，禁止彻底移除"
            "（真实台账请用「移除」注销，避免误删）",
            {"device_id": device_id, "register_channel": d.register_channel},
        )

    active = (
        session.query(Lease)
        .filter(Lease.device_id == device_id, Lease.state.in_(LeaseState.ACTIVE))
        .first()
    )
    if active is not None:
        raise DomainError(
            "HAS_ACTIVE_LEASE",
            f"该占位设备有活跃租约 {active.lease_id}，请等租约结束后再彻底移除",
            {"lease_id": active.lease_id},
        )

    # 1.0.1：默认先写设备级规则（删行前还能挂 display_name）
    device_keys: list[str] = []
    if keep_device_rule:
        for key in _comres_tombstone_keys(d):
            _upsert_comres_tombstone(
                session, key, kind="device", d=d,
                actor_email=actor_email, reason="purge",
            )
            device_keys.append(key)

    # 来源端口先算好（删除设备行后无法反查）。
    # eng_config.comres_origin 存在时只按 origin 写一条端口规则（避免同口重复行）；
    # 无 origin 才回退 wl_port_binding 反查。
    _targets = _comres_port_targets(session, d)
    origin = _comres_port_origin(d)
    port_targets = _targets if origin is None else [
        t for t in _targets
        if t.get("usb_serial") == str(origin.get("usb_serial") or "").strip()
        or not (origin.get("usb_serial") or "").strip()
    ]
    port_keys: list[str] = []
    for t in port_targets:
        key = comres_port_tombstone_key(
            t["node_id"], usb_serial=t["usb_serial"], com_name=t["com_name"])
        if not key:
            continue
        # d 不挂进端口行：忽略名单不显示已删设备的 MAC/ID
        _upsert_comres_tombstone(
            session, key, kind="port", d=None,
            node_id=t["node_id"], com_name=t["com_name"],
            usb_serial=t["usb_serial"], actor_email=actor_email,
            reason="purge",
        )
        port_keys.append(key)
    # 端口行清掉历史残留的 device_id/display_name（避免显示已删设备）
    if port_keys:
        for row in (
            session.query(ComresDeviceTombstone)
            .filter(ComresDeviceTombstone.match_key.in_(port_keys))
            .all()
        ):
            row.device_id = None
            row.display_name = None

    released_bindings = _release_serial_bindings_for_device(session, device_id)

    # 物理删除仅属于该设备的子表数据（先子后父）
    port_ids = [
        r[0] for r in (
            session.query(DeviceSerialPort.id)
            .filter(DeviceSerialPort.device_id == device_id)
            .all()
        )
    ]
    deleted_actions = 0
    if port_ids:
        deleted_actions = (
            session.query(SerialAction)
            .filter(SerialAction.port_id.in_(port_ids))
            .delete(synchronize_session=False)
        )
    deleted_ports = (
        session.query(DeviceSerialPort)
        .filter(DeviceSerialPort.device_id == device_id)
        .delete(synchronize_session=False)
    )
    deleted_states = (
        session.query(SerialState)
        .filter(SerialState.device_id == device_id)
        .delete(synchronize_session=False)
    )
    deleted_cursors = (
        session.query(SerialLogCursor)
        .filter(SerialLogCursor.device_id == device_id)
        .delete(synchronize_session=False)
    )
    # 0.54.46（P1-6）：设备删除/退役解绑——先取受影响 PowerRes 通道键，再级联硬删
    _purged_power_bindings = [
        (r.node_id, r.power_dev, r.channel)
        for r in session.query(PowerResBinding)
        .filter(PowerResBinding.device_id == device_id)
        .all()
    ]
    deleted_power = (
        session.query(PowerResBinding)
        .filter(PowerResBinding.device_id == device_id)
        .delete(synchronize_session=False)
    )
    if _purged_power_bindings:
        from app.domain import powerres as _powerres

        for _nid, _pd, _ch in _purged_power_bindings:
            _powerres.record_change_event(session, _nid, _pd, _ch, "binding", "delete")
    # 租约 / 刷机任务：仅属于该设备的运行记录（历史一并硬删，审计留档兜底）
    deleted_leases = (
        session.query(Lease)
        .filter(Lease.device_id == device_id)
        .delete(synchronize_session=False)
    )
    session.query(FlashJob).filter(FlashJob.device_id == device_id).delete(
        synchronize_session=False)
    # 排队等这台设备的请求取消
    from app.constants import QueueState
    for entry in (
        session.query(QueueEntry)
        .filter(
            QueueEntry.target_type == "device",
            QueueEntry.target_code == device_id,
            QueueEntry.state == QueueState.QUEUED,
        )
        .all()
    ):
        entry.state = QueueState.CANCELLED

    # keep_device_rule=False：旧语义，清掉设备级行，忽略名单只留端口规则
    deleted_device_keys: list[str] = []
    if not keep_device_rule:
        for row in (
            session.query(ComresDeviceTombstone)
            .filter(
                ComresDeviceTombstone.device_id == device_id,
                ComresDeviceTombstone.kind == "device",
            )
            .all()
        ):
            deleted_device_keys.append(row.match_key)
            session.delete(row)
        # 亦清按 mac/sn 命中、可能未挂 device_id 的设备级行
        for key in _comres_tombstone_keys(d):
            row = (
                session.query(ComresDeviceTombstone)
                .filter(
                    ComresDeviceTombstone.match_key == key,
                    ComresDeviceTombstone.kind == "device",
                )
                .first()
            )
            if row is None:
                continue
            if row.match_key not in deleted_device_keys:
                deleted_device_keys.append(row.match_key)
            session.delete(row)

    audit.record(
        session, actor=actor_email, action="comres_device_purged",
        device_id=device_id,
        detail={
            "display_name": d.display_name,
            "mac": d.mac,
            "sn": d.sn,
            "node": (port_targets[0]["node_id"] if port_targets else None),
            "operator": actor_email,
            "port_keys": port_keys,
            "device_keys": device_keys,
            "keep_device_rule": keep_device_rule,
            "released_bindings": released_bindings,
            "deleted": {
                "serial_ports": deleted_ports,
                "serial_actions": deleted_actions,
                "serial_states": deleted_states,
                "serial_log_cursors": deleted_cursors,
                "power_bindings": deleted_power,
                "leases": deleted_leases,
                "device_tombstones": deleted_device_keys,
            },
        },
    )
    session.delete(d)
    session.commit()
    logger.info(
        "占位设备彻底移除: device=%s port_keys=%s device_keys=%s operator=%s",
        device_id, port_keys, device_keys, actor_email,
    )
    return {
        "purged": True,
        "port_keys": port_keys,
        "device_keys": device_keys,
        "keep_device_rule": keep_device_rule,
    }


def _comres_tombstone_keys(d: Device) -> list[str]:
    """占位设备的忽略名单键：mac 归一化 + sn（0.54.38 起统一走 identity 共享函数）。"""
    return comres_tombstone_keys(d.mac, d.sn)


def _comres_port_origin(d: Device) -> dict | None:
    """device.eng_config.comres_origin（0.54.40 建档时记录的来源端口）。"""
    try:
        eng = json.loads(d.eng_config or "{}")
    except (ValueError, TypeError):
        return None
    origin = eng.get("comres_origin") if isinstance(eng, dict) else None
    if isinstance(origin, dict) and (origin.get("node_id") or "").strip():
        return origin
    return None


def _usb_serial_from_json(raw: str | None) -> str | None:
    """从 probe_json / fingerprint_json 浅层提取 usb_serial（适配器序列号）。"""
    try:
        val = json.loads(raw) if raw else None
    except (ValueError, TypeError):
        return None
    if not isinstance(val, dict):
        return None
    for src in (val, val.get("fingerprint"), val.get("probe")):
        if isinstance(src, dict):
            usv = str(src.get("usb_serial") or "").strip()
            if usv:
                return usv
    return None


def _comres_port_targets(session: Session, d: Device) -> list[dict]:
    """推出占位设备的来源端口（0.54.40）：eng_config.comres_origin 优先，
    其次 wl_port_binding 反查（usb_serial 从 probe/fingerprint JSON 提取，
    缺失用 com_name 兜底）；推不出的端口不硬猜、不返回。"""
    targets: list[dict] = []
    seen: set[tuple[str, str]] = set()
    origin = _comres_port_origin(d)
    if origin:
        nid = str(origin["node_id"]).strip()
        usv = str(origin.get("usb_serial") or "").strip()
        com = str(origin.get("com_name") or "").strip()
        ident = usv or com
        if ident:
            targets.append({"node_id": nid, "com_name": com or None, "usb_serial": usv or None})
            seen.add((nid, ident))
    for b in (
        session.query(WireLogPortBinding)
        .filter(WireLogPortBinding.bound_device_id == d.device_id)
        .all()
    ):
        usv = _usb_serial_from_json(b.probe_json) or _usb_serial_from_json(b.fingerprint_json)
        com = (b.com_name or "").strip()
        ident = usv or com
        if not ident or (b.node_id, ident) in seen:
            continue
        seen.add((b.node_id, ident))
        targets.append({"node_id": b.node_id, "com_name": com or None, "usb_serial": usv})
    return targets


def _upsert_comres_tombstone(
    session: Session, key: str, *, kind: str = "device",
    d: Device | None = None, node_id: str | None = None,
    com_name: str | None = None, usb_serial: str | None = None,
    actor_email: str | None = None, reason: str = "user_removed",
) -> None:
    """按 match_key upsert tombstone（kind=device/port）；重复写只更新元数据。"""
    now = utcnow()
    row = (
        session.query(ComresDeviceTombstone)
        .filter(ComresDeviceTombstone.match_key == key)
        .first()
    )
    if row is None:
        # P2（0.54.38）：并发写者撞 uq_comres_tombstone_key 唯一索引时，
        # savepoint 内捕获 IntegrityError 后回退走更新分支（一行防御）
        try:
            with session.begin_nested():
                session.add(ComresDeviceTombstone(
                    match_key=key, kind=kind,
                    device_id=d.device_id if d is not None else None,
                    display_name=d.display_name if d is not None else None,
                    node_id=node_id, com_name=com_name, usb_serial=usb_serial,
                    created_by=actor_email, reason=reason,
                    created_at=now, updated_at=now,
                ))
            return
        except IntegrityError:
            # begin_nested 上下文已回滚 savepoint，外层事务不受影响
            row = (
                session.query(ComresDeviceTombstone)
                .filter(ComresDeviceTombstone.match_key == key)
                .first()
            )
            if row is None:
                raise
    row.updated_at = now
    row.created_by = actor_email
    row.kind = kind
    if d is not None:
        row.device_id = d.device_id
        row.display_name = d.display_name
    if node_id:
        row.node_id = node_id
    if com_name:
        row.com_name = com_name
    if usb_serial:
        row.usb_serial = usb_serial


def _write_comres_tombstones(
    session: Session, d: Device, actor_email: str,
    include_port: bool = True,
) -> bool:
    """按 match_key upsert tombstone；重复移除只更新 updated_at / created_by。

    0.54.40：设备级（mac/sn）之外，同时写端口级 key（port:<node>:<usb_serial 或
    com_name>），同端口换板/换 MAC 也不再自动建档。来源端口取 eng_config.comres_origin，
    其次 wl_port_binding 反查；推不出端口则不写（不硬猜）。
    """
    keys = _comres_tombstone_keys(d)
    if not keys:
        return False
    now = utcnow()
    # 来源节点：取该设备最近一次串口绑定的 node_id（可空）
    last_binding = (
        session.query(WireLogPortBinding)
        .filter(WireLogPortBinding.bound_device_id == d.device_id)
        .order_by(WireLogPortBinding.id.desc())
        .first()
    )
    node_id = last_binding.node_id if last_binding is not None else None
    for key in keys:
        _upsert_comres_tombstone(
            session, key, kind="device", d=d, node_id=node_id,
            actor_email=actor_email,
        )
        audit.record(
            session, actor=actor_email, action="comres_tombstone_written",
            device_id=d.device_id,
            detail={"match_key": key, "kind": "device", "reason": "user_removed"},
        )
    if include_port:
        for t in _comres_port_targets(session, d):
            port_key = comres_port_tombstone_key(
                t["node_id"], usb_serial=t["usb_serial"], com_name=t["com_name"])
            if not port_key:
                continue
            _upsert_comres_tombstone(
                session, port_key, kind="port", d=d,
                node_id=t["node_id"], com_name=t["com_name"],
                usb_serial=t["usb_serial"], actor_email=actor_email,
            )
            audit.record(
                session, actor=actor_email, action="comres_tombstone_written",
                device_id=d.device_id,
                detail={"match_key": port_key, "kind": "port",
                        "reason": "user_removed", "node_id": t["node_id"],
                        "com_name": t["com_name"], "usb_serial": t["usb_serial"]},
            )
    return True


def comres_tombstone_list(session: Session, q: str | None = None) -> list[dict]:
    """忽略名单列表（admin）；q 按 match_key / display_name / device_id 模糊搜。"""
    query = session.query(ComresDeviceTombstone).order_by(
        ComresDeviceTombstone.updated_at.desc()
    )
    q = (q or "").strip()
    if q:
        like = f"%{q}%"
        query = query.filter(
            ComresDeviceTombstone.match_key.ilike(like)
            | ComresDeviceTombstone.display_name.ilike(like)
            | ComresDeviceTombstone.device_id.ilike(like)
        )
    return [
        {
            "match_key": t.match_key,
            "kind": getattr(t, "kind", None) or "device",
            "device_id": t.device_id,
            "display_name": t.display_name,
            "node_id": t.node_id,
            "com_name": t.com_name,
            "usb_serial": t.usb_serial,
            "created_by": t.created_by,
            "reason": t.reason,
            "created_at": t.created_at.isoformat() if t.created_at else None,
            "updated_at": t.updated_at.isoformat() if t.updated_at else None,
        }
        for t in query.all()
    ]


def _tombstone_keys_for_device(d: Device) -> list[str]:
    """设备身份对应的 tombstone 键（mac 归一化 / sn；与写入侧同一共享函数）。"""
    return comres_tombstone_keys(d.mac, d.sn)


def _clear_tombstones_for_device(session: Session, d: Device, actor_email: str) -> int:
    """人工登记命中忽略名单时清除 tombstone 并复活 ignored 设备（pending）。

    只在人工入口调用（device_register）；心跳自动建档不得调用。
    0.54.40：设备级 key 之外，同时清来源端口级 key（origin/绑定反推，推不出不猜）。
    """
    keys = list(_tombstone_keys_for_device(d))
    for t in _comres_port_targets(session, d):
        pk = comres_port_tombstone_key(
            t["node_id"], usb_serial=t["usb_serial"], com_name=t["com_name"])
        if pk:
            keys.append(pk)
    if not keys:
        return 0
    rows = (
        session.query(ComresDeviceTombstone)
        .filter(ComresDeviceTombstone.match_key.in_(keys))
        .all()
    )
    cleared: list[str] = []
    kinds: dict[str, str] = {}
    for row in rows:
        cleared.append(row.match_key)
        kinds[row.match_key] = getattr(row, "kind", None) or "device"
        session.delete(row)
    if not cleared:
        return 0
    if d.status == DeviceStatus.IGNORED:
        d.status = DeviceStatus.PENDING
        d.retired_at = None
    audit.record(
        session, actor=actor_email, action="tombstone_cleared_by_manual_register",
        device_id=d.device_id,
        detail={"match_keys": cleared, "kinds": kinds, "cleared_by": actor_email},
    )
    logger.info(
        "人工登记清除忽略名单: device=%s match_keys=%s actor=%s",
        d.device_id, cleared, actor_email,
    )
    return len(cleared)


def comres_tombstone_remove(
    session: Session, match_key: str, actor_email: str
) -> dict:
    """恢复自动登记：按 match_key 精确删除 tombstone（0.54.40 支持 device/port）。

    kind=device：原记录 ignored → pending、清 retired_at；
    kind=port：只删端口级 key，不动设备行——下一轮心跳该端口即可正常自动建档。
    """
    key = (match_key or "").strip()
    row = (
        session.query(ComresDeviceTombstone)
        .filter(ComresDeviceTombstone.match_key == key)
        .first()
    )
    if row is None:
        raise DomainError("NOT_FOUND", f"tombstone {key} not found")
    kind = getattr(row, "kind", None) or "device"
    device_id = row.device_id
    session.delete(row)
    revived = False
    if kind == "device" and device_id:
        dev = session.get(Device, device_id)
        if dev is not None and dev.status == DeviceStatus.IGNORED:
            dev.status = DeviceStatus.PENDING
            dev.retired_at = None
            revived = True
    audit.record(
        session, actor=actor_email, action="comres_tombstone_removed",
        device_id=device_id,
        detail={"match_key": key, "kind": kind, "revived": revived},
    )
    session.commit()
    return {"match_key": key, "kind": kind, "removed": True, "revived": revived}


def comres_port_tombstone_add(
    session: Session, *, node_id: str, com_name: str | None = None,
    usb_serial: str | None = None, actor_email: str,
    reason: str = "manual",
) -> dict:
    """0.54.40：手动忽略某端口（admin）。port:<node_id>:<usb_serial 或 com_name>。"""
    key = comres_port_tombstone_key(node_id, usb_serial=usb_serial,
                                    com_name=com_name)
    if not key:
        raise DomainError(
            "COMRES_PORT_KEY_EMPTY",
            "node_id + (usb_serial 或 com_name) 必填，无法构造端口级 match_key",
        )
    _upsert_comres_tombstone(
        session, key, kind="port",
        node_id=(node_id or "").strip(),
        com_name=(com_name or "").strip() or None,
        usb_serial=(usb_serial or "").strip() or None,
        actor_email=actor_email, reason=reason,
    )
    audit.record(
        session, actor=actor_email, action="comres_port_tombstone_written",
        detail={"match_key": key, "kind": "port", "reason": reason,
                "node_id": node_id, "com_name": com_name, "usb_serial": usb_serial},
    )
    session.commit()
    return {"match_key": key, "kind": "port", "removed": False}


def device_duplicate_merge(
    session: Session,
    source_id: str,
    target_id: str,
    actor_email: str,
    is_admin: bool = False,
) -> dict:
    """v0.54.32：存量重复登记合并——把 source（重复行）并入 target，source 置 retired。

    前置：管理员操作；两台都存在且非 retired；同 (ip, adb_port)；source 无活跃租约。
    合并：target 缺失的非空字段（MAC/SN/asset_tag/firmware/位置/负责人等）由 source 补齐；
    source 置 retired 并释放串口绑定；审计 action=device_duplicate_merge。
    """
    if not is_admin:
        raise DomainError("FORBIDDEN", "只有管理员可以执行重复设备合并")
    from app.constants import LeaseState
    if source_id == target_id:
        raise DomainError("VALIDATION_ERROR", "source 与 target 不能是同一台设备")
    src = session.get(Device, source_id)
    tgt = session.get(Device, target_id)
    if src is None or tgt is None:
        raise DomainError("NOT_FOUND", f"device {source_id if src is None else target_id} not found")
    for d in (src, tgt):
        if d.status == DeviceStatus.RETIRED or d.retired_at is not None:
            raise DomainError(
                "VALIDATION_ERROR",
                f"设备 {d.device_id} 已注销（retired），无需合并",
            )
    # 必须是同一 ADB 地址的重复行（或同 MAC）
    same_addr = (
        (src.ip or "").strip()
        and (src.ip or "").strip() == (tgt.ip or "").strip()
        and (src.adb_port or 5555) == (tgt.adb_port or 5555)
    )
    same_mac = (
        is_usable_mac(src.mac)
        and is_usable_mac(tgt.mac)
        and mac_match_key(src.mac) == mac_match_key(tgt.mac)
    )
    if not (same_addr or same_mac):
        raise DomainError(
            "DEVICE_ADB_MISMATCH",
            f"设备 {source_id}({src.adb_address}) 与 {target_id}({tgt.adb_address}) "
            "不是同一 ADB 地址/MAC，拒绝合并（避免误并不同实物）",
            {"source_id": source_id, "target_id": target_id},
        )
    # 两边都有可用但不同的 MAC → 大概率是两台不同实物（DHCP 复用 IP），拒绝合并
    if (
        same_addr
        and is_usable_mac(src.mac) and is_usable_mac(tgt.mac)
        and mac_match_key(src.mac) != mac_match_key(tgt.mac)
    ):
        raise DomainError(
            "DEVICE_ADB_MISMATCH",
            f"设备 {source_id} 与 {target_id} 可用 MAC 不同（{src.mac} vs {tgt.mac}），"
            "可能是 DHCP 复用 IP 导致的两台不同设备，请人工核实后处理",
            {"source_id": source_id, "target_id": target_id,
             "source_mac": src.mac, "target_mac": tgt.mac},
        )

    active = (
        session.query(Lease)
        .filter(Lease.device_id == source_id, Lease.state.in_(LeaseState.ACTIVE))
        .first()
    )
    if active is not None:
        raise DomainError(
            "DEVICE_HAS_ACTIVE_LEASE",
            f"设备 {source_id} 有活跃租约 {active.lease_id}，请等租约结束后再合并",
            {"lease_id": active.lease_id, "target_id": target_id},
        )
    from app.domain import device_review, network_identity
    if device_review.pending(src):
        return network_identity.merge_adb(session, target_id, source_id, actor_email)
    if device_review.pending(tgt):
        network_identity.reject("请保留正式设备 ID")
    network_identity.lock_idle(session, {source_id, target_id})
    from app.domain import comres
    if any(not comres._automatic_relation(b) for b in session.query(WireLogPortBinding)
           .filter(WireLogPortBinding.bound_device_id.in_((source_id, target_id)))):
        network_identity.reject("设备存在人工绑定")
    tgt_lease = (
        session.query(Lease)
        .filter(Lease.device_id == target_id, Lease.state.in_(LeaseState.ACTIVE))
        .first()
    )

    # 字段补齐：target 空/占位，而 source 非空 → 搬过去（不覆盖 target 已有值）
    merged_fields: list[str] = []
    if (not tgt.mac or is_placeholder_mac(tgt.mac)) and is_usable_mac(src.mac):
        tgt.mac = src.mac
        merged_fields.append("mac")
    for attr in ("sn", "asset_tag", "firmware_version", "position_code", "owner",
                 "android_version", "build_fingerprint", "model_class"):
        s_val = getattr(src, attr, None)
        t_val = getattr(tgt, attr, None)
        if s_val and not t_val:
            setattr(tgt, attr, s_val)
            merged_fields.append(attr)

    # 强身份字段搬到 target 后必须从 source 清掉，否则撞 uq_device_mac / uq_device_sn
    src.mac = None
    src.sn = None

    # source 置 retired + 释放串口绑定
    released_bindings = _release_serial_bindings_for_device(session, source_id)
    src.status = DeviceStatus.RETIRED
    src.retired_at = utcnow()
    audit.record(
        session,
        actor=actor_email,
        action="device_duplicate_merge",
        device_id=source_id,
        detail={
            "target_id": target_id,
            "merged_fields": merged_fields,
            "released_bindings": released_bindings,
            "source_had_lease": False,
            "target_lease_id": tgt_lease.lease_id if tgt_lease else None,
        },
    )
    session.commit()
    return {
        "device_id": source_id,
        "status": DeviceStatus.RETIRED,
        "target_id": target_id,
        "merged_fields": merged_fields,
    }


def _release_serial_bindings_for_device(session: Session, device_id: str) -> list[dict]:
    """释放某设备持有的全部串口绑定（不清 binding 行 / 不删设备）。

    返回 released_bindings 明细，供 unregister / 存量清理审计复用。
    """
    from app.domain import serial_ownership
    serial_ownership.lock(session)
    rows = (session.query(WireLogPortBinding).filter_by(bound_device_id=device_id)
            .order_by(WireLogPortBinding.id).with_for_update().populate_existing().all())
    released: list[dict] = []
    for b in rows:
        released.append({
            "binding_id": b.id,
            "node_id": b.node_id,
            "slot": b.slot,
            "com_name": b.com_name,
            "endpoint": b.endpoint,
            "previous_device_id": b.bound_device_id,
        })
        serial_ownership.cleanup(session, b)
        b.manual_state = b.auto_device_id = b.bound_device_id = None
        b.allocated_by = None
        b.allocated_at = None
        b.allocated_expire = None
    return released


def release_bindings_of_retired_devices(
    session: Session, actor_email: str = "admin@corp.com"
) -> dict:
    """一次性清理：释放已 retired 但仍占串口绑定的设备。

    运维脚本显式调用；不在生产启动时自动跑。幂等：无残留绑定时 released=0。
    """
    retired_ids = [
        r[0]
        for r in (
            session.query(Device.device_id)
            .filter(Device.status == DeviceStatus.RETIRED)
            .all()
        )
    ]
    if not retired_ids:
        return {"released": 0, "devices": []}

    bound_ids = {
        r[0]
        for r in (
            session.query(WireLogPortBinding.bound_device_id)
            .filter(WireLogPortBinding.bound_device_id.in_(retired_ids))
            .distinct()
            .all()
        )
        if r[0]
    }
    devices_out: list[dict] = []
    total = 0
    for device_id in sorted(bound_ids):
        released = _release_serial_bindings_for_device(session, device_id)
        if not released:
            continue
        total += len(released)
        audit.record(
            session,
            actor=actor_email,
            action="retired_bindings_released",
            device_id=device_id,
            detail={"released_bindings": released},
        )
        devices_out.append({"device_id": device_id, "released": len(released)})
    session.commit()
    return {"released": total, "devices": devices_out}


def _retire_device(session: Session, d: Device, actor_email: str) -> None:
    # 通知排队等这台设备的人
    from app.models import QueueEntry
    from app.constants import QueueState

    waiters = (
        session.query(QueueEntry)
        .filter(
            QueueEntry.target_type == "device",
            QueueEntry.target_code == d.device_id,
            QueueEntry.state == QueueState.QUEUED,
        )
        .all()
    )
    if waiters:
        emails = []
        for w in waiters:
            w.state = QueueState.CANCELLED
            if w.principal:
                emails.append(w.principal.email)
        notify_device_unregistered(session, d, list(set(emails)))

    d.status = DeviceStatus.RETIRED
    d.retired_at = utcnow()
    # 下架时释放位置：设备不再占用该物理位置（原位置记录到审计明细）。
    # 同位置允许放多台设备，因此这里只是业务上的“空出”，不是唯一索引约束。
    released_position = d.position_code
    d.position_code = None
    # retired 立即释放串口绑定，避免资源页长期显示「已绑定未分配」。
    released_bindings = _release_serial_bindings_for_device(session, d.device_id)
    detail: dict | None = None
    if released_position or released_bindings:
        detail = {}
        if released_position:
            detail["released_position"] = released_position
        if released_bindings:
            detail["released_bindings"] = released_bindings
    audit.record(
        session,
        actor=actor_email,
        action="unregister",
        device_id=d.device_id,
        detail=detail,
    )


# ---------- v0.26 共享策略与设备编辑 ----------

def _norm_str_list(values) -> list[str]:
    if not values:
        return []
    if isinstance(values, str):
        values = [values]
    out: list[str] = []
    seen: set[str] = set()
    for v in values:
        item = str(v).strip()
        key = item.lower()
        if item and key not in seen:
            seen.add(key)
            out.append(item)
    return out


def _apply_share(device: Device, share_scope, emails, labels) -> None:
    scope = (share_scope or "shared").strip()
    if scope not in device_acl.SHARE_SCOPES:
        raise DomainError("VALIDATION_ERROR", f"非法共享模式：{share_scope}")
    emails = _norm_str_list(emails)
    labels = _norm_str_list(labels)
    for e in emails:
        if "@" not in e:
            raise DomainError("VALIDATION_ERROR", f"邮箱格式不正确：{e}")
    if scope in ("shared", "private"):
        emails, labels = [], []
    device.share_scope = scope
    device.allowed_emails = json.dumps(emails) if emails else None
    device.allowed_agent_labels = json.dumps(labels) if labels else None


# v0.54.45 字段分级：
# - admin：全部字段。
# - 注册者（registered_by==actor）：基础字段 + 连接字段 + 共享策略 + 锁定；
#   机型/MAC/SN/asset_tag 仍仅 admin（显式传入时忽略）。
# - 被授权使用者（restricted 且命中 allowed_emails）：仅
#   display_name/owner/position_code/ip/adb_port；共享/锁定/身份字段显式传入 → 403。
_EDITABLE_USER_FORBIDDEN_KEYS = frozenset({
    "share_scope", "allowed_emails", "allowed_agent_labels",
    "locked", "locked_reason",
    "model_class", "mac", "sn", "asset_tag",
})


def device_update(
    session: Session,
    device_id: str,
    actor_email: str,
    is_admin: bool,
    changes: dict,
) -> dict:
    """编辑设备。admin 可改全部；注册者可改基础/连接/共享/锁定；restricted 名单使用者可改
    名称/责任人/位置/IP/ADB 端口。其余情况 FORBIDDEN。"""
    d = session.get(Device, device_id)
    if d is None:
        raise DomainError("NOT_FOUND", f"device {device_id} not found")
    email_l = (actor_email or "").strip().lower()
    is_registrant = bool(
        d.registered_by and email_l and d.registered_by.strip().lower() == email_l
    )
    is_authorized_user = (
        not is_admin and not is_registrant
        and (d.share_scope or "shared") == device_acl.SHARE_RESTRICTED
        and email_l
        and email_l in {e.lower() for e in device_acl.allowed_emails(d)}
    )
    if not (is_admin or is_registrant or is_authorized_user):
        raise DomainError("FORBIDDEN", "只有注册人或被授权的使用者可以编辑该设备")
    if is_authorized_user and _EDITABLE_USER_FORBIDDEN_KEYS & set(changes.keys()):
        raise DomainError(
            "FORBIDDEN",
            "被授权的使用者只能修改 名称/责任人/位置/IP/ADB 端口，"
            "共享方式、锁定、机型与 MAC/SN 需联系注册人或管理员",
        )

    def take(key):
        return changes[key] if key in changes else None

    # 身份字段：仅 admin（非 admin 显式传入时忽略，保持历史行为）
    if is_admin:
        if take("model_class") is not None:
            mc = str(take("model_class")).strip() or None
            if mc is not None and session.get(ProductType, mc) is None:
                raise DomainError("UNKNOWN_MODEL", f"机型 {mc} 不在机型字典中；请先在「设置 → 设备类型」新增或派生该机型")
            from app.domain import device_review, network_identity
            if mc and device_review.pending(d):
                d = network_identity.lock_idle(session, {device_id})[device_id]
                device_review.classify(session, d, mc, actor_email, "admin")
            else:
                d.model_class = mc
        if take("mac") is not None:
            from app.models import DeviceMacAlias
            key = mac_match_key(take("mac"))
            if key and session.get(DeviceMacAlias, key):
                raise DomainError("IDENTITY_CONFLICT", "该地址是已确认的网卡别名，请从网络接口设置主网卡")
            d.mac = str(take("mac")).strip() or None
        if take("sn") is not None:
            d.sn = str(take("sn")).strip() or None
        if take("asset_tag") is not None:
            d.asset_tag = str(take("asset_tag")).strip() or None

    # 连接字段：所有可编辑者（含 restricted 名单使用者）；改 ip/port 前先算目标值，
    # 避免与其它设备 ADB 地址重复（v0.54.32 语义不变，v0.54.45 起对非 admin 同样生效）。
    adb_changed = ("ip" in changes) or ("adb_port" in changes)
    if adb_changed:
        new_ip = str(take("ip")).strip() if take("ip") is not None else d.ip
        new_port = int(take("adb_port")) if take("adb_port") is not None else d.adb_port
        conflicts = _adb_conflict_devices(session, new_ip, new_port, exclude_id=d.device_id)
        if conflicts:
            raise _conflict_error(session, {}, conflicts[0])
        if (new_ip, new_port or 5555) != (d.ip, d.adb_port or 5555):
            from app.domain import serial_link
            serial_link.record_adb_probe(d, None)
        if take("ip") is not None:
            d.ip = new_ip or None
        if take("adb_port") is not None:
            d.adb_port = new_port
        # 活跃租约的 adb_address 跟随更新，避免 Agent 拿到旧地址。
        # ip 清空时选择跟随置空（与设备一致；串口接入场景 Agent 走串口判活）。
        lease = (
            session.query(Lease)
            .filter(Lease.device_id == d.device_id, Lease.state.in_(LeaseState.ACTIVE))
            .first()
        )
        if lease is not None and lease.adb_address:
            old_addr = lease.adb_address
            new_addr = f"{d.ip}:{d.adb_port}" if d.ip else None
            if old_addr != new_addr:
                lease.adb_address = new_addr
                audit.record(
                    session, actor=actor_email,
                    action="device_adb_repoint",
                    device_id=d.device_id,
                    detail={"old": old_addr, "new": new_addr},
                )

    if take("display_name") is not None:
        d.display_name = str(take("display_name")).strip() or None
    if take("owner") is not None:
        d.owner = " ".join(str(take("owner")).split())
    if take("position_code") is not None:
        d.position_code = " ".join(str(take("position_code")).split())

    # 锁定与共享策略：仅 admin 或注册者（restricted 名单使用者已在上方 403）。
    if is_admin or is_registrant:
        if take("locked") is not None:
            want = bool(take("locked"))
            if want != bool(d.locked):
                d.locked = want
                d.locked_by = actor_email if want else None
                d.locked_reason = (
                    (" ".join(str(take("locked_reason") or "").split()) or None) if want else None
                )
                audit.record(
                    session, actor=actor_email,
                    action="device_lock" if want else "device_unlock",
                    device_id=d.device_id,
                    detail={"locked_by": d.locked_by, "reason": d.locked_reason},
                )

        old_scope = d.share_scope or "shared"
        if take("share_scope") is not None or take("allowed_emails") is not None or take("allowed_agent_labels") is not None:
            _apply_share(
                d,
                take("share_scope") or old_scope,
                take("allowed_emails") or [],
                take("allowed_agent_labels") or [],
            )

        # 收紧共享时，取消该设备上不再符合资格的 QUEUED 排队并通知。
        from app.models import QueueEntry
        from app.constants import QueueState
        for entry in (
            session.query(QueueEntry)
            .filter(
                QueueEntry.target_type == "device",
                QueueEntry.target_code == d.device_id,
                QueueEntry.state == QueueState.QUEUED,
            )
            .all()
        ):
            principal = entry.principal
            ok = device_acl.can_use_device(
                session, d,
                principal.email if principal else None,
                None, is_admin=False,
            )
            if not ok:
                entry.state = QueueState.CANCELLED
                audit.record(
                    session, actor=actor_email, action="queue_cancel_share_change",
                    device_id=d.device_id, detail={"entry_id": entry.entry_id},
                )

    audit.record(
        session, actor=actor_email, action="device_update",
        device_id=d.device_id, detail={"fields": sorted(changes.keys())},
    )
    session.commit()
    lease_info = _active_lease_for_device(session, d.device_id)
    return _public_device(
        d,
        session,
        for_agent=False,
        holder_email=(lease_info or {}).get("holder_email"),
        lease_info=lease_info,
        viewer_email=actor_email,
    )
