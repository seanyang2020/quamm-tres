"""PowerRes 电源资源域：独立于 WireLogPortBinding / COMRes。

登记「节点 + 电源设备 + 通道」的 TCP 控制端点，并绑定成被测设备上的
DeviceSerialPort(role=power)，供 capabilities 产出 power item。
"""
from __future__ import annotations

from collections import defaultdict
from functools import wraps

import json
import logging
import time
from datetime import datetime, timedelta, timezone

from sqlalchemy import func
from sqlalchemy.orm import Session

from app import serial_tcp
from app.domain import serial_ownership as ownership
from app.config import settings
from app.domain import audit
from app.domain.catalog import DomainError
from app.domain.serial import _clamp_hold_ms
from app.models import (
    DebugResourceBinding,
    Lease,
    Device,
    DeviceSerialPort,
    PowerResBinding,
    PowerResChangeLog,
    PowerResInventory,
    PowerResNodeCap,
    RemovedPowerDevice,
    SerialAction,
    WireLogNode,
)
from app.serial_tcp import SerialBusy, SerialConfigError, parse_endpoint
from app.utils import utcnow

NOTE_MAX_LEN = 255
_NOTE_UNSET = object()


def normalize_binding_note(note) -> str | None:
    """自由文本备注：trim 后空串/None → NULL；超长拒绝。"""
    if note is None:
        return None
    text = str(note).strip()
    if not text:
        return None
    if len(text) > NOTE_MAX_LEN:
        raise DomainError(
            "POWERRES_BAD_PAYLOAD",
            f"备注最长 {NOTE_MAX_LEN} 个字符",
            {"max_length": NOTE_MAX_LEN, "length": len(text)},
        )
    return text


def _utc_iso_z(value) -> str | None:
    """把 naive/aware datetime 统一输出为带 Z 的 UTC ISO8601。

    SQLite 取回多为 naive UTC；裸 isoformat() 无时区后缀时，前端 Date.parse
    会按本地时区解析，导致「陈旧 N 分钟」被加上时区偏移。
    例：2026-12-14T10:48:47.110636Z（可保留毫秒）。
    """
    if value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.endswith("Z") or text.endswith("z"):
            return text[:-1] + "Z"
        # 已带显式偏移则规范到 UTC Z
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00").replace("z", "+00:00"))
        except ValueError:
            return text if text.endswith("Z") else (text + "Z")
        value = parsed
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is not None:
        value = value.astimezone(timezone.utc).replace(tzinfo=None)
    text = value.isoformat()
    if text.endswith("+00:00"):
        return text[:-6] + "Z"
    if text.endswith("Z"):
        return text
    return text + "Z"

_log = logging.getLogger(__name__)
# 非法 device_state 只 warning 一次（按归一前原文）
_warned_device_states: set[str] = set()

SLOT_MIN = 1
SLOT_MAX = 16

LOCATION_MAX_LEN = 64
DRIVER_MAX_LEN = 32

# PT7a：通道级动作（admin 直控，不经 DeviceSerialPort）
CHANNEL_ACTIONS = ("power_on", "power_off", "power_cycle", "power_query")
_CHANNEL_OP = {
    "power_on": 0x01,
    "power_off": 0x00,
    "power_query": 0x05,
}
_CHANNEL_STATE_BY_ACTION = {
    "power_on": "on",
    "power_off": "off",
    "power_cycle": "on",
}
_CHANNEL_HOLD_TTL_SEC = 120.0
_CHANNEL_HOLD_WAIT_MS = 3000
_CHANNEL_HARD_TIMEOUT_S = 8.0


def _clean_location(value) -> str | None:
    """PT5a：location 规范化；超限报 POWERRES_BAD_PAYLOAD（不静默截断）。"""
    s = str(value).strip() if value is not None and str(value).strip() else None
    if s and len(s) > LOCATION_MAX_LEN:
        raise DomainError(
            "POWERRES_BAD_PAYLOAD",
            f"location 超长（≤{LOCATION_MAX_LEN}）",
        )
    return s


def _clean_driver(value) -> str | None:
    s = str(value).strip() if value is not None and str(value).strip() else None
    if s and len(s) > DRIVER_MAX_LEN:
        raise DomainError(
            "POWERRES_BAD_PAYLOAD",
            f"driver 超长（≤{DRIVER_MAX_LEN}）",
        )
    return s


def _parse_restart_hold_ms(value) -> int | None:
    """通道级 restart_hold_ms：仅采纳 int 且 >=0，否则 NULL（非法/缺失）。"""
    if value is None or value is False:
        return None
    if isinstance(value, bool):
        return None
    try:
        v = int(value)
    except (TypeError, ValueError):
        return None
    if v < 0:
        return None
    return v


_STATE_SRC_VALUES = frozenset({
    "confirmed", "observed", "cached", "stale", "unknown",
})


def _clean_state_src(value) -> str | None:
    """0.54.44：状态来源白名单归一；非法/缺失 → None（前端视为 unknown）。"""
    s = str(value).strip().lower() if value is not None and str(value).strip() else None
    if s not in _STATE_SRC_VALUES:
        return None
    return s


def _parse_state_at(value) -> int | None:
    """0.54.44：状态时间（hub epoch 秒）；非法/缺失/负值 → None。"""
    if value is None or value is False:
        return None
    if isinstance(value, bool):
        return None
    try:
        v = int(value)
    except (TypeError, ValueError):
        return None
    if v < 0:
        return None
    return v


def _inventory_meta(session: Session, node_id: str, power_dev: str) -> dict:
    """从 inventory 同 (node_id, power_dev) 行取设备级 location/driver（缺省 None）。"""
    row = (
        session.query(PowerResInventory)
        .filter(
            PowerResInventory.node_id == node_id,
            PowerResInventory.power_dev == power_dev,
        )
        .first()
    )
    return {
        "location": row.location if row else None,
        "driver": row.driver if row else None,
    }


def list_bindings(session: Session, node_id: str) -> list[dict]:
    _require_node(session, node_id)
    rows = (
        session.query(PowerResBinding)
        .filter(PowerResBinding.node_id == node_id)
        .order_by(PowerResBinding.power_dev, PowerResBinding.channel)
        .all()
    )
    keys = {(i.power_dev, i.channel) for i in
            session.query(PowerResInventory).filter_by(node_id=node_id)}
    return [dict(_binding_dict(b), stale=(b.power_dev, b.channel) not in keys) for b in rows]


def current_bindings(session: Session):
    b, i = PowerResBinding, PowerResInventory
    return session.query(b).join(i, (b.node_id == i.node_id) &
                                 (b.power_dev == i.power_dev) &
                                 (b.channel == i.channel)).filter(b.enabled.is_(True))


def _load_inventory_context(
    session: Session, node_id: str
) -> tuple[dict, dict]:
    """加载节点 bindings / leases 映射，供行渲染复用（list_inventory / changes 同源）。"""
    from app.domain import powerres_lease

    bindings = {
        (b.power_dev, b.channel): b
        for b in session.query(PowerResBinding)
        .filter(PowerResBinding.node_id == node_id)
        .all()
    }
    leases = {
        (l["power_dev"], l["channel"]): l
        for l in powerres_lease.list_leases(session, node_id)
    }
    return bindings, leases


def _inventory_row_dict(
    session: Session,
    row: PowerResInventory,
    bindings: dict,
    leases: dict,
    *,
    hub_cadence=None,
) -> dict:
    """把 inventory 行渲染成与 GET /inventory 完全同构的完整行 dict（含 lease/binding 快照）。

    0.54.44：/changes 复用本构造，保证增量 patch 不会擦掉 bound/lease 等 join 字段。
    """
    cadence = hub_cadence if hub_cadence is not None else node_hub_cadence(
        session, row.node_id,
    )
    bound = bindings.get((row.power_dev, row.channel))
    lease = leases.get((row.power_dev, row.channel))
    reason = _channel_disabled_reason(session, row, bound, hub_cadence=cadence)
    stale, stale_since = _channel_stale_info(row, hub_cadence=cadence)
    health = channel_health(row, hub_cadence=cadence)
    age = state_age_s(row)
    return {
        "node_id": row.node_id,
        "power_dev": row.power_dev,
        "name": row.name,
        "com": row.com,
        "channel": row.channel,
        "endpoint": row.endpoint,
        "state": row.state,
        "location": row.location,
        "driver": row.driver,
        "restart_hold_ms": row.restart_hold_ms,
        "registered": bool(row.registered),
        "online": not _channel_offline_row(row, hub_cadence=cadence),
        "disabled_reason": reason,
        "bound": bound is not None,
        "bound_slot": bound.slot if bound else None,
        "bound_device_id": bound.device_id if bound else None,
        "enabled": bool(bound.enabled) if bound is not None else None,
        "lease": (
            {
                "holder": lease["holder"],
                "expire_at": lease["expire_at"],
            }
            if lease is not None
            else None
        ),
        "state_src": row.state_src,
        "state_at": row.state_at,
        "updated_at": _utc_iso_z(row.updated_at),
        # 1.2.4：超过软阈值未更新 → 前端「状态陈旧」告警
        "stale": bool(stale),
        "stale_since": _utc_iso_z(stale_since) if stale_since else None,
        # 1.2.21：拆分健康语义；停更 ≠ 离线
        "channel_health": health,
        "state_age_s": age,
        # 1.2.22：hub 设备探测态（USB 掉线 → absent）
        "device_state": getattr(row, "device_state", None),
        "error_code": getattr(row, "error_code", None),
        "error": getattr(row, "error", None),
        "probe_at": getattr(row, "probe_at", None),
    }


def list_inventory(session: Session, node_id: str) -> list[dict]:
    _require_node(session, node_id)
    inv_rows = (
        session.query(PowerResInventory)
        .filter(PowerResInventory.node_id == node_id)
        .order_by(PowerResInventory.power_dev, PowerResInventory.channel)
        .all()
    )
    bindings, leases = _load_inventory_context(session, node_id)
    cadence = node_hub_cadence(session, node_id)
    return [
        _inventory_row_dict(session, row, bindings, leases, hub_cadence=cadence)
        for row in inv_rows
    ]


_FAIL_STATES = frozenset({
    "fail", "failed", "error", "offline", "unreachable", "down",
})

# hub 1.2.18：devices[].device_state；非法值归一 unknown
_DEVICE_STATES = frozenset({"ok", "absent", "busy", "faulted", "unknown"})
# device_state 失败类（非 absent）→ channel_health=hub_offline
_DEVICE_FAIL_STATES = frozenset({"busy", "faulted"})

# hub /api/ports power 段契约默认：周期 full 对账 600s（无上报时兜底，非离线魔法阈值）
HUB_DEFAULT_FULL_RECONCILE_SEC = 600
# 软/硬阈值公式地板与垫量（相对 hub 心跳与 full_reconcile_sec，不用作「离线」判定）
CHANNEL_HEALTH_SOFT_FLOOR_S = 90
CHANNEL_HEALTH_HARD_PAD_S = 60
# stale_unknown 动作闸门：向 hub 通道端点发 status/query 的可达探测超时
CHANNEL_STATUS_PROBE_TIMEOUT_S = 3.0


def _positive_int(value, default: int) -> int:
    try:
        v = int(value)
    except (TypeError, ValueError):
        return max(1, int(default))
    return v if v > 0 else max(1, int(default))


def resolve_hub_cadence(hub_cadence=None) -> dict:
    """归一 hub 电源同步节拍：优先调用方/节点上报，缺省用 settings + hub 契约默认。"""
    c = hub_cadence if isinstance(hub_cadence, dict) else {}
    hb = _positive_int(
        c.get("heartbeat_s", c.get("sync_heartbeat_s")),
        settings.powerres_sync_heartbeat_s,
    )
    full = _positive_int(
        c.get("full_reconcile_sec"),
        HUB_DEFAULT_FULL_RECONCILE_SEC,
    )
    sync_mode = str(c.get("sync_mode") or "full").strip().lower() or "full"
    return {
        "sync_mode": sync_mode,
        "heartbeat_s": hb,
        "full_reconcile_sec": full,
    }


def channel_thresholds(hub_cadence=None) -> tuple[int, int]:
    """软阈值 / 硬阈值（秒）。

    软 = max(3×hb, 90s)；硬 = max(full_reconcile_sec + 2×hb, 软 + 60s)。
    """
    c = resolve_hub_cadence(hub_cadence)
    hb = int(c["heartbeat_s"])
    soft = max(3 * hb, CHANNEL_HEALTH_SOFT_FLOOR_S)
    hard = max(
        int(c["full_reconcile_sec"]) + 2 * hb,
        soft + CHANNEL_HEALTH_HARD_PAD_S,
    )
    return soft, hard


def node_hub_cadence(session: Session | None, node_id: str | None) -> dict:
    """从 PowerResNodeCap 读节点上报的 sync 节拍；无则走默认。"""
    if session is None or not node_id:
        return resolve_hub_cadence(None)
    row = session.get(PowerResNodeCap, str(node_id))
    if row is None:
        return resolve_hub_cadence(None)
    raw = {}
    if getattr(row, "sync_mode", None):
        raw["sync_mode"] = row.sync_mode
    if getattr(row, "full_reconcile_sec", None) is not None:
        raw["full_reconcile_sec"] = row.full_reconcile_sec
    if getattr(row, "sync_heartbeat_s", None) is not None:
        raw["heartbeat_s"] = row.sync_heartbeat_s
    return resolve_hub_cadence(raw or None)


def state_age_s(inv_row) -> int | None:
    """距 inventory.updated_at 的秒数；无时间戳 → None。"""
    if inv_row is None or getattr(inv_row, "updated_at", None) is None:
        return None
    return max(0, int((utcnow() - inv_row.updated_at).total_seconds()))


