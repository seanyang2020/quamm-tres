"""设备层串口能力（领域层）。

职责边界：
- 这里管**定义**（设备↔端口↔动作）、**执行**（调 app.serial_tcp）、**状态与审计**；
- 权限（谁能调）由 API/MCP 层按租约与 admin 判定，本层只收 `by` 与 `lease_id` 用于留痕；
- 不假设 tres-logs 的实现在哪，只要求它把每路串口映射成 tcp://host:port。
"""
from __future__ import annotations

import time
from typing import Any

from sqlalchemy.orm import Session

from app import serial_tcp
from app.domain import serial_ownership
from app.domain import audit
from app.domain.catalog import DomainError
from app.models import (
    Device,
    DeviceSerialPort,
    PowerResBinding,
    SerialAction,
    SerialLogCursor,
    SerialState,
)
from app.utils import utcnow

VALID_ROLES = ("log", "power", "mode", "spare")
VALID_TRANSPORTS = ("tcp", "local")
POWER_KEYS = ("power_on", "power_off", "power_cycle")
MODE_KEYS = ("mode_normal", "mode_fastboot", "mode_edl")
POWER_CYCLE_HOLD_MS = 1200   # 断电保持；电源板电容释放一般 1~3s，必要时调
HOLD_MS_MIN = 500
HOLD_MS_MAX = 30000
DEFAULT_TTL_SEC = 120.0
DEFAULT_HARD_TIMEOUT_S = 5.0
DEFAULT_HOLD_WAIT_MS = 2000  # 共享串口：被占时最多等这么久（等持有方 release）
HEALTH_FAIL_SUSPECT = 3      # 连续失败几次后标 suspect（不再无脑重试）

_POWER_STATE_BY_KEY = {"power_on": "on", "power_off": "off", "power_cycle": "on"}
_MODE_STATE_BY_KEY = {
    "mode_normal": "normal",
    "mode_fastboot": "fastboot",
    "mode_edl": "edl",
}


# ---------------------------------------------------------------- 基础

def _device(session: Session, device_id: str) -> Device:
    d = session.get(Device, device_id)
    if d is None:
        raise DomainError("NOT_FOUND", f"device {device_id} not found")
    return d


def _port_target(port: DeviceSerialPort) -> tuple[str, str]:
    """port -> (transport, 目标)。tcp 用 endpoint，local 用 port_name。"""
    if port.transport == "local":
        if not port.port_name:
            raise DomainError("SERIAL_CONFIG", f"串口 {port.slot} 缺 port_name")
        return ("local", port.port_name)
    if not port.endpoint:
        raise DomainError(
            "SERIAL_CONFIG",
            f"串口 {port.slot} 没有 endpoint（tres-logs 侧的 tcp://host:port）",
        )
    return ("tcp", port.endpoint)


def _hold_key(port: DeviceSerialPort) -> str:
    """占用键用物理通道而不是设备槽位：两台设备误配同一端点时也能防串台。"""
    if port.transport == "local":
        return f"local:{port.port_name or ('slot%s' % port.slot)}"
    ep = serial_tcp.canonical_endpoint(port.endpoint)
    return f"tcp:{ep or ('slot%s' % port.slot)}"


def _port_dict(port: DeviceSerialPort, actions: list[SerialAction] | None = None) -> dict:
    return {
        "slot": port.slot,
        "role": port.role,
        "label": port.label,
        "transport": port.transport,
        "endpoint": port.endpoint,
        "port_name": port.port_name,
        "channel": port.channel,
        "baudrate": port.baudrate,
        "databits": port.databits,
        "stopbits": port.stopbits,
        "parity": port.parity,
        "encoding_default": port.encoding_default,
        "enabled": bool(port.enabled),
        "health": {
            "state": port.health_state or "unknown",
            "fail_count": int(port.health_fail_count or 0),
            "checked_at": port.health_checked_at.isoformat() if port.health_checked_at else None,
            "error": port.health_error,
        },
        "actions": [
            {
                "action_key": a.action_key,
                "display_name": a.display_name,
                "kind": a.kind,
                "steps": a.steps or [],
                "inter_step_ms": a.inter_step_ms,
                "enabled": bool(a.enabled),
                "sort": a.sort,
            }
            for a in (actions or [])
            if a.enabled
        ],
    }


def list_ports(session: Session, device_id: str) -> list[dict]:
    _device(session, device_id)
    ports = (
        session.query(DeviceSerialPort)
        .filter(DeviceSerialPort.device_id == device_id)
        .order_by(DeviceSerialPort.slot)
        .all()
    )
    acts = {
        p.id: session.query(SerialAction)
        .filter(SerialAction.port_id == p.id)
        .order_by(SerialAction.sort, SerialAction.id)
        .all()
        for p in ports
    }
    return [_port_dict(p, acts.get(p.id)) for p in ports]


# ---------------------------------------------------------------- 配置（admin）

