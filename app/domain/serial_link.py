"""串口设备链路判活与事件驱动恢复（与 probe 结论解耦）。

判活只认链路：node online 且（reach_ok / shell_reachable / link_state=ok 且新鲜）。
probe / health_state 只影响 status_reason 与固件识别，不得单独把设备打成 offline。
"""
from __future__ import annotations

import json
import logging
import urllib.error
import urllib.request
from datetime import datetime, timezone
from typing import Any

from sqlalchemy.orm import Session

from app.config import settings
from app.constants import DeviceStatus, HealthLevel, LeaseState
from app.domain import audit
from app.domain.notices import notify_device_recovered
from app.domain.probe import ProbeResult
from app.models import Device, Lease, WireLogNode, WireLogPortBinding
from app.utils import utcnow

logger = logging.getLogger("quamm-res.serial_link")

# 手动探测：hub /api/ports 缓存 probe 新鲜窗口
HUB_PROBE_CACHE_TTL_S = 600

# status_reason 枚举（设备详情；字段只增）
STATUS_REASON_OK = "ok"
STATUS_REASON_NODE_OFFLINE = "node_offline"
STATUS_REASON_ENDPOINT_UNREACHABLE = "endpoint_unreachable"
STATUS_REASON_PROBE_FAILED = "probe_failed"
STATUS_REASON_PROBE_NO_RESPONSE = "probe_no_response"

_STATUS_REASONS = frozenset({
    STATUS_REASON_OK,
    STATUS_REASON_NODE_OFFLINE,
    STATUS_REASON_ENDPOINT_UNREACHABLE,
    STATUS_REASON_PROBE_FAILED,
    STATUS_REASON_PROBE_NO_RESPONSE,
})

_PROBE_FAIL_HEALTH = frozenset({
    "open_failed", "fail", "error", "probe_failed", "offline",
})
_PROBE_NO_RESP_HEALTH = frozenset({"no_response", "probe_partial"})

_HUB_HTTP_TIMEOUT_S = 6.0


def link_freshness_window_s() -> int:
    """链路新鲜窗口：与 comres stale 口径对齐 max(3*hb, floor)。"""
    hb = int(getattr(settings, "comres_heartbeat_interval_s", 60) or 60)
    floor = int(getattr(settings, "comres_stale_floor_s", 180) or 180)
    return max(3 * max(hb, 1), floor)


def _parse_ts(value: Any) -> datetime | None:
    """解析 hub/probe 时间戳：毫秒 epoch / 秒 epoch / ISO 字符串。"""
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        ts = float(value)
        if ts > 1e12:  # ms
            ts = ts / 1000.0
        try:
            return datetime.fromtimestamp(ts, timezone.utc).replace(tzinfo=None)
        except (OverflowError, OSError, ValueError):
            return None
    text = str(value).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is not None:
        dt = dt.replace(tzinfo=None)
    return dt


def _is_fresh(checked_at: datetime | None, *, window_s: int | None = None) -> bool:
    if checked_at is None:
        return False
    win = int(window_s if window_s is not None else link_freshness_window_s())
    age = (utcnow() - checked_at).total_seconds()
    return age <= win


def binding_link_ok(
    binding: WireLogPortBinding,
    node: WireLogNode | None,
    *,
    port: dict | None = None,
) -> bool:
    """链路是否可达（不计 probe/health_state）。

    兼容旧节点：无 link_state 时仅看 reach_ok / shell_reachable。
    """
    if node is None or (node.status or "").lower() != "online":
        return False
    if binding.reach_ok is True:
        return True
    if bool(binding.shell_reachable):
        return True

    link_state = None
    if port and port.get("link_state") is not None:
        link_state = str(port.get("link_state") or "").strip().lower()
    elif getattr(binding, "link_state", None):
        link_state = str(binding.link_state or "").strip().lower()
    if link_state in ("ok", "up", "online"):
        # 新鲜窗口：优先 port 上报时间，否则 binding.last_checked_at
        checked = None
        if port:
            checked = (
                _parse_ts(port.get("link_checked_at"))
                or _parse_ts(port.get("checked_at"))
            )
        if checked is None:
            checked = binding.last_checked_at
        if _is_fresh(checked):
            return True
    return False