def channel_health(inv_row, *, hub_cadence=None) -> str:
    """通道健康语义（与「离线」拆分）。

    返回（判定顺序）：
      - ``unregistered``：本机未注册 / 行不存在
      - ``hub_absent``：hub 明确上报 device_state=absent（USB 掉线 / 端口不存在）
      - ``hub_offline``：hub 明确失败类 channel state，或 device_state∈{busy,faulted}
      - ``stale_unknown``：数据停更超过软阈值（含超硬上限）——未知，不等于离线
      - ``ok``：注册且非失败态，且未超软阈值（或无 updated_at）
    """
    if inv_row is None:
        return "unregistered"
    if not bool(getattr(inv_row, "registered", True)):
        return "unregistered"
    ds = getattr(inv_row, "device_state", None)
    if isinstance(ds, str) and ds.strip().lower() == "absent":
        return "hub_absent"
    if isinstance(ds, str) and ds.strip().lower() in _DEVICE_FAIL_STATES:
        return "hub_offline"
    if _channel_failed(getattr(inv_row, "state", None)):
        return "hub_offline"
    age = state_age_s(inv_row)
    if age is None:
        return "ok"
    soft, _hard = channel_thresholds(hub_cadence)
    if age > soft:
        return "stale_unknown"
    return "ok"


def power_on_health(inv) -> str | None:
    """离线上电只排除明确不可用的通道。实体设备离线不影响通道健康。"""
    health = channel_health(inv)
    blocked = {"unregistered", "hub_absent", "hub_offline"}
    if inv is None or inv.detached_by_node or health in blocked or (inv.state or "").strip().lower() in blocked:
        return None
    return health


def _channel_online(state) -> bool:
    """通道是否视为在线：有状态且非失败类。"""
    if state is None:
        return False
    text = str(state).strip().lower()
    if not text:
        return False
    return text not in _FAIL_STATES


def _channel_failed(state) -> bool:
    if state is None:
        return False
    text = str(state).strip().lower()
    return text in _FAIL_STATES


def _channel_offline_row(row, *, hub_cadence=None) -> bool:
    """通道「真正不可用（online=False）」：hub_offline 或 hub_absent。

    数据停更不再等于离线（见 ``channel_health`` → stale_unknown）。
    state=NULL（手工通道 / 老 hub 未报状态）视为未知，不算离线。
    """
    if row is None:
        return True
    return channel_health(row, hub_cadence=hub_cadence) in (
        "hub_offline", "hub_absent",
    )


def power_state_stale_ttl_s(hub_cadence=None) -> int:
    """电源状态陈旧软阈值（秒）= channel_thresholds 软阈值。"""
    soft, _hard = channel_thresholds(hub_cadence)
    return soft


def _channel_stale_info(row, *, hub_cadence=None) -> tuple[bool, str | None]:
    """超过软阈值未更新 → (stale=True, stale_since ISO)。

    无 updated_at 不判陈旧（与 offline 口径区分：手工通道可能长期不刷）。
    """
    if row is None or row.updated_at is None:
        return False, None
    soft, _hard = channel_thresholds(hub_cadence)
    elapsed = (utcnow() - row.updated_at).total_seconds()
    if elapsed <= soft:
        return False, None
    return True, _utc_iso_z(row.updated_at)


def _channel_disabled_reason(
    session: Session,
    inv,
    binding,
    *,
    hub_cadence=None,
) -> str | None:
    """通道不可用原因，优先级 unregistered > device_absent > offline > device_missing。

    stale_unknown 不视为不可用（前端靠 channel_health / state_age_s 展示「状态未知」）。
    """
    health = channel_health(inv, hub_cadence=hub_cadence)
    if health == "unregistered":
        return "unregistered"
    if health == "hub_absent":
        return "device_absent"
    if health == "hub_offline":
        return "offline"
    if binding is not None:
        if session.get(Device, binding.device_id) is None:
            return "device_missing"
    return None


def _normalize_device_state(raw) -> str | None:
    """归一 hub devices[].device_state；缺省/空 → None（老 hub 兼容）；非法 → unknown。"""
    if raw is None:
        return None
    text = str(raw).strip().lower()
    if not text:
        return None
    if text in _DEVICE_STATES:
        return text
    if text not in _warned_device_states:
        _warned_device_states.add(text)
        _log.warning("powerres: 未知 device_state=%r，归一为 unknown", raw)
    return "unknown"


def _parse_optional_bool(raw):
    """三态 bool：None 保持 None，不 ``bool()`` 强转。"""
    if raw is None:
        return None
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)) and raw in (0, 1):
        return bool(raw)
    text = str(raw).strip().lower()
    if text in ("", "null", "none"):
        return None
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off"):
        return False
    return None


def _parse_probe_at_ms(raw) -> int | None:
    """hub last_probe_at_ms → int 毫秒；非法/缺省 → None。"""
    if raw is None or raw is False:
        return None
    try:
        v = int(raw)
    except (TypeError, ValueError):
        return None
    return v if v >= 0 else None


def _clean_error_text(raw, *, max_len: int = 256) -> str | None:
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    return text[:max_len]


def _clean_error_code(raw, *, max_len: int = 64) -> str | None:
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    return text[:max_len]


def aggregate_devices(items: list[dict] | None) -> list[dict]:
    """把通道级 inventory 行聚合成插线板（设备）总览行。

    多设备 / 多通道 / 部分离线 / 未绑定均可测；不改 inventory API。
    返回按 (node_id, power_dev) 排序的设备列表。
    """
    groups: dict[tuple[str, str], list[dict]] = {}
    for row in items or []:
        if not isinstance(row, dict):
            continue
        nid = str(row.get("node_id") or "").strip()
        pdev = str(row.get("power_dev") or "").strip()
        if not nid or not pdev:
            continue
        groups.setdefault((nid, pdev), []).append(row)

    out: list[dict] = []
    for key in sorted(groups.keys()):
        rows = sorted(
            groups[key],
            key=lambda r: (r.get("channel") is None, r.get("channel") or 0),
        )
        head = rows[0]
        channels = len(rows)
        online_n = sum(1 for r in rows if _channel_online(r.get("state")))
        fail_n = sum(1 for r in rows if _channel_failed(r.get("state")))
        bound_n = sum(
            1 for r in rows
            if r.get("enabled") is not False and (r.get("bound") is True
            or (isinstance(r.get("bound"), dict) and r.get("bound"))
            or r.get("bound_device_id"))
        )
        if fail_n and online_n:
            status = "partial"
        elif fail_n:
            status = "failed"
        elif online_n == channels and channels > 0:
            status = "online"
        elif online_n:
            status = "partial"
        else:
            status = "unknown"
        location = None
        for r in rows:
            loc = r.get("location")
            if loc is not None and str(loc).strip():
                location = str(loc).strip()
                break
        driver = None
        for r in rows:
            drv = r.get("driver")
            if drv is not None and str(drv).strip():
                driver = str(drv).strip()
                break
        name = None
        for r in rows:
            nm = r.get("name")
            if nm is not None and str(nm).strip():
                name = str(nm).strip()
                break
        com = None
        for r in rows:
            c = r.get("com")
            if c is not None and str(c).strip():
                com = str(c).strip()
                break
        stale_n = sum(1 for r in rows if r.get("stale") is True)
        stale_since = None
        for r in rows:
            if r.get("stale") and r.get("stale_since"):
                if stale_since is None or str(r["stale_since"]) < str(stale_since):
                    stale_since = r["stale_since"]
        # 1.2.22：设备级探测字段（取首个非空；absent 优先）
        device_state = None
        error_code = None
        error = None
        probe_at = None
        for r in rows:
            ds = r.get("device_state")
            if ds == "absent" or (device_state is None and ds):
                device_state = ds
            if error_code is None and r.get("error_code"):
                error_code = r.get("error_code")
            if error is None and r.get("error"):
                error = r.get("error")
            if probe_at is None and r.get("probe_at") is not None:
                probe_at = r.get("probe_at")
            if ds == "absent":
                # absent 时优先保留该行的 error_code/error
                if r.get("error_code"):
                    error_code = r.get("error_code")
                if r.get("error"):
                    error = r.get("error")
        out.append({
            "node_id": key[0],
            "power_dev": key[1],
            "name": name,
            "location": location,
            "driver": driver,
            "com": com,
            "channels": channels,
            "online_channels": online_n,
            "failed_channels": fail_n,
            "bound_channels": bound_n,
            "status": status,
            "stale": stale_n > 0,
            "stale_channels": stale_n,
            "stale_since": stale_since,
            "device_state": device_state,
            "error_code": error_code,
            "error": error,
            "probe_at": probe_at,
            "channel_rows": rows,
        })
    return out


def overview(session: Session) -> dict:
    """只返回有电源 inventory 或已有绑定的节点（供前端下拉）。"""
    inv_node_ids = {
        r[0]
        for r in session.query(PowerResInventory.node_id).distinct().all()
    }
    bind_node_ids = {
        r[0]
        for r in session.query(PowerResBinding.node_id).distinct().all()
    }
    node_ids = sorted(inv_node_ids | bind_node_ids)
    nodes: list[dict] = []
    for nid in node_ids:
        node = session.get(WireLogNode, nid)
        if node is None:
            continue
        inv_rows = (
            session.query(PowerResInventory)
            .filter(PowerResInventory.node_id == nid)
            .all()
        )
        bound_cnt = (
            current_bindings(session)
            .filter(PowerResBinding.node_id == nid)
            .count()
        )
        devices = {r.power_dev for r in inv_rows if r.power_dev}
        nodes.append({
            "node_id": nid,
            "display_name": node.display_name,
            "devices": len(devices),
            "channels": len(inv_rows),
            "bound": int(bound_cnt),
        })
    return {"ok": True, "nodes": nodes}


@ownership.serialized
def upsert_inventory_item(
    session: Session,
    node_id: str,
    power_dev: str,
    channel: int,
    *,
    name: str | None = None,
    com: str | None = None,
    endpoint: str | None = None,
    state: str | None = None,
    location: str | None = None,
    driver: str | None = None,
) -> list[dict]:
    """手工登记单条电源资源：幂等 upsert（唯一键 node_id+power_dev+channel）。"""
    _require_node(session, node_id)
    power_dev = str(power_dev or "").strip()
    if not power_dev:
        raise DomainError("POWERRES_BAD_PAYLOAD", "power_dev 不能为空")
    try:
        channel = int(channel)
    except (TypeError, ValueError) as e:
        raise DomainError("POWERRES_BAD_PAYLOAD", f"非法 channel: {channel!r}") from e

    name_s = (str(name).strip() if name is not None and str(name).strip() else None)
    com_s = (str(com).strip() if com is not None and str(com).strip() else None)
    ep_raw = (str(endpoint).strip() if endpoint is not None else "")
    ep_s = _validate_endpoint(ep_raw) if ep_raw else None
    state_s = (
        str(state).strip()
        if state is not None and str(state).strip()
        else None
    )
    location_s = _clean_location(location)
    driver_s = _clean_driver(driver)

    now = utcnow()
    row = (
        session.query(PowerResInventory)
        .filter_by(node_id=node_id, power_dev=power_dev, channel=channel)
        .one_or_none()
    )
    if row is None:
        row = PowerResInventory(
            node_id=node_id,
            power_dev=power_dev,
            channel=channel,
            updated_at=now,
        )
        session.add(row)
    row.name = name_s
    row.com = com_s
    row.endpoint = ep_s
    row.state = state_s
    row.location = location_s
    row.driver = driver_s
    row.updated_at = now
    session.flush()
    if row.registered and not row.detached_by_node:
        _restore_binding_for_channel(session, node_id, power_dev, channel, ep_s)
    _reconcile_power_bindings(session, node_id, _report(), set(), "admin")
    # 0.54.46（P1-6）：手工登记路径也写事件（1s 窗口内幂等合并）
    record_change_event(session, node_id, power_dev, channel, "upsert")
    session.commit()
    return list_inventory(session, node_id)


@ownership.serialized
def delete_inventory_item(
    session: Session,
    node_id: str,
    power_dev: str,
    channel: int,
) -> dict:
    """删除手工/上报的 inventory 行（不解绑；绑定独立）。"""
    _require_node(session, node_id)
    power_dev = str(power_dev or "").strip()
    try:
        channel = int(channel)
    except (TypeError, ValueError) as e:
        raise DomainError("POWERRES_BAD_PAYLOAD", f"非法 channel: {channel!r}") from e

    row = (
        session.query(PowerResInventory)
        .filter_by(node_id=node_id, power_dev=power_dev, channel=channel)
        .one_or_none()
    )
    if row is None:
        raise DomainError(
            "NOT_FOUND",
            f"powerres inventory not found: {node_id}/{power_dev}/ch{channel}",
        )
    session.delete(row)
    session.flush()
    _reconcile_power_bindings(session, node_id, _report(), {(power_dev, channel)}, "admin")
    # 0.54.46（P1-6）：手工删除路径写 remove 事件
    record_change_event(session, node_id, power_dev, channel, "remove")
    session.commit()
    return {
        "ok": True,
        "deleted": {
            "node_id": node_id,
            "power_dev": power_dev,
            "channel": channel,
        },
        "inventory": list_inventory(session, node_id),
    }


_CHANGE_LOG_KEEP = 1000
# 0.54.46（P1-5）：读路径不再裁剪；写路径仅在超出 keep+gate 时才删（避免低频写也扫表）。
_CHANGE_LOG_PRUNE_GATE = 100
# 0.54.46：同一通道 1s 窗口内多次事件合并为一行（覆盖 op/payload/created_at）。
_CHANGE_MERGE_WINDOW_SEC = 1.0


def _norm(v):
    """比较用归一：None 与空串等价（避免已存 NULL 与空串误判为变更）。"""
    return v if v is not None else None


def _inv_changed(
    row,
    *,
    name,
    com,
    endpoint,
    state_s,
    location_s,
    driver_s,
    hold_ms,
    register,
    state_src_s,
    state_at,
    device_state_s=None,
    error_code_s=None,
    error_s=None,
    probe_at_ms=None,
) -> bool:
    """判定 upsert 是否为「实际变更」（决定是否写 change_log）。"""
    if row is None:
        return True
    return (
        row.name != name
        or row.com != com
        or row.endpoint != endpoint
        or row.state != state_s
        or row.location != location_s
        or row.driver != driver_s
        or row.restart_hold_ms != hold_ms
        or bool(row.registered) != bool(register)
        or row.state_src != state_src_s
        or row.state_at != state_at
        or getattr(row, "device_state", None) != device_state_s
        or getattr(row, "error_code", None) != error_code_s
        or getattr(row, "error", None) != error_s
        or getattr(row, "probe_at", None) != probe_at_ms
    )