@serial_ownership.serialized
def upsert_ports(
    session: Session,
    device_id: str,
    ports: list[dict],
    *,
    actor: str,
    replace: bool = False,
) -> dict:
    """按 slot 合并（默认）或全量替换端口与动作。

    传 replace=True 时，未出现在 ports 里的 slot 会被删除（连同其动作）。
    """
    _device(session, device_id)
    if not isinstance(ports, list):
        raise DomainError("SERIAL_CONFIG", "ports 必须是数组")
    seen: set[int] = set()
    for raw in ports:
        if not isinstance(raw, dict):
            raise DomainError("SERIAL_CONFIG", "ports 里每一项都必须是对象")
        try:
            slot = int(raw.get("slot"))
        except (TypeError, ValueError):
            raise DomainError("SERIAL_CONFIG", "每个端口必须有整数 slot")
        if slot < 1 or slot > 16:
            raise DomainError("SERIAL_CONFIG", f"slot 越界: {slot}（1..16）")
        role = str(raw.get("role") or "spare")
        if role not in VALID_ROLES:
            raise DomainError("SERIAL_CONFIG", f"role 非法: {role}（{'/'.join(VALID_ROLES)}）")
        transport = str(raw.get("transport") or "tcp")
        if transport not in VALID_TRANSPORTS:
            raise DomainError("SERIAL_CONFIG", f"transport 非法: {transport}")
        endpoint = (str(raw.get("endpoint") or "").strip() or None)
        port_name = (str(raw.get("port_name") or "").strip() or None)
        if transport == "tcp":
            if not endpoint:
                raise DomainError("SERIAL_CONFIG", f"slot {slot} 是 tcp，必须给 endpoint")
            try:
                host, number = serial_tcp.parse_endpoint(endpoint)
                endpoint = f"tcp://{host}:{number}"
            except serial_tcp.SerialConfigError as e:
                raise DomainError("SERIAL_CONFIG", e.message) from e
        elif not port_name:
            raise DomainError("SERIAL_CONFIG", f"slot {slot} 是 local，必须给 port_name")
        if slot in seen:
            raise DomainError("SERIAL_CONFIG", f"slot 重复: {slot}")
        seen.add(slot)

        port = (
            session.query(DeviceSerialPort)
            .filter(
                DeviceSerialPort.device_id == device_id,
                DeviceSerialPort.slot == slot,
            )
            .first()
        )
        if port is None:
            port = DeviceSerialPort(device_id=device_id, slot=slot, created_at=utcnow())
            session.add(port)
        port.wirelog_binding_id = None
        if port.health_state == "conflict":
            port.health_state, port.health_error = "unknown", None
        port.role = role
        port.label = (str(raw.get("label") or "").strip() or None)
        port.transport = transport
        port.endpoint = endpoint
        port.port_name = port_name
        port.channel = (str(raw.get("channel") or "").strip() or None)
        port.baudrate = int(raw.get("baudrate") or 115200)
        port.databits = int(raw.get("databits") or 8)
        port.stopbits = int(raw.get("stopbits") or 1)
        port.parity = str(raw.get("parity") or "N")[:1].upper()
        enc = str(raw.get("encoding_default") or "hex").lower()
        port.encoding_default = enc if enc in ("hex", "text") else "hex"
        port.enabled = bool(raw.get("enabled", True))
        session.flush()

        acts = raw.get("actions")
        if acts is not None:
            if not isinstance(acts, list):
                raise DomainError("SERIAL_CONFIG", f"slot {slot} 的 actions 必须是数组")
            for a in acts:
                _upsert_action(session, port, a)
            keep = {str(a.get("action_key")) for a in acts if isinstance(a, dict)}
            for old in session.query(SerialAction).filter(SerialAction.port_id == port.id).all():
                if old.action_key not in keep:
                    session.delete(old)

    if replace:
        for old in (
            session.query(DeviceSerialPort)
            .filter(DeviceSerialPort.device_id == device_id)
            .all()
        ):
            if old.slot not in seen:
                session.query(SerialAction).filter(SerialAction.port_id == old.id).delete()
                session.delete(old)

    audit.record(
        session,
        actor=actor,
        action="serial_config",
        device_id=device_id,
        detail={"slots": sorted(seen), "replace": replace},
    )
    session.commit()
    return {"device_id": device_id, "ports": list_ports(session, device_id)}


def _upsert_action(session: Session, port: DeviceSerialPort, raw: dict) -> None:
    key = str(raw.get("action_key") or "").strip()
    if not key:
        raise DomainError("SERIAL_CONFIG", f"slot {port.slot} 有动作缺 action_key")
    kind = str(raw.get("kind") or "").strip()
    if not kind:
        kind = "power" if key.startswith("power_") else ("mode" if key.startswith("mode_") else "custom")
    if kind not in ("power", "mode", "custom"):
        raise DomainError("SERIAL_CONFIG", f"动作 {key} 的 kind 非法: {kind}")
    raw_steps = raw.get("steps")
    if key == "power_cycle" and not raw_steps:
        # power_cycle 允许留空：执行时按 power_off -> 保持 -> power_on 组合跑
        steps = []
    else:
        try:
            steps = serial_tcp.normalize_steps(raw_steps)
        except serial_tcp.SerialError as e:
            raise DomainError("SERIAL_CONFIG", f"动作 {key}: {e.message}") from e

    act = (
        session.query(SerialAction)
        .filter(SerialAction.port_id == port.id, SerialAction.action_key == key)
        .first()
    )
    if act is None:
        act = SerialAction(port_id=port.id, action_key=key)
        session.add(act)
    act.display_name = (str(raw.get("display_name") or "").strip() or None)
    act.kind = kind
    act.steps = steps
    act.inter_step_ms = max(0, int(raw.get("inter_step_ms") or 0))
    act.enabled = bool(raw.get("enabled", True))
    act.sort = int(raw.get("sort") or 0)