def serial_device_probe_result(
    session: Session, device: Device,
) -> ProbeResult:
    """巡检用：链路 ok → L3（可恢复 status）；否则 L0。

    probe/health_state 不进入判活分支。
    """
    binding = (
        session.query(WireLogPortBinding)
        .filter(WireLogPortBinding.bound_device_id == device.device_id)
        .order_by(WireLogPortBinding.slot)
        .first()
    )
    if binding is None:
        return ProbeResult(level=HealthLevel.L0, extra={"reason": "no_binding"})
    node = session.get(WireLogNode, binding.node_id)
    if node is None or (node.status or "").lower() != "online":
        return ProbeResult(
            level=HealthLevel.L0,
            extra={"reason": "serial_host_not_online", "node": binding.node_id},
        )
    if binding_link_ok(binding, node):
        return ProbeResult(
            level=HealthLevel.L3,
            extra={
                "serial_endpoint": binding.endpoint,
                "com": binding.com_name,
                "via": "serial_link",
                "reach_ok": binding.reach_ok,
                "shell_reachable": bool(binding.shell_reachable),
                "link_state": getattr(binding, "link_state", None),
                "health_state": binding.health_state,
            },
        )
    return ProbeResult(
        level=HealthLevel.L0,
        extra={
            "reason": "serial_unreachable",
            "com": binding.com_name,
            "endpoint": binding.endpoint,
            "reach_ok": binding.reach_ok,
            "shell_reachable": bool(binding.shell_reachable),
            "link_state": getattr(binding, "link_state", None),
            "health_state": binding.health_state,
        },
    )


def _has_active_lease(session: Session, device_id: str) -> bool:
    return (
        session.query(Lease)
        .filter(Lease.device_id == device_id, Lease.state.in_(LeaseState.ACTIVE))
        .first()
        is not None
    )


def recover_device_if_offline(
    session: Session,
    device_id: str | None,
    *,
    actor: str = "system",
    reason: str = "link_ok",
    commit: bool = False,
) -> bool:
    """链路 ok / 会话开始时：offline → available（有租约则 occupied）。

    立即生效，不等 patrol_fail_threshold。返回是否发生了恢复。
    """
    if not device_id:
        return False
    device = session.get(Device, device_id)
    if device is None or device.status != DeviceStatus.OFFLINE:
        return False
    if bool(device.locked):
        return False

    if _has_active_lease(session, device.device_id):
        device.status = DeviceStatus.OCCUPIED
    else:
        device.status = DeviceStatus.AVAILABLE
    device.consecutive_failures = 0
    device.last_seen_at = utcnow()
    # 事件驱动恢复不强制抬 health_level；链路 ok 时至少不低于 L1 展示
    if (device.health_level or "") == HealthLevel.L0:
        device.health_level = HealthLevel.L3
    notify_device_recovered(session, device, device.owner)
    audit.record(
        session,
        actor=actor,
        action="recovered",
        device_id=device.device_id,
        detail={"via": "event_driven", "reason": reason},
    )
    if commit:
        session.commit()
    return True


def maybe_recover_binding_device(
    session: Session,
    binding: WireLogPortBinding,
    node: WireLogNode | None = None,
    *,
    port: dict | None = None,
    actor: str = "system",
    reason: str = "link_ok",
) -> bool:
    """若 binding 链路 ok 且绑了 offline 设备 → 立即恢复。"""
    if not binding.bound_device_id:
        return False
    if node is None:
        node = session.get(WireLogNode, binding.node_id)
    if not binding_link_ok(binding, node, port=port):
        return False
    return recover_device_if_offline(
        session, binding.bound_device_id, actor=actor, reason=reason,
    )