def _new_change_row(
    now, node_id: str, power_dev: str, channel: int, op: str, payload: dict
) -> PowerResChangeLog:
    return PowerResChangeLog(
        node_id=node_id,
        power_dev=power_dev,
        channel=channel,
        op=op,
        payload_json=json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
        created_at=now,
    )


def _change_event_payload(
    node_id: str, power_dev: str, channel: int, op: str, event: str | None = None
) -> dict:
    """0.54.46（P1-1）：事件载荷只存最小字段，不存完整行（完整行由 /changes 读时渲染）。"""
    p = {"op": op, "node_id": node_id, "power_dev": power_dev, "channel": int(channel)}
    if event:
        p["event"] = event
    return p


def _merge_change_row(
    session: Session,
    now,
    node_id: str,
    power_dev: str,
    channel: int,
    op: str,
    payload: dict,
) -> None:
    """0.54.46：同 (node_id, power_dev, channel) 1s 窗口内已有行 → 覆盖为最新态。

    覆盖旧行不移动 id（rev 语义不变）；只保留最新 op/payload，前端按行整体替换。
    """
    window_start = now - timedelta(seconds=_CHANGE_MERGE_WINDOW_SEC)
    row = (
        session.query(PowerResChangeLog)
        .filter(
            PowerResChangeLog.node_id == node_id,
            PowerResChangeLog.power_dev == power_dev,
            PowerResChangeLog.channel == int(channel),
            PowerResChangeLog.created_at > window_start,
        )
        .order_by(PowerResChangeLog.id.desc())
        .first()
    )
    if row is not None:
        # Health transitions are historical evidence. A rapid recovery or
        # another update must not overwrite the last lost/conflict event.
        try:
            prior = json.loads(row.payload_json or "{}")
        except ValueError:
            prior = {}
        if isinstance(prior, dict) and prior.get("event") in (
            "power_device_lost", "power_device_recover", "power_state_conflict"
        ):
            row = None
    if row is not None:
        row.op = op
        row.payload_json = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        row.created_at = now
        return
    session.add(_new_change_row(now, node_id, power_dev, channel, op, payload))


def record_change_event(
    session: Session,
    node_id: str,
    power_dev: str,
    channel: int,
    op: str,
    event: str | None = None,
) -> None:
    """0.54.46：向 change_log 追加一条最小载荷事件（同事务，不 commit，由调用方提交）。

    op ∈ upsert|remove|lease|binding；lease/binding 事件带 event 细分
    （acquire/renew/release/expire/forced_release/disable/restore/create/delete/note）。
    入参非法时静默忽略（事件写入不得影响主流程）。
    """
    node_id = str(node_id or "").strip()
    power_dev = str(power_dev or "").strip()
    try:
        channel_i = int(channel)
    except (TypeError, ValueError):
        return
    if not node_id or not power_dev:
        return
    _merge_change_row(
        session, utcnow(), node_id, power_dev, channel_i, op,
        _change_event_payload(node_id, power_dev, channel_i, op, event),
    )


def _node_latest_rev(session: Session, node_id: str) -> int:
    """节点内最新 rev = change_log 最新 id（无记录为 0）。"""
    row = (
        session.query(PowerResChangeLog.id)
        .filter(PowerResChangeLog.node_id == node_id)
        .order_by(PowerResChangeLog.id.desc())
        .first()
    )
    return int(row[0]) if row else 0


def _get_node_cap(session: Session, node_id: str) -> bool:
    row = session.get(PowerResNodeCap, node_id)
    return bool(row.incremental_declared) if row is not None else False


def _set_node_hub_cadence(
    row: PowerResNodeCap, *, sync_mode=None, full_reconcile_sec=None, sync_heartbeat_s=None,
) -> None:
    """缺省的节拍字段保留上次值。"""
    if sync_mode is not None:
        text = str(sync_mode).strip().lower()
        row.sync_mode = text or None
    if full_reconcile_sec is not None:
        try:
            v = int(full_reconcile_sec)
            row.full_reconcile_sec = v if v > 0 else None
        except (TypeError, ValueError):
            pass
    if sync_heartbeat_s is not None:
        try:
            v = int(sync_heartbeat_s)
            row.sync_heartbeat_s = v if v > 0 else None
        except (TypeError, ValueError):
            pass


def _prune_node_change_log(session: Session, node_id: str, keep: int) -> int:
    ids = [
        r[0]
        for r in session.query(PowerResChangeLog.id)
        .filter(PowerResChangeLog.node_id == node_id)
        .order_by(PowerResChangeLog.id.desc())
        .limit(keep)
        .all()
    ]
    if not ids:
        return 0
    min_keep = min(ids)
    return (
        session.query(PowerResChangeLog)
        .filter(
            PowerResChangeLog.node_id == node_id,
            PowerResChangeLog.id < min_keep,
        )
        .delete(synchronize_session=False)
    )


def prune_change_log(session: Session, node_id: str, keep: int = _CHANGE_LOG_KEEP) -> int:
    """裁剪单节点 change_log：只保留最近 ``keep`` 行（返回删除行数，自动提交）。

    0.54.46（P1-5）：加门控——总行数 ≤ keep+gate 时直接跳过（避免只读/低频写
    路径每次都做 DELETE 扫描）；超出阈值才真正裁剪回 keep。
    """
    total = (
        session.query(PowerResChangeLog.id)
        .filter(PowerResChangeLog.node_id == node_id)
        .count()
    )
    if total <= keep + _CHANGE_LOG_PRUNE_GATE:
        return 0
    n = _prune_node_change_log(session, node_id, keep)
    if n:
        session.commit()
    return n


def prune_change_logs_all(session: Session, keep: int = _CHANGE_LOG_KEEP) -> int:
    """裁剪全部节点 change_log（启动时由 migrate 调用）。"""
    node_ids = [
        r[0]
        for r in session.query(PowerResChangeLog.node_id).distinct().all()
    ]
    total = 0
    for node_id in node_ids:
        total += _prune_node_change_log(session, node_id, keep)
    if total:
        session.commit()
    return total


def get_inventory(session: Session, node_id: str) -> dict:
    """GET /inventory 响应：节点级 rev + 通道完整行（0.54.44）。"""
    _require_node(session, node_id)
    return {
        "rev": _node_latest_rev(session, node_id),
        "channels": list_inventory(session, node_id),
    }


def changes(session: Session, node_id: str, since) -> dict:
    """GET /changes?since=<rev>：返回本节点 since 之后变更的完整行 + removed。

    - 每个变更行与 GET /inventory 完全同构（含 lease/binding 快照）。
    - ``since < 最小保留 id`` 或 ``since > max_rev``（节点 log 被清空，P2-1）
      → truncated=true，前端强制回退全量。
    - 窗口内同一通道多次 upsert/remove 收敛为最终态（last-write-wins）。
    """
    _require_node(session, node_id)
    try:
        since_i = int(since)
    except (TypeError, ValueError) as e:
        raise DomainError("POWERRES_BAD_PAYLOAD", f"非法 since: {since!r}") from e
    if since_i < 0:
        since_i = 0

    # 0.54.46（P1-5）：只读路径不再裁剪（写路径门控裁剪已覆盖增长）。
    max_rev = _node_latest_rev(session, node_id)
    if since_i > max_rev:
        # P2-1：游标领先于服务端最新 rev（log 被清空/换库）→ 前端回退全量重置游标
        return {"max_rev": max_rev, "truncated": True, "channels": [], "removed": []}

    min_row = (
        session.query(PowerResChangeLog.id)
        .filter(PowerResChangeLog.node_id == node_id)
        .order_by(PowerResChangeLog.id.asc())
        .first()
    )
    min_id = int(min_row[0]) if min_row else None
    if min_id is not None and since_i < min_id:
        return {"max_rev": max_rev, "truncated": True, "channels": [], "removed": []}

    log_rows = (
        session.query(PowerResChangeLog)
        .filter(
            PowerResChangeLog.node_id == node_id,
            PowerResChangeLog.id > since_i,
        )
        .order_by(PowerResChangeLog.id.asc())
        .all()
    )

    # last-write-wins：窗口内 upsert/remove 收敛为最终态
    final_present: dict[tuple[str, int], None] = {}
    final_removed: dict[tuple[str, int], None] = {}
    for lg in log_rows:
        key = (lg.power_dev, lg.channel)
        if lg.op == "remove":
            final_present.pop(key, None)
            final_removed[key] = None
        else:
            final_removed.pop(key, None)
            final_present[key] = None

    bindings, leases = _load_inventory_context(session, node_id)
    cadence = node_hub_cadence(session, node_id)
    channels: list[dict] = []
    for key in sorted(final_present.keys()):
        pd, ch = key
        row = (
            session.query(PowerResInventory)
            .filter_by(node_id=node_id, power_dev=pd, channel=ch)
            .one_or_none()
        )
        if row is not None:
            channels.append(
                _inventory_row_dict(
                    session, row, bindings, leases, hub_cadence=cadence,
                )
            )

    removed = [
        {"node_id": node_id, "power_dev": pd, "channel": ch}
        for pd, ch in sorted(final_removed.keys())
    ]
    return {
        "max_rev": max_rev,
        "truncated": False,
        "channels": channels,
        "removed": removed,
    }


def _sync_counter(value, field: str) -> int:
    if value is None:
        return 0
    if type(value) is not int or not 0 <= value < 2**63:
        raise DomainError("POWERRES_BAD_PAYLOAD", f"{field} 必须是非负 64 位整数")
    return value


def _lock_sync_cap(session: Session, node_id: str) -> PowerResNodeCap | None:
    """串行化同节点上报。持锁到库存、事件和游标一同提交。"""
    if session.get_bind().dialect.name == "sqlite":
        # SQLite 忽略 FOR UPDATE。先取写锁，即使首次上报还没有 cap 行。
        session.query(PowerResNodeCap).filter_by(node_id=node_id).update(
            {PowerResNodeCap.sync_revision: PowerResNodeCap.sync_revision},
            synchronize_session=False,
        )
    else:
        session.query(WireLogNode.node_id).filter_by(node_id=node_id).with_for_update().one()
    return session.get(PowerResNodeCap, node_id, populate_existing=True)


def _sync_replayed(
    cap: PowerResNodeCap | None, mode: str, epoch: int, revision: int,
) -> bool:
    last_epoch = (cap.sync_epoch or 0) if cap else 0
    if not epoch and not last_epoch and not revision:
        return False  # 其他节点的无序号协议。
    if epoch != last_epoch:
        if epoch < last_epoch:
            return True
        if mode != "full":
            raise DomainError("POWERRES_BAD_PAYLOAD", "新会话须先全量上报")
        return False
    return bool(cap and cap.sync_revision and revision <= cap.sync_revision)


def _channel_number(value) -> int:
    if isinstance(value, str):
        value = value.strip()
        if value.isascii() and value.isdigit() and len(value) <= 10:
            value = int(value)
    if type(value) is not int or not 1 <= value < 2**31:
        raise DomainError("POWERRES_BAD_PAYLOAD", "channel 必须为正整数")
    return value


def _validate_sync_shape(devices: list, removed: list) -> None:
    """在修改任何库存前检查整批结构，避免残缺快照被解释为删除。"""
    keys = set()
    for raw in devices:
        if not isinstance(raw, dict):
            raise DomainError("POWERRES_BAD_PAYLOAD", "devices[] 必须是对象")
        device = raw.get("id") or raw.get("power_dev")
        if not isinstance(device, str) or not 1 <= len(device.strip()) <= 64:
            raise DomainError("POWERRES_BAD_PAYLOAD", "devices[].id 必须为 1–64 字符")
        channels = raw.get("channels")
        if not isinstance(channels, list):
            raise DomainError("POWERRES_BAD_PAYLOAD", "channels 必须是数组")
        for ch in channels:
            if not isinstance(ch, dict):
                raise DomainError("POWERRES_BAD_PAYLOAD", "channels[] 必须是对象")
            key = device.strip(), _channel_number(ch.get("ch", ch.get("channel")))
            if key in keys:
                raise DomainError("POWERRES_BAD_PAYLOAD", "同一电源通道重复上报")
            keys.add(key)
    for rem in removed:
        device = rem.get("power_dev") if isinstance(rem, dict) else None
        if not isinstance(device, str) or not device.strip():
            raise DomainError("POWERRES_BAD_PAYLOAD", "removed[].power_dev 不能为空")
        _channel_number(rem.get("channel"))


def _rollback_on_error(fn):
    @wraps(fn)
    def run(session, *args, **kwargs):
        try:
            return fn(session, *args, **kwargs)
        except Exception:
            session.rollback()
            raise
    return run