@serial_ownership.serialized
def delete_port(session: Session, device_id: str, slot: int, *, actor: str) -> dict:
    _device(session, device_id)
    port = (
        session.query(DeviceSerialPort)
        .filter(DeviceSerialPort.device_id == device_id, DeviceSerialPort.slot == slot)
        .first()
    )
    if port is None:
        raise DomainError("NOT_FOUND", f"{device_id} 没有串口 slot {slot}")
    session.query(SerialAction).filter(SerialAction.port_id == port.id).delete()
    session.delete(port)
    audit.record(
        session, actor=actor, action="serial_config", device_id=device_id,
        detail={"deleted_slot": slot},
    )
    session.commit()
    return {"device_id": device_id, "deleted_slot": slot}


# ---------------------------------------------------------------- 能力声明

def _state_dict(state: SerialState | None) -> dict:
    if state is None:
        return {
            "power_state": "unknown",
            "mode_state": "unknown",
            "last_action": None,
            "last_result": None,
            "last_by": None,
            "last_at": None,
        }
    return {
        "power_state": state.power_state,
        "mode_state": state.mode_state,
        "last_action": state.last_action,
        "last_result": state.last_result,
        "last_by": state.last_by,
        "last_at": state.last_at.isoformat() if state.last_at else None,
    }


def _dict_hold_key(port: dict) -> str:
    """dict 版占用键（与 _hold_key 同口径）。"""
    if port.get("transport") == "local":
        return f"local:{port.get('port_name') or ('slot%s' % port.get('slot'))}"
    ep = serial_tcp.canonical_endpoint(port.get("endpoint"))
    return f"tcp:{ep or ('slot%s' % port.get('slot'))}"


def _shared_map(session: Session, device_id: str) -> dict[str, list[dict]]:
    """一个物理串口被哪些设备共用（一路电源/串口挂多台设备）。

    用户口径：一个串口可以给多台设备供电，所以共用是正常配置，
    但控制完必须释放，否则后一台拿不到。这里只做「告知」，互斥由占用表保证。
    """
    rows = (
        session.query(DeviceSerialPort)
        .filter(DeviceSerialPort.enabled.is_(True))
        .all()
    )
    out: dict[str, list[dict]] = {}
    for p in rows:
        out.setdefault(_hold_key(p), []).append(
            {
                "device_id": p.device_id,
                "slot": p.slot,
                "role": p.role,
                "label": p.label,
                "self": p.device_id == device_id,
            }
        )
    return {k: v for k, v in out.items() if len(v) > 1}


def caps(session: Session, device_id: str) -> dict:
    """能力声明：AI/skill 拿到这份就知道"能不能断电、怎么发、现在谁占着"。"""
    ports = list_ports(session, device_id)
    state = session.get(SerialState, device_id)

    log_port = next((p for p in ports if p["role"] == "log" and p["enabled"]), None)
    from app.domain import serial_link
    rows = serial_link.links(session, device_id)
    if rows or serial_link.serial_required(session.get(Device, device_id)):
        active = next((b for b, n in rows if serial_link.binding_link_ok(b, n)), None)
        log_port = {"slot": active.slot, "endpoint": active.endpoint} if active else None
    power_ports = [p for p in ports if p["role"] == "power" and p["enabled"]]
    mode_ports = [p for p in ports if p["role"] == "mode" and p["enabled"]]

    power_keys: list[str] = []
    mode_keys: list[str] = []
    for p in power_ports:
        for a in p["actions"]:
            if a["action_key"] in POWER_KEYS or a["kind"] == "power":
                if a["action_key"] not in power_keys:
                    power_keys.append(a["action_key"])
    for p in mode_ports:
        for a in p["actions"]:
            if a["action_key"] in MODE_KEYS or a["kind"] == "mode":
                if a["action_key"] not in mode_keys:
                    mode_keys.append(a["action_key"])

    # 共享串口：同一物理口被多台设备声明时，告诉 AI 动了会连带谁
    shared = _shared_map(session, device_id)
    for p in ports:
        key = _dict_hold_key(p)
        peers = [x for x in shared.get(key, []) if not x["self"]]
        p["shared"] = bool(peers)
        p["shared_with"] = [
            {"device_id": x["device_id"], "slot": x["slot"], "label": x["label"]}
            for x in peers
        ]

    busy = None
    for p in ports:
        key = _dict_hold_key(p)
        h = serial_tcp.holder_of(key)
        if h:
            busy = {"slot": p["slot"], "role": p["role"], "shared": p["shared"], **h}
            break

    degraded = [
        {
            "slot": p["slot"],
            "role": p["role"],
            "state": p["health"]["state"],
            "fail_count": p["health"]["fail_count"],
            "error": p["health"]["error"],
            "checked_at": p["health"]["checked_at"],
        }
        for p in ports
        if p["health"]["state"] in ("fail", "suspect")
    ]

    result = {
        "device_id": device_id,
        "ports": ports,
        "log": (
            {
                "available": True,
                "slot": log_port["slot"],
                "channel": log_port.get("channel"),
                "endpoint": log_port.get("endpoint"),
                "note": "log 串口由 tres-logs 独占采集，TRES 只读其接口/文件，不双开",
            }
            if log_port
            else {"available": False}
        ),
        "power": {"available": bool(power_keys), "actions": power_keys},
        "mode": {"available": bool(mode_keys), "actions": mode_keys},
        "state": _state_dict(state),
        "busy": busy,
        "power_cycle_hold_ms": POWER_CYCLE_HOLD_MS,
        # 有配置就算「有」，但可能当前不通：healthy=false + degraded 给出原因，
        # 由 AI 决定是重试、probe 还是放弃——不把救命手段（断电重启）直接藏掉。
        "healthy": not degraded,
        "degraded": degraded,
        "shared_endpoints": {
            k: [
                {"device_id": x["device_id"], "slot": x["slot"], "role": x["role"]}
                for x in v
            ]
            for k, v in shared.items()
        },
    }

    # Phase 1：统一能力发现增强（失败不阻断旧 caps）
    try:
        from app.domain import capabilities as cap_svc

        if cap_svc.is_enabled(session):
            snap = cap_svc.build_snapshot(session, device_id)
            ctx = cap_svc._load_context(session, [device_id])
            result["capability_revision"] = snap["revision"]
            result["observed_channels"] = [
                cap_svc._observed_channel_dict(b, ctx["nodes"].get(b.node_id))
                for b in ctx["bindings"].get(device_id, [])
            ]
            result["serial_capabilities"] = [
                i for i in snap["items"] if i.get("kind") in cap_svc.SERIAL_KINDS
            ]
            result["ports"] = [
                cap_svc.enrich_declared_port(
                    p,
                    items=snap["items"],
                    bindings=ctx["bindings"].get(device_id, []),
                    nodes=ctx["nodes"],
                    shared_keys=ctx["shared_keys"],
                )
                for p in result["ports"]
            ]
    except Exception:  # noqa: BLE001 - 附加字段，不阻断旧契约
        pass
    return result