def device_status_reason(session: Session, device: Device) -> str:
    """设备详情 status_reason 枚举。"""
    binding = (
        session.query(WireLogPortBinding)
        .filter(WireLogPortBinding.bound_device_id == device.device_id)
        .order_by(WireLogPortBinding.slot)
        .first()
    )
    if binding is None:
        # 非串口 / 未挂串口：offline → endpoint_unreachable，其余 ok
        if device.status == DeviceStatus.OFFLINE:
            return STATUS_REASON_ENDPOINT_UNREACHABLE
        err = (device.last_probe_error or "").lower()
        if "no_response" in err or "no response" in err:
            return STATUS_REASON_PROBE_NO_RESPONSE
        if device.health_level == HealthLevel.L0 and err:
            return STATUS_REASON_PROBE_FAILED
        return STATUS_REASON_OK

    node = session.get(WireLogNode, binding.node_id)
    if node is None or (node.status or "").lower() != "online":
        return STATUS_REASON_NODE_OFFLINE
    if not binding_link_ok(binding, node):
        return STATUS_REASON_ENDPOINT_UNREACHABLE

    hs = (binding.health_state or "").lower()
    if hs in _PROBE_NO_RESP_HEALTH:
        return STATUS_REASON_PROBE_NO_RESPONSE
    if hs in _PROBE_FAIL_HEALTH:
        return STATUS_REASON_PROBE_FAILED

    # probe_json / last_probe_error 兜底
    probe = _json_obj(binding.probe_json) or {}
    status = str(
        probe.get("status")
        or (probe.get("probe") or {}).get("status")
        or ""
    ).lower()
    if status in _PROBE_NO_RESP_HEALTH or status == "no_response":
        return STATUS_REASON_PROBE_NO_RESPONSE
    if status in _PROBE_FAIL_HEALTH:
        return STATUS_REASON_PROBE_FAILED
    err = (device.last_probe_error or "").lower()
    if "no_response" in err or "no response" in err:
        return STATUS_REASON_PROBE_NO_RESPONSE
    if err and device.health_level != HealthLevel.L3:
        return STATUS_REASON_PROBE_FAILED
    return STATUS_REASON_OK


def _json_obj(raw: str | None) -> dict | None:
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def primary_binding_for_device(
    session: Session, device_id: str,
) -> WireLogPortBinding | None:
    return (
        session.query(WireLogPortBinding)
        .filter(WireLogPortBinding.bound_device_id == device_id)
        .order_by(WireLogPortBinding.slot)
        .first()
    )


def _hub_base(node: WireLogNode) -> str | None:
    cfg = node.config_json if isinstance(node.config_json, dict) else {}
    host = (
        str(cfg.get("advertise_host") or "").strip()
        or str(cfg.get("console_host") or "").strip()
        or (node.ip or "").strip()
    )
    if not host:
        return None
    raw_port = cfg.get("http_port")
    try:
        http_port = int(raw_port) if raw_port not in (None, "") else 8787
    except (TypeError, ValueError):
        http_port = 8787
    return f"http://{host}:{http_port}"


def _hub_token(node: WireLogNode) -> str:
    caps = node.caps_json if isinstance(node.caps_json, dict) else {}
    return str(caps.get("local_token") or "").strip()


def _hub_http_get(url: str, token: str) -> tuple[int, Any | None, str | None]:
    headers = {
        "Accept": "application/json",
        "X-Auth-Token": token,
        "Authorization": "Bearer " + token,
    }
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(  # noqa: S310 - 内网节点
            req, timeout=_HUB_HTTP_TIMEOUT_S
        ) as resp:
            raw = resp.read().decode("utf-8", "replace")
            status = int(getattr(resp, "status", None) or resp.getcode() or 200)
    except urllib.error.HTTPError as exc:
        raw = ""
        try:
            raw = exc.read().decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            pass
        body = None
        if raw.strip():
            try:
                body = json.loads(raw)
            except ValueError:
                body = None
        msg = None
        if isinstance(body, dict):
            msg = body.get("message") or body.get("error") or body.get("detail")
        if not msg:
            msg = (raw.strip()[:160] if raw.strip() else None) or f"HTTP {exc.code}"
        return int(exc.code), body, str(msg)
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return 0, None, f"端侧不可达: {exc}"

    if not raw.strip():
        return status, None, None
    try:
        return status, json.loads(raw), None
    except ValueError:
        return status, None, f"端侧返回非 JSON: {raw[:120]}"