@_rollback_on_error
@ownership.serialized
def sync_inventory(
    session: Session,
    node_id: str,
    devices: list,
    *,
    mode: str = "full",
    removed: list | None = None,
    revision: int | None = None,
    sync_epoch: int | None = None,
    incremental_declared: bool | None = None,
    sync_mode: str | None = None,
    full_reconcile_sec: int | None = None,
    sync_heartbeat_s: int | None = None,
) -> dict:
    """节点侧覆盖写 inventory。

    0.54.42：每通道可带 ``register``（缺省 True 兼容老 hub）。写 ``registered``
    列，不再因未注册而删除行；true→false 翻转禁用 binding + 释放租约，
    false→true 翻转恢复 binding（endpoint 刷新，slot/SerialAction 原样保留）。

    0.54.44（P0-2/P0-3/P1-2）：
      - mode=full（缺省，兼容旧 hub）：幂等 upsert + 清理本节点未再出现的行。
      - mode=delta：只 upsert 变更行；删除只走显式 ``removed[]``
        （``{node_id,power_dev,channel}``），绝不自动清理；upsert 幂等、删除幂等，
        重复/乱序不产生额外删除。
      - 每次 sync 在同一事务内为每个「实际变更通道 / 删除」插入一行 change_log；
        rev 即 change_log.id（禁止应用层 max+1）。
    """
    from app.domain import powerres_lease

    # Refresh cached channel/port state only after the ownership lock (t1885).
    session.expire_all()
    _require_node(session, node_id)
    if not isinstance(devices, list):
        raise DomainError("POWERRES_BAD_PAYLOAD", "devices 必须是数组")
    mode_s = str(mode or "full").strip().lower()
    if mode_s not in ("full", "delta"):
        raise DomainError("POWERRES_BAD_PAYLOAD", f"非法 mode: {mode!r}（允许 full/delta）")
    if removed is None:
        removed = []
    if not isinstance(removed, list):
        raise DomainError("POWERRES_BAD_PAYLOAD", "removed 必须是数组")

    _validate_sync_shape(devices, removed)
    revision = _sync_counter(revision, "revision")
    epoch = _sync_counter(sync_epoch, "sync_epoch")
    if sync_epoch is not None and not (epoch and revision):
        raise DomainError("POWERRES_BAD_PAYLOAD", "sync_epoch 与 revision 必须同时为正整数")
    cap = _lock_sync_cap(session, node_id)
    if _sync_replayed(cap, mode_s, epoch, revision):
        out = {
            "node_id": node_id, "upserted": 0, "removed": 0, "disabled_bindings": [],
            "ignored": True, "incremental": True,
            "incremental_declared": _get_node_cap(session, node_id),
            "rev": _node_latest_rev(session, node_id),
        }
        if mode_s == "full":
            out["inventory"] = list_inventory(session, node_id)
        session.commit()
        return out

    now = utcnow()
    restores = []
    seen: set[tuple[str, int]] = set()
    upserted = 0
    removed_n = 0
    disabled_bindings: list[dict] = []

    for raw in devices:
        power_dev = (raw.get("id") or raw["power_dev"]).strip()
        name = (str(raw.get("name") or "").strip() or None)
        com = (str(raw.get("com") or "").strip() or None)
        # PT5a：设备级 location/driver（契约 ≤64/≤32，缺省 None）
        location_s = _clean_location(raw.get("location"))
        driver_s = _clean_driver(raw.get("driver"))
        # 1.2.22：设备级探测态（hub 1.2.18）；字段缺省完全退化
        # online 三态透传：允许 None，禁止 bool() 强转（仅解析校验，不单独落库）
        _ = _parse_optional_bool(raw.get("online")) if "online" in raw else None
        device_has_state = "device_state" in raw
        device_state_s = (
            _normalize_device_state(raw.get("device_state"))
            if device_has_state
            else None
        )
        removed_device = session.get(RemovedPowerDevice, (node_id, power_dev))
        if removed_device:
            if device_state_s != "ok":
                continue
            session.delete(removed_device)
        # 老 hub 不带 device_state 键 → 不覆盖已有列；带键则写入（含归一 unknown）
        error_code_s = (
            _clean_error_code(raw.get("error_code"))
            if ("error_code" in raw or device_has_state)
            else None
        )
        error_s = (
            _clean_error_text(raw.get("error"))
            if ("error" in raw or device_has_state)
            else None
        )
        probe_at_ms = (
            _parse_probe_at_ms(
                raw.get("last_probe_at_ms")
                if "last_probe_at_ms" in raw
                else raw.get("probe_at")
            )
            if ("last_probe_at_ms" in raw or "probe_at" in raw or device_has_state)
            else None
        )
        # probed 仅契约透传，不落库
        if "probed" in raw:
            _ = _parse_optional_bool(raw.get("probed"))
        for ch_raw in raw["channels"]:
            channel = int(ch_raw.get("ch", ch_raw.get("channel")))
            endpoint = (str(ch_raw.get("endpoint") or "").strip() or None)
            state = ch_raw.get("state")
            state_s = (str(state).strip() if state is not None and str(state).strip() else None)
            hold_ms = _parse_restart_hold_ms(ch_raw.get("restart_hold_ms"))
            reg_raw = ch_raw.get("register")
            register = True if reg_raw is None else bool(reg_raw)
            state_src_s = _clean_state_src(ch_raw.get("state_src"))
            state_at = _parse_state_at(ch_raw.get("state_at"))
            # 通道级 present / last_query_error：缺省兼容；error 可回落到通道文案
            if "present" in ch_raw:
                _ = _parse_optional_bool(ch_raw.get("present"))
            ch_query_err = _clean_error_text(ch_raw.get("last_query_error"))
            # 本通道落库用的探测字段：老 hub 不带 device_state → 保留原值
            if device_has_state:
                row_device_state = device_state_s
                row_error_code = error_code_s
                row_error = error_s or ch_query_err
                row_probe_at = probe_at_ms
            else:
                row_device_state = None  # 占位；写入时跳过
                row_error_code = None
                row_error = ch_query_err if "last_query_error" in ch_raw else None
                row_probe_at = None
            key = (power_dev, channel)
            seen.add(key)
            row = (
                session.query(PowerResInventory)
                .filter_by(node_id=node_id, power_dev=power_dev, channel=channel)
                .one_or_none()
            )
            prev_registered = bool(row.registered) if row is not None else None
            prev_device_state = (
                getattr(row, "device_state", None) if row is not None else None
            )
            # 老 hub：比较/写入时用现有列，避免把 NULL 误判为变更
            cmp_device_state = (
                row_device_state if device_has_state
                else (getattr(row, "device_state", None) if row is not None else None)
            )
            cmp_error_code = (
                row_error_code if device_has_state
                else (getattr(row, "error_code", None) if row is not None else None)
            )
            cmp_error = (
                row_error if (device_has_state or "last_query_error" in ch_raw)
                else (getattr(row, "error", None) if row is not None else None)
            )
            cmp_probe_at = (
                row_probe_at if device_has_state
                else (getattr(row, "probe_at", None) if row is not None else None)
            )
            changed = _inv_changed(
                row,
                name=name,
                com=com,
                endpoint=endpoint,
                state_s=state_s,
                location_s=location_s,
                driver_s=driver_s,
                hold_ms=hold_ms,
                register=register,
                state_src_s=state_src_s,
                state_at=state_at,
                device_state_s=cmp_device_state,
                error_code_s=cmp_error_code,
                error_s=cmp_error,
                probe_at_ms=cmp_probe_at,
            )
            if row is None:
                row = PowerResInventory(
                    node_id=node_id,
                    power_dev=power_dev,
                    channel=channel,
                    updated_at=now,
                )
                session.add(row)
            row.name = name
            row.com = com
            row.endpoint = endpoint
            row.state = state_s
            row.location = location_s
            row.driver = driver_s
            row.restart_hold_ms = hold_ms
            row.registered = register
            row.state_src = state_src_s
            row.state_at = state_at
            if device_has_state:
                row.device_state = row_device_state
                row.error_code = row_error_code
                row.error = row_error
                row.probe_at = row_probe_at
            elif "last_query_error" in ch_raw:
                row.error = row_error
            row.updated_at = now
            upserted += 1

            # 1.2.0：通道重新 register=true → 清除资源级 detached
            if register:
                from app.domain import node_res as node_res_svc
                node_res_svc.clear_powercom_detached(row)

            # 1.2.22：device_state 翻转事件 + absent∧state=on 冲突
            flip_event = None
            if device_has_state:
                if prev_device_state == "absent" and row_device_state == "ok":
                    flip_event = "power_device_recover"
                elif prev_device_state == "ok" and row_device_state == "absent":
                    flip_event = "power_device_lost"
            conflict = (
                device_has_state
                and row_device_state == "absent"
                and (state_s or "").strip().lower() == "on"
            )

            if changed or flip_event or conflict:
                payload = _change_event_payload(
                    node_id, power_dev, channel, "upsert", flip_event,
                )
                if flip_event:
                    payload["device_state"] = row_device_state
                    if row_error_code:
                        payload["error_code"] = row_error_code
                _merge_change_row(
                    session, now, node_id, power_dev, channel, "upsert", payload,
                )
                if conflict:
                    # 冲突单独落一行，避免与 flip 事件在 1s 窗口内互相覆盖
                    c_payload = _change_event_payload(
                        node_id, power_dev, channel, "upsert", "power_state_conflict",
                    )
                    c_payload["device_state"] = row_device_state
                    c_payload["state"] = state_s
                    if row_error_code:
                        c_payload["error_code"] = row_error_code
                    session.add(
                        _new_change_row(
                            now, node_id, power_dev, channel, "upsert", c_payload,
                        )
                    )

            # 注册状态翻转：disable / restore binding（行不删，slot 不漂移）
            if not register and prev_registered is not False:
                disabled_bindings.extend(
                    _disable_binding_for_channel(session, node_id, power_dev, channel)
                )
                powerres_lease.release_forced_by_node(
                    session, node_id, power_dev, channel
                )
            elif register and not prev_registered:
                restores.append(row)

    removed_keys = []
    if mode_s == "delta":
        # P0-2：delta 不自动清理；删除语义由显式 removed[] 承载（幂等）。
        for rem in removed:
            r_power_dev = rem["power_dev"].strip()
            r_ch = int(rem["channel"])
            r_row = (
                session.query(PowerResInventory)
                .filter_by(node_id=node_id, power_dev=r_power_dev, channel=r_ch)
                .one_or_none()
            )
            if r_row is None:
                continue
            removed_keys.append((r_power_dev, r_ch))
            session.delete(r_row)
            removed_n += 1
    else:
        # full：清理本节点未再上报的 inventory 行（旧行为）
        existing = (
            session.query(PowerResInventory)
            .filter(PowerResInventory.node_id == node_id)
            .all()
        )
        for row in existing:
            if (row.power_dev, row.channel) not in seen:
                session.delete(row)
                removed_n += 1
                _merge_change_row(
                    session, now, node_id, row.power_dev, row.channel, "remove",
                    _change_event_payload(node_id, row.power_dev, row.channel, "remove"),
                )

    # 先对账最终快照，避免同批 delta 改名时按旧键禁用已迁移的绑定。
    session.flush()
    scope = None if mode_s == "full" else {
        (item["power_dev"].strip(), int(item["channel"])) for item in removed
    }
    report = _report()
    for item in restores:
        if item in session and not item.detached_by_node:
            _restore_binding_for_channel(session, node_id, item.power_dev, item.channel, item.endpoint)
    _reconcile_power_bindings(session, node_id, report, scope, "node")
    disabled_bindings.extend(report["details"]["disabled"])
    for dev, ch in removed_keys:
        _merge_change_row(
            session, now, node_id, dev, ch, "remove",
            _change_event_payload(node_id, dev, ch, "remove"),
        )

    # 同一行只创建一次。Session 关闭了 autoflush，重复 get 看不到待插入行。
    if revision or any(v is not None for v in (
        incremental_declared, sync_mode, full_reconcile_sec, sync_heartbeat_s,
    )):
        if cap is None:
            cap = PowerResNodeCap(node_id=node_id, incremental_declared=False)
            session.add(cap)
        if incremental_declared is not None:
            cap.incremental_declared = bool(incremental_declared)
        if revision:
            cap.sync_epoch = epoch
            cap.sync_revision = revision
        cap.updated_at = now
        _set_node_hub_cadence(
            cap, sync_mode=sync_mode, full_reconcile_sec=full_reconcile_sec,
            sync_heartbeat_s=sync_heartbeat_s,
        )
    declared = bool(cap and cap.incremental_declared)
    session.commit()

    prune_change_log(session, node_id, keep=_CHANGE_LOG_KEEP)

    out = {
        "node_id": node_id,
        "upserted": upserted,
        "removed": removed_n,
        "disabled_bindings": disabled_bindings,
        "incremental": True,
        "incremental_declared": declared,
        "rev": _node_latest_rev(session, node_id),
    }
    if mode_s == "full":
        out["inventory"] = list_inventory(session, node_id)
    return out


def _endpoint_key(endpoint: str | None) -> tuple[str, int] | None:
    try:
        host, port = parse_endpoint(endpoint or "")
    except SerialConfigError:
        return None
    return host.casefold(), port


def _report(dry_run=False):
    keys = ("migrated", "disabled", "repaired", "skipped", "pruned")
    return {"dry_run": dry_run, "details": {k: [] for k in keys}}


def _held(session, node_id, dev, ch):
    from app.domain import powerres_lease
    lease = powerres_lease._active_lease(session, node_id, dev, ch)
    return lease is not None and lease.expire_at > utcnow()


def _device_held(session, device_id):
    from app.constants import LeaseState
    return session.query(Lease.lease_id).filter_by(device_id=device_id).filter(
        Lease.state.in_(LeaseState.ACTIVE)).first() is not None


def _protected(session, b):
    return _held(session, b.node_id, b.power_dev, b.channel) or _device_held(session, b.device_id)


def _power_role():
    return func.lower(func.trim(DeviceSerialPort.role)) == "power"


def _virtual_keys(session, node_id):
    return {r.resource_identity["key"].casefold() for r in session.query(DebugResourceBinding)
            .filter_by(node_id=node_id, resource_kind="powercom")}