def serial_summary(session: Session, device_id: str) -> dict:
    """给 res_device_info / res_list_devices 用的轻量摘要（不含 steps）。"""
    try:
        c = caps(session, device_id)
    except DomainError:
        return {"available": False}
    return {
        "available": bool(c["ports"]),
        "log": c["log"],
        "power": c["power"],
        "mode": c["mode"],
        "state": c["state"],
        "busy": c["busy"],
        "healthy": c.get("healthy", True),
        "degraded": c.get("degraded", []),
        "shared": bool(c.get("shared_endpoints")),
    }


# ---------------------------------------------------------------- 执行

def _find_action(
    session: Session, device_id: str, action_key: str, slot: int | None = None
) -> tuple[DeviceSerialPort, SerialAction]:
    expect_role = (
        "power" if action_key.startswith("power_")
        else ("mode" if action_key.startswith("mode_") else None)
    )
    ports = (
        session.query(DeviceSerialPort)
        .filter(DeviceSerialPort.device_id == device_id, DeviceSerialPort.enabled.is_(True))
        .order_by(DeviceSerialPort.slot)
        .all()
    )
    if slot is not None:
        ports = [p for p in ports if p.slot == slot]
    elif expect_role == "power":
        power = [p for p in ports if p.role == "power"]
        from app.domain.powerres import current_bindings
        if len(power) > 1 or current_bindings(session).filter(PowerResBinding.device_id == device_id).count() > 1:
            raise DomainError("POWER_SLOT_REQUIRED", "多路电源请指定 slot",
                              {"ports": [{"slot": p.slot, "label": p.label} for p in power]})
    if not ports:
        raise DomainError(
            "SERIAL_NOT_CONFIGURED",
            f"{device_id} 还没配串口（先在设备编辑里添加串口与动作）",
        )
    for p in ports:
        if expect_role and p.role != expect_role:
            continue
        act = (
            session.query(SerialAction)
            .filter(
                SerialAction.port_id == p.id,
                SerialAction.action_key == action_key,
                SerialAction.enabled.is_(True),
            )
            .first()
        )
        if act is not None:
            return p, act
    # power_cycle 允许由 power_off + power_on 组合推出
    if action_key == "power_cycle":
        p = next((x for x in ports if x.role == "power"), None)
        if p is not None:
            return p, SerialAction(port_id=p.id, action_key="power_cycle", steps=None)
    raise DomainError(
        "SERIAL_ACTION_NOT_FOUND",
        f"{device_id} 没有定义动作 {action_key}",
        {"available_actions": sorted(_all_action_keys(session, device_id))},
    )


def _all_action_keys(session: Session, device_id: str) -> set[str]:
    ports = session.query(DeviceSerialPort).filter(DeviceSerialPort.device_id == device_id).all()
    if not ports:
        return set()
    rows = (
        session.query(SerialAction)
        .filter(SerialAction.port_id.in_([p.id for p in ports]), SerialAction.enabled.is_(True))
        .all()
    )
    return {r.action_key for r in rows}


def _write_state(
    session: Session,
    device_id: str,
    action_key: str,
    result: str,
    by: str,
) -> None:
    st = session.get(SerialState, device_id)
    if st is None:
        st = SerialState(device_id=device_id)
        session.add(st)
    if result == "ok":
        if action_key in _POWER_STATE_BY_KEY:
            st.power_state = _POWER_STATE_BY_KEY[action_key]
        if action_key in _MODE_STATE_BY_KEY:
            st.mode_state = _MODE_STATE_BY_KEY[action_key]
    elif action_key in _POWER_STATE_BY_KEY:
        st.power_state = "unknown"
    st.last_action = action_key
    st.last_result = result
    st.last_by = by
    st.last_at = utcnow()