def _ports_list(body: Any) -> list:
    if isinstance(body, list):
        return body
    if isinstance(body, dict):
        ports = body.get("ports")
        if isinstance(ports, list):
            return ports
    return []


def _port_com(port: dict) -> str:
    raw = (
        port.get("com")
        or port.get("com_name")
        or port.get("port_name")
        or port.get("name")
        or port.get("tty")
        or ""
    )
    return str(raw).strip()


def fetch_hub_port_for_binding(
    session: Session, binding: WireLogPortBinding,
) -> dict | None:
    """经节点代理读 hub GET /api/ports，按 com_name 匹配；失败返回 None。"""
    node = session.get(WireLogNode, binding.node_id)
    if node is None:
        return None
    base = _hub_base(node)
    token = _hub_token(node)
    com_name = (binding.com_name or "").strip()
    if not base or not token or not com_name:
        return None
    status, body, err = _hub_http_get(f"{base}/api/ports", token)
    if status < 200 or status >= 300 or body is None:
        logger.info(
            "hub /api/ports unavailable node=%s status=%s err=%s",
            binding.node_id, status, err,
        )
        return None
    want = com_name.lower()
    for p in _ports_list(body):
        if isinstance(p, dict) and _port_com(p).lower() == want:
            return p
    return None


def hub_probe_age_s(port: dict) -> float | None:
    """hub 端口 probe 年龄（秒）；无法解析返回 None。"""
    probe = port.get("probe") if isinstance(port.get("probe"), dict) else {}
    ts = (
        _parse_ts(probe.get("ts"))
        or _parse_ts(probe.get("at"))
        or _parse_ts(probe.get("probed_at"))
        or _parse_ts(port.get("probed_at"))
        or _parse_ts(port.get("fp_collected_at"))
        or _parse_ts((port.get("fingerprint") or {}).get("collected_at")
                     if isinstance(port.get("fingerprint"), dict) else None)
    )
    if ts is None:
        return None
    return max(0.0, (utcnow() - ts).total_seconds())


def hub_probe_is_fresh(port: dict, *, ttl_s: int = HUB_PROBE_CACHE_TTL_S) -> bool:
    age = hub_probe_age_s(port)
    if age is None:
        return False
    return age <= float(ttl_s)