def _reconcile_power_bindings(session, node_id, report, scope, actor):
    """先按唯一端点迁移，再禁用缺失绑定和修复投影。写入方已持有节点锁。"""
    details = report["details"]
    preview = report["dry_run"]
    migrated = set()
    bindings = session.query(PowerResBinding).filter_by(node_id=node_id).all()
    if not bindings:
        return
    occupied = {(b.power_dev, b.channel) for b in bindings}
    planned = defaultdict(int)
    targets = defaultdict(list)
    sources = defaultdict(list)
    virtual = _virtual_keys(session, node_id)
    current = {}
    for row in session.query(PowerResInventory).filter_by(node_id=node_id):
        current[row.power_dev, row.channel] = row
        key = _endpoint_key(row.endpoint)
        if key:
            targets[key].append(row)

    # Do not infer a rename while the original channel still exists. Require
    # uniqueness on both sides, including disabled history and offline siblings.
    for b in bindings:
        key = _endpoint_key(b.endpoint)
        if key:
            sources[key].append(b)
    for binding in bindings:
        old = binding.power_dev, binding.channel
        key = _endpoint_key(binding.endpoint)
        if old in current or key not in targets:
            continue
        rows, owners = targets[key], sources[key]
        if len(rows) > 1 or len(owners) > 1:
            rows = [r for r in rows if r.channel == binding.channel]
            owners = [b for b in owners if b.channel == binding.channel]
        if len(rows) == 1 and (rows[0].power_dev, rows[0].channel) in occupied:
            details["skipped"].append(dict(_binding_dict(binding), reason="occupied_target"))
            _log.warning("powerres reconcile conflict node=%s old=%s target=%s", node_id, old, rows[0].power_dev)
            continue
        if len(rows) != 1 or len(owners) != 1:
            details["skipped"].append(dict(_binding_dict(binding), reason="ambiguous_endpoint"))
            continue
        row = rows[0]
        if row.power_dev == binding.power_dev and row.channel != binding.channel:
            details["skipped"].append(dict(_binding_dict(binding), reason="channel_changed"))
            continue
        if not row.registered or row.detached_by_node:
            continue
        new = row.power_dev, row.channel
        if f"{row.power_dev}:CH{row.channel}".casefold() in virtual:
            details["skipped"].append(dict(_binding_dict(binding), reason="virtual_owner"))
            continue
        if _protected(session, binding) or _held(session, node_id, *new):
            details["skipped"].append(dict(_binding_dict(binding), reason="leased_migration"))
            continue
        if binding.enabled and current_bindings(session).filter(
                PowerResBinding.device_id == binding.device_id).count() + planned[binding.device_id] >= MAX_POWER_CHANNELS:
            details["skipped"].append(dict(_binding_dict(binding), reason="capacity"))
            continue
        if not preview:
            _lock_power_target(session, binding.device_id)
        slot = dict(device_id=binding.device_id, slot=binding.slot)
        port = session.query(DeviceSerialPort).filter_by(**slot).one_or_none()
        other = session.query(PowerResBinding).filter_by(**slot, enabled=True).filter(
            PowerResBinding.id != binding.id
        ).first()
        if other or (port and (port.role or "").strip().lower() != "power"):
            details["skipped"].append(dict(slot, reason="slot_conflict"))
            _log.warning("powerres reconcile slot conflict node=%s binding=%s", node_id, binding.id)
            continue

        change = dict(_binding_dict(binding), new_power_dev=new[0], new_channel=new[1])
        details["migrated"].append(change)
        migrated.add(binding.id)
        occupied.add(new)
        if preview:
            planned[binding.device_id] += int(binding.enabled)
            continue
        audit.record(session, actor, "powerres_migrate", detail=change)
        binding.power_dev, binding.channel = new
        binding.endpoint = row.endpoint
        binding.com = row.com
        binding.label = f"{row.power_dev} CH{row.channel}"
        binding.updated_at = utcnow()
        port = _upsert_power_port(
            session, **slot, endpoint=row.endpoint, channel=row.channel,
            label=binding.label, com=row.com,
        )
        port.enabled = binding.enabled
        _ensure_default_power_actions(session, port, row.channel)
        record_change_event(session, node_id, *new, "binding", "create")

    # 迁移后再判断缺失。保留 remove 为最终增量事件，禁用原因另记审计。
    for b in bindings:
        if b.id in migrated:
            continue
        key = b.power_dev, b.channel
        row = current.get(key)
        enabled = b.enabled
        if enabled and row is None:
            if scope is not None and key not in scope:
                continue
            if _protected(session, b):
                _log.warning("powerres stale leased node=%s key=%s", node_id, key)
                details["skipped"].append(dict(_binding_dict(b), reason="leased"))
                continue
            enabled = False
            change = dict(_binding_dict(b), enabled=False)
            details["disabled"].append(change)
            if not preview:
                _lock_power_target(session, b.device_id)
                b.enabled = False
                b.updated_at = utcnow()
                audit.record(session, actor, "powerres_disable_stale", detail=change)
                session.flush()
        _repair_projection(session, b, row, enabled, report, actor)


def _repair_projection(session, b, row, enabled, report, actor):
    details = report["details"]
    slot = dict(device_id=b.device_id, slot=b.slot)
    port = session.query(DeviceSerialPort).filter_by(**slot).first()
    if not enabled:
        if not port or not port.enabled or (port.role or "").strip().lower() != "power":
            return
    else:
        endpoint = row.endpoint or b.endpoint
        com = row.com or b.com
        label = b.label or f"{b.power_dev} CH{b.channel}"
        if (port and port.role == "power" and port.enabled and port.transport == "tcp"
                and port.endpoint == b.endpoint == endpoint and port.port_name == b.com == com
                and port.channel == f"ch{b.channel}" and port.label == label
                and port.baudrate == 115200 and port.encoding_default == "hex"
                and {"power_on", "power_off", "power_cycle"}.issubset(
                    a.action_key for a in session.query(SerialAction).filter_by(port_id=port.id))):
            return

    if not report["dry_run"]:
        _lock_power_target(session, b.device_id)
    other = session.query(PowerResBinding).filter_by(**slot, enabled=True).filter(
        PowerResBinding.id != b.id).first()
    if other or (port and (port.role or "").strip().lower() != "power"):
        if enabled:
            details["skipped"].append(dict(slot, reason="slot_conflict"))
        return
    if _protected(session, b):
        details["skipped"].append(dict(slot, reason="leased_port"))
        return
    change = dict(slot, binding_id=b.id, enabled=enabled, node_id=b.node_id)
    details["repaired"].append(change)
    if report["dry_run"]:
        return
    if enabled:
        b.endpoint, b.com = endpoint, com
        b.updated_at = utcnow()
        port = _upsert_power_port(session, **slot, endpoint=endpoint, channel=b.channel,
                                  label=label, com=com)
        _ensure_default_power_actions(session, port, b.channel)
    else:
        port.enabled = False
    session.flush()
    audit.record(session, actor, "powerres_repair_port", detail=change)


def _orphan_ports(session, report, actor):
    owned = session.query(PowerResBinding.id).filter(
        PowerResBinding.device_id == DeviceSerialPort.device_id,
        PowerResBinding.slot == DeviceSerialPort.slot,
    ).exists()
    ports = session.query(DeviceSerialPort).filter_by(enabled=True).filter(_power_role(), ~owned)
    if not report["dry_run"]:
        ports = ports.with_for_update()
    for port in ports.all():
        change = dict(device_id=port.device_id, slot=port.slot, enabled=False)
        if _device_held(session, port.device_id):
            report["details"]["skipped"].append(dict(change, reason="leased_port"))
            continue
        report["details"]["repaired"].append(change)
        if report["dry_run"]:
            continue
        port.enabled = False
        audit.record(session, actor, "powerres_repair_port", detail=change)


def _finish(session, report):
    report.update({key: len(items) for key, items in report["details"].items()})
    if report["dry_run"] is False:
        session.commit()
    return report


def diagnostics(session):
    """Pure snapshot. Do not call list_leases here: it lazily expires leases."""
    from app.domain.comres_prune import node_effectively_online
    from app.models import PowerResLease

    result = {name: [] for name in (
        "orphan_bindings", "orphan_ports", "count_mismatches", "conflicts", "channels",
    )}
    inventory = {(r.node_id, r.power_dev, r.channel): r for r in session.query(PowerResInventory)}
    ports = {(p.device_id, p.slot): p for p in session.query(DeviceSerialPort)}
    manual = {_endpoint_key(p.endpoint) for p in ports.values()
              if p.enabled and p.endpoint and (p.role or "").strip().lower() != "power"}
    leased = {(l.node_id, l.power_dev, l.channel) for l in session.query(PowerResLease).filter(
        PowerResLease.state == "active", PowerResLease.expire_at > utcnow())}
    nodes = {n.node_id: node_effectively_online(n) for n in session.query(WireLogNode)}
    virtual = {(r.node_id, r.resource_identity["key"].casefold()): r.device_id
               for r in session.query(DebugResourceBinding).filter_by(resource_kind="powercom")}
    aliases = defaultdict(list)
    for row in inventory.values():
        if row.com:
            aliases[row.node_id, ownership.port_name(row.com), row.channel].append(row.power_dev)
    physical = {}
    disabled = {}
    owners = {}
    counts = defaultdict(int)
    for b in session.query(PowerResBinding):
        key = b.node_id, b.power_dev, b.channel
        if key not in inventory:
            # COM numbers can be reassigned. Offer candidates only for human review.
            candidates = aliases.get((b.node_id, ownership.port_name(b.com), b.channel), []) if b.com else []
            result["orphan_bindings"].append(dict(_binding_dict(b), leased=key in leased,
                                                  com_candidates=candidates))
            continue
        if not b.enabled:
            disabled[key] = b.device_id
            continue
        physical[key] = b.device_id
        counts[b.device_id] += 1
        slot = b.device_id, b.slot
        port = ports.get(slot)
        if slot in owners or not port or not port.enabled or (
                port.role or "").strip().lower() != "power" or (
                port.channel != f"ch{b.channel}" or _endpoint_key(port.endpoint) !=
                _endpoint_key(inventory[key].endpoint or b.endpoint)):
            result["conflicts"].append(dict(binding_id=b.id, reason="slot_or_projection"))
        owners[slot] = b.id
    for device_id, count in counts.items():
        if count > MAX_POWER_CHANNELS:
            result["conflicts"].append(dict(device_id=device_id, reason="capacity", count=count))
    for slot, port in ports.items():
        if port.enabled and (port.role or "").strip().lower() == "power" and slot not in owners:
            result["orphan_ports"].append(dict(device_id=port.device_id, slot=port.slot, id=port.id))

    expected = defaultdict(lambda: {"channels": 0, "bound": 0})
    for key, row in inventory.items():
        nid, dev, ch = key
        expected[nid]["channels"] += 1
        expected[nid]["bound"] += int(key in physical)
        virtual_id = virtual.get((nid, f"{dev}:CH{ch}".casefold()))
        reasons = []
        if key in physical:
            reasons.append("physical_binding")
        if key in disabled:
            # Lease admission rejects disabled bindings even though they count as zero.
            reasons.append("binding_disabled")
        if virtual_id:
            reasons.append("virtual_binding")
        if key in leased:
            reasons.append("leased")
        if not nodes.get(nid):
            reasons.append("node_offline")
        if row.detached_by_node:
            reasons.append("detached")
        if not _endpoint_key(row.endpoint):
            reasons.append("invalid_endpoint")
        elif _endpoint_key(row.endpoint) in manual:
            reasons.append("manual_serial")
        reason = _channel_disabled_reason(session, row, None)
        if reason:
            reasons.append(reason)
        item = dict(node_id=nid, power_dev=dev, channel=ch, physical_device_id=physical.get(key),
                    virtual_device_id=virtual_id, disabled_device_id=disabled.get(key),
                    unavailable_reasons=reasons)
        result["channels"].append(item)
        if key in physical and (virtual_id or "manual_serial" in reasons):
            result["conflicts"].append(dict(item, reason="multiple_owners"))
    actual = {n["node_id"]: {k: n[k] for k in ("channels", "bound")}
              for n in overview(session)["nodes"]}
    for nid in sorted(set(actual) | set(expected)):
        if actual.get(nid) != expected[nid]:
            result["count_mismatches"].append(dict(node_id=nid, overview=actual.get(nid),
                                                   inventory=expected[nid]))
    result["counts"] = {name: len(items) for name, items in result.items()}
    return result


def _maintenance(fn):
    @wraps(fn)
    def run(session, **kwargs):
        if kwargs.get("dry_run", True):
            return fn(session, **kwargs)
        ownership.lock(session)
        session.flush()
        session.expire_all()
        return fn(session, **kwargs)
    return run


@_rollback_on_error
@_maintenance
def reconcile(session, *, dry_run=True, actor="admin"):
    report = _report(dry_run)
    for nid, in session.query(PowerResBinding.node_id).distinct().order_by(PowerResBinding.node_id).all():
        if not dry_run:
            _lock_sync_cap(session, nid)
        _reconcile_power_bindings(session, nid, report, None, actor)
    _orphan_ports(session, report, actor)
    return _finish(session, report)


@_rollback_on_error
@_maintenance
def prune_stale(session, *, older_than_days=30, dry_run=True, confirm=False, actor="admin"):
    if not dry_run and confirm is not True:
        raise DomainError("POWERRES_BAD_PAYLOAD", "删除前必须 confirm=true")
    if type(older_than_days) is not int or not 0 <= older_than_days <= 365000:
        raise DomainError("POWERRES_BAD_PAYLOAD", "older_than_days 必须是 0..365000 的整数")
    cutoff = utcnow() - timedelta(days=older_than_days)
    report = _report(dry_run)
    b = PowerResBinding
    planned = {}
    candidates = session.query(b).filter(b.enabled.is_(False), b.updated_at < cutoff)
    for nid, in candidates.with_entities(b.node_id).distinct().order_by(b.node_id).all():
        if not dry_run:
            _lock_sync_cap(session, nid)
        rows = candidates.filter_by(node_id=nid).order_by(b.id)
        if not dry_run:
            rows = rows.with_for_update()
        for binding in rows.all():
            key = dict(node_id=nid, power_dev=binding.power_dev, channel=binding.channel)
            if session.query(PowerResInventory).filter_by(**key).first():
                continue
            if _protected(session, binding):
                report["details"]["skipped"].append(dict(key, reason="leased"))
                continue
            if not dry_run:
                _lock_power_target(session, binding.device_id)
            slot = dict(device_id=binding.device_id, slot=binding.slot)
            change = dict(_binding_dict(binding), deleted_port_id=None)
            # 多条历史绑定可能共用一个槽，预览与执行都在最后一条才清端口。
            ids = planned.setdefault((binding.device_id, binding.slot), set())
            ids.add(binding.id)
            if not session.query(b).filter_by(**slot).filter(~b.id.in_(ids)).first():
                port = session.query(DeviceSerialPort).filter_by(**slot, enabled=False).filter(_power_role()).first()
                if port:
                    change["deleted_port_id"] = port.id
                    if not dry_run:
                        session.query(SerialAction).filter_by(port_id=port.id).delete()
                        session.delete(port)
            report["details"]["pruned"].append(change)
            if not dry_run:
                audit.record(session, actor, "powerres_prune_stale", detail=change)
                session.delete(binding)
                session.flush()
    return _finish(session, report)