def _exec_steps(
    port: DeviceSerialPort,
    steps,
    *,
    hard_timeout_s: float = DEFAULT_HARD_TIMEOUT_S,
) -> serial_tcp.ActionResult:
    return serial_tcp.execute_steps(
        _port_target(port),
        steps,
        default_encoding=port.encoding_default or "hex",
        baudrate=port.baudrate or 115200,
        hard_timeout_s=hard_timeout_s,
    )


def _clamp_hold_ms(hold_ms: int | None) -> int:
    """hold_ms 缺省用 POWER_CYCLE_HOLD_MS；显式传入则夹紧到 [HOLD_MS_MIN, HOLD_MS_MAX]。"""
    if hold_ms is None:
        return POWER_CYCLE_HOLD_MS
    return max(HOLD_MS_MIN, min(HOLD_MS_MAX, int(hold_ms)))


def _reject_power_guard(
    session: Session,
    device_id: str,
    action_key: str,
    port: DeviceSerialPort,
    *,
    by: str,
    lease_id: str | None,
    code: str,
    message: str,
    detail: dict | None = None,
) -> None:
    """校验失败：写一条 result=rejected 审计后抛 DomainError（HTTP 侧映为 400）。"""
    result = {
        "device_id": device_id,
        "action_key": action_key,
        "result": "rejected",
        "error": message,
        "error_code": code,
        "duration_ms": 0,
    }
    if detail:
        result["detail"] = detail
    _audit(session, device_id, action_key, port, lease_id, by, result)
    session.commit()
    raise DomainError(code, message, detail or {"action_key": action_key})


def _guard_power_action(
    session: Session,
    device_id: str,
    action_key: str,
    port: DeviceSerialPort,
    *,
    by: str,
    lease_id: str | None,
    confirm: bool,
) -> None:
    """power_on/off/cycle：confirm（off/cycle）→ binding.enabled。顺序在 acquire 之前。"""
    if action_key not in POWER_KEYS:
        return
    if action_key in ("power_off", "power_cycle") and not confirm:
        _reject_power_guard(
            session,
            device_id,
            action_key,
            port,
            by=by,
            lease_id=lease_id,
            code="CONFIRM_REQUIRED",
            message=f"{action_key} 需要 confirm=true 二次确认",
            detail={"action_key": action_key},
        )
    disabled = (
        session.query(PowerResBinding.id)
        .filter(
            PowerResBinding.device_id == device_id,
            PowerResBinding.slot == port.slot,
            PowerResBinding.enabled.is_(False),
        )
        .first()
    )
    from app.domain.powerres import current_bindings
    if disabled is not None and not current_bindings(session).filter(
            PowerResBinding.device_id == device_id, PowerResBinding.slot == port.slot).first():
        _reject_power_guard(
            session,
            device_id,
            action_key,
            port,
            by=by,
            lease_id=lease_id,
            code="POWER_DISABLED",
            message=f"设备 {device_id} 的 PowerRes 绑定已停用，拒绝电源动作",
            detail={"action_key": action_key, "device_id": device_id},
        )