def apply_hub_probe_cache_to_device(
    session: Session,
    device: Device,
    binding: WireLogPortBinding,
    port: dict,
    *,
    actor_email: str,
) -> dict:
    """用 hub 缓存 probe 回填设备字段，不占端口。"""
    now = utcnow()
    probe = port.get("probe") if isinstance(port.get("probe"), dict) else {}
    fingerprint = port.get("fingerprint")
    if not isinstance(fingerprint, dict) or not fingerprint:
        fingerprint = (
            probe.get("fingerprint")
            if isinstance(probe.get("fingerprint"), dict)
            else None
        )
    status = str(probe.get("status") or binding.health_state or "").lower()
    score = probe.get("score")

    # 同步 binding 侧缓存（不改 hub 协议；只写 TRES 侧）
    if probe:
        binding.probe_json = json.dumps(probe, ensure_ascii=False)[:8000]
    if isinstance(fingerprint, dict) and fingerprint:
        binding.fingerprint_json = json.dumps(fingerprint, ensure_ascii=False)[:64000]
        if status in ("probed", "ok"):
            binding.health_state = "probed"
        ident = fingerprint.get("identity") if isinstance(
            fingerprint.get("identity"), dict
        ) else {}
        if ident.get("mac") and not binding.shell_mac:
            binding.shell_mac = str(ident["mac"]).strip().lower()
        if ident.get("ip") and not binding.shell_ip:
            binding.shell_ip = str(ident["ip"]).strip()
    if status == "no_response":
        binding.health_state = "no_response"
    elif status == "open_failed":
        binding.health_state = "open_failed"
    elif status == "probed":
        binding.health_state = "probed"
    binding.last_checked_at = now

    device.last_probe_at = now
    promoted = demoted = False
    link_ok = binding_link_ok(binding, session.get(WireLogNode, binding.node_id))
    has_useful_fp = (
        isinstance(fingerprint, dict)
        and fingerprint.get("verdict") not in (None, "", "empty", "failed")
    )

    if status in ("probed", "ok") or has_useful_fp:
        device.health_level = HealthLevel.L3
        device.consecutive_failures = 0
        device.last_seen_at = now
        device.last_probe_error = None
        if score is not None:
            try:
                sc = float(score)
                conf = int(round(sc * 100)) if sc <= 1.0 else int(round(sc))
                device.probe_confidence = max(int(device.probe_confidence or 0), conf)
            except (TypeError, ValueError):
                pass
        if isinstance(fingerprint, dict) and fingerprint:
            apply_fingerprint_fields(device, fingerprint)
        if (
            device.status in (DeviceStatus.PENDING, DeviceStatus.OFFLINE)
            and not bool(device.locked)
        ):
            if _has_active_lease(session, device.device_id):
                device.status = DeviceStatus.OCCUPIED
            else:
                device.status = DeviceStatus.AVAILABLE
            promoted = True
    else:
        # probe 失败：链路 ok 时不降 offline；只记原因
        device.last_probe_error = f"hub_cache:{status or 'unknown'}"[:512]
        if not link_ok:
            device.health_level = HealthLevel.L0
        elif (device.health_level or "") == HealthLevel.L0:
            device.health_level = HealthLevel.L3
        if device.status == DeviceStatus.OFFLINE and link_ok:
            recover_device_if_offline(
                session, device.device_id, actor=actor_email, reason="hub_cache_link_ok",
            )
            promoted = device.status != DeviceStatus.OFFLINE

    audit.record(
        session,
        actor=actor_email,
        action="device_probe",
        device_id=device.device_id,
        detail={
            "level": device.health_level,
            "promoted": promoted,
            "demoted": demoted,
            "source": device.source,
            "manual": True,
            "via": "hub_ports_cache",
            "probe_status": status,
            "probe_age_s": hub_probe_age_s(port),
            "error": device.last_probe_error,
        },
    )
    return {
        "device_id": device.device_id,
        "level": device.health_level,
        "status": device.status,
        "promoted": promoted,
        "demoted": demoted,
        "note": "使用 hub /api/ports 缓存 probe，未占用串口",
        "consecutive_failures": device.consecutive_failures,
        "last_probe_at": device.last_probe_at.isoformat() if device.last_probe_at else None,
        "last_probe_error": device.last_probe_error,
        "via": "hub_ports_cache",
        "probe_status": status or None,
        "probe_age_s": hub_probe_age_s(port),
    }


def apply_fingerprint_fields(device: Device, fingerprint: dict) -> None:
    """浅层回填指纹身份 / 工程名 / evidence。"""
    ident = fingerprint.get("identity") if isinstance(fingerprint.get("identity"), dict) else {}
    system = fingerprint.get("system") if isinstance(fingerprint.get("system"), dict) else {}
    if ident.get("mac") and not device.mac:
        device.mac = str(ident["mac"]).strip().lower()
    if ident.get("sn") and not device.sn:
        device.sn = str(ident["sn"]).strip()
    if ident.get("ip") and not device.ip:
        device.ip = str(ident["ip"]).strip()
    project = system.get("project")
    if project and not device.project_name:
        device.project_name = str(project).strip()
    device.probe_evidence = json.dumps(
        {"source": "hub_ports_cache", "fingerprint": fingerprint},
        ensure_ascii=False,
    )[:8000]
    if not device.probe_confidence:
        device.probe_confidence = 60