def _disable_binding_for_channel(
    session: Session, node_id: str, power_dev: str, channel: int
) -> list[dict]:
    """注册 true→false：binding 保留但置 enabled=False，并禁用对应 DeviceSerialPort。"""
    binding = (
        session.query(PowerResBinding)
        .filter_by(node_id=node_id, power_dev=power_dev, channel=channel)
        .one_or_none()
    )
    if binding is None:
        return []
    if bool(binding.enabled):
        binding.enabled = False
        binding.updated_at = utcnow()
    session.flush()
    _disable_power_port(session, binding.device_id, binding.slot, binding.id)
    # 0.54.46（P1-6）：binding disable 不改 inventory 行 → delta 不触发，需显式事件
    record_change_event(
        session, node_id, power_dev, channel, "binding", "disable",
    )
    return [_binding_dict(binding)]


MAX_POWER_CHANNELS = 3


def _lock_power_target(session, device_id):
    from sqlalchemy import update
    if session.get_bind().dialect.name == "sqlite":
        session.execute(update(Device).where(Device.device_id == device_id)
                        .values(device_id=device_id).execution_options(synchronize_session=False))
    else:
        session.query(Device.device_id).filter_by(device_id=device_id).with_for_update().one()


def _restore_binding_for_channel(
    session: Session,
    node_id: str,
    power_dev: str,
    channel: int,
    endpoint: str | None,
) -> None:
    """注册 false→true：binding 命中 → 恢复 + 刷新 endpoint/port（幂等）。

    binding 缺失 → 只写 inventory 等人工 bind；目标 Device 已删 →
    保持 enabled=False + 审计 powerres_restore_target_missing。
    """
    binding = (
        session.query(PowerResBinding)
        .filter_by(node_id=node_id, power_dev=power_dev, channel=channel)
        .one_or_none()
    )
    if binding is None or binding.enabled:
        return
    device = session.get(Device, binding.device_id)
    if device is None:
        binding.enabled = False
        binding.updated_at = utcnow()
        audit.record(
            session,
            actor="node",
            action="powerres_restore_target_missing",
            detail={
                "node_id": node_id,
                "power_dev": power_dev,
                "channel": channel,
                "device_id": binding.device_id,
            },
        )
        session.flush()
        return
    _lock_power_target(session, binding.device_id)
    if (_protected(session, binding)
            or f"{power_dev}:CH{channel}".casefold() in _virtual_keys(session, node_id)):
        return
    others = current_bindings(session).filter(
        PowerResBinding.device_id == binding.device_id, PowerResBinding.id != binding.id,
        PowerResBinding.enabled.is_(True)).all()
    port = session.query(DeviceSerialPort).filter_by(device_id=binding.device_id, slot=binding.slot).first()
    if (len(others) >= MAX_POWER_CHANNELS or any(b.slot == binding.slot for b in others)
            or (port and (port.role or "").strip().lower() != "power")
            or not _vacate_stale(session, binding.device_id, binding.slot)):
        audit.record(session, actor="node", action="powerres_restore_conflict",
                     detail={"device_id": binding.device_id, "slot": binding.slot})
        return
    binding.enabled = True
    if endpoint:
        binding.endpoint = endpoint
    binding.updated_at = utcnow()
    port = _upsert_power_port(
        session,
        device_id=binding.device_id,
        slot=binding.slot,
        endpoint=binding.endpoint,
        channel=channel,
        label=binding.label or f"{power_dev} CH{channel}",
        com=binding.com,
    )
    session.flush()
    _ensure_default_power_actions(session, port, channel)
    # 0.54.46（P1-6）：恢复绑定事件
    record_change_event(
        session, node_id, power_dev, channel, "binding", "restore",
    )


@ownership.serialized
def bind(
    session: Session,
    node_id: str,
    power_dev: str,
    channel: int,
    endpoint: str,
    *,
    device_id: str,
    label: str | None = None,
    com: str | None = None,
    slot: int | None = None,
    note=_NOTE_UNSET,
) -> dict:
    """绑定电源通道到被测设备：写 PowerResBinding + upsert DeviceSerialPort(role=power)。"""
    _require_node(session, node_id)
    device_id = str(device_id or "").strip()
    if not device_id:
        raise DomainError("POWERRES_BAD_PAYLOAD", "device_id 不能为空")
    device = session.get(Device, device_id)
    if device is None:
        raise DomainError("NOT_FOUND", f"device {device_id} not found")
    if device.status in ("retired", "ignored", "pending_removal"):
        raise DomainError("BAD_PARAM", "设备状态不允许绑定电源")

    power_dev = str(power_dev or "").strip()
    if not power_dev:
        raise DomainError("POWERRES_BAD_PAYLOAD", "power_dev 不能为空")
    try:
        channel = int(channel)
    except (TypeError, ValueError) as e:
        raise DomainError("POWERRES_BAD_PAYLOAD", f"非法 channel: {channel!r}") from e

    # 绑定前置：unregistered / hub_absent / hub_offline 拒绝；stale_unknown 允许并回执 state_stale。
    inv_row = (
        session.query(PowerResInventory)
        .filter_by(node_id=node_id, power_dev=power_dev, channel=channel)
        .one_or_none()
    )
    cadence = node_hub_cadence(session, node_id)
    health = channel_health(inv_row, hub_cadence=cadence)
    if health == "unregistered":
        raise DomainError(
            "POWERRES_BIND_UNREGISTERED",
            f"通道 {power_dev} CH{channel} 本机未注册，禁止绑定",
            {
                "node_id": node_id,
                "power_dev": power_dev,
                "channel": channel,
                "disabled_reason": "unregistered",
                "channel_health": health,
            },
        )
    if health == "hub_absent":
        ds = getattr(inv_row, "device_state", None) if inv_row is not None else None
        ec = getattr(inv_row, "error_code", None) if inv_row is not None else None
        err = getattr(inv_row, "error", None) if inv_row is not None else None
        ec_s = ec or "COM_NOT_FOUND"
        err_s = err or "端口不存在"
        raise DomainError(
            "POWERRES_BIND_DEVICE_ABSENT",
            (
                f"通道 {power_dev} CH{channel} 所在设备缺失"
                f"（hub 上报 {ec_s}：{err_s}），请检查 USB 连接后重试"
            ),
            {
                "node_id": node_id,
                "power_dev": power_dev,
                "channel": channel,
                "disabled_reason": "device_absent",
                "channel_health": health,
                "device_state": ds,
                "error_code": ec,
                "error": err,
                "state_age_s": state_age_s(inv_row),
            },
        )
    if health == "hub_offline":
        raise DomainError(
            "POWERRES_BIND_CHANNEL_OFFLINE",
            f"通道 {power_dev} CH{channel} hub 报离线，禁止绑定",
            {
                "node_id": node_id,
                "power_dev": power_dev,
                "channel": channel,
                "disabled_reason": "offline",
                "channel_health": health,
                "device_state": (
                    getattr(inv_row, "device_state", None)
                    if inv_row is not None else None
                ),
                "error_code": (
                    getattr(inv_row, "error_code", None)
                    if inv_row is not None else None
                ),
                "state_age_s": state_age_s(inv_row),
                "last_reported_at": (
                    _utc_iso_z(inv_row.updated_at)
                    if inv_row is not None and inv_row.updated_at
                    else None
                ),
            },
        )

    ep = _validate_endpoint(endpoint)
    label_s = (str(label).strip() if label else "") or f"{power_dev} CH{channel}"
    com_s = (str(com).strip() if com else None) or None

    from app.domain import endpoint_update, powerres_lease
    endpoint_update.require_available(session, node_id)
    _lock_power_target(session, device_id)
    held = powerres_lease._active_lease(session, node_id, power_dev, channel)
    if held and held.expire_at > utcnow() and held.holder.startswith("debug:"):
        raise DomainError("POWERRES_LEASE_HELD", "该通道在调试租约中")
    if f"{power_dev}:CH{channel}".casefold() in _virtual_keys(session, node_id):
        raise DomainError("POWERRES_BIND_OCCUPIED", "通道已分配给虚拟设备")
    occupied = current_bindings(session).filter(
        PowerResBinding.device_id == device_id, PowerResBinding.enabled.is_(True),
        ~((PowerResBinding.node_id == node_id) & (PowerResBinding.power_dev == power_dev)
          & (PowerResBinding.channel == channel)),
    ).all()
    if len(occupied) >= MAX_POWER_CHANNELS:
        raise DomainError("POWERRES_BIND_OCCUPIED", "该设备已绑定三路电源，请先解绑",
                          {"existing": [_binding_dict(b) for b in occupied]})

    existing = (
        session.query(PowerResBinding)
        .filter_by(node_id=node_id, power_dev=power_dev, channel=channel)
        .one_or_none()
    )
    if existing is not None:
        # 复用原 slot；若换了 device 则转到新 device（仍复用 slot 号语义在原 device 上）
        use_slot = existing.slot
        if existing.device_id != device_id:
            _protect_offline_lease(session, existing.device_id)
            # 旧 device 端口禁用，新 device 重新分配/占用同语义
            _disable_power_port(session, existing.device_id, existing.slot, existing.id)
            use_slot = _allocate_slot(session, device_id, prefer=slot, reuse=None)
        elif not existing.enabled:
            use_slot = _allocate_slot(session, device_id, prefer=existing.slot if slot is None else slot, reuse=None)
        target_device_id = device_id
    else:
        use_slot = _allocate_slot(session, device_id, prefer=slot, reuse=None)
        target_device_id = device_id

    note_value = None if note is _NOTE_UNSET else normalize_binding_note(note)

    now = utcnow()
    port = _upsert_power_port(
        session,
        device_id=target_device_id,
        slot=use_slot,
        endpoint=ep,
        channel=channel,
        label=label_s,
        com=com_s,
    )
    _ensure_default_power_actions(session, port, channel)

    if existing is None:
        binding = PowerResBinding(
            node_id=node_id,
            device_id=target_device_id,
            slot=use_slot,
            power_dev=power_dev,
            channel=channel,
            endpoint=ep,
            com=com_s,
            label=label_s,
            note=note_value,
            enabled=True,
            created_at=now,
            updated_at=now,
        )
        session.add(binding)
    else:
        binding = existing
        binding.device_id = target_device_id
        binding.slot = use_slot
        binding.endpoint = ep
        binding.com = com_s
        binding.label = label_s
        if note is not _NOTE_UNSET:
            binding.note = note_value
        binding.enabled = True
        binding.updated_at = now

    # 0.54.46（P1-6）：绑定创建/变更事件（1s 窗口内自动合并）
    record_change_event(session, node_id, power_dev, channel, "binding", "create")
    session.commit()
    age = state_age_s(inv_row)
    return {
        "binding": _binding_dict(binding),
        "port": {
            "device_id": port.device_id,
            "slot": port.slot,
            "role": port.role,
            "endpoint": port.endpoint,
            "channel": port.channel,
            "label": port.label,
            "enabled": bool(port.enabled),
        },
        "channel_health": health,
        "state_stale": health == "stale_unknown",
        "state_age_s": age,
    }


def _protect_offline_lease(session, device_id):
    from app.models import Lease
    from app.constants import LeaseState
    if session.query(Lease).filter_by(device_id=device_id, force_offline=True).filter(
            Lease.state.in_(LeaseState.ACTIVE)).first():
        raise DomainError("DEVICE_BUSY", "离线申请租约期间禁止解绑电源")


@ownership.serialized
def unbind(session: Session, node_id: str, power_dev: str, channel: int) -> dict:
    power_dev = str(power_dev or "").strip()
    try:
        channel = int(channel)
    except (TypeError, ValueError) as e:
        raise DomainError("POWERRES_BAD_PAYLOAD", f"非法 channel: {channel!r}") from e

    binding = (
        session.query(PowerResBinding)
        .filter_by(node_id=node_id, power_dev=power_dev, channel=channel)
        .one_or_none()
    )
    if binding is None:
        raise DomainError(
            "NOT_FOUND",
            f"powerres binding not found: {node_id}/{power_dev}/ch{channel}",
        )

    _protect_offline_lease(session, binding.device_id)
    port = _disable_power_port(session, binding.device_id, binding.slot, binding.id)
    brief = _binding_dict(binding)
    session.delete(binding)
    # 0.54.46（P1-6）：解绑事件
    record_change_event(session, node_id, power_dev, channel, "binding", "delete")
    session.commit()
    return {
        "binding": brief,
        "port": (
            {
                "device_id": port.device_id,
                "slot": port.slot,
                "role": port.role,
                "enabled": bool(port.enabled),
            }
            if port is not None
            else None
        ),
    }


def update_binding_note(
    session: Session,
    note,
    *,
    binding_id: int | None = None,
    node_id: str | None = None,
    power_dev: str | None = None,
    channel: int | None = None,
) -> dict:
    """管理员更新绑定备注。按 binding id，或 node_id + power_dev + channel 定位。"""
    binding = None
    if binding_id is not None and str(binding_id).strip() != "":
        try:
            bid = int(binding_id)
        except (TypeError, ValueError) as e:
            raise DomainError("POWERRES_BAD_PAYLOAD", f"非法 binding id: {binding_id!r}") from e
        binding = session.get(PowerResBinding, bid)
        if binding is None:
            raise DomainError("NOT_FOUND", f"powerres binding not found: id={bid}")
    else:
        node_id = str(node_id or "").strip()
        power_dev = str(power_dev or "").strip()
        if not node_id or not power_dev or channel is None:
            raise DomainError(
                "POWERRES_BAD_PAYLOAD",
                "请提供 binding id，或 node_id + power_dev + channel",
            )
        try:
            channel_i = int(channel)
        except (TypeError, ValueError) as e:
            raise DomainError("POWERRES_BAD_PAYLOAD", f"非法 channel: {channel!r}") from e
        binding = (
            session.query(PowerResBinding)
            .filter_by(node_id=node_id, power_dev=power_dev, channel=channel_i)
            .one_or_none()
        )
        if binding is None:
            raise DomainError(
                "NOT_FOUND",
                f"powerres binding not found: {node_id}/{power_dev}/ch{channel_i}",
            )

    binding.note = normalize_binding_note(note)
    binding.updated_at = utcnow()
    record_change_event(
        session, binding.node_id, binding.power_dev, binding.channel, "binding", "note",
    )
    session.commit()
    return {"binding": _binding_dict(binding)}