def run_action(
    session: Session,
    device_id: str,
    action_key: str,
    *,
    by: str,
    lease_id: str | None = None,
    ttl_sec: float = DEFAULT_TTL_SEC,
    hold_ms: int | None = None,
    wait_ms: int = DEFAULT_HOLD_WAIT_MS,
    hard_timeout_s: float = DEFAULT_HARD_TIMEOUT_S,
    dry_run: bool = False,
    slot: int | None = None,
    confirm: bool = False,
) -> dict:
    """服务端执行一个已定义的动作（含 power_cycle 的 off/hold/on 组合）。"""
    _device(session, device_id)
    port, act = _find_action(session, device_id, action_key, slot)
    from app.domain import node_res as node_res_svc
    node_res_svc.ensure_serial_port_accessible(session, device_id, port)
    key = _hold_key(port)
    hold = _clamp_hold_ms(hold_ms)
    # 入口闸：confirm → enabled →（其后）acquire
    _guard_power_action(
        session,
        device_id,
        action_key,
        port,
        by=by,
        lease_id=lease_id,
        confirm=confirm,
    )

    if dry_run:
        planned = [s for s in (act.steps or [])]
        return {
            "device_id": device_id,
            "action_key": action_key,
            "port": _port_dict(port),
            "steps": planned,
            "dry_run": True,
            "hold_ms": hold if action_key == "power_cycle" else 0,
        }

    t_all = time.monotonic()
    acquired = False
    outcome: dict = {"ok": None, "error": None, "code": None}
    try:
        # 共享串口（一路口挂多台设备）排队：持有方控制完 release，这边最多等 wait_ms
        try:
            serial_tcp.acquire_wait(key, by, ttl_sec, wait_ms)
        except serial_tcp.SerialBusy as e:
            raise DomainError(
                "SERIAL_BUSY",
                f"{device_id} 的串口（slot{port.slot} {port.role}）正被 "
                f"{(e.detail or {}).get('holder')} 占用，等了 {wait_ms}ms 仍未释放",
                {
                    "port_slot": port.slot,
                    "role": port.role,
                    "waited_ms": wait_ms,
                    **(e.detail or {}),
                },
            ) from e
        acquired = True
        node_res_svc.ensure_serial_port_accessible(session, device_id, port)
        if action_key == "power_cycle" and not act.steps:
            # 组合动作：power_off -> 保持 -> power_on
            off_act = (
                session.query(SerialAction)
                .filter(SerialAction.port_id == port.id, SerialAction.action_key == "power_off",
                        SerialAction.enabled.is_(True))
                .first()
            )
            on_act = (
                session.query(SerialAction)
                .filter(SerialAction.port_id == port.id, SerialAction.action_key == "power_on",
                        SerialAction.enabled.is_(True))
                .first()
            )
            if off_act is None or on_act is None:
                raise DomainError(
                    "SERIAL_ACTION_NOT_FOUND",
                    "power_cycle 未定义，且缺少 power_off / power_on，无法组合执行",
                )
            r_off = _exec_steps(port, off_act.steps, hard_timeout_s=hard_timeout_s)
            if not r_off.ok:
                outcome.update(
                    ok=False,
                    error=getattr(r_off, "error", None),
                    code=getattr(r_off, "error_code", None),
                )
                result = {
                    "device_id": device_id, "action_key": action_key,
                    "result": "fail", "phase": "power_off",
                    "detail": r_off.to_dict(),
                    "duration_ms": int((time.monotonic() - t_all) * 1000),
                }
                _write_state(session, device_id, action_key, "fail", by)
                _audit(session, device_id, action_key, port, lease_id, by, result)
                session.commit()
                return result
            time.sleep(hold / 1000.0)
            r_on = _exec_steps(port, on_act.steps, hard_timeout_s=hard_timeout_s)
            if not r_on.ok:
                outcome.update(
                    ok=False,
                    error=getattr(r_on, "error", None),
                    code=getattr(r_on, "error_code", None),
                )
                result = {
                    "device_id": device_id, "action_key": action_key,
                    "result": "fail", "phase": "power_on",
                    "detail": r_on.to_dict(), "hold_ms": hold,
                    "duration_ms": int((time.monotonic() - t_all) * 1000),
                }
                _write_state(session, device_id, action_key, "fail", by)
                _audit(session, device_id, action_key, port, lease_id, by, result)
                session.commit()
                return result
            outcome.update(ok=True, error=None, code=None)
            result = {
                "device_id": device_id, "action_key": action_key,
                "result": "ok", "hold_ms": hold,
                "steps": [s.to_dict() for s in r_off.steps] + [s.to_dict() for s in r_on.steps],
                "response_tail": (r_off.response_tail + r_on.response_tail)[-512:],
                "duration_ms": int((time.monotonic() - t_all) * 1000),
            }
            _write_state(session, device_id, action_key, "ok", by)
            _audit(session, device_id, action_key, port, lease_id, by, result)
            session.commit()
            return result

        r = _exec_steps(port, act.steps or [], hard_timeout_s=hard_timeout_s)
        out = r.to_dict()
        outcome.update(
            ok=r.ok,
            error=getattr(r, "error", None),
            code=getattr(r, "error_code", None),
        )
        result = {
            "device_id": device_id,
            "action_key": action_key,
            "port_slot": port.slot,
            "port_role": port.role,
            "transport": r.transport,
            "target": r.target,
            "result": "ok" if r.ok else "fail",
            "matched": all(s["matched"] for s in out["steps"]) if out["steps"] else False,
            "steps": out["steps"],
            "response_tail": out["response_tail"],
            "duration_ms": int((time.monotonic() - t_all) * 1000),
            "error": out["error"],
            "error_code": out["error_code"],
        }
        _write_state(session, device_id, action_key, result["result"], by)
        _audit(session, device_id, action_key, port, lease_id, by, result)
        session.commit()
        return result
    finally:
        # 共享串口必须控制完就放，否则后面那台设备一直排队
        if acquired:
            serial_tcp.release(key, by)
        if outcome["ok"] is not None:
            _touch_health(session, port, outcome["ok"], outcome["error"], outcome["code"])
            try:
                session.commit()
            except Exception:
                session.rollback()


def _audit(
    session: Session,
    device_id: str,
    action_key: str,
    port: DeviceSerialPort,
    lease_id: str | None,
    by: str,
    result: dict,
) -> None:
    audit.record(
        session,
        actor=by,
        action="serial_action",
        device_id=device_id,
        lease_id=lease_id,
        detail={
            "action_key": action_key,
            "port_id": port.id,
            "slot": port.slot,
            "role": port.role,
            "transport": port.transport,
            "endpoint": port.endpoint or port.port_name,
            "steps": len(result.get("steps") or []),
            "matched": result.get("matched"),
            "result": result.get("result"),
            "duration_ms": result.get("duration_ms"),
            "error": result.get("error"),
            "error_code": result.get("error_code"),
            "by": by,
        },
    )


# ---------------------------------------------------------------- 健康 / 释放

def _touch_health(
    session: Session,
    port: DeviceSerialPort,
    ok: bool,
    error: str | None = None,
    code: str | None = None,
) -> None:
    """端口健康回写。

    配置会在现场失效（端口拔了 / tres-logs 重启 / endpoint 变了），所以：
    - 成功：state=ok、计数清零；
    - 连接/配置类失败：累计计数，到阈值标 suspect（不再让 AI 无脑重试）；
    - 业务失败（expect 不匹配等）：记 fail 但不升级 suspect（可能只是命令/波特率问题）。
    """
    port.health_checked_at = utcnow()
    if ok:
        port.health_state = "ok"
        port.health_fail_count = 0
        port.health_error = None
        return

    port_invalid = code in ("SERIAL_CONNECT", "SERIAL_CONFIG")
    if port_invalid:
        cnt = int(port.health_fail_count or 0) + 1
        port.health_fail_count = cnt
        port.health_state = "suspect" if cnt >= HEALTH_FAIL_SUSPECT else "fail"
    else:
        port.health_state = "fail"
    msg = f"{code}: {error}" if code else (error or "失败")
    port.health_error = str(msg)[:400]


@serial_ownership.guard_holders
def release_device_ports(
    session: Session,
    device_id: str,
    *,
    actor: str,
    slot: int | None = None,
) -> dict:
    """手动释放该设备占用的物理串口（异常中断后的兜底）。

    共享串口（一路口挂多台设备）必须控制完就放，否则后面那台一直 busy。
    """
    _device(session, device_id)
    q = session.query(DeviceSerialPort).filter(
        DeviceSerialPort.device_id == device_id,
        DeviceSerialPort.enabled.is_(True),
    )
    if slot is not None:
        q = q.filter(DeviceSerialPort.slot == int(slot))
    from app.domain import node_res as node_res_svc
    ports = q.order_by(DeviceSerialPort.slot).populate_existing().all()
    for p in ports:
        node_res_svc.ensure_serial_port_accessible(session, device_id, p)
    released = []
    for p in ports:
        key = _hold_key(p)
        if serial_tcp.force_release(key):
            released.append({"slot": p.slot, "role": p.role, "key": key})
    audit.record(
        session,
        actor=actor,
        action="serial_release",
        device_id=device_id,
        detail={"released": released, "by": actor},
    )
    session.commit()
    return {
        "device_id": device_id,
        "released": released,
        "released_count": len(released),
    }


# ---------------------------------------------------------------- 读 / 自检 / 上报

def read_serial(
    session: Session,
    device_id: str,
    *,
    slot: int | None = None,
    seconds: float = 3.0,
    max_bytes: int = 8192,
    by: str,
    ttl_sec: float = DEFAULT_TTL_SEC,
) -> dict:
    _device(session, device_id)
    ports = (
        session.query(DeviceSerialPort)
        .filter(DeviceSerialPort.device_id == device_id, DeviceSerialPort.enabled.is_(True))
        .order_by(DeviceSerialPort.slot)
        .all()
    )
    if slot is not None:
        ports = [p for p in ports if p.slot == slot]
    if not ports:
        raise DomainError("SERIAL_NOT_CONFIGURED", f"{device_id} 没有可用串口")
    # 默认优先读 log 口，其次第一个
    port = next((p for p in ports if p.role == "log"), ports[0])
    from app.domain import node_res as node_res_svc
    node_res_svc.ensure_serial_port_accessible(session, device_id, port)

    key = _hold_key(port)
    try:
        serial_tcp.acquire_wait(key, by, ttl_sec, DEFAULT_HOLD_WAIT_MS)
    except serial_tcp.SerialBusy as e:
        raise DomainError(
            "SERIAL_BUSY",
            f"{device_id} 的串口（slot{port.slot} {port.role}）正被 "
            f"{(e.detail or {}).get('holder')} 占用，读不到",
            {"port_slot": port.slot, "role": port.role, **(e.detail or {})},
        ) from e
    try:
        node_res_svc.ensure_serial_port_accessible(session, device_id, port)
        r = serial_tcp.read_stream(
            _port_target(port), seconds=seconds, max_bytes=max_bytes,
            baudrate=port.baudrate or 115200,
        )
    finally:
        serial_tcp.release(key, by)

    if port.role == "log":
        cur = session.get(SerialLogCursor, {"device_id": device_id, "port_id": port.id})
        if cur is None:
            cur = SerialLogCursor(device_id=device_id, port_id=port.id, last_offset=0)
            session.add(cur)
        cur.last_offset = (cur.last_offset or 0) + int(r.get("bytes") or 0)
        cur.last_read_at = utcnow()
        session.commit()

    r.update({"device_id": device_id, "slot": port.slot, "role": port.role})
    return r


def probe_port(
    session: Session,
    device_id: str,
    *,
    slot: int | None = None,
    by: str,
    seconds: float = 2.0,
) -> dict:
    _device(session, device_id)
    ports = (
        session.query(DeviceSerialPort)
        .filter(DeviceSerialPort.device_id == device_id)
        .order_by(DeviceSerialPort.slot)
        .all()
    )
    if slot is not None:
        ports = [p for p in ports if p.slot == slot]
    if not ports:
        raise DomainError("SERIAL_NOT_CONFIGURED", f"{device_id} 没有配串口")
    from app.domain import node_res as node_res_svc
    results = []
    for p in ports:
        node_res_svc.ensure_serial_port_accessible(session, device_id, p)
        key = _hold_key(p)
        holder = serial_tcp.holder_of(key)
        if holder:
            results.append({
                "slot": p.slot, "role": p.role, "connected": False,
                "busy": holder, "had_bytes": False, "error": "端口被占用，未探测",
            })
            continue
        serial_tcp.acquire(key, by, 30)
        try:
            node_res_svc.ensure_serial_port_accessible(session, device_id, p)
            r = serial_tcp.probe_target(
                _port_target(p), baudrate=p.baudrate or 115200, seconds=seconds
            )
        finally:
            serial_tcp.release(key, by)
        results.append({
            "slot": p.slot, "role": p.role,
            "endpoint": p.endpoint or p.port_name,
            "channel": p.channel,
            "connected": r.get("connected"),
            "had_bytes": r.get("had_bytes"),
            "bytes": r.get("bytes"),
            "error": r.get("error"),
        })
        if r.get("connected"):
            _touch_health(session, p, True)
        else:
            _touch_health(session, p, False, r.get("error") or "连不上", "SERIAL_CONNECT")
    session.commit()
    return {
        "device_id": device_id,
        "ports": results,
        "healthy": all(x.get("connected") for x in results if x.get("busy") is None),
    }