def channel_action(
    session: Session,
    node_id: str,
    power_dev: str,
    channel: int,
    action: str,
    *,
    by: str,
    hold_ms: int | None = None,
    force: bool = False,
    reason: str | None = None,
    refresh: bool = False,
) -> dict:
    """PT7a：管理员通道级动作——直接对通道 endpoint 发继电器帧，不经 DeviceSerialPort。

    占用键 ``powerres:{node_id}:{power_dev}:{channel}``，与设备串口 holder 隔离。
    已绑定且 ``enabled=False`` → ``POWER_DISABLED``；未绑定可直接执行。
    0.54.42：已绑定通道要求业务租约（无/他人持有 → 409 POWERRES_LEASE_HELD）；
    ``force=true`` + ``reason`` 必填可抢租并审计 ``powerres_force_action``。
    """
    _require_node(session, node_id)
    power_dev = str(power_dev or "").strip()
    if not power_dev:
        raise DomainError("POWERRES_BAD_PAYLOAD", "power_dev 不能为空")
    try:
        channel = int(channel)
    except (TypeError, ValueError) as e:
        raise DomainError("POWERRES_BAD_PAYLOAD", f"非法 channel: {channel!r}") from e

    from app.domain import powerres_lease
    inv, binding = powerres_lease.locked_channel(session, node_id, power_dev, channel)

    action_key = str(action or "").strip()
    # 0.54.44：前端「刷新状态」= power_query 且 refresh=true → 审计事件独立化
    audit_action = (
        "powerres_state_refresh"
        if (refresh and action_key == "power_query")
        else "powerres_channel_action"
    )
    detail_base = {
        "node_id": node_id,
        "power_dev": power_dev,
        "channel": channel,
        "action": action_key or str(action),
    }
    t0 = time.monotonic()

    def _audit_fail(error_code: str, **extra) -> None:
        d = {
            **detail_base,
            "result": "failed",
            "error_code": error_code,
            "duration_ms": int((time.monotonic() - t0) * 1000),
            **{k: v for k, v in extra.items() if v is not None},
        }
        audit.record(
            session,
            actor=by,
            action=audit_action,
            detail=d,
        )
        session.commit()

    def _reject(code: str, message: str, detail: dict | None = None) -> None:
        _audit_fail(code)
        raise DomainError(code, message, detail or {
            "node_id": node_id, "power_dev": power_dev, "channel": channel,
        })

    if action_key not in CHANNEL_ACTIONS:
        _reject(
            "POWERRES_BAD_ACTION",
            f"非法 action: {action!r}（允许 {', '.join(CHANNEL_ACTIONS)}）",
        )

    if inv is None:
        _reject(
            "POWERRES_UNKNOWN_CHANNEL",
            f"未知通道: {node_id}/{power_dev}/ch{channel}",
        )
    endpoint = (inv.endpoint or "").strip()
    if not endpoint:
        _reject(
            "POWERRES_NO_ENDPOINT",
            f"通道端点缺失: {node_id}/{power_dev}/ch{channel}",
        )

    cadence = node_hub_cadence(session, node_id)
    # 不可用原因细分（unregistered > device_absent > device_missing > hub_offline）；
    # hub_absent 直接拒绝、不 probe；stale_unknown → 端点探测后细分错误码。
    disabled_reason = _channel_disabled_reason(
        session, inv, binding, hub_cadence=cadence,
    )
    if disabled_reason == "unregistered":
        _reject(
            "POWERRES_UNREGISTERED",
            f"通道 {power_dev} CH{channel} 本机未注册（本机使用中），不可远端操作",
            {
                "node_id": node_id,
                "power_dev": power_dev,
                "channel": channel,
                "disabled_reason": "unregistered",
            },
        )
    if disabled_reason == "device_absent":
        ec = getattr(inv, "error_code", None)
        err = getattr(inv, "error", None)
        audit.record(
            session,
            actor=by,
            action=audit_action,
            detail={
                **detail_base,
                "result": "failed",
                "error_code": "POWERRES_CHANNEL_DEVICE_ABSENT",
                "disabled_reason": "device_absent",
                "channel_health": "hub_absent",
                "device_state": getattr(inv, "device_state", None),
                "hub_error_code": ec,
            },
        )
        session.commit()
        raise DomainError(
            "POWERRES_CHANNEL_DEVICE_ABSENT",
            (
                f"通道 {power_dev} CH{channel} 所在设备缺失"
                f"（hub 上报 {ec or 'COM_NOT_FOUND'}：{err or '端口不存在'}），"
                f"请检查 USB 连接后重试"
            ),
            {
                "node_id": node_id,
                "power_dev": power_dev,
                "channel": channel,
                "disabled_reason": "device_absent",
                "channel_health": "hub_absent",
                "device_state": getattr(inv, "device_state", None),
                "error_code": ec,
                "error": err,
            },
        )
    if disabled_reason == "device_missing":
        _reject(
            "POWERRES_BINDING_DEVICE_MISSING",
            f"通道 {power_dev} CH{channel} 绑定的设备 {binding.device_id} 已删除，请重新绑定",
            {
                "node_id": node_id,
                "power_dev": power_dev,
                "channel": channel,
                "disabled_reason": "device_missing",
            },
        )
    health = channel_health(inv, hub_cadence=cadence)
    if health == "hub_offline":
        hub_ec = getattr(inv, "error_code", None)
        offline_msg = (
            f"通道 {power_dev} CH{channel} 离线（state={inv.state!r}"
            + (f", error_code={hub_ec}" if hub_ec else "")
            + "），拒绝电源动作"
        )
        audit.record(
            session,
            actor=by,
            action=audit_action,
            detail={
                **detail_base,
                "result": "failed",
                "error_code": "POWERRES_CHANNEL_OFFLINE",
                "disabled_reason": "offline",
                "channel_health": health,
                "device_state": getattr(inv, "device_state", None),
                "hub_error_code": hub_ec,
            },
        )
        session.commit()
        raise DomainError(
            "POWERRES_CHANNEL_OFFLINE",
            offline_msg,
            {
                "node_id": node_id,
                "power_dev": power_dev,
                "channel": channel,
                "disabled_reason": "offline",
                "channel_health": health,
                "device_state": getattr(inv, "device_state", None),
                "error_code": hub_ec,
                "state_age_s": state_age_s(inv),
            },
        )
    if health == "stale_unknown":
        probed_ok, probed_state, probe_fail_code = _probe_channel_status(
            endpoint, channel, timeout_s=CHANNEL_STATUS_PROBE_TIMEOUT_S,
        )
        if not probed_ok:
            fail_code = probe_fail_code or "POWERRES_CHANNEL_UNREACHABLE"
            if fail_code == "POWERRES_CHANNEL_ENDPOINT_UNREACHABLE":
                fail_msg = (
                    f"通道 {power_dev} CH{channel} 端点不可达（TCP 连接失败）"
                )
            elif fail_code == "POWERRES_CHANNEL_NO_REPLY":
                fail_msg = (
                    f"通道 {power_dev} CH{channel} 端点无回包（已连通）"
                )
            else:
                fail_code = "POWERRES_CHANNEL_UNREACHABLE"
                fail_msg = (
                    f"通道 {power_dev} CH{channel} 端点不可达（hub 未回包）"
                )
            audit.record(
                session,
                actor=by,
                action=audit_action,
                detail={
                    **detail_base,
                    "result": "failed",
                    "error_code": fail_code,
                    "channel_health": health,
                    "state_age_s": state_age_s(inv),
                },
            )
            session.commit()
            raise DomainError(
                fail_code,
                fail_msg,
                {
                    "node_id": node_id,
                    "power_dev": power_dev,
                    "channel": channel,
                    "channel_health": health,
                    "state_age_s": state_age_s(inv),
                },
            )
        if probed_state is not None:
            inv.state = probed_state
        inv.updated_at = utcnow()
        if _channel_failed(inv.state):
            audit.record(
                session,
                actor=by,
                action=audit_action,
                detail={
                    **detail_base,
                    "result": "failed",
                    "error_code": "POWERRES_CHANNEL_OFFLINE",
                    "disabled_reason": "offline",
                    "channel_health": "hub_offline",
                    "probed_state": inv.state,
                },
            )
            session.commit()
            raise DomainError(
                "POWERRES_CHANNEL_OFFLINE",
                f"通道 {power_dev} CH{channel} 离线（state={inv.state!r}），拒绝电源动作",
                {
                    "node_id": node_id,
                    "power_dev": power_dev,
                    "channel": channel,
                    "disabled_reason": "offline",
                    "channel_health": "hub_offline",
                    "state_age_s": state_age_s(inv),
                },
            )

    # 兜底：binding 被人工置 disabled（无上述三种原因）→ 维持原错误码
    if binding is not None and not bool(binding.enabled):
        _reject(
            "POWER_DISABLED",
            f"通道 {power_dev} CH{channel} 已停用，拒绝电源动作",
        )

    # 0.54.42：已绑定通道要求业务租约；无 binding → admin 直操作（保留审计）
    # 0.54.44（P1-6）：power_query 为只读「刷新状态」，豁免租约检查。
    if action_key != "power_query":
        held = powerres_lease._active_lease(session, node_id, power_dev, channel)
        if held and held.expire_at > utcnow() and held.holder.startswith("debug:") and held.holder != by:
            _reject("POWERRES_LEASE_HELD", "电源正由调试租约占用")
    if binding is not None and action_key != "power_query":
        lease = None
        if not force:
            lease = powerres_lease.active_lease_dict(session, node_id, power_dev, channel)
        if force:
            if not (reason and str(reason).strip()):
                _reject("BAD_PARAM", "force=true 时 reason 必填")
            stolen = powerres_lease.force_steal(
                session, node_id, power_dev, channel, by, str(reason).strip(), commit=False,
            )
            audit.record(
                session,
                actor=by,
                action="powerres_force_action",
                detail={
                    **detail_base,
                    "prev_holder": stolen["prev_holder"],
                    "reason": str(reason).strip(),
                },
            )
            # Keep node admission locked through I/O so detach cannot overtake the action.
            session.flush()
        elif lease is None:
            audit.record(
                session,
                actor=by,
                action="powerres_lease_denied",
                detail={
                    **detail_base,
                    "result": "failed",
                    "error_code": "POWERRES_LEASE_HELD",
                    "holder": None,
                    "expire_at": None,
                    "reason": "no_active_lease",
                },
            )
            session.commit()
            raise DomainError(
                "POWERRES_LEASE_HELD",
                f"通道 {power_dev} CH{channel} 尚无租约，请先 acquire",
                {
                    "node_id": node_id,
                    "power_dev": power_dev,
                    "channel": channel,
                    "holder": None,
                    "expire_at": None,
                },
            )
        elif lease.get("holder") != by:
            audit.record(
                session,
                actor=by,
                action="powerres_lease_denied",
                detail={
                    **detail_base,
                    "result": "failed",
                    "error_code": "POWERRES_LEASE_HELD",
                    "holder": lease.get("holder"),
                    "expire_at": lease.get("expire_at"),
                },
            )
            session.commit()
            raise DomainError(
                "POWERRES_LEASE_HELD",
                f"通道 {power_dev} CH{channel} 已被 {lease.get('holder')} 租用",
                {
                    "node_id": node_id,
                    "power_dev": power_dev,
                    "channel": channel,
                    "holder": lease.get("holder"),
                    "expire_at": lease.get("expire_at"),
                },
            )

    # PT8-tres：已注册通道强制用 inventory.restart_hold_ms；手工通道仍用请求 hold
    if inv.restart_hold_ms is not None:
        hold = _clamp_hold_ms(int(inv.restart_hold_ms))
    else:
        hold = _clamp_hold_ms(hold_ms)
    hold_key = f"powerres:{node_id}:{power_dev}:{channel}"
    acquired = False

    try:
        try:
            serial_tcp.acquire_wait(
                hold_key, by, _CHANNEL_HOLD_TTL_SEC, _CHANNEL_HOLD_WAIT_MS,
            )
        except SerialBusy as e:
            holder = (e.detail or {}).get("holder")
            _audit_fail(
                "POWERRES_BUSY",
                hold_ms=hold if action_key == "power_cycle" else None,
            )
            raise DomainError(
                "POWERRES_BUSY",
                f"通道 {power_dev} CH{channel} 正被 {holder} 占用",
                {"holder": holder, **(e.detail or {})},
            ) from e
        acquired = True

        target = ("tcp", endpoint)
        state_out: str | None = None
        exec_detail: dict = {}

        if action_key == "power_cycle":
            # off → hold → on；一次 acquire 覆盖全程（两次 execute_steps + sleep）
            r_off = serial_tcp.execute_steps(
                target,
                [{"data": _relay_frame_hex(channel, 0x00), "encoding": "hex"}],
                default_encoding="hex",
                baudrate=115200,
                hard_timeout_s=_CHANNEL_HARD_TIMEOUT_S,
            )
            if not r_off.ok:
                code = getattr(r_off, "error_code", None) or "SERIAL_WRITE"
                _audit_fail(
                    code,
                    hold_ms=hold,
                    phase="power_off",
                    error=getattr(r_off, "error", None),
                )
                return {
                    **detail_base,
                    "result": "failed",
                    "error_code": code,
                    "error": getattr(r_off, "error", None),
                    "phase": "power_off",
                    "hold_ms": hold,
                    "duration_ms": int((time.monotonic() - t0) * 1000),
                    "state": inv.state,
                }
            time.sleep(hold / 1000.0)
            r_on = serial_tcp.execute_steps(
                target,
                [{"data": _relay_frame_hex(channel, 0x01), "encoding": "hex"}],
                default_encoding="hex",
                baudrate=115200,
                hard_timeout_s=_CHANNEL_HARD_TIMEOUT_S,
            )
            if not r_on.ok:
                code = getattr(r_on, "error_code", None) or "SERIAL_WRITE"
                _audit_fail(
                    code,
                    hold_ms=hold,
                    phase="power_on",
                    error=getattr(r_on, "error", None),
                )
                return {
                    **detail_base,
                    "result": "failed",
                    "error_code": code,
                    "error": getattr(r_on, "error", None),
                    "phase": "power_on",
                    "hold_ms": hold,
                    "duration_ms": int((time.monotonic() - t0) * 1000),
                    "state": inv.state,
                }
            state_out = "on"
            exec_detail["hold_ms"] = hold
        else:
            op = _CHANNEL_OP[action_key]
            steps = [{"data": _relay_frame_hex(channel, op), "encoding": "hex"}]
            if action_key == "power_query":
                # 等应答：任意非空回包；解析 A0|ch|state|sum
                steps[0].update({
                    "expect_mode": "regex",
                    "expect": r".+",
                    "timeout_ms": 800,
                })
            r = serial_tcp.execute_steps(
                target,
                steps,
                default_encoding="hex",
                baudrate=115200,
                hard_timeout_s=_CHANNEL_HARD_TIMEOUT_S,
            )
            if not r.ok:
                code = getattr(r, "error_code", None) or "SERIAL_WRITE"
                _audit_fail(code, error=getattr(r, "error", None))
                return {
                    **detail_base,
                    "result": "failed",
                    "error_code": code,
                    "error": getattr(r, "error", None),
                    "duration_ms": int((time.monotonic() - t0) * 1000),
                    "state": inv.state,
                }
            if action_key == "power_query":
                state_out = _parse_query_state(
                    getattr(r, "response_tail", "") or "",
                    channel,
                ) or inv.state
                exec_detail["response_tail"] = getattr(r, "response_tail", "") or ""
            else:
                state_out = _CHANNEL_STATE_BY_ACTION[action_key]

        # 成功：更新 inventory.state / updated_at
        if state_out is not None:
            inv.state = state_out
        if action_key == "power_query":
            # 0.54.44：TRES 本地 query 成功即视为「查询(observed)」，刷新来源与相对时间
            inv.state_src = "observed"
            inv.state_at = int(time.time())
        inv.updated_at = utcnow()
        duration_ms = int((time.monotonic() - t0) * 1000)
        audit_detail = {
            **detail_base,
            "result": "ok",
            "duration_ms": duration_ms,
            "state": inv.state,
            **exec_detail,
        }
        if action_key == "power_cycle":
            audit_detail["hold_ms"] = hold
        audit.record(
            session,
            actor=by,
            action=audit_action,
            detail=audit_detail,
        )
        session.commit()
        out = {
            **detail_base,
            "result": "ok",
            "state": inv.state,
            "duration_ms": duration_ms,
            "endpoint": endpoint,
        }
        if action_key == "power_cycle":
            out["hold_ms"] = hold
        return out
    finally:
        if acquired:
            serial_tcp.release(hold_key, by)