def report_result(
    session: Session,
    device_id: str,
    action_key: str,
    result: str,
    *,
    by: str,
    detail: dict | None = None,
) -> dict:
    """skill 直连 TCP 执行后回填状态与审计（by 必须非空，防匿名伪造）。"""
    _device(session, device_id)
    if not by:
        raise DomainError("AGENT_INFO_REQUIRED", "上报必须带 by（agent_info）")
    if action_key not in _all_action_keys(session, device_id):
        raise DomainError(
            "SERIAL_ACTION_NOT_FOUND",
            f"{device_id} 没有定义动作 {action_key}，不接受上报",
        )
    normalized = "ok" if str(result).lower() in ("ok", "success", "true") else "fail"
    _write_state(session, device_id, action_key, normalized, by)
    audit.record(
        session,
        actor=by,
        action="serial_report",
        device_id=device_id,
        detail={"action_key": action_key, "result": normalized, **(detail or {})},
    )
    session.commit()
    state = session.get(SerialState, device_id)
    return {"device_id": device_id, "action_key": action_key, "result": normalized,
            "state": _state_dict(state)}


# ---------------------------------------------------------------- 权限 / 列表标记

def check_access(
    session: Session,
    device_id: str,
    *,
    email: str,
    is_admin: bool,
    action_key: str | None = None,
    confirm: bool = False,
    allow_admin_bypass: bool = True,
) -> None:
    """执行类操作的权限：活跃租约持有人；可选 admin 直通；EDL 额外要求 admin + confirm。

    allow_admin_bypass=True（默认，MCP/历史路径）：admin 无需租约即可操作。
    allow_admin_bypass=False（Web 执行路径）：admin 同样必须持有该设备活跃租约。
    """
    from app.constants import LeaseState
    from app.models import Lease

    if action_key in ("mode_edl",):
        if not is_admin:
            raise DomainError(
                "FORBIDDEN", "mode_edl 只允许管理员执行（进 EDL 后设备不再响应）"
            )
        if not confirm:
            raise DomainError(
                "CONFIRM_REQUIRED", "mode_edl 需要 confirm=true 二次确认",
                {"action_key": action_key},
            )
    if is_admin and allow_admin_bypass:
        return
    lease = (
        session.query(Lease)
        .filter(Lease.device_id == device_id, Lease.state.in_(LeaseState.ACTIVE))
        .first()
    )
    holder = lease.principal.email if (lease and lease.principal) else None
    if lease is None:
        raise DomainError(
            "NO_LEASE",
            f"当前没有 {device_id} 的活跃租约；串口动作要求先 res_apply 拿到租约",
        )
    if holder and holder != email:
        raise DomainError(
            "FORBIDDEN",
            f"{device_id} 当前租约持有人是 {holder}，只有持有人或管理员能操作串口",
            {"holder": holder},
        )


def serial_flags(session: Session) -> dict[str, dict]:
    """一次查询算出所有设备的串口能力标记（供 res_list_devices 附在每条上）。"""
    ports = session.query(DeviceSerialPort).filter(DeviceSerialPort.enabled.is_(True)).all()
    if not ports:
        return {}
    acts = (
        session.query(SerialAction)
        .filter(
            SerialAction.port_id.in_([p.id for p in ports]),
            SerialAction.enabled.is_(True),
        )
        .all()
    )
    keys_by_port: dict[int, set[str]] = {}
    for a in acts:
        keys_by_port.setdefault(a.port_id, set()).add(a.action_key)

    out: dict[str, dict] = {}
    for p in ports:
        f = out.setdefault(
            p.device_id,
            {
                "log": False,
                "power": False,
                "mode": False,
                "slots": 0,
                "power_n": 0,
                "log_n": 0,
            },
        )
        f["slots"] += 1
        if p.role == "log":
            f["log"] = True
            f["log_n"] += 1
        elif p.role == "power":
            f["power_n"] += 1
            if (keys_by_port.get(p.id) or set()) & set(POWER_KEYS):
                f["power"] = True
        elif p.role == "mode" and (keys_by_port.get(p.id) or set()) & set(MODE_KEYS):
            f["mode"] = True
    return out


def reset_state(session: Session, device_id: str, *, actor: str) -> dict:
    """admin 手工把状态归零（例如换了电源板后不想带着旧的 on/off 判断）。"""
    st = session.get(SerialState, device_id)
    if st is None:
        st = SerialState(device_id=device_id)
        session.add(st)
    st.power_state = "unknown"
    st.mode_state = "unknown"
    st.last_action = None
    st.last_result = "reset"
    st.last_by = actor
    st.last_at = utcnow()
    session.commit()
    return _state_dict(st)