def _probe_channel_status(
    endpoint: str,
    channel: int,
    *,
    timeout_s: float = CHANNEL_STATUS_PROBE_TIMEOUT_S,
) -> tuple[bool, str | None, str | None]:
    """向 hub 通道端点发 status/query 帧做真实可达校验。

    返回 ``(reachable, probed_state, fail_code)``：
      - 有回包 → ``(True, state|None, None)``（state 解析失败仍算可达）；
      - TCP 连不上 → ``(False, None, POWERRES_CHANNEL_ENDPOINT_UNREACHABLE)``；
      - 连上但无回包 → ``(False, None, POWERRES_CHANNEL_NO_REPLY)``；
      - 其它 → ``(False, None, POWERRES_CHANNEL_UNREACHABLE)``（兜底别名）。
    """
    steps = [{
        "data": _relay_frame_hex(channel, _CHANNEL_OP["power_query"]),
        "encoding": "hex",
        "expect_mode": "regex",
        "expect": r".+",
        "timeout_ms": max(100, int(float(timeout_s) * 1000)),
    }]
    try:
        r = serial_tcp.execute_steps(
            ("tcp", endpoint),
            steps,
            default_encoding="hex",
            baudrate=115200,
            hard_timeout_s=max(0.5, float(timeout_s) + 0.5),
        )
    except Exception:  # noqa: BLE001 — 探测失败一律视为不可达
        return False, None, "POWERRES_CHANNEL_UNREACHABLE"
    if not getattr(r, "ok", False):
        code = getattr(r, "error_code", None) or ""
        if code == "SERIAL_CONNECT":
            return False, None, "POWERRES_CHANNEL_ENDPOINT_UNREACHABLE"
        if code in ("SERIAL_TIMEOUT", "SERIAL_WRITE"):
            return False, None, "POWERRES_CHANNEL_NO_REPLY"
        err = getattr(r, "error", None) or ""
        if "未匹配" in str(err) or "timeout" in str(err).lower():
            return False, None, "POWERRES_CHANNEL_NO_REPLY"
        return False, None, "POWERRES_CHANNEL_UNREACHABLE"
    # ok=True 表示 expect 已匹配（有回包）；state 解析失败仍算可达，保留原 state。
    tail = getattr(r, "response_tail", "") or ""
    return (
        True,
        _parse_query_state(tail, channel) if str(tail).strip() else None,
        None,
    )


def _parse_query_state(response: str, channel: int) -> str | None:
    """从 query 应答解析状态。优先 ASCII hex（如 A00101A2），其次 latin-1 字节流。"""
    if not response:
        return None

    def _from_bytes(raw: bytes) -> str | None:
        if not raw or len(raw) < 4:
            return None
        for i in range(0, len(raw) - 3):
            if raw[i] != 0xA0:
                continue
            if raw[i + 1] != int(channel):
                continue
            st = raw[i + 2]
            chk = (0xA0 + int(channel) + st) & 0xFF
            if raw[i + 3] != chk:
                continue
            if st == 0x01:
                return "on"
            if st == 0x00:
                return "off"
            return f"0x{st:02X}"
        return None

    hx = "".join(c for c in str(response).upper() if c in "0123456789ABCDEF")
    if len(hx) >= 8:
        try:
            got = _from_bytes(bytes.fromhex(hx[: len(hx) - (len(hx) % 2)]))
            if got:
                return got
        except ValueError:
            pass
    try:
        got = _from_bytes(str(response).encode("latin-1", errors="ignore"))
        if got:
            return got
    except Exception:
        pass
    return None


# ---- internals -------------------------------------------------------------

def _require_node(session: Session, node_id: str) -> WireLogNode:
    node = session.get(WireLogNode, node_id)
    if node is None:
        raise DomainError("NOT_FOUND", f"node {node_id} not found")
    return node


def _validate_endpoint(endpoint: str) -> str:
    ep = (str(endpoint or "").strip())
    if not ep:
        raise DomainError("POWERRES_BAD_ENDPOINT", "endpoint 为空")
    try:
        parse_endpoint(ep)
    except SerialConfigError as e:
        raise DomainError("POWERRES_BAD_ENDPOINT", e.message) from e
    return ep


def _vacate_stale(session, device_id, slot):
    # Partial unique index covers ALL enabled records, including orphans.
    owner = session.query(PowerResBinding).filter_by(
        device_id=device_id, slot=slot, enabled=True).first()
    if owner is None:
        return True
    if _protected(session, owner) or current_bindings(session).filter(
            PowerResBinding.id == owner.id).first():
        return False
    owner.enabled = False
    owner.updated_at = utcnow()
    audit.record(session, "system", "powerres_disable_stale", detail=_binding_dict(owner))
    session.flush()
    return True


def _allocate_slot(
    session: Session,
    device_id: str,
    *,
    prefer: int | None,
    reuse: int | None,
) -> int:
    if reuse is not None:
        return int(reuse)

    ports = {
        p.slot: p
        for p in session.query(DeviceSerialPort)
        .filter(DeviceSerialPort.device_id == device_id)
        .all()
    }

    candidates: list[int] = []
    if prefer is not None:
        try:
            pref = int(prefer)
        except (TypeError, ValueError) as e:
            raise DomainError("POWERRES_BAD_PAYLOAD", f"非法 slot: {prefer!r}") from e
        if pref < SLOT_MIN or pref > SLOT_MAX:
            raise DomainError(
                "POWERRES_BAD_PAYLOAD",
                f"slot 越界: {pref}（允许 {SLOT_MIN}..{SLOT_MAX}）",
            )
        candidates.append(pref)
    candidates.extend(s for s in range(SLOT_MIN, SLOT_MAX + 1) if s not in candidates)

    reserved = {b.slot for b in current_bindings(session).filter(PowerResBinding.device_id == device_id)}
    for s in candidates:
        if s in reserved:
            continue
        existing = ports.get(s)
        if existing is None:
            if _vacate_stale(session, device_id, s):
                return s
            continue
        # 已属于别的 role → 跳过，不覆盖
        if (existing.role or "").strip().lower() != "power":
            continue
        if _vacate_stale(session, device_id, s):
            return s

    raise DomainError(
        "POWERRES_NO_SLOT",
        f"被测设备最多 {SLOT_MAX} 个电源口（slot {SLOT_MIN}..{SLOT_MAX}）；"
        "32 通道插线板不能全部绑定到同一台被测设备，请分摊到多台设备",
    )


def _upsert_power_port(
    session: Session,
    *,
    device_id: str,
    slot: int,
    endpoint: str,
    channel: int,
    label: str,
    com: str | None,
) -> DeviceSerialPort:
    port = (
        session.query(DeviceSerialPort)
        .filter(
            DeviceSerialPort.device_id == device_id,
            DeviceSerialPort.slot == slot,
        )
        .first()
    )
    if port is None:
        port = DeviceSerialPort(
            device_id=device_id,
            slot=slot,
            created_at=utcnow(),
        )
        session.add(port)
    elif (port.role or "").strip().lower() not in ("power", ""):
        # 防御：分配逻辑应已跳过，这里再挡一次
        raise DomainError(
            "POWERRES_SLOT_CONFLICT",
            f"slot {slot} 已属于 role={port.role}，不能覆盖",
        )

    # A recycled slot must never replay the old relay channel's command.
    if port.id and port.channel != f"ch{channel}":
        for action in session.query(SerialAction).filter_by(port_id=port.id):
            if action.action_key in ("power_off", "power_on"):
                op = int(action.action_key == "power_on")
                action.steps = [{"data": _relay_frame_hex(channel, op), "encoding": "hex"}]
            elif action.action_key == "power_cycle":
                action.steps = None
            else:
                action.enabled = False
    port.role = "power"
    port.label = label
    port.transport = "tcp"
    port.endpoint = endpoint
    port.port_name = com
    port.channel = f"ch{channel}"
    port.baudrate = 115200
    port.encoding_default = "hex"
    port.enabled = True
    session.flush()
    return port


def _disable_power_port(
    session: Session, device_id: str, slot: int, binding_id: int | None = None
) -> DeviceSerialPort | None:
    if binding_id is not None and session.query(PowerResBinding).filter_by(
        device_id=device_id, slot=slot, enabled=True
    ).filter(PowerResBinding.id != binding_id).first():
        return None
    port = (
        session.query(DeviceSerialPort)
        .filter(
            DeviceSerialPort.device_id == device_id,
            DeviceSerialPort.slot == slot,
        )
        .first()
    )
    if port is not None and (port.role or "").strip().lower() == "power":
        port.enabled = False
        session.flush()
    return port


def _ensure_default_power_actions(
    session: Session, port: DeviceSerialPort, channel: int
) -> None:
    """若尚无 power_on/off，按继电器 A0|ch|op|sum 帧补默认动作。

    steps 写规范：``{"data": "<hex>", "encoding": "hex"}``。
    ``power_cycle`` 不落库 steps——执行层按 power_off → hold → power_on 组合。
    """
    existing = {
        a.action_key
        for a in session.query(SerialAction).filter(SerialAction.port_id == port.id).all()
    }
    defaults = (
        ("power_on", 0x01),
        ("power_off", 0x00),
    )
    for key, op in defaults:
        if key in existing:
            continue
        hx = _relay_frame_hex(channel, op)
        session.add(SerialAction(
            port_id=port.id,
            action_key=key,
            display_name=key,
            kind="power",
            steps=[{"data": hx, "encoding": "hex"}],
            inter_step_ms=0,
            enabled=True,
            sort=0,
        ))
    # composed power_cycle：空 steps，执行时 off→hold→on；有则跳过
    if "power_cycle" not in existing:
        session.add(SerialAction(
            port_id=port.id,
            action_key="power_cycle",
            display_name="power_cycle",
            kind="power",
            steps=[],
            inter_step_ms=0,
            enabled=True,
            sort=0,
        ))
    session.flush()


def _relay_frame_hex(channel: int, op: int) -> str:
    start = 0xA0
    chk = (start + int(channel) + int(op)) & 0xFF
    return f"{start:02X}{int(channel):02X}{int(op):02X}{chk:02X}"


def _binding_dict(b: PowerResBinding) -> dict:
    d = {
        "id": b.id,
        "node_id": b.node_id,
        "device_id": b.device_id,
        "slot": b.slot,
        "power_dev": b.power_dev,
        "channel": b.channel,
        "endpoint": b.endpoint,
        "com": b.com,
        "label": b.label,
        "note": b.note,
        "enabled": bool(b.enabled),
        "created_at": b.created_at.isoformat() if b.created_at else None,
        "updated_at": b.updated_at.isoformat() if b.updated_at else None,
    }
    bind_session = Session.object_session(b)
    if bind_session is not None:
        d.update(_inventory_meta(bind_session, b.node_id, b.power_dev))
    return d
