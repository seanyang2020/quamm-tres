"""COMRes 域：TCP COM 资源注册 / 解注册 / 心跳 / 自动匹配 / 占用续约。

契约 §2.7。复用 wl_node / wl_port_binding / wl_audit；与旧 wirelog 北向并存。
唯一键（t942）：node_id + com（com_name）；端点独占：ip 非空时 (ip, tcp_port) 全局互斥。
com_key = "{ip}:{tcp_port}" 仍作端点索引。

健康口径三层（勿合并）：
- bind_health：节点自报 health_state / shell_reachable（板侧本地串口自检）
- reach：TRES→endpoint TCP 连通性（probe_reach 写 reach_*）
- session：当前是否占用/打开（allocated / shell 会话）
"""
from __future__ import annotations

import errno
import hashlib
import json
import logging
import re
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import literal, case, func, and_, not_, or_, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.domain import serial_ownership as ownership
from app.config import settings
from app.constants import DeviceStatus, HealthLevel, RegisterChannel
from app.domain import audit as audit_log
from app.domain.catalog import DomainError
from app.domain import wirelog, network_identity as netid
from app.domain.identity import (
    board_sn,
    comres_tombstone_keys,
    comres_port_tombstone_key,
    is_usable_mac,
    mac_match_key,
)
from app.models import (
    DeviceMacAlias,
    ComresDeviceTombstone,
    Device,
    Setting,
    WireLogNode,
    WireLogPortBinding,
    WlPackage,
)

# 兼容旧 import：tests / wirelog 曾从本模块取 _mac_match_key
_mac_match_key = mac_match_key
from app.serial_tcp import SerialConfigError, parse_endpoint, canonical_endpoint
from app.utils import new_device_id, utcnow

# 未分配资源：节点侧默认心跳间隔（契约 §2.7；无上报时兜底，与 settings 默认 60 对齐）
HEARTBEAT_INTERVAL_S = 60
# register 即时可达性：单口超时 / 本轮上限 / 并发度（超出留给 worker）
REGISTER_REACH_TIMEOUT_S = 0.8
REGISTER_REACH_MAX = 8
REGISTER_REACH_WORKERS = 4
_HB_INTERVAL_MIN_S = 10
_HB_INTERVAL_MAX_S = 3600
# 已分配资源：占用方续约缺省 TTL（契约 §2.7；Q4 待拍板，先按 15 分钟）
ALLOCATED_TTL_S = 15 * 60
# auto:<basis> 占用窗口独立于心跳缺省：保留 2 小时，覆盖仍按 3600s 心跳的旧节点一次漏报
AUTO_ALLOCATED_TTL_S = 2 * 3600
# 兼容旧引用：全局兜底 stale（逐节点请用 comres_prune.node_stale_timeout_s）
NODE_STALE_S = 180


def default_heartbeat_interval_s() -> int:
    """全局心跳缺省：settings.comres_heartbeat_interval_s，缺省 60。"""
    return int(getattr(settings, "comres_heartbeat_interval_s", HEARTBEAT_INTERVAL_S)
               or HEARTBEAT_INTERVAL_S)

# 1.0.1：陈旧自动占位 TTL（天）；缺省恒定，settings/env 可覆盖
COMRES_PLACEHOLDER_TTL_DAYS = 7
COMRES_PLACEHOLDER_RETIRE_LIMIT = 200
# 自动占位 owner/registered_by：空 / system / 纯 IP / node_id（wl 前缀）；含 @ 视为人工
_AUTO_PLACEHOLDER_ACTOR_RE = re.compile(
    r"^(|system|\d{1,3}(?:\.\d{1,3}){3}|wl[a-f0-9]*)$"
)

# 不进可分配池、资源池视图灰显
_INACTIVE_HEALTH = frozenset({"offline", "stale", "superseded"})

# 1.2.5：register/heartbeat 共用 ports[] 校验上限
COMRES_MAX_PORTS_PER_REQUEST = 256
COMRES_MAX_COM_LEN = 64

_LOG = logging.getLogger("app.domain.comres")

# ----------------------------------------------------------------
# P1（0.54.31）：客户端应用版本上报 + 版本策略（不阻断，仅提示）
# ----------------------------------------------------------------
# 策略存 Setting 单键 JSON；结构：
#   {"default": {...}, "platforms": {"Windows": {...}}, "nodes": {"<node_id>": {...}}}
# 优先级：节点 > platform > default。
SETTING_VERSION_POLICY = "comres_version_policy"
_POLICY_CHANNELS = frozenset({"prod", "beta"})
_POLICY_PACKAGE_NAME = "deskserialhub"

# 客户端应用版本：SemVer X.Y.Z[-prerelease][+build]。
# 0.4.50-beta.1 是合法 SemVer 且低于 0.4.50（prerelease < 正式版）。
_SEMVER_RE = re.compile(
    r"^[vV]?(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?(?:\+([0-9A-Za-z.-]+))?$"
)


@dataclass(frozen=True)
class _ClientSemVer:
    major: int
    minor: int
    patch: int
    prerelease: tuple = ()  # 正式版为空 tuple（最高）；prerelease 各段归一化为可比元素


def _semver_pre_part(part: str):
    """SemVer prerelease 段：数字 < 字母；数字按数值、字母按字典序比较。"""
    return (0, int(part)) if part.isdigit() else (1, part)


def parse_client_semver(value: str | None) -> _ClientSemVer | None:
    """解析客户端应用版本；非法（纯垃圾串）返回 None。"""
    if not isinstance(value, str):
        return None
    m = _SEMVER_RE.match(value.strip())
    if not m:
        return None
    pre = m.group(4)
    prerelease = tuple(_semver_pre_part(p) for p in pre.split(".")) if pre else ()
    return _ClientSemVer(
        major=int(m.group(1)),
        minor=int(m.group(2)),
        patch=int(m.group(3)),
        prerelease=prerelease,
    )


def _semver_lt(a: _ClientSemVer, b: _ClientSemVer) -> bool:
    core = (a.major, a.minor, a.patch)
    other = (b.major, b.minor, b.patch)
    if core != other:
        return core < other
    if not a.prerelease and not b.prerelease:
        return False
    if not a.prerelease:
        return False  # 正式版 >= 任何 prerelease
    if not b.prerelease:
        return True   # prerelease < 正式版
    return a.prerelease < b.prerelease


def _write_app_version_fields(node: WireLogNode, payload: dict) -> None:
    """把 app_version / app_channel / app_build 写入节点列；缺失不清空已有值。"""
    if not isinstance(payload, dict):
        return
    if payload.get("app_version"):
        node.client_app_version = str(payload["app_version"])[:32]
    if payload.get("app_channel"):
        node.client_app_channel = str(payload["app_channel"])[:16]
    if payload.get("app_build"):
        node.client_app_build = str(payload["app_build"])[:64]


# deskserialhub 0.4.55+ 心跳「外部视角」位置字段；缺失跳过，不清空已有值。
# 0.4.61+ 另报物理登记位置字符串 location（≤64）。
_LOCATION_STR_KEYS = (
    "advertise_host", "console_url", "machine_name", "platform", "location",
)
_LOCATION_INT_KEYS = ("tcp_base_port", "tcp_port_count")
_LOCATION_MAX_LEN = 64


def _merge_location_fields(node: WireLogNode, payload: dict | None) -> None:
    """把客户端上报的位置/接入字段合并进 node.config_json。

    读 payload 顶层；缺失即跳过（不报错、不覆盖已有值）。
    platform 有值时写入 config_json，供 `_node_platform` 回读。
    location 字符串截断至 ≤64 字。
    """
    if not isinstance(payload, dict):
        return
    updates: dict = {}
    for key in _LOCATION_STR_KEYS:
        raw = payload.get(key)
        if raw is None:
            continue
        text = str(raw).strip()
        if not text:
            continue
        if key == "location":
            text = text[:_LOCATION_MAX_LEN]
        updates[key] = text
    for key in _LOCATION_INT_KEYS:
        raw = payload.get(key)
        if raw is None or raw == "":
            continue
        try:
            updates[key] = int(raw)
        except (TypeError, ValueError):
            continue
    if not updates:
        return
    cfg = dict(node.config_json or {}) if isinstance(node.config_json, dict) else {}
    cfg.update(updates)
    node.config_json = cfg


def registered_location(node: WireLogNode | None) -> str | None:
    """节点登记位置字符串（config_json.location）；无则 None。"""
    if node is None:
        return None
    cfg = node.config_json if isinstance(node.config_json, dict) else {}
    raw = cfg.get("location")
    if raw is None:
        return None
    text = str(raw).strip()
    return text[:_LOCATION_MAX_LEN] if text else None


def _node_platform(node: WireLogNode, payload: dict | None) -> str | None:
    """尽力推导节点平台（Windows|Linux|macOS）；未知返回 None → 走 default。"""
    raw = None
    if isinstance(payload, dict):
        raw = payload.get("platform")
    if not raw and isinstance(node.config_json, dict):
        raw = node.config_json.get("platform")
    if not raw and isinstance(node.caps_json, dict):
        raw = node.caps_json.get("platform")
    if not isinstance(raw, str) or not raw.strip():
        return None
    r = raw.strip().lower()
    if r.startswith("win"):
        return "Windows"
    if r.startswith("linux"):
        return "Linux"
    if r in ("darwin", "mac", "macos"):
        return "macOS"
    return None


def get_version_policy(session: Session) -> dict:
    """读 comres_version_policy（JSON）。空 / 非法 / 无配置 → {}。"""
    row = session.get(Setting, SETTING_VERSION_POLICY)
    if row is None or not row.value or not row.value.strip():
        return {}
    try:
        data = json.loads(row.value)
    except (ValueError, TypeError):
        _LOG.warning("comres_version_policy 存储值非法 JSON，按空策略处理")
        return {}
    return data if isinstance(data, dict) else {}


def validate_version_policy(policy: dict | None) -> tuple[dict, str | None]:
    """校验并规范化策略；返回 (normalized, None) 或 ({}, 错误说明)。"""
    if policy is None:
        return {}, None
    if not isinstance(policy, dict):
        return {}, "策略顶层必须是 JSON 对象"
    if not policy or policy.get("default") is None:
        # 清空：{} 或 {"default": null} → 恢复不限制
        return {}, None

    def _check_block(block, path):
        if not isinstance(block, dict):
            return None, f"{path} 必须是对象"
        if "min_version" not in block or not isinstance(block["min_version"], str) \
                or parse_client_semver(block["min_version"]) is None:
            return None, f"{path}.min_version 不是合法 SemVer"
        out = {"min_version": block["min_version"].strip()}
        if "enforce" in block:
            if not isinstance(block["enforce"], bool):
                return None, f"{path}.enforce 必须是布尔值"
            out["enforce"] = block["enforce"]
        else:
            out["enforce"] = False
        if "channel" in block:
            ch = block["channel"]
            if not isinstance(ch, str) or ch.strip().lower() not in _POLICY_CHANNELS:
                return None, f"{path}.channel 只能是 prod|beta"
            out["channel"] = ch.strip().lower()
        else:
            out["channel"] = "prod"
        if "package_id" in block:
            pid = block["package_id"]
            if isinstance(pid, bool) or not isinstance(pid, int):
                return None, f"{path}.package_id 必须是整数"
            out["package_id"] = pid
        if block.get("message") is not None:
            out["message"] = str(block["message"])
        return out, None

    norm: dict = {}
    if "default" in policy and policy["default"] is not None:
        block, err = _check_block(policy["default"], "default")
        if err:
            return {}, err
        norm["default"] = block
    if "platforms" in policy:
        if not isinstance(policy["platforms"], dict):
            return {}, "platforms 必须是对象"
        norm["platforms"] = {}
        for k, v in policy["platforms"].items():
            block, err = _check_block(v, f"platforms.{k}")
            if err:
                return {}, err
            norm["platforms"][k] = block
    if "nodes" in policy:
        if not isinstance(policy["nodes"], dict):
            return {}, "nodes 必须是对象"
        norm["nodes"] = {}
        for k, v in policy["nodes"].items():
            block, err = _check_block(v, f"nodes.{k}")
            if err:
                return {}, err
            norm["nodes"][k] = block
    return norm, None


def set_version_policy(session: Session, policy: dict | None, actor: str) -> dict:
    """校验后写 comres_version_policy，并审计操作者与前后值。非法抛 DomainError。"""
    norm, err = validate_version_policy(policy)
    if err:
        raise DomainError("COMRES_BAD_VERSION_POLICY", err)
    before = get_version_policy(session)
    stored = json.dumps(norm, ensure_ascii=False, sort_keys=True) if norm else None
    row = session.get(Setting, SETTING_VERSION_POLICY)
    now = utcnow()
    if row is None:
        if stored is not None:
            session.add(Setting(key=SETTING_VERSION_POLICY, value=stored, updated_at=now))
    elif stored is None:
        session.delete(row)
    else:
        row.value = stored
        row.updated_at = now
    audit_log.record(
        session,
        actor=actor,
        action="comres_version_policy_update",
        detail={"before": before, "after": norm},
    )
    session.commit()
    return {"policy": norm}


def _package_brief(pkg: WlPackage | None) -> dict | None:
    if pkg is None:
        return None
    return {
        "id": pkg.id,
        "name": pkg.name,
        "version": pkg.version,
        "size": int(pkg.size_bytes or 0),
        "sha256": pkg.sha256,
        "download_url": f"/api/packages/{pkg.id}/download",
    }


def _resolve_policy_package(
    session: Session, node: WireLogNode, payload: dict, block: dict
) -> dict | None:
    """按策略 package_id，或 name+platform+channel 匹配最新包。"""
    if block.get("package_id"):
        pkg = session.get(WlPackage, int(block["package_id"]))
        return _package_brief(pkg)
    channel = str(block.get("channel") or "prod")
    platform = _node_platform(node, payload)
    q = session.query(WlPackage).filter_by(name=_POLICY_PACKAGE_NAME, channel=channel)
    if platform:
        q = q.filter_by(platform=platform)
    pkg = q.order_by(WlPackage.id.desc()).first()
    if pkg is None and platform:
        pkg = (
            session.query(WlPackage)
            .filter_by(name=_POLICY_PACKAGE_NAME, channel=channel)
            .order_by(WlPackage.id.desc())
            .first()
        )
    return _package_brief(pkg)


def resolve_version_policy(
    session: Session, node: WireLogNode, payload: dict | None
) -> dict | None:
    """解析版本策略；返回 None（不参与/合规）或 version_policy dict。

    命中「低于阈值」时把节点 version_too_old 置 1 并写审计；合规时清 0
    （若此前为 1，写 recovered 审计）。缺失/非法 app_version → 放行（None）。
    """
    policy = get_version_policy(session)
    if not policy:
        return None

    app_version = None
    if isinstance(payload, dict):
        app_version = str(payload.get("app_version") or "").strip() or None
    if not app_version:
        app_version = node.client_app_version or None
    parsed = parse_client_semver(app_version)
    if parsed is None:
        _LOG.warning(
            "节点 %s 未上报合法 app_version（%r），版本策略放行",
            node.node_id, app_version,
        )
        return None

    block = None
    matched = "default"
    nodes_map = policy.get("nodes") if isinstance(policy.get("nodes"), dict) else {}
    if node.node_id in nodes_map:
        block = nodes_map[node.node_id]
        matched = f"node:{node.node_id}"
    if block is None:
        platforms_map = (
            policy.get("platforms") if isinstance(policy.get("platforms"), dict) else {}
        )
        platform = _node_platform(node, payload)
        if platform and platform in platforms_map:
            block = platforms_map[platform]
            matched = f"platform:{platform}"
    if block is None:
        block = policy.get("default")
    if not isinstance(block, dict) or not block.get("min_version"):
        return None

    min_parsed = parse_client_semver(str(block["min_version"]))
    if min_parsed is None:
        return None

    too_old = _semver_lt(parsed, min_parsed)
    was_old = bool(getattr(node, "version_too_old", 0))
    node.version_too_old = 1 if too_old else 0
    detail = {
        "app_version": app_version,
        "min_version": str(block["min_version"]),
        "matched": matched,
    }
    if too_old and not was_old:
        _audit(session, node.node_id, "comres_node_version_too_old",
               actor="system", result="warn", detail=detail)
    elif not too_old and was_old:
        _audit(session, node.node_id, "comres_node_version_recovered",
               actor="system", result="ok", detail=detail)
    if not too_old:
        return None

    return {
        "min_version": str(block["min_version"]),
        "enforce": bool(block.get("enforce", False)),
        "matched": matched,
        "reason": f"{app_version} < {block['min_version']}",
        "message": block.get("message"),
        "package": _resolve_policy_package(session, node, payload, block),
    }


def _audit(session, node_id, action, actor=None, result="ok", detail=None):
    wirelog._audit(session, node_id, action, actor=actor, result=result, detail=detail)


def _coerce_heartbeat_interval_s(raw) -> int:
    """校验心跳间隔；非法抛 COMRES_BAD_HEARTBEAT_INTERVAL（不静默改写）。"""
    try:
        val = int(raw)
    except (TypeError, ValueError) as e:
        raise DomainError(
            "COMRES_BAD_HEARTBEAT_INTERVAL",
            f"heartbeat_interval_s 非法: {raw!r}（合法范围 {_HB_INTERVAL_MIN_S}–{_HB_INTERVAL_MAX_S}）",
        ) from e
    if val < _HB_INTERVAL_MIN_S or val > _HB_INTERVAL_MAX_S:
        raise DomainError(
            "COMRES_BAD_HEARTBEAT_INTERVAL",
            f"heartbeat_interval_s={val} 超出合法范围 "
            f"{_HB_INTERVAL_MIN_S}–{_HB_INTERVAL_MAX_S}",
        )
    return val


def resolve_heartbeat_interval_s(payload: dict | None, node: WireLogNode | None) -> int:
    """优先级：payload 顶层 > payload.config > node.config_json > 全局 settings。"""
    payload = payload or {}
    if payload.get("heartbeat_interval_s") is not None:
        return _coerce_heartbeat_interval_s(payload.get("heartbeat_interval_s"))
    cfg_in = payload.get("config")
    if isinstance(cfg_in, dict) and cfg_in.get("heartbeat_interval_s") is not None:
        return _coerce_heartbeat_interval_s(cfg_in.get("heartbeat_interval_s"))
    existing = getattr(node, "config_json", None) if node is not None else None
    if isinstance(existing, dict) and existing.get("heartbeat_interval_s") is not None:
        return _coerce_heartbeat_interval_s(existing.get("heartbeat_interval_s"))
    return default_heartbeat_interval_s()


def _persist_heartbeat_interval(node: WireLogNode, interval_s: int) -> None:
    cfg = dict(node.config_json or {}) if isinstance(node.config_json, dict) else {}
    cfg["heartbeat_interval_s"] = int(interval_s)
    node.config_json = cfg


def _validate_endpoint(endpoint: str | None) -> str | None:
    """校验 endpoint，非空时统一写入 tcp://host:port。"""
    if endpoint is None:
        return None
    ep = str(endpoint).strip()
    if not ep:
        return ""
    try:
        host, port = parse_endpoint(ep)
    except SerialConfigError as e:
        raise DomainError("COMRES_BAD_ENDPOINT", f"endpoint 格式非法: {ep}") from e
    return f"tcp://{host}:{port}"


def _parse_ip_port(endpoint: str | None, fallback_ip: str | None):
    """从 endpoint 解析 (ip, tcp_port)；endpoint 空时用 fallback_ip，port 未知。"""
    if endpoint:
        try:
            host, port = parse_endpoint(endpoint)
            return host, port
        except SerialConfigError:
            pass
    return (fallback_ip.strip() if fallback_ip else None), None


def make_com_key(ip: str | None, tcp_port: int | None) -> str | None:
    if not ip or tcp_port is None:
        return None
    return f"{ip}:{int(tcp_port)}"


def _port_com_name(port: dict) -> str:
    """从 port 提取 com 名（com / port_name / com_name / tty）。"""
    com = port.get("com") or port.get("port_name") or port.get("com_name") or port.get("tty")
    return ownership.port_name(str(com)) if com else ""


def validate_comres_ports(ports_in, *, local_ip: str | None = None) -> list:
    """register / heartbeat 共用 ports[] 校验。

    - 单请求数量 ≤ 256
    - 每口 com 非空且 ≤ 64 字符；若带 slot 则 slot ≥ 1
    - 请求内按 com / com_key / endpoint 去重，重复 → COMRES_DUP_PORT
    """
    if ports_in is None:
        return []
    if not isinstance(ports_in, list):
        raise DomainError("COMRES_BAD_PORTS", "ports 必须为数组")
    if len(ports_in) > COMRES_MAX_PORTS_PER_REQUEST:
        raise DomainError(
            "COMRES_TOO_MANY_PORTS",
            f"单请求 ports 不得超过 {COMRES_MAX_PORTS_PER_REQUEST}",
            {"count": len(ports_in), "max": COMRES_MAX_PORTS_PER_REQUEST},
        )

    seen_com: set[str] = set()
    seen_com_key: set[str] = set()
    seen_endpoint: set[str] = set()

    for i, port in enumerate(ports_in):
        if not isinstance(port, dict):
            raise DomainError("COMRES_BAD_PORT", f"ports[{i}] 必须为对象")
        port.pop("_decision", None)
        port.pop("_target", None)
        if port.get("identity_state") not in (None, "fresh", "unknown"):
            raise DomainError("COMRES_BAD_PORT", "identity_state 无效")
        if port.get("identity_state") == "unknown":
            for field in ("sn", "mac", "ip", "fingerprint", "shell_mac", "shell_ip"):
                port.pop(field, None)


        if port.get("slot") is not None:
            try:
                slot = int(port["slot"])
            except (TypeError, ValueError) as e:
                raise DomainError("COMRES_BAD_SLOT", "slot 必须为正整数") from e
            if slot < 1:
                raise DomainError("COMRES_BAD_SLOT", "slot 必须 >= 1")

        com_name = _port_com_name(port)
        if not com_name:
            raise DomainError("COMRES_BAD_COM", "com 不能为空")
        if len(com_name) > COMRES_MAX_COM_LEN:
            raise DomainError(
                "COMRES_BAD_COM",
                f"com 长度不得超过 {COMRES_MAX_COM_LEN}",
                {"com": com_name[:80], "max": COMRES_MAX_COM_LEN},
            )
        port["com"] = com_name
        com_l = com_name.lower()
        if com_l in seen_com:
            raise DomainError(
                "COMRES_DUP_PORT",
                f"请求内重复 com: {com_name}",
                {"com": com_name, "field": "com"},
            )
        seen_com.add(com_l)

        raw_ep = port.get("endpoint")
        ep_norm = None
        if raw_ep is not None and str(raw_ep).strip():
            ep_norm = _validate_endpoint(raw_ep)
            ep_key = (ep_norm or "").strip().lower()
            if ep_key:
                if ep_key in seen_endpoint:
                    raise DomainError(
                        "COMRES_DUP_PORT",
                        f"请求内重复 endpoint: {ep_norm}",
                        {"endpoint": ep_norm, "field": "endpoint"},
                    )
                seen_endpoint.add(ep_key)

        # com_key：显式字段优先，否则由 endpoint / local_ip 推导
        com_key = (str(port.get("com_key") or "").strip() or None)
        if not com_key and ep_norm:
            host, tcp_port = _parse_ip_port(ep_norm, local_ip)
            if "endpoint" in port and ep_norm:
                try:
                    host, tcp_port = parse_endpoint(ep_norm)
                except SerialConfigError:
                    pass
            com_key = make_com_key(host, tcp_port)
        if com_key:
            ck = canonical_endpoint(com_key)
            if ck in seen_com_key:
                raise DomainError(
                    "COMRES_DUP_PORT",
                    f"请求内重复 com_key: {com_key}",
                    {"com_key": com_key, "com": com_name, "field": "com_key"},
                )
            seen_com_key.add(ck)

    return ports_in


def _integrity_port_conflict(exc: IntegrityError, ports_in: list | None = None) -> DomainError:
    """IntegrityError → 409 COMRES_PORT_CONFLICT（附冲突 com/com_key）。"""
    msg = str(getattr(exc, "orig", None) or exc)
    com = None
    com_key = None
    if ports_in:
        # 尽力从本请求 ports 回填；多口冲突时取首个带 com_key 的
        for p in ports_in:
            if not isinstance(p, dict):
                continue
            com = _port_com_name(p) or com
            com_key = (str(p.get("com_key") or "").strip() or com_key)
            if com and com_key:
                break
    return DomainError(
        "COMRES_PORT_CONFLICT",
        "端口绑定冲突（唯一约束）",
        {"com": com, "com_key": com_key, "db_error": msg[:240]},
    )


# 1.2.5 P1：仅统计 heartbeat() 调用（register 不占额度）
_HB_FREQ_LOCK = threading.Lock()
_HB_LAST_MONO: dict[str, float] = {}
_HB_FREQ_MAX_TRACKED = 10000


def reset_heartbeat_frequency_state() -> None:
    """测试用：清空心跳频率桶。"""
    with _HB_FREQ_LOCK:
        _HB_LAST_MONO.clear()


def check_heartbeat_frequency(node_id: str, interval_s: int) -> None:
    """同节点 max(interval_s/3, 1s) 内重复心跳 → COMRES_HEARTBEAT_TOO_FREQUENT。"""
    if not node_id:
        return
    min_gap = max(float(interval_s) / 3.0, 1.0)
    now = time.monotonic()
    with _HB_FREQ_LOCK:
        last = _HB_LAST_MONO.get(node_id)
        if last is not None and (now - last) < min_gap:
            raise DomainError(
                "COMRES_HEARTBEAT_TOO_FREQUENT",
                f"心跳过于频繁（最小间隔 {min_gap:.1f}s）",
                {"node_id": node_id, "min_interval_s": min_gap},
            )
        _HB_LAST_MONO[node_id] = now
        if len(_HB_LAST_MONO) > _HB_FREQ_MAX_TRACKED:
            items = sorted(_HB_LAST_MONO.items(), key=lambda kv: kv[1])
            for k, _ in items[: len(items) // 2]:
                _HB_LAST_MONO.pop(k, None)


def _allocation_marker_active(binding: WireLogPortBinding, now=None) -> bool:
    """allocated_by 存在且未过期（含 auto:*；TTL 回收 / 续约用）。"""
    now = now or utcnow()
    if not binding.allocated_by:
        return False
    if binding.allocated_expire is not None and binding.allocated_expire <= now:
        return False
    return True


def _is_auto_allocation(binding: WireLogPortBinding) -> bool:
    return bool(binding.allocated_by) and str(binding.allocated_by).startswith("auto:")


def _automatic_relation(binding):
    if binding.manual_state:
        return False
    return _is_auto_allocation(binding) or bool(
        binding.bound_device_id and binding.auto_device_id == binding.bound_device_id
    )


def _is_allocated(binding: WireLogPortBinding, now=None) -> bool:
    """真实租用占用：非 auto:* 且 marker 未过期。

    F6：``auto:*`` 是自动绑定占位，展示/registrar 口径算 bound，不算已分配。
    """
    if not _allocation_marker_active(binding, now):
        return False
    return not _is_auto_allocation(binding)


def _is_bound(binding: WireLogPortBinding, now=None) -> bool:
    """已绑定：有 bound_device_id，或有效的 auto:* 占位。"""
    if binding.bound_device_id:
        return True
    return _is_auto_allocation(binding) and _allocation_marker_active(binding, now)


def _is_online_binding(binding: WireLogPortBinding) -> bool:
    """可分配/三态视图口径：offline/stale/superseded 不进 allocated/bound/pool。"""
    return (binding.health_state or "").lower() not in _INACTIVE_HEALTH


def _port_allocated_view(binding: WireLogPortBinding, now=None) -> dict:
    now = now or utcnow()
    allocated = _is_allocated(binding, now)
    bound = _is_bound(binding, now)
    marker = _allocation_marker_active(binding, now)
    return {
        "com": binding.com_name,
        "slot": binding.slot,
        "endpoint": binding.endpoint,
        "allocated": allocated,
        "bound": bound,
        # 保留 allocated_by 便于审计（含 auto:*），即使 allocated=false
        "allocated_by": binding.allocated_by if marker else None,
        "allocated_expire": (
            binding.allocated_expire.isoformat()
            if marker and binding.allocated_expire else None
        ),
        "bound_device_id": binding.bound_device_id,
    }


def _clear_allocation(binding: WireLogPortBinding) -> dict:
    """解除占用，保留 bound_device_id；返回审计 detail 片段。"""
    detail = {
        "com": binding.com_name, "com_key": binding.com_key, "endpoint": binding.endpoint,
        "was_allocated_by": binding.allocated_by,
        "was_device_id": binding.bound_device_id,
        "allocated_expire": (
            binding.allocated_expire.isoformat() if binding.allocated_expire else None
        ),
        "kept_bound_device_id": binding.bound_device_id,
    }
    if _is_auto_allocation(binding):
        binding.auto_device_id = binding.bound_device_id
    binding.allocated_by = None
    binding.allocated_at = None
    binding.allocated_expire = None
    return detail


def expire_allocations(session: Session) -> list[dict]:
    """超时未续约 → 解除占用（仅节点非 online）；节点失联 → 释放 auto 占用。

    t942：已分配端口只在「节点非 online 且 allocated TTL 到期」时回收；
    正常 online 节点上的续约窗口由占用方 allocated-heartbeat 维持，不因 TTL
    单独清掉（避免幽灵占用与误伤并存时的口径漂移）。
    保留 bound_device_id，落入「已绑定未分配」。
    """
    now = utcnow()
    released = []
    nodes = {n.node_id: n for n in session.query(WireLogNode).all()}
    rows = (session.query(WireLogPortBinding)
            .filter(WireLogPortBinding.allocated_expire.isnot(None))
            .filter(WireLogPortBinding.allocated_expire <= now)
            .all())
    for b in rows:
        node = nodes.get(b.node_id)
        if node is not None and (node.status or "") == "online":
            continue
        detail = _clear_allocation(b)
        detail["reason"] = "ttl_expired_node_not_online"
        _audit(session, b.node_id, "comres_release_expired",
               result="ok", detail=detail)
        released.append({"node_id": b.node_id, "com_key": b.com_key, **detail})

    # 节点失联：曾上报且超逐节点 stale 阈值 → 释放仍有效的 auto:* 占用
    from app.domain.comres_prune import node_stale_timeout_s

    for node in session.query(WireLogNode).filter(
            WireLogNode.last_heartbeat_at.isnot(None)).all():
        age = (now - node.last_heartbeat_at).total_seconds()
        if age <= node_stale_timeout_s(node):
            continue
        autos = (
            session.query(WireLogPortBinding)
            .filter_by(node_id=node.node_id)
            .filter(WireLogPortBinding.allocated_by.isnot(None))
            .all()
        )
        for b in autos:
            if not _is_auto_allocation(b):
                continue
            if not _allocation_marker_active(b, now):
                continue
            detail = _clear_allocation(b)
            detail["reason"] = "node_stale"
            detail["stale_timeout_s"] = node_stale_timeout_s(node)
            detail["last_heartbeat_at"] = (
                node.last_heartbeat_at.isoformat() if node.last_heartbeat_at else None
            )
            _audit(session, b.node_id, "comres_auto_release_stale",
                   result="ok", detail=detail)
            released.append({"node_id": b.node_id, "com_key": b.com_key, **detail})

    if released:
        from app.domain.serial_link import reconcile_devices
        reconcile_devices(session, [r["was_device_id"] for r in released])
        session.commit()
    return released


def _mark_allocated(binding: WireLogPortBinding, by: str, ttl_s: int | None = None):
    now = utcnow()
    if ttl_s is not None:
        ttl = int(ttl_s)
    elif str(by).startswith("auto:"):
        ttl = AUTO_ALLOCATED_TTL_S
    else:
        ttl = ALLOCATED_TTL_S
    if by.startswith("auto:"):
        binding.auto_device_id = binding.bound_device_id
    binding.allocated_by = by
    binding.allocated_at = now
    binding.allocated_expire = now + timedelta(seconds=ttl)


def _renew_auto_lease_if_needed(binding: WireLogPortBinding) -> None:
    """心跳/再上报时刷新 auto 占用，使其覆盖至下次 2 倍心跳窗口。"""
    if _is_auto_allocation(binding) and _allocation_marker_active(binding):
        _mark_allocated(binding, by=binding.allocated_by)


def _fp_identity(port: dict) -> dict:
    """从 port.fingerprint.identity 取字典；缺失返回空 dict。"""
    fp = port.get("fingerprint")
    if not isinstance(fp, dict):
        return {}
    ident = fp.get("identity")
    return ident if isinstance(ident, dict) else {}


def _sn_variants(sn: str) -> list[str]:
    """SN 候选：原值 + 去掉 ``vid:pid:`` 前缀后的裸芯片序列号。

    standalone 的端口唯一键是 ``vid:pid:serial``（stable_key），而 device.sn 传统上存裸
    序列号；两边都试，避免同一个物理设备被建成两条 device 记录。
    """
    raw = (sn or "").strip()
    if not raw:
        return []
    out = [raw]
    if ":" in raw:
        tail = raw.rsplit(":", 1)[-1].strip()
        if tail and tail not in out:
            out.append(tail)
    return out


def _device_by_mac_key(session: Session, mac_key: str | None) -> "Device | None":
    """按归一化 MAC 键命中非 retired 设备；多行时取首条（不抛 MultipleResultsFound）。

    跳过库内占位 MAC 行（占位不作匹配键）。
    """
    if not mac_key:
        return None
    rows = (
        session.query(Device)
        .filter(Device.mac.isnot(None), Device.status.notin_([DeviceStatus.RETIRED, DeviceStatus.IGNORED]))
        .all()
    )
    for dev in rows:
        if not is_usable_mac(dev.mac):
            continue
        if mac_match_key(dev.mac) == mac_key:
            return dev
    return (session.query(Device).join(DeviceMacAlias)
            .filter(DeviceMacAlias.mac_key == mac_key, Device.status.notin_(netid.INACTIVE)).first())


def _device_by_sn(session: Session, sn: str) -> "Device | None":
    for cand in _sn_variants(board_sn(sn)):
        device = (
            session.query(Device)
            .filter(Device.sn == cand, Device.status.notin_([DeviceStatus.RETIRED, DeviceStatus.IGNORED]))
            .first()
        )
        if device is not None:
            return device
    return None


def _device_by_ip(session: Session, ip: str) -> "Device | None":
    if not ip:
        return None
    return (
        session.query(Device)
        .filter(Device.ip == ip, Device.status.notin_([DeviceStatus.RETIRED, DeviceStatus.IGNORED]))
        .first()
    )


def _sn_taken_by_other(session: Session, sn: str, device: "Device") -> bool:
    for cand in _sn_variants(board_sn(sn)):
        other = (session.query(Device)
                 .filter(Device.sn == cand, Device.device_id != device.device_id)
                 .first())
        if other is not None:
            return True
    return False


# v0.54.36：忽略名单（tombstone）审计去重。
# v0.54.38：从"每轮 clear 的 set"改为按 match_key 记 last_audit_at 的 dict + 24h
# 时间窗——多节点/多轮心跳在同一 24h 内对同一 match_key 只写一条审计，不刷屏。
_TOMBSTONE_AUDIT_WINDOW_S = 24 * 3600
_tombstone_audit_at: dict[str, "datetime"] = {}


def _tombstoned_identity(session: Session, mac: str | None = None,
                         sn: str | None = None) -> str | None:
    """命中忽略名单返回 match_key，否则 None（mac 归一化 + sn 双键）。

    v0.54.37 双保险：除 tombstone 表外，status=ignored 的既有记录同样视为
    命中（防止 tombstone 缺行时自动建档撞唯一索引或复活）。
    """
    # 0.54.38：match_key 拼装统一走 identity 共享函数（mac 归一化 + sn 大写）
    keys = comres_tombstone_keys(mac, sn)
    if not keys:
        return None
    row = (
        session.query(ComresDeviceTombstone)
        .filter(ComresDeviceTombstone.match_key.in_(keys))
        .first()
    )
    if row is not None:
        return row.match_key
    # ignored 记录兜底：同 mac / 同 sn 已被忽略 → 视同 tombstone
    q = session.query(Device).filter(Device.status == DeviceStatus.IGNORED)
    if is_usable_mac(mac):
        mk = mac_match_key(mac)
        for d in q.filter(Device.mac.isnot(None)).all():
            if is_usable_mac(d.mac) and mac_match_key(d.mac) == mk:
                return f"mac:{mk}"
    if sn_val := (sn or "").strip():
        d = q.filter(Device.sn == sn_val).first()
        if d is not None:
            return f"sn:{sn_val.upper()}"
    return None


def _tombstoned_port(session: Session, node_id: str | None,
                     usb_serial: str | None = None,
                     com_name: str | None = None) -> str | None:
    """端口级忽略名单命中（0.54.40）：port:<node_id>:<usb_serial 或 com_name>。"""
    key = comres_port_tombstone_key(node_id, usb_serial=usb_serial,
                                    com_name=com_name)
    if not key:
        return None
    row = (
        session.query(ComresDeviceTombstone)
        .filter(ComresDeviceTombstone.match_key == key)
        .first()
    )
    return row.match_key if row is not None else None


def _revive_retired_device(device: "Device") -> "Device":
    """复活 retired 设备：与 catalog 注册命中已有记录一致，落 pending 并清 retired_at。

    不改 display_name / owner / register_channel / source / asset_tag 等业务字段。
    """
    device.status = DeviceStatus.PENDING
    device.retired_at = None
    return device


def _reuse_retired_by_identity(
    session: Session,
    mac: str | None = None,
    sn: str | None = None,
    ip: str | None = None,
) -> "Device | None":
    """按 MAC / SN / IP 在含 retired 的全表中找唯一 retired 记录并复活。

    - MAC：``mac_match_key`` 归一化后比较；占位 MAC 不作匹配键。
    - SN：精确匹配（strip）；
    - IP：仅在既无 mac 又无 sn 时才用，且要求唯一命中（多条不采用）。
      COMRes 心跳在无 sn/mac 时会提前 miss，不会走到本函数的 IP 分支；
      wirelog 建机可显式走 IP 唯一复活。
    命中唯一一条 retired → status=pending、retired_at=None；否则返回 None。
    """
    # 0.54.38 防御下沉：函数内部自查 tombstone/ignored，不依赖调用方先查
    # （防止未来新调用点绕过外层检查复活被忽略设备）
    if _tombstoned_identity(session, mac=mac, sn=sn):
        return None
    mac_key = mac_match_key(mac) if is_usable_mac(mac) else None
    if mac_key:
        hits = [
            d for d in session.query(Device)
            .filter(Device.mac.isnot(None), Device.status == DeviceStatus.RETIRED)
            .all()
            if is_usable_mac(d.mac) and mac_match_key(d.mac) == mac_key
        ]
        if len(hits) == 1:
            return _revive_retired_device(hits[0])
        if hits:
            return None
        # 无 retired MAC 命中：继续试 SN（调用方可能同时带了 sn）

    sn_val = (sn or "").strip() or None
    if sn_val:
        hits = (
            session.query(Device)
            .filter(Device.sn == sn_val, Device.status == DeviceStatus.RETIRED)
            .all()
        )
        if len(hits) == 1:
            return _revive_retired_device(hits[0])
        return None

    # IP：仅既无 mac 又无 sn 时才用；全表唯一命中且为 retired 才复活，
    # 多条不采用。COMRes 心跳在无 sn/mac 时提前 miss，不会走到此分支
    # （test：仅 IP 相同不复活）；wirelog 建机可显式走唯一 IP 复活。
    ip_val = (ip or "").strip() or None
    if ip_val and not mac_key and not sn_val:
        all_ip = session.query(Device).filter(Device.ip == ip_val).all()
        if len(all_ip) == 1 and str(all_ip[0].status) == DeviceStatus.RETIRED:
            return _revive_retired_device(all_ip[0])
    return None


def _match_device(session: Session, port: dict, local_ip: str | None):
    """按 MAC → SN → IP 优先级匹配 device。返回 (device|None, basis)。

    候选顺序：fingerprint.identity.mac → port.mac/shell_mac → identity.sn →
    port.sn → identity.ip / port.ip / shell_ip / local_ip / endpoint host。
    来自 fingerprint.identity 的命中 basis 为 fp_mac / fp_sn / fp_ip。
    所有候选排除 status=retired；MAC 两侧统一 ``mac_match_key`` 归一化；
    占位 MAC 跳过。
    """
    ident = _fp_identity(port)

    fp_mac_raw = (ident.get("mac") or "").strip()
    fp_mac_key = mac_match_key(fp_mac_raw) if is_usable_mac(fp_mac_raw) else None
    if fp_mac_key:
        device = _device_by_mac_key(session, fp_mac_key)
        if device is not None:
            return device, "fp_mac"

    mac_raw = (port.get("mac") or port.get("shell_mac") or "").strip()
    mac_key = mac_match_key(mac_raw) if is_usable_mac(mac_raw) else None
    if mac_key and mac_key != fp_mac_key:
        device = _device_by_mac_key(session, mac_key)
        if device is not None:
            return device, "mac"

    fp_sn = (ident.get("sn") or "").strip()
    if fp_sn:
        device = _device_by_sn(session, fp_sn)
        if device is not None:
            return device, "fp_sn"

    port_sn = (port.get("sn") or "").strip()
    # 上报方带了 usb_serial → port.sn 是适配器序列号，不参与设备匹配
    if port_sn and not port.get("usb_serial"):
        device = _device_by_sn(session, port_sn)
        if device is not None:
            return device, "sn"

    fp_ip = (ident.get("ip") or "").strip()
    port_ip = (port.get("ip") or port.get("shell_ip") or "").strip()
    fallback_ip = (local_ip or "").strip()
    endpoint_ip = ""
    if port.get("endpoint"):
        try:
            endpoint_ip, _ = parse_endpoint(str(port["endpoint"]))
            endpoint_ip = (endpoint_ip or "").strip()
        except SerialConfigError:
            endpoint_ip = ""

    # IP 候选：identity.ip 优先（fp_ip），否则 port/local/endpoint（ip）
    if fp_ip:
        device = _device_by_ip(session, fp_ip)
        if device is not None:
            return device, "fp_ip"

    for cand in (port_ip, fallback_ip, endpoint_ip):
        if cand and cand != fp_ip:
            device = _device_by_ip(session, cand)
            if device is not None:
                return device, "ip"

    return None, "miss"


def _next_slot(session: Session, node_id: str) -> int:
    rows = (session.query(WireLogPortBinding.slot)
            .filter_by(node_id=node_id).all())
    used = {r[0] for r in rows}
    slot = 1
    while slot in used:
        slot += 1
    return slot


def _find_binding(session, node_id: str, *, com_key=None, slot=None,
                  com=None, endpoint=None, ip=None):
    q = session.query(WireLogPortBinding).filter_by(node_id=node_id)
    if com_key:
        return q.filter_by(com_key=com_key).one_or_none()
    if endpoint is not None or ip is not None:
        ep = _validate_endpoint(endpoint) if endpoint is not None else None
        host, port = _parse_ip_port(ep or None, ip)
        key = make_com_key(host, port)
        if key:
            hit = q.filter_by(com_key=key).one_or_none()
            if hit is not None:
                return hit
    if com:
        hit = q.filter(WireLogPortBinding.com_name == str(com).strip()).first()
        if hit is not None:
            return hit
    if slot is not None:
        return q.filter_by(slot=int(slot)).one_or_none()
    return None


def _endpoint_online_window_s() -> int:
    """对方 last_seen「仍算更新」的窗口：与 prune stale 口径一致。"""
    from app.domain.comres_prune import stale_timeout_s
    return stale_timeout_s()


def _holder_endpoint_active(other: WireLogPortBinding,
                            other_node: WireLogNode | None,
                            *, now=None, window_s: int | None = None) -> bool:
    """占位方是否仍构成真冲突（F5）。

    仅当：节点 online，且 binding 非 inactive，且 last_checked_at 在活跃窗口内。
    """
    now = now or utcnow()
    window_s = window_s if window_s is not None else _endpoint_online_window_s()
    if other_node is None or (other_node.status or "") != "online":
        return False
    hs = (other.health_state or "").lower()
    if hs in _INACTIVE_HEALTH:
        return False
    checked = other.last_checked_at
    if checked is None:
        return False
    return (now - checked).total_seconds() <= window_s


def _resolve_endpoint_exclusivity(session: Session, node: WireLogNode,
                                  host: str | None, tcp_port: int | None,
                                  com_key: str | None) -> str | None:
    """端点独占：ip 非空时 (ip, tcp_port) 全局唯一。

    返回 None 表示可进池；返回 \"endpoint_conflict\" 表示对方仍活跃占位。
    F5：对方非 online / health 非活跃 / last_checked 过期 → 接管（superseded +
    ``comres_endpoint_takeover``）；已 superseded 的不重复写 takeover（幂等）。
    """
    if not host or tcp_port is None or not com_key:
        return None
    others = (
        session.query(WireLogPortBinding)
        .filter((WireLogPortBinding.com_key == com_key)
                | (WireLogPortBinding.tcp_port == tcp_port)
                | WireLogPortBinding.tcp_port.is_(None))
        .filter(WireLogPortBinding.node_id != node.node_id)
        .all()
    )
    if not others:
        return None

    now = utcnow()
    window = _endpoint_online_window_s()
    conflict = False
    for other in others:
        if not (ownership.endpoint_match(other.com_key, com_key)
                or ownership.endpoint_match(other.endpoint, com_key)):
            continue
        hs = (other.health_state or "").lower()
        if hs == "superseded":
            continue
        other_node = session.get(WireLogNode, other.node_id)
        if (_is_allocated(other) or (other.bound_device_id and other.bound_device_id in netid.active_ids(session))
                or _holder_endpoint_active(other, other_node, now=now, window_s=window)):
            conflict = True
            continue
        # 失效占位 → 接管
        was = other.health_state
        node_status = other_node.status if other_node else None
        reason = "holder_not_online"
        if other_node is not None and (other_node.status or "") == "online":
            if hs in _INACTIVE_HEALTH:
                reason = "holder_inactive_health"
            else:
                reason = "holder_last_checked_stale"
        other.health_state = "superseded"
        _audit(session, other.node_id, "comres_endpoint_takeover",
               actor=node.node_id, result="ok", detail={
                   "com_key": com_key,
                   "com": other.com_name,
                   "ip": host,
                   "tcp_port": int(tcp_port),
                   "by_node": node.node_id,
                   "was_health_state": was,
                   "holder_node_status": node_status,
                   "holder_last_checked_at": (
                       other.last_checked_at.isoformat()
                       if other.last_checked_at else None
                   ),
                   "reason": reason,
               })
    return "endpoint_conflict" if conflict else None


def _upsert_comres_binding(session, node: WireLogNode, port: dict,
                           local_ip: str | None
                           ) -> tuple[WireLogPortBinding | dict, bool]:
    """按 (node_id, com) upsert；端点冲突时返回 (dict(reason=endpoint_conflict), False)。

    第二返回值 needs_reach_probe：新建或 endpoint/tcp_port 相对上次变化时为 True。
    保留 slot / com_key 兼容旧唯一约束。
    """
    raw_ep = port.get("endpoint")
    if "endpoint" in port:
        ep = _validate_endpoint(raw_ep)
        # 空串落库为 None（与 wirelog 口径一致）
        ep_store = ep if ep else None
    else:
        ep_store = None
        ep = None

    host, tcp_port = _parse_ip_port(ep_store, local_ip or node.ip)
    if "endpoint" in port and ep_store:
        host, tcp_port = parse_endpoint(ep_store)
    com_key = make_com_key(host, tcp_port)

    com = port.get("com") or port.get("port_name") or port.get("com_name") or port.get("tty")
    com_name = str(com).strip() if com else None

    # 端点独占：冲突则本端口不进池
    conflict = _resolve_endpoint_exclusivity(session, node, host, tcp_port, com_key)
    if conflict:
        _audit(session, node.node_id, "comres_endpoint_conflict",
               result="conflict", detail={
                   "com": com_name, "com_key": com_key, "endpoint": ep_store,
                   "reason": conflict,
               })
        return ({
            "com": com_name,
            "slot": port.get("slot"),
            "endpoint": ep_store,
            "allocated": False,
            "allocated_by": None,
            "tcp_port": int(tcp_port) if tcp_port is not None else None,
            "com_key": com_key,
            "health_state": None,
            "bound_device_id": None,
            "reason": conflict,
        }, False)

    slot_raw = port.get("slot")
    binding = None
    # t942：优先按 (node_id, com) 定位，同 com 覆盖
    if com_name:
        binding = next((p for p in session.query(WireLogPortBinding).filter_by(node_id=node.node_id)
                        if ownership.normalize(p.com_name) == ownership.normalize(com_name)), None)
    if binding is None and com_key:
        binding = next((p for p in session.query(WireLogPortBinding).filter_by(node_id=node.node_id)
                        if ownership.endpoint_match(p.com_key or p.endpoint, com_key)), None)
    if binding is None and slot_raw is not None:
        binding = (session.query(WireLogPortBinding)
                   .filter_by(node_id=node.node_id, slot=int(slot_raw))
                   .one_or_none())
    is_new = binding is None
    old_endpoint = None if is_new else binding.endpoint
    old_tcp_port = None if is_new else binding.tcp_port
    if binding is None:
        slot = int(slot_raw) if slot_raw is not None else _next_slot(session, node.node_id)
        binding = WireLogPortBinding(node_id=node.node_id, slot=slot)
        session.add(binding)

    if "endpoint" in port:
        binding.endpoint = ep_store
    if tcp_port is not None:
        binding.tcp_port = int(tcp_port)
    if com_key:
        binding.com_key = com_key

    if com_name:
        ownership.guard_name(session, binding, com_name)
        binding.com_name = com_name
    if port.get("tty"):
        binding.tty_name = str(port["tty"]).strip()
    elif com_name and not binding.tty_name:
        binding.tty_name = com_name
    if port.get("baud") is not None:
        baud = int(port["baud"])
        if baud <= 0:
            raise DomainError("COMRES_BAD_BAUD", f"baud 必须 > 0: {baud}")
        binding.baud = baud
    # 再次上报即恢复 online（含从 offline/stale/superseded 恢复）；显式 health_state 优先
    if port.get("health_state"):
        binding.health_state = str(port["health_state"])
    else:
        binding.health_state = "online"
    if port.get("probe") is not None:
        binding.probe_json = json.dumps(port["probe"], ensure_ascii=False)[:8000]
    # 顶层 mac/ip 仍按既有口径写入；fingerprint.identity 仅在 shell_* 为空时回填
    if port.get("shell_mac") or port.get("mac"):
        binding.shell_mac = str(port.get("shell_mac") or port.get("mac")).strip().lower()
    if port.get("shell_ip") or port.get("ip"):
        binding.shell_ip = str(port.get("shell_ip") or port.get("ip")).strip()
    binding.shell_reachable = bool(port.get("shell_reachable"))
    binding.link_state = None
    if port.get("link_state") is not None:
        ls = str(port.get("link_state") or "").strip().lower() or None
        binding.link_state = ls
    _persist_fingerprint(session, binding, port)
    _enrich_port_from_fingerprint(port)
    binding.last_checked_at = utcnow()
    stamp, rejected, boundary, invalidate = _link_observation(port, binding.last_checked_at, binding)
    binding.link_checked_at = stamp

    # 新建或 endpoint/tcp_port 变化 → 需要即时探测；变化时先清旧 reach_*，避免残留
    endpoint_changed = (
        is_new
        or canonical_endpoint(old_endpoint) != canonical_endpoint(binding.endpoint)
        or old_tcp_port != binding.tcp_port
    )
    needs_probe = bool((endpoint_changed or invalidate) and (binding.endpoint or "").strip())
    if is_new:
        binding.link_rejected_until, binding.link_rejected_at = rejected, boundary
    else:
        session.flush()
        values = _heartbeat_evidence(literal(stamp), literal(binding.last_checked_at), endpoint_changed)
        session.execute(update(WireLogPortBinding).where(WireLogPortBinding.id == binding.id)
                        .values(**values).execution_options(synchronize_session=False))
        session.refresh(binding, attribute_names=list(values))
    return binding, needs_probe


def _heartbeat_evidence(stamp, now, moved):
    """Evaluate against the row at UPDATE time, including ON CONFLICT retries."""
    b = WireLogPortBinding
    future = stamp > now
    legacy = and_(b.link_rejected_until.isnot(None), b.link_rejected_at.is_(None))
    advance = and_(future, or_(b.link_rejected_at.is_(None), now > b.link_rejected_at))
    clear = or_(moved, legacy, and_(future, or_(b.reach_checked_at.is_(None),
                                               b.reach_checked_at <= now)))
    return {
        "link_rejected_until": case(
            (and_(future, or_(b.link_rejected_until.is_(None), stamp > b.link_rejected_until)), stamp),
            else_=b.link_rejected_until),
        "link_rejected_at": case((or_(legacy, advance), now), else_=b.link_rejected_at),
        **{field: case((clear, None), else_=getattr(b, field))
           for field in ("reach_ok", "reach_checked_at", "reach_error")},
    }


def _link_observation(port, now, binding):
    from app.domain.serial_link import _parse_ts
    stamp = None
    if "link_checked_at" in port:
        stamp = _parse_ts(port["link_checked_at"]) or datetime.min
    # Even a small positive skew can straddle a grant. Remember the largest
    # rejected stamp across missing fields and replays after wall-clock catch-up.
    rejected = binding.link_rejected_until if binding else None
    boundary = binding.link_rejected_at if binding else None
    # Every future report invalidates cached probes, even repeated/lower stamps.
    # After clock catch-up the stored cutoff still blocks replay of hub evidence.
    future = stamp is not None and stamp > now
    invalidate = future or (rejected is not None and boundary is None)
    if future:
        rejected = max(rejected or stamp, stamp)
    if invalidate:
        boundary = max(boundary or now, now)
    return stamp, rejected, boundary, invalidate


def _bulk_upsert_comres_bindings(
    session: Session,
    node: WireLogNode,
    ports_in: list,
    local_ip: str | None,
) -> tuple[list, list[WireLogPortBinding]]:
    """每节点批量 upsert（SQLite ON CONFLICT(node_id, com_key) DO UPDATE）。

    返回 ``(touched, probe_candidates)``；touched 与 ports_in 同序（可含
    endpoint_conflict dict）。已有行 com_key 空/变更、或无 com_key 时回退 ORM。
    """
    if session.get_bind().dialect.name == "postgresql":
        from sqlalchemy.dialects.postgresql import insert as upsert
    else:
        from sqlalchemy.dialects.sqlite import insert as upsert

    if not ports_in:
        return [], []

    existing = (
        session.query(WireLogPortBinding)
        .filter_by(node_id=node.node_id)
        .all()
    )
    by_com: dict[str, WireLogPortBinding] = {}
    by_key: dict[str, WireLogPortBinding] = {}
    by_slot: dict[int, WireLogPortBinding] = {}
    used_slots: set[int] = set()
    for b in existing:
        if b.com_name:
            by_com[ownership.normalize(b.com_name).lower()] = b
        if b.com_key or b.endpoint:
            by_key[canonical_endpoint(b.com_key or b.endpoint)] = b
        if b.slot is not None:
            by_slot[int(b.slot)] = b
            used_slots.add(int(b.slot))

    def _alloc_slot(prefer: int | None) -> int:
        if prefer is not None and prefer not in used_slots:
            used_slots.add(prefer)
            return prefer
        slot = 1
        while slot in used_slots:
            slot += 1
        used_slots.add(slot)
        return slot

    now = utcnow()
    # 与 ports_in 对齐的占位；批量写后再填 binding
    placeholders: list = [None] * len(ports_in)
    probe_flags: list[bool] = [False] * len(ports_in)
    equivalent_pairs = set()
    upsert_rows: list[dict] = []
    upsert_indexes: list[int] = []  # ports_in 下标
    orm_indexes: list[int] = []

    busy = netid.active_ids(session) if existing else set()
    protected = netid.protected_bindings(session, existing, busy)
    for idx, port in enumerate(ports_in):
        raw_ep = port.get("endpoint")
        if "endpoint" in port:
            ep = _validate_endpoint(raw_ep)
            ep_store = ep if ep else None
        else:
            ep_store = None

        host, tcp_port = _parse_ip_port(ep_store, local_ip or node.ip)
        if "endpoint" in port and ep_store:
            try:
                host, tcp_port = parse_endpoint(ep_store)
            except SerialConfigError:
                pass
        com_key = make_com_key(host, tcp_port)
        if not com_key and port.get("com_key"):
            com_key = str(port.get("com_key")).strip() or None

        com_name = _port_com_name(port) or None

        conflict = _resolve_endpoint_exclusivity(
            session, node, host, tcp_port, com_key,
        )
        if conflict:
            _audit(session, node.node_id, "comres_endpoint_conflict",
                   result="conflict", detail={
                       "com": com_name, "com_key": com_key, "endpoint": ep_store,
                       "reason": conflict,
                   })
            placeholders[idx] = {
                "com": com_name,
                "slot": port.get("slot"),
                "endpoint": ep_store,
                "allocated": False,
                "allocated_by": None,
                "tcp_port": int(tcp_port) if tcp_port is not None else None,
                "com_key": com_key,
                "health_state": None,
                "bound_device_id": None,
                "reason": conflict,
            }
            continue

        slot_raw = port.get("slot")
        prefer_slot = int(slot_raw) if slot_raw is not None else None
        binding = None
        if com_name and com_name.lower() in by_com:
            binding = by_com[com_name.lower()]
        elif com_key and canonical_endpoint(com_key) in by_key:
            binding = by_key[canonical_endpoint(com_key)]
        elif prefer_slot is not None and prefer_slot in by_slot:
            binding = by_slot[prefer_slot]

        if binding and (binding.id in protected or _is_allocated(binding)):
            port["_decision"] = "in_use"
            # 在租期间仅刷新链路，新 COM/端点/指纹不能替换当前资源。
            if ((com_name and com_name != binding.com_name)
                    or ("endpoint" in port and canonical_endpoint(ep_store) != canonical_endpoint(binding.endpoint))):
                placeholders[idx] = binding
                continue
            for field in ("fingerprint", "mac", "ip", "shell_mac", "shell_ip", "probe", "baud"):
                port.pop(field, None)

        if binding:
            ownership.guard_name(session, binding, com_name)
        # 无 com_key，或已有行 com_key 空/变更 → ORM（保 slot/com 身份）
        if not com_key or (
            binding is not None
            and (
                not binding.com_key
                or binding.com_key != com_key
            )
        ):
            orm_indexes.append(idx)
            continue

        is_new = binding is None
        old_endpoint = None if is_new else binding.endpoint
        old_tcp_port = None if is_new else binding.tcp_port
        slot = _alloc_slot(prefer_slot) if is_new else int(binding.slot)

        baud = 115200 if is_new else (binding.baud or 115200)
        if port.get("baud") is not None:
            baud = int(port["baud"])
            if baud <= 0:
                raise DomainError("COMRES_BAD_BAUD", f"baud 必须 > 0: {baud}")

        health_state = (
            str(port["health_state"]) if port.get("health_state") else "online"
        )

        if port.get("tty"):
            tty_name = str(port["tty"]).strip()
        elif com_name and (is_new or not (binding.tty_name or "")):
            tty_name = com_name
        else:
            tty_name = None if is_new else binding.tty_name

        if port.get("shell_mac") or port.get("mac"):
            shell_mac = str(port.get("shell_mac") or port.get("mac")).strip().lower()
        else:
            shell_mac = None if is_new else binding.shell_mac

        if port.get("shell_ip") or port.get("ip"):
            shell_ip = str(port.get("shell_ip") or port.get("ip")).strip()
        else:
            shell_ip = None if is_new else binding.shell_ip

        if "shell_reachable" in port:
            shell_reachable = bool(port["shell_reachable"])
        else:
            shell_reachable = False

        if port.get("link_state") is not None:
            link_state = str(port.get("link_state") or "").strip().lower() or None
        else:
            link_state = None

        if port.get("probe") is not None:
            probe_json = json.dumps(port["probe"], ensure_ascii=False)[:8000]
        else:
            probe_json = None if is_new else binding.probe_json

        fingerprint_json = None if is_new else binding.fingerprint_json
        fp = port.get("fingerprint")
        fp_new_json = None
        if isinstance(fp, dict) and _fingerprint_has_content(fp):
            fp_new_json = json.dumps(fp, ensure_ascii=False)[:64000]
        if fp_new_json is not None and fp_new_json != fingerprint_json:
            # 与 ORM 路径 _persist_fingerprint 对齐：内容变化时写审计。
            # wl_audit 不属 wl_port_binding 写语句，不影响 ≤2 目标。
            old_fp = _parse_fingerprint_json(fingerprint_json)
            _audit(session, node.node_id, "comres_fingerprint_update",
                   result="ok", detail={
                       "com": com_name,
                       "com_key": com_key,
                       "slot": slot,
                       "first": is_new or binding is None,
                       "cleared_fields": _fp_cleared_fields(old_fp, fp),
                       "verdict": fp.get("verdict"),
                       "schema": fp.get("schema"),
                   })
            fingerprint_json = fp_new_json
        elif fp_new_json is not None:
            fingerprint_json = fp_new_json
        if fp_new_json is not None:
            # identity 回填 shell_*（仅当前值为空），与 _backfill_shell_from_identity 对齐
            ident = fp.get("identity") if isinstance(fp.get("identity"), dict) else {}
            id_mac = (ident.get("mac") or "").strip().lower()
            id_ip = (ident.get("ip") or "").strip()
            if id_mac and not shell_mac:
                shell_mac = id_mac
            if id_ip and not shell_ip:
                shell_ip = id_ip

        endpoint_for_row = (
            ep_store if "endpoint" in port else (None if is_new else binding.endpoint)
        )
        tcp_for_row = (
            int(tcp_port) if tcp_port is not None
            else (None if is_new else binding.tcp_port)
        )
        endpoint_changed = is_new or canonical_endpoint(old_endpoint) != canonical_endpoint(endpoint_for_row)
        if not endpoint_changed and old_endpoint != endpoint_for_row:
            equivalent_pairs.add((old_endpoint, endpoint_for_row))
        endpoint_changed = endpoint_changed or old_tcp_port != tcp_for_row
        stamp, rejected, boundary, invalidate = _link_observation(port, now, binding)
        needs_probe = bool((endpoint_changed or invalidate) and (endpoint_for_row or "").strip())
        probe_flags[idx] = needs_probe

        upsert_rows.append({
            "node_id": node.node_id,
            "slot": slot,
            "endpoint": endpoint_for_row,
            "tcp_port": tcp_for_row,
            "com_key": com_key,
            "com_name": com_name,
            "tty_name": tty_name,
            "baud": baud,
            "health_state": health_state,
            "probe_json": probe_json,
            "shell_mac": shell_mac,
            "shell_ip": shell_ip,
            "shell_reachable": shell_reachable,
            "link_state": link_state,
            "link_checked_at": stamp,
            "link_rejected_until": rejected,
            "link_rejected_at": boundary,
            "fingerprint_json": fingerprint_json,
            "last_checked_at": now,
            "bound_device_id": None if is_new else binding.bound_device_id,
            "allocated_by": None if is_new else binding.allocated_by,
            "allocated_at": None if is_new else binding.allocated_at,
            "allocated_expire": None if is_new else binding.allocated_expire,
            "probe_fail_streak": (
                0 if is_new else int(getattr(binding, "probe_fail_streak", 0) or 0)
            ),
            "detached_by_node": (
                False if is_new else bool(getattr(binding, "detached_by_node", False))
            ),
            "detached_at": None if is_new else binding.detached_at,
            "detached_reason": None if is_new else binding.detached_reason,
        })
        upsert_indexes.append(idx)
        # 预占 slot / 索引，避免同批冲突
        by_key[canonical_endpoint(com_key)] = binding  # type: ignore[assignment]
        if com_name:
            by_com[com_name.lower()] = binding  # type: ignore[assignment]
        by_slot[slot] = binding  # type: ignore[assignment]

    if upsert_rows:
        stmt = upsert(WireLogPortBinding).values(upsert_rows)
        excluded = stmt.excluded
        # lock_nodes 刷新过历史写法。只豁免当前行与 excluded 仍符合的等价对，
        # 不能把 Python 快照上的“未迁移”直接套到冲突行。
        endpoint_moved = WireLogPortBinding.endpoint.is_distinct_from(excluded.endpoint)
        if equivalent_pairs:
            same = or_(*(and_(WireLogPortBinding.endpoint.is_not_distinct_from(old),
                              excluded.endpoint.is_not_distinct_from(new))
                         for old, new in equivalent_pairs))
            endpoint_moved = and_(endpoint_moved, not_(same))
        stmt = stmt.on_conflict_do_update(
            index_elements=["node_id", "com_key"],
            set_={
                "ownership_version": case(
                    (or_(endpoint_moved, WireLogPortBinding.slot.is_distinct_from(excluded.slot),
                         WireLogPortBinding.com_name.is_distinct_from(excluded.com_name)),
                     func.coalesce(WireLogPortBinding.ownership_version, 0) + 1),
                    else_=WireLogPortBinding.ownership_version,
                ),
                "slot": excluded.slot,
                "endpoint": excluded.endpoint,
                "tcp_port": excluded.tcp_port,
                "com_name": excluded.com_name,
                "tty_name": excluded.tty_name,
                "baud": excluded.baud,
                "health_state": excluded.health_state,
                "probe_json": excluded.probe_json,
                "shell_mac": excluded.shell_mac,
                "shell_ip": excluded.shell_ip,
                "shell_reachable": excluded.shell_reachable,
                "link_state": excluded.link_state,
                "link_checked_at": excluded.link_checked_at,
                **_heartbeat_evidence(excluded.link_checked_at, excluded.last_checked_at, or_(
                    endpoint_moved,
                    WireLogPortBinding.tcp_port.is_distinct_from(excluded.tcp_port),
                )),
                "fingerprint_json": excluded.fingerprint_json,
                "last_checked_at": excluded.last_checked_at,
            },
        )
        session.execute(stmt)
        # 不能用 expire_all()：它会丢弃 node 上尚未 flush 的 status/config_json
        # 等改动（register/heartbeat 在调用本函数前已设置）。批量行只用
        # populate_existing() 刷新 identity map 中受影响的 binding。
        keys = [r["com_key"] for r in upsert_rows]
        loaded = (
            session.query(WireLogPortBinding)
            .populate_existing()
            .filter_by(node_id=node.node_id)
            .filter(WireLogPortBinding.com_key.in_(keys))
            .all()
        )
        by_loaded = {b.com_key: b for b in loaded if b.com_key}
        for i, row in zip(upsert_indexes, upsert_rows):
            placeholders[i] = by_loaded.get(row["com_key"])

    probe_candidates: list[WireLogPortBinding] = []
    for idx in orm_indexes:
        binding, needs_probe = _upsert_comres_binding(
            session, node, ports_in[idx], local_ip,
        )
        placeholders[idx] = binding
        if not isinstance(binding, dict) and needs_probe:
            probe_candidates.append(binding)

    touched: list = []
    for idx, item in enumerate(placeholders):
        if item is None:
            raise DomainError(
                "COMRES_UPSERT_FAILED",
                f"ports[{idx}] 批量 upsert 后未找到绑定",
            )
        touched.append(item)
        if (
            not isinstance(item, dict)
            and probe_flags[idx]
            and item not in probe_candidates
        ):
            probe_candidates.append(item)

    return touched, probe_candidates


def _port_identity(port: dict) -> tuple[str | None, str | None, str | None]:
    """从 port 提取 (sn, mac, ip)；优先 fingerprint.identity，缺失为 None。

    身份优先级：fingerprint.identity.sn（板子 shell 读到的设备 SN）> 显式
    ``device_sn`` > ``port.sn``。但上报方若带了 ``usb_serial``，说明它已明确区分
    「适配器序列号 vs 设备序列号」，此时 ``port.sn`` 是适配器序列号，不算设备身份。
    """
    ident = _fp_identity(port)
    port_sn = (port.get("sn") or "").strip()
    if port_sn and port.get("usb_serial"):
        port_sn = ""
    sn = board_sn(ident.get("sn") or port.get("device_sn") or port_sn)
    mac = (ident.get("mac") or port.get("mac") or port.get("shell_mac") or "").strip().lower() or None
    ip = (ident.get("ip") or port.get("ip") or port.get("shell_ip") or "").strip() or None
    return sn, mac, ip


def _enrich_port_from_fingerprint(port: dict) -> None:
    """兼容旧字段：identity 有值时回填 port.sn/mac/ip（仅原值为空时）。"""
    ident = _fp_identity(port)
    if not ident:
        return
    for key in ("sn", "mac", "ip"):
        cur = (port.get(key) or "").strip()
        if cur:
            continue
        val = (ident.get(key) or "").strip()
        if not val:
            continue
        port[key] = val.lower() if key == "mac" else val


def _fp_leaf_values(obj, prefix: str = "") -> dict[str, str]:
    """扁平化 fingerprint 叶子字符串；用于审计 cleared_fields。"""
    out: dict[str, str] = {}
    if isinstance(obj, dict):
        for k, v in obj.items():
            path = f"{prefix}.{k}" if prefix else str(k)
            if isinstance(v, (dict, list)):
                out.update(_fp_leaf_values(v, path))
            elif v is None:
                continue
            else:
                s = str(v).strip()
                if s:
                    out[path] = s
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            path = f"{prefix}[{i}]"
            if isinstance(v, (dict, list)):
                out.update(_fp_leaf_values(v, path))
            elif v is None:
                continue
            else:
                s = str(v).strip()
                if s:
                    out[path] = s
    return out


def _fp_cleared_fields(old_fp: dict | None, new_fp: dict | None) -> list[str]:
    """返回从有值变为空的字段路径（避免审计写全文）。"""
    old_leaves = _fp_leaf_values(old_fp or {})
    new_leaves = _fp_leaf_values(new_fp or {})
    return sorted(k for k in old_leaves if k not in new_leaves)


def _parse_fingerprint_json(raw: str | None):
    if not raw:
        return None
    try:
        val = json.loads(raw)
    except (ValueError, TypeError):
        return None
    return val if isinstance(val, dict) else None


def _fingerprint_has_content(fp: dict) -> bool:
    """指纹必须有身份或系统字段才算有效；空壳（只有 schema/verdict）一律不落库。"""
    if not isinstance(fp, dict):
        return False
    ident = fp.get("identity") if isinstance(fp.get("identity"), dict) else {}
    sysd = fp.get("system") if isinstance(fp.get("system"), dict) else {}
    for key in ("mac", "sn", "ip"):
        if str(ident.get(key) or "").strip():
            return True
    for key in ("os", "kernel", "hostname", "project", "model", "build_info",
                "uname", "proc_version"):
        if str(sysd.get(key) or "").strip():
            return True
    return bool(fp.get("net"))


def _persist_fingerprint(session: Session, binding: WireLogPortBinding,
                         port: dict) -> None:
    """带有效 fingerprint 则落库；空壳/缺失保留旧值。identity 回填 shell_*（仅空时）。"""
    fp = port.get("fingerprint")
    if fp is None:
        return
    if not isinstance(fp, dict):
        return
    if not _fingerprint_has_content(fp):
        return

    new_json = json.dumps(fp, ensure_ascii=False)
    if len(new_json) > 64000:
        new_json = new_json[:64000]
    old_raw = binding.fingerprint_json
    if old_raw == new_json:
        # 仍尝试回填 shell_*（可能此前未落）
        _backfill_shell_from_identity(binding, fp)
        return

    old_fp = _parse_fingerprint_json(old_raw)
    cleared = _fp_cleared_fields(old_fp, fp)
    binding.fingerprint_json = new_json
    _backfill_shell_from_identity(binding, fp)
    _audit(session, binding.node_id, "comres_fingerprint_update",
           result="ok", detail={
               "com": binding.com_name,
               "com_key": binding.com_key,
               "slot": binding.slot,
               "first": old_raw is None,
               "cleared_fields": cleared,
               "verdict": fp.get("verdict"),
               "schema": fp.get("schema"),
           })


def _backfill_shell_from_identity(binding: WireLogPortBinding, fp: dict) -> None:
    ident = fp.get("identity") if isinstance(fp.get("identity"), dict) else {}
    mac = (ident.get("mac") or "").strip().lower()
    ip = (ident.get("ip") or "").strip()
    if mac and not binding.shell_mac:
        binding.shell_mac = mac
    if ip and not binding.shell_ip:
        binding.shell_ip = ip


def _fill_device_missing(session: Session, device: Device, port: dict) -> list[str]:
    """仅回填设备缺失字段；返回实际写入的字段名。"""
    sn, mac, ip = _port_identity(port)
    filled = []
    if sn and not device.sn and not _sn_taken_by_other(session, sn, device):
        device.sn = sn if _fp_identity(port).get("sn") else _sn_variants(sn)[-1]
        filled.append("sn")
    if is_usable_mac(mac) and not device.mac:
        device.mac = mac
        filled.append("mac")
    if ip and not device.ip:
        device.ip = ip
        filled.append("ip")
    return filled


def _create_device_from_port(session: Session, port: dict,
                             actor: str | None = None,
                             node_id: str | None = None) -> Device:
    """port 带设备身份（mac，或 fingerprint/device_sn 的 SN）时建档。

    ``port.sn`` 是 USB 适配器序列号，不算身份，避免造出 comres-<适配器SN> 这类假设备。
    INSERT 前含 retired 查重：同 mac/sn 已被占用则复用（复活）该记录，避免
    ``uq_device_mac`` / ``uq_device_sn`` 撞唯一索引导致心跳 500。
    0.54.40：把来源端口写进 device.eng_config.comres_origin（JSON 合并），
    便于移除占位时反查端口写端口级 tombstone。
    """
    sn, mac, ip = _port_identity(port)
    if sn and not is_usable_mac(mac):
        mac = None
    if not sn and not mac:
        raise DomainError("COMRES_NO_IDENTITY", "自动建档需要 sn 或 mac")
    # 0.54.38 / 1.0.1 防御下沉：设备级 + 端口级 tombstone 一律拒绝建档
    if _tombstoned_identity(session, mac=mac, sn=sn):
        raise DomainError(
            "COMRES_TOMBSTONED",
            f"设备已被忽略（tombstone/ignored），拒绝自动建档: sn={sn} mac={mac}",
        )
    com_val = str(port.get("com") or port.get("com_name") or "").strip() or None
    usv = str(port.get("usb_serial") or "").strip() or None
    if node_id and _tombstoned_port(
        session, node_id, usb_serial=usv, com_name=com_val,
    ):
        raise DomainError(
            "COMRES_PORT_TOMBSTONED",
            f"来源端口已被忽略，拒绝自动建档: node={node_id} "
            f"com={com_val} usb_serial={usv}",
        )
    # 兜底防撞：含 retired 的同 mac / 同 sn → 复用，不 INSERT
    reused = _reuse_retired_by_identity(session, mac=mac, sn=sn, ip=None)
    if reused is not None:
        return reused
    if mac:
        existed_mac = _device_by_mac_key(session, _mac_match_key(mac))
        if existed_mac is not None:
            return existed_mac
    if sn:
        existed = (session.query(Device).filter_by(sn=sn).first()
                   if _fp_identity(port).get("sn") else _device_by_sn(session, sn))
        if existed is not None:
            return existed
    now = utcnow()
    # 0.54.40：来源端口（node_id + COM + 适配器序列号），供移除占位时反查端口
    origin: dict = {}
    if node_id and str(node_id).strip():
        origin["node_id"] = str(node_id).strip()
    if com_val:
        origin["com_name"] = com_val
    if usv:
        origin["usb_serial"] = usv
    eng_config = None
    if origin:
        eng_config = {"comres_origin": origin}  # 新设备无既有 eng_config，直接写
    device = Device(
        device_id=new_device_id(),
        display_name=f"comres-{sn or mac}",
        sn=sn,
        mac=mac,
        ip=ip,
        owner=actor or "system",
        status=DeviceStatus.PENDING,
        health_level=HealthLevel.L0,
        registered_by=actor,
        register_channel=RegisterChannel.COMRES_TCP,
        source="serial",
        last_seen_at=now,
        created_at=now,
        eng_config=json.dumps(eng_config, ensure_ascii=False)
        if eng_config else None,
    )
    session.add(device)
    session.flush()
    return device


def _other_binding_for_device(session: Session, device_id: str,
                              exclude_binding_id: int | None):
    """同一 device 是否已被其它端口绑定（冲突判定）。"""
    q = (session.query(WireLogPortBinding)
         .filter(WireLogPortBinding.bound_device_id == device_id))
    if exclude_binding_id is not None:
        q = q.filter(WireLogPortBinding.id != exclude_binding_id)
    return q.first()


def _binding_identity_drifted(session, binding: WireLogPortBinding,
                              port: dict) -> bool:
    """端口上报的设备身份，和当前绑定设备是否已经对不上。

    - 有 MAC：MAC 不同即漂移（绑定设备 MAC 为空也算，交给重新匹配决定）；
    - 无 MAC 有 IP：IP 不同即漂移；
    - 都没有：不算漂移（沿用旧绑定）。
    """
    if not binding.bound_device_id:
        return False
    dev = session.get(Device, binding.bound_device_id)
    if dev is None:
        return False
    observed_sn = board_sn(_fp_identity(port).get("sn"))
    if observed_sn and observed_sn != dev.sn:
        return True
    mac = (port.get("mac") or port.get("shell_mac") or "").strip()
    if not mac:
        ident = _fp_identity(port)
        mac = (ident.get("mac") or "").strip()
    port_mac_key = _mac_match_key(mac)
    if port_mac_key:
        return _mac_match_key(dev.mac) != port_mac_key
    ip = (port.get("ip") or port.get("shell_ip") or "").strip()
    if ip:
        return (dev.ip or "").strip() != ip
    return False


def _retire_superseded_placeholder(session, device_id: str) -> None:
    """被更强身份顶掉的 comres 自动占位设备（comres-<适配器SN>）标记 retired。

    只处理 comres_tcp 通道、名字是 comres- 前缀、且当前没有任何端口绑定的占位，
    真设备（有 MAC / 有实际业务字段）不动。
    """
    dev = session.get(Device, device_id)
    if dev is None or dev.register_channel != RegisterChannel.COMRES_TCP:
        return
    if not str(dev.display_name or "").startswith("comres-"):
        return
    others = (session.query(WireLogPortBinding)
              .filter(WireLogPortBinding.bound_device_id == device_id).count())
    if others:
        return
    dev.status = DeviceStatus.RETIRED
    dev.retired_at = utcnow()
    _audit(session, "", "comres_placeholder_retired", result="ok",
           detail={"device_id": device_id, "display_name": dev.display_name})


def _is_comres_placeholder(session, device_id: str | None) -> bool:
    """该绑定是否指向 auto 建出来的 comres-<适配器SN> 占位设备。"""
    if not device_id:
        return False
    dev = session.query(Device).filter(Device.device_id == device_id).first()
    if dev is None:
        return False
    channel = str(getattr(dev, "register_channel", "") or "")
    name = str(getattr(dev, "display_name", "") or "")
    return channel.startswith("comres") or name.startswith("comres-")


# t1203：探测失败状态集合（累计 streak）；成功集合（归零）只含 probed
_PROBE_FAIL_STATES = frozenset({"open_failed", "no_response"})
_PROBE_OK_STATES = frozenset({"probed"})


def _history_identity_port(binding: WireLogPortBinding) -> dict | None:
    """从 binding.fingerprint_json 取历史 identity.mac/sn 合成匹配 port（不含 ip）。"""
    fp = _parse_fingerprint_json(binding.fingerprint_json)
    if not isinstance(fp, dict):
        return None
    ident = fp.get("identity")
    if not isinstance(ident, dict):
        return None
    mac = (ident.get("mac") or "").strip()
    sn = (ident.get("sn") or "").strip()
    if not mac and not sn:
        return None
    synthetic: dict = {"fingerprint": {"identity": {}}}
    if mac:
        synthetic["fingerprint"]["identity"]["mac"] = mac
    if sn:
        synthetic["fingerprint"]["identity"]["sn"] = sn
    return synthetic


def _history_identity_match(session: Session, binding: WireLogPortBinding,
                            local_ip: str | None):
    """历史指纹回退 B：仅按历史 mac/sn 重跑匹配；命中返回 (device, basis)。

    历史 IP 不采用（避免把旧网络位置当身份）；basis 用 fp_history_mac / fp_history_sn。
    """
    port = _history_identity_port(binding)
    if port is None:
        return None
    device, h_basis = _match_device(session, port, local_ip)
    if device is None:
        return None
    if h_basis in ("fp_mac", "mac"):
        return device, "fp_history_mac"
    if h_basis in ("fp_sn", "sn"):
        return device, "fp_history_sn"
    return None


def _probe_fail_keep_bound(session: Session, binding: WireLogPortBinding) -> bool:
    """唯一串口例外：设备无 ip / 无 adb_port，且没有被其它端口绑定时保留绑定。

    adb_port 非空（含 0 以外任意值）即视为有 ADB；其余情况照常解绑。
    """
    device_id = binding.bound_device_id
    if not device_id:
        return False
    if _other_binding_for_device(session, device_id, binding.id) is not None:
        return False
    dev = session.get(Device, device_id)
    if dev is None:
        return False
    if (dev.ip or "").strip():
        return False
    if dev.adb_port:
        return False
    return True


def _retire_orphan_placeholders(session, usb_serial: str | None) -> None:
    """清掉历史上以适配器 SN 造出来的孤儿占位（无任何端口绑定）。"""
    serial = str(usb_serial or "").rsplit(":", 1)[-1].strip()
    if not serial:
        return
    rows = (session.query(Device)
            .filter(Device.register_channel == RegisterChannel.COMRES_TCP)
            .filter(Device.sn == serial).all())
    for dev in rows:
        if str(dev.status) == str(DeviceStatus.RETIRED):
            continue
        bound = (session.query(WireLogPortBinding)
                 .filter(WireLogPortBinding.bound_device_id == dev.device_id).count())
        if bound:
            continue
        dev.status = DeviceStatus.RETIRED
        dev.retired_at = utcnow()
        _audit(session, "", "comres_placeholder_retired", result="ok",
               detail={"device_id": dev.device_id, "display_name": dev.display_name,
                       "reason": "orphan_serial", "serial": serial})


def placeholder_ttl_days() -> int:
    """陈旧自动占位 TTL（天）：settings/env 优先，非法/缺失回落常量。"""
    raw = getattr(settings, "comres_placeholder_ttl_days", None)
    try:
        val = int(raw) if raw is not None else COMRES_PLACEHOLDER_TTL_DAYS
    except (TypeError, ValueError):
        return COMRES_PLACEHOLDER_TTL_DAYS
    return val if val > 0 else COMRES_PLACEHOLDER_TTL_DAYS


def _is_auto_placeholder_actor(value: str | None) -> bool:
    """owner / registered_by 是否像自动占位写入（空/system/IP/node_id）。"""
    v = (value or "").strip().lower()
    if "@" in v:
        return False
    return bool(_AUTO_PLACEHOLDER_ACTOR_RE.match(v))


def retire_stale_placeholders(
    session: Session,
    *,
    days: int | None = None,
    limit: int = COMRES_PLACEHOLDER_RETIRE_LIMIT,
    actor: str = "prune",
    commit: bool = True,
) -> dict:
    """1.0.1：陈旧 comres 自动占位 → retired（不写 tombstone，可复用复活）。

    判定：register_channel=comres_tcp 且 display_name 以 comres- 开头，
    owner/registered_by 均为自动占位形态，无 active lease，status∈(pending,offline)，
    last_seen_at < now - TTL。单轮上限 limit（默认 200），幂等。
    """
    from app.constants import LeaseState
    from app.models import Lease

    ttl_days = int(days) if days is not None and int(days) > 0 else placeholder_ttl_days()
    cap = max(1, min(int(limit or COMRES_PLACEHOLDER_RETIRE_LIMIT), 1000))
    now = utcnow()
    cutoff = now - timedelta(days=ttl_days)
    candidates = (
        session.query(Device)
        .filter(Device.register_channel == RegisterChannel.COMRES_TCP)
        .filter(Device.status.in_([DeviceStatus.PENDING, DeviceStatus.OFFLINE]))
        .filter(Device.last_seen_at.isnot(None))
        .filter(Device.last_seen_at < cutoff)
        .order_by(Device.last_seen_at.asc())
        .limit(cap * 3)  # 预取后按 actor/lease 过滤，仍保证单轮 ≤cap
        .all()
    )
    scanned: list[dict] = []
    retired: list[dict] = []
    for d in candidates:
        if len(retired) >= cap:
            break
        if not str(d.display_name or "").startswith("comres-"):
            continue
        if not (
            _is_auto_placeholder_actor(d.owner)
            and _is_auto_placeholder_actor(d.registered_by)
        ):
            continue
        active = (
            session.query(Lease)
            .filter(Lease.device_id == d.device_id, Lease.state.in_(LeaseState.ACTIVE))
            .first()
        )
        if active is not None:
            continue
        brief = {
            "device_id": d.device_id,
            "display_name": d.display_name,
            "mac": d.mac,
            "sn": d.sn,
            "last_seen_at": (
                d.last_seen_at.isoformat() if d.last_seen_at else None
            ),
            "status": d.status,
        }
        scanned.append(brief)
        d.status = DeviceStatus.RETIRED
        d.retired_at = now
        audit_log.record(
            session, actor=actor, action="comres_placeholder_auto_retire",
            device_id=d.device_id,
            detail={
                "device_id": d.device_id,
                "display_name": d.display_name,
                "mac": d.mac,
                "sn": d.sn,
                "last_seen_at": brief["last_seen_at"],
                "ttl_days": ttl_days,
            },
        )
        retired.append({**brief, "status": DeviceStatus.RETIRED})
    if commit:
        session.commit()
    return {
        "ok": True,
        "ttl_days": ttl_days,
        "scanned": scanned,
        "retired": retired,
        "scanned_count": len(scanned),
        "retired_count": len(retired),
    }


def _android_wired(port):
    fp = port.get("fingerprint") or {}
    system = fp.get("system")
    return (bool(str(port.get("usb_serial") or "").strip())
            and (fp.get("pattern_id") == "android-console"
                 or (isinstance(system, dict) and str(system.get("os")).lower() == "android")))


def _same_wiring_origin(device, binding, port):
    """Android 本地管理 MAC 仅允许绑回同一节点、COM 与 USB 接线来源。"""
    from app.domain.catalog import _eng_config_dict
    origin = (_eng_config_dict(device) or {}).get("comres_origin")
    if not isinstance(origin, dict):
        return False
    node_id = str(binding.node_id or "").strip()
    com_name = str(binding.com_name or "").strip()
    usb = str(port.get("usb_serial") or getattr(binding, "usb_serial", None) or "").strip()
    if not (node_id and com_name and usb):
        return False
    return (
        str(origin.get("node_id") or "").strip() == node_id
        and str(origin.get("com_name") or "").strip() == com_name
        and str(origin.get("usb_serial") or "").strip() == usb
    )


def _wired_observation(port):
    """工厂默认或 Android 本地管理地址仅能证明当前接线。"""
    fp = port.get("fingerprint") or {}
    ident = _fp_identity(port)
    key = mac_match_key(ident.get("mac"))
    if (port.get("identity_state") != "fresh" or not key or not netid.local(key)
            or int(key[:2], 16) & 1 or (is_usable_mac(key) and not _android_wired(port))
            or len(set(bytes.fromhex(key))) < (2 if is_usable_mac(key) else 5)
            or fp.get("source") != "probe" or fp.get("verdict") not in ("ok", "partial")
            or ident.get("mac_iface") != "eth0" or not isinstance(fp.get("net"), list)):
        return None
    matches = [nic for nic in fp["net"] if isinstance(nic, dict) and nic.get("iface") == "eth0"]
    if len(matches) != 1 or mac_match_key(matches[0].get("mac")) != key:
        return None
    ip = matches[0].get("ip")
    return dict(iface="eth0", mac=netid.display_mac(key), ip=ip if netid.management_ip(ip) else None)


def _register_wired_observation(session, b, port, card, busy):
    # 接线身份不写入全局唯一的 Device.mac / sn，也不把板内网 IP 自动当成 ADB。
    from app.domain.debug_binding import serial_bound
    if not b.bound_device_id and serial_bound(session, b):
        return "virtual_device"
    usb = str(port.get("usb_serial") or "").strip()
    origin = dict(node_id=b.node_id, com_name=b.com_name, usb_serial=usb)
    # Android 可在重启时重置 eth0 地址。仅在本接线内复用待核实记录。
    android = _android_wired(port)
    scope = json.dumps([origin, "android-eth0" if android else card["mac"]], sort_keys=True).encode()
    did = "dev_" + hashlib.sha256(scope).hexdigest()[:20]
    if android and not session.get(Device, did):
        # 旧版按出厂 MAC 派生 ID。只恢复同一接线上的唯一实测档案。
        from app.domain.catalog import _eng_config_dict
        previous_ids = [d.device_id for d in session.query(Device).filter(
            Device.register_channel == RegisterChannel.COMRES_TCP,
            Device.status.notin_(netid.INACTIVE), Device.eng_config.contains('"wired_observation"'))
            if (_eng_config_dict(d) or {}).get("comres_origin") == origin]
        if len(previous_ids) > 1:
            return "network_conflict"
        if previous_ids:
            did = previous_ids[0]
    if _tombstoned_port(session, b.node_id, usb, b.com_name) or _tombstoned_identity(session, mac=card["mac"]):
        return "tombstoned"
    if did in busy:
        return "in_use"
    if b.bound_device_id and b.bound_device_id != did:
        return "network_conflict"
    d = session.get(Device, did)
    now = utcnow()
    config = dict(comres_origin=origin, wired_observation=card)
    if d is None:
        d = Device(device_id=did, display_name=f'{b.com_name} · eth0 {card["mac"]}',
                   owner="system", status=DeviceStatus.PENDING, health_level=HealthLevel.L0,
                   register_channel=RegisterChannel.COMRES_TCP, source="serial",
                   created_at=now, eng_config=json.dumps(config))
        session.add(d)
        _audit(session, b.node_id, "comres_device_register", detail={
            "basis": "wired_port", "device_id": did, "com": b.com_name, "mac": card["mac"]})
    else:
        from app.domain.catalog import _eng_config_dict
        existing = _eng_config_dict(d)
        if (d.status in netid.INACTIVE or d.locked or d.mac or d.sn
                or not isinstance(existing, dict) or existing.get("comres_origin") != origin
                or _other_binding_for_device(session, did, b.id) is not None):
            return "network_conflict"
        previous = existing.get("wired_observation") or {}
        if previous.get("mac") != card["mac"]:
            if d.status != DeviceStatus.PENDING or existing.get("manual_identity") or d.ip or d.model_class:
                return "network_conflict"
            try:
                netid.lock_idle(session, {did})
            except DomainError:
                return "in_use"
            _audit(session, b.node_id, "comres_identity_change", result="wired_mac_changed",
                   detail={"device_id": did, "com": b.com_name, "previous": previous, "current": card})
            if d.display_name == f'{b.com_name} · eth0 {previous.get("mac")}':
                d.display_name = f'{b.com_name} · eth0 {card["mac"]}'
        existing["wired_observation"] = card
        d.eng_config = json.dumps(existing, ensure_ascii=False)
    d.last_seen_at = now
    session.flush()
    b.shell_mac, b.shell_ip = card["mac"], card["ip"]
    b.bound_device_id = did
    _mark_allocated(b, "auto:wired_port")
    return "wired_port"


def _verified_ip_candidate(session, candidates, port, busy):
    """IP 只缩小范围，串口 MAC 必须由同一地址最近的 ADB 探测独立确认。"""
    from app.domain import serial_link
    sn, mac, ip = _port_identity(port)
    key = mac_match_key(mac)
    if (len(candidates) != 1 or not netid.management_ip(ip) or not key
            or not is_usable_mac(mac) or netid.local(key) or int(key[:2], 16) & 1):
        return None
    d = candidates[0]
    config = serial_link._json_obj(d.eng_config) or {}
    if (d.source != "real" or d.locked or d.device_id in busy or d.mac or d.sn
            or d.status not in ("available", "offline", "pending") or config.get("manual_identity")
            or not serial_link.adb_verified_recently(d)
            or key not in (config.get("adb_verified_macs") or [])
            or _other_binding_for_device(session, d.device_id, None)
            or _tombstoned_identity(session, mac=mac, sn=sn)):
        return None
    return d


def _provisional_port(session, node, b, p, busy):
    """Scope a weak observation to this wiring. Never infer equivalence across ports."""
    import hashlib
    import re
    from app.domain.debug_binding import serial_bound

    usb = str(p.get("usb_serial") or "").strip()
    if (p.get("identity_state") != "fresh" or not usb or not b.com_name
            or not b.endpoint or serial_bound(session, b)
            or _tombstoned_port(session, b.node_id, usb, b.com_name)
            or str(b.health_state).lower() in ("offline", "silent", "booting", "open_failed")):
        return False
    fp = p.get("fingerprint") or {}
    system = fp.get("system")
    if not isinstance(system, dict):
        return False
    kernel = str(system.get("kernel") or "").strip()
    build = str(system.get("build_info") or "")
    platform = re.search(r"(?m)^platform=([a-zA-Z0-9_.-]+)", build)
    model = (platform.group(1) if platform else
             str(system.get("model") or system.get("project") or system.get("hostname") or "").strip())
    if (not re.match(r"^(Linux|Android|Darwin|FreeBSD)\s+\d", kernel)
            or not re.fullmatch(r"[\w.-]{2,64}", model) or model.lower() in {"unknown", "localhost"}):
        return False
    anchor = [b.node_id, b.com_name, usb, kernel[:256], model]
    digest = hashlib.sha256(json.dumps(anchor).encode()).hexdigest()
    did = "dev_" + digest[:20]
    if b.bound_device_id and b.bound_device_id != did:
        return False
    if did in busy or _other_binding_for_device(session, did, b.id):
        p["_decision"] = "in_use"
        return True
    now = utcnow()
    d = session.get(Device, did)
    if d is None:
        meta = {"provisional": digest, "comres_origin": {
            "node_id": b.node_id, "com_name": b.com_name, "usb_serial": usb}}
        d = Device(device_id=did,
                   display_name=f"{node.display_name}-{b.com_name} · {model}（暂定）"[:128],
                   owner=node.ip or "system", status=DeviceStatus.PENDING,
                   health_level=HealthLevel.L0, registered_by=node.ip or "system",
                   register_channel=RegisterChannel.COMRES_TCP, source="serial",
                   last_seen_at=now, created_at=now, eng_config=json.dumps(meta))
        session.add(d)
        session.flush()
        _audit(session, node.node_id, "comres_provisional", detail={"com": b.com_name, "device_id": did})
    elif (d.locked or d.status != DeviceStatus.PENDING or d.sn or d.mac
          or json.loads(d.eng_config or "{}").get("provisional") != digest):
        return False
    d.last_seen_at = now
    b.bound_device_id = did
    _mark_allocated(b, "auto:provisional")
    p["_decision"] = "provisional"
    return True


def _plan_identity_batch(session, node, touched, ports):
    """在同一事务中先解析全批身份，再释放可移动的自动关系。"""
    from collections import Counter
    from app import serial_tcp
    from app.domain.serial import _dict_hold_key
    from app.domain.node_res import is_tcp_com_detached

    observations = {}
    busy = netid.active_ids(session)
    nics = {}
    seen = set()
    for b, p in zip(touched, ports):
        if isinstance(b, dict):
            continue
        seen.add(b.id)
        if (p.get("_decision") == "in_use" or b.bound_device_id in busy or _is_allocated(b)
                or serial_tcp.holder_of(_dict_hold_key(dict(endpoint=b.endpoint, slot=b.slot)))):
            p["_decision"] = "in_use"
            continue
        from app.domain import port_identity
        if (b.com_name and not is_tcp_com_detached(b)
                and port_identity.observe(session, b, p)):
            continue
        if ownership.protected(session, b):
            p["_decision"] = "manual" if b.manual_state else "network_conflict"
            continue
        cards = netid.interfaces(p.get("fingerprint"))
        if not p.get("identity_state") and not _fp_identity(p).get("sn") and not cards:
            continue
        protected = (is_tcp_com_detached(b)
                     or (b.bound_device_id and not _automatic_relation(b)))
        if p.get("identity_state") == "unknown" or (
                protected and _binding_identity_drifted(session, b, p)):
            b.fingerprint_json = b.shell_mac = b.shell_ip = b.probe_json = None
            b.probe_fail_streak = 0
            b.reach_ok = b.reach_error = b.reach_checked_at = None
        if is_tcp_com_detached(b):
            continue
        if b.bound_device_id and not _automatic_relation(b):
            p["_decision"] = "manual"
            continue
        nics[b.id] = cards
        netid.select_network(p)
        sn, mac, _ = _port_identity(p)
        key = mac_match_key(mac) if is_usable_mac(mac) else None
        observations[b.id] = (b, p, sn, key)
    if not observations:
        return
    session.flush()
    sns = {sn for _, _, sn, _ in observations.values() if sn}
    keys = {key for _, _, _, key in observations.values() if key}
    keys.update(k for cards in nics.values() for k in cards)
    aliases = {k: did for k, did in session.query(DeviceMacAlias.mac_key, DeviceMacAlias.device_id)
               .filter(DeviceMacAlias.mac_key.in_(keys))}
    candidates = Device.sn.in_(sns) | Device.device_id.in_(set(aliases.values()))
    if keys:
        mac_ids = [did for did, mac in session.query(Device.device_id, Device.mac)
                   .filter(Device.mac.isnot(None)) if is_usable_mac(mac) and mac_match_key(mac) in keys]
        candidates = candidates | Device.device_id.in_(mac_ids)
    devices = (session.query(Device)
               .filter(candidates, Device.status.notin_([DeviceStatus.RETIRED, DeviceStatus.IGNORED]))
               .order_by(Device.device_id).with_for_update().populate_existing().all())
    counts = Counter(sn for _, _, sn, _ in observations.values() if sn)
    addresses = {bid: set(nics[bid]) | ({key} if key else set())
                 for bid, (_, _, _, key) in observations.items()}
    repeated = Counter(k for keys in addresses.values() for k in keys)
    targets = {}
    # 多网卡板的管理地址可能在第二张网卡上，按端口去重。
    port_ips = {}
    for bid, (_, p, _, _) in observations.items():
        values = {_port_identity(p)[2]} | {v["ip"] for v in nics[bid].values() if v["up"]}
        port_ips[bid] = {ip for ip in values if netid.management_ip(ip)}
    ips = Counter(ip for values in port_ips.values() for ip in values)
    by_ip = {}
    if ips:
        for d in session.query(Device).filter(Device.ip.in_(list(ips)), Device.status.notin_(netid.INACTIVE)):
            by_ip.setdefault(d.ip, []).append(d)
    for bid, (b, p, sn, key) in observations.items():
        if not (sn or key or nics[bid]):
            card = _wired_observation(p)
            if card:
                p["_decision"] = _register_wired_observation(session, b, p, card, busy)
                continue
        if p.get("identity_state") == "unknown" or not (sn or key):
            if not nics[bid] and _provisional_port(session, node, b, p, busy):
                continue
            p["_decision"] = "unknown"
            continue
        matched_aliases = {aliases[k] for k in addresses[bid] if k in aliases}
        hits = [d for d in devices if (sn and d.sn == sn) or d.device_id in matched_aliases or
                (is_usable_mac(d.mac) and mac_match_key(d.mac) in addresses[bid])]
        if any(d.device_id in busy for d in hits) or busy.intersection(matched_aliases):
            p["_decision"] = "in_use"
            continue
        if (not sn and key and netid.local(key) and not matched_aliases
                and _android_wired(p) and all(netid.local(k) for k in addresses[bid])):
            card = _wired_observation(p)
            if hits:
                # 即便同址也不能从别的节点认领原板。保留本口既有匹配。
                # 绑定被清空后，同接线来源的唯一 MAC 命中仍可自动回绑，不要求 ADB 在线。
                same_hit = len(hits) == 1 and (
                    b.bound_device_id == hits[0].device_id
                    or (not b.bound_device_id and _same_wiring_origin(hits[0], b, p))
                )
                if not same_hit:
                    p["_decision"] = "network_conflict"
                    continue
            elif card:
                p["_decision"] = _register_wired_observation(session, b, p, card, busy)
                continue
            elif _fp_identity(p).get("mac_iface") == "eth0":
                p["_decision"] = "network_conflict"
                continue
        # 不允许单凭另一接口的随机 MAC 认领新端口。已确认别名仍可独立命中。
        weak_only = False
        if hits and not sn and key and nics[bid] and not matched_aliases:
            owner = hits[0]
            observed = mac_match_key(owner.mac)
            weak_only = (observed in nics[bid] and netid.local(observed)
                         and observed != key and b.bound_device_id != owner.device_id)
        if (len(hits) > 1 or weak_only or any(repeated[k] > 1 for k in addresses[bid])
                or matched_aliases.difference(d.device_id for d in hits)
                or (hits and sn and board_sn(hits[0].sn) and hits[0].sn != sn)
                or (not hits and not sn and key and netid.local(key) and b.bound_device_id and nics[bid])):
            p["_decision"] = "network_conflict"
            continue
        usb = str(p.get("usb_serial") or "")
        if counts[sn] > 1 or (sn and sn in (usb, usb.split(":")[-1])):
            p["_decision"] = "conflict"
            continue
        if any(_tombstoned_identity(session, mac=card["mac"]) for card in nics[bid].values()):
            p["_decision"] = "tombstoned"
            continue
        if hits and (_tombstoned_identity(session, mac=_port_identity(p)[1], sn=sn)
                     or _tombstoned_port(session, node.node_id, usb, b.com_name)):
            p["_decision"] = "tombstoned"
            continue
        if (not hits and nics[bid] and not b.bound_device_id and p.get("identity_state") == "fresh"
                and not netid.management_ip(b.shell_ip)):
            b.shell_mac = _fp_identity(p).get("mac") or b.shell_mac
            b.shell_ip = _fp_identity(p).get("ip") or b.shell_ip
        same_ip = [d for ip in port_ips[bid] for d in by_ip.get(ip, ())]
        if not hits and any(ips[ip] > 1 for ip in port_ips[bid]):
            p["_decision"] = "network_conflict"
            continue
        if not hits and same_ip:
            if len(same_ip) == 1 and nics[bid]:
                # 仅采用在同一接口上实测的 MAC/IP 对，不拼接两张网卡的证据。
                pairs = [(k, v) for k, v in nics[bid].items()
                         if v["ip"] == same_ip[0].ip and v["up"] and not v["local"]]
                if len(pairs) != 1:
                    p["_decision"] = "network_conflict"
                    continue
                netid.select_network(p, pairs[0][0])
                _, selected_mac, selected_ip = _port_identity(p)
                if mac_match_key(selected_mac) != pairs[0][0] or selected_ip != same_ip[0].ip:
                    p["_decision"] = "network_conflict"
                    continue
            d = _verified_ip_candidate(session, same_ip, p, busy)
            if (not d or _tombstoned_port(session, node.node_id, usb, b.com_name)):
                p["_decision"] = "network_conflict"
                continue
            b.shell_mac, b.shell_ip = _port_identity(p)[1:]
            targets[bid] = d.device_id
            p["_target"] = (d, "adb_mac")
        elif hits:
            d = hits[0]
            netid.select_network(p, mac_match_key(d.mac))
            if nics[bid]:
                b.shell_mac = _fp_identity(p).get("mac") or b.shell_mac
                b.shell_ip = _fp_identity(p).get("ip") or d.ip
            targets[bid] = d.device_id
            p["_target"] = (d, "fp_sn" if sn and sn == d.sn else "fp_mac")
        else:
            p["_target"] = (None, "miss")

    holders = (session.query(WireLogPortBinding)
               .filter(WireLogPortBinding.bound_device_id.in_(set(targets.values())))
               .with_for_update().all())
    duplicates = Counter(targets.values())
    for bid, target in targets.items():
        _, p, _, _ = observations[bid]
        if duplicates[target] > 1:
            p["_decision"] = "conflict"
        for h in holders:
            if h.id == bid or h.bound_device_id != target:
                continue
            absent = (h.node_id == node.node_id and h.id not in seen
                      and not any(isinstance(x, dict) for x in touched))
            if (ownership.protected(session, h) or not _automatic_relation(h) or _is_allocated(h) or is_tcp_com_detached(h)
                    or (h.id in observations and observations[h.id][1].get("_decision") == "network_conflict")
                    or not (absent or h.health_state == "offline" or h.id in observations)):
                p["_decision"] = "conflict"

    for bid, (b, p, sn, key) in observations.items():
        decision = p.get("_decision")
        if decision in ("network_conflict", "in_use", "wired_port", "corrected", "provisional"):
            if decision == "network_conflict":
                _audit(session, b.node_id, "comres_identity_change", result=decision,
                       detail={"com": b.com_name, "previous": b.bound_device_id,
                               "macs": sorted(addresses[bid])})
            continue
        if decision or (b.bound_device_id and b.bound_device_id != targets.get(bid)):
            _audit(session, b.node_id, "comres_identity_change", result=decision or "move",
                   detail={"com": b.com_name, "previous": b.bound_device_id, "sn": sn})
            b.auto_device_id = b.bound_device_id = None
            b.allocated_by = b.allocated_expire = b.allocated_at = None
            b.probe_fail_streak = 0
            b.reach_ok = b.reach_checked_at = b.reach_error = None
            b.shell_ip = b.shell_mac = None
            b.shell_reachable = bool(p.get("shell_reachable"))
            b.link_state = p.get("link_state")
            # Heartbeat already persisted the monotonic rejection fences.
            b.link_checked_at = _link_observation(p, utcnow(), b)[0]
            if decision:
                b.fingerprint_json = b.probe_json = None
            else:
                _backfill_shell_from_identity(b, p.get("fingerprint") or {})
        if not decision and bid in targets:
            for h in holders:
                if h.id not in observations and h.bound_device_id == targets[bid]:
                    h.auto_device_id = h.bound_device_id = h.allocated_by = h.allocated_expire = None
                    h.fingerprint_json = h.shell_mac = h.shell_ip = h.probe_json = None
                    h.allocated_at = h.reach_ok = h.reach_checked_at = h.reach_error = None
                    h.shell_reachable = False
                    h.link_state = None
                    h.probe_fail_streak = 0
    session.flush()


def _apply_auto_match(session, binding: WireLogPortBinding, port: dict,
                      local_ip: str | None) -> dict:
    """匹配 / 自动建档 / 冲突进池；命中或建档则绑定并标记 auto:* 占位。

    F6：auto 绑定响应 ``allocated=false, bound=true``，避免 registrar 误跳探活。
    """
    # 1.2.0：节点已 detach 的口不自动占位/建档（heartbeat 不清标记；register 才清）
    from app.domain import node_res as node_res_svc
    from app.domain.debug_binding import serial_bound
    if any(p.bound_device_id or serial_bound(session, p) for p in ownership.peers(session, binding)):
        return dict(basis="conflict", device_id=binding.bound_device_id, allocated=False, bound=True)
    if binding.manual_state == "manual_detach":
        return dict(basis="manual", device_id=None, allocated=False, bound=False)
    if serial_bound(session, binding):
        return dict(basis="virtual_device", device_id=None, allocated=False, bound=True)
    if node_res_svc.is_tcp_com_detached(binding):
        return {
            "basis": "detached_by_node",
            "device_id": binding.bound_device_id,
            "allocated": False,
            "bound": bool(binding.bound_device_id),
        }

    # 真实租用：不抢占（也不累计 probe_fail_streak）
    if _is_allocated(binding):
        return {
            "basis": "keep_allocated",
            "device_id": binding.bound_device_id,
            "allocated": True,
            "bound": True,
        }

    if binding.bound_device_id and not _automatic_relation(binding):
        return {"basis": "manual", "device_id": binding.bound_device_id,
                "allocated": False, "bound": True}
    decision = port.pop("_decision", None)
    target = port.pop("_target", None)
    if decision:
        return {"basis": "conflict" if decision == "network_conflict" else decision, "device_id": binding.bound_device_id,
                "allocated": False, "bound": bool(binding.bound_device_id)}

    # t1203：探测失败连续计数；probed 归零；其余状态（online/offline/skipped/
    # pending/unknown/None）不动计数。达到阈值且不满足唯一串口例外 → 自动解绑。
    unbind_done = False
    hs_now = (binding.health_state or "").lower()
    streak = int(getattr(binding, "probe_fail_streak", 0) or 0)
    if hs_now in _PROBE_FAIL_STATES:
        streak += 1
        binding.probe_fail_streak = streak
    elif hs_now in _PROBE_OK_STATES:
        streak = 0
        binding.probe_fail_streak = 0
    threshold = int(getattr(settings, "comres_probe_fail_unbind_streak", 3) or 3)
    if hs_now in _PROBE_FAIL_STATES and streak >= threshold:
        if _probe_fail_keep_bound(session, binding):
            # 唯一串口例外：设备无 ip/adb_port 且唯一绑定 → 保留，走正常匹配流程
            _audit(session, binding.node_id, "comres_probe_fail_keep", result="ok",
                   detail={"com": binding.com_name, "com_key": binding.com_key,
                           "device_id": binding.bound_device_id,
                           "streak": streak, "health_state": binding.health_state})
        elif binding.bound_device_id:
            prev_unbind_id = binding.bound_device_id
            binding.auto_device_id = binding.bound_device_id = None
            binding.allocated_by = None
            binding.allocated_expire = None
            binding.probe_fail_streak = 0
            unbind_done = True
            _audit(session, binding.node_id, "comres_probe_fail_unbind",
                   result="ok", detail={
                       "com": binding.com_name, "com_key": binding.com_key,
                       "endpoint": binding.endpoint,
                       "device_id": prev_unbind_id,
                       "streak": streak, "threshold": threshold,
                       "health_state": binding.health_state,
                   })
            # 本轮结束：不再做历史指纹回退 / 重绑
            return {"basis": "probe_fail_unbind", "device_id": None,
                    "allocated": False, "bound": False}

    _enrich_port_from_fingerprint(port)

    # 已有 auto 占位：身份没变才 keep_bound；探到更准的身份（MAC/IP）或换了设备，
    # 必须重新匹配，否则一次弱身份（只剩适配器 SN）会把错误绑定锁死到 TTL 结束。
    # 已绑 retired 设备时禁止 keep_bound，强制重匹配（否则 drift=false 会短路）。
    prev_device_id = binding.bound_device_id
    drifted = target is not None or _binding_identity_drifted(session, binding, port)
    prev_retired = False
    if prev_device_id:
        prev_dev = session.get(Device, prev_device_id)
        prev_retired = (
            prev_dev is not None
            and str(prev_dev.status or "") == DeviceStatus.RETIRED
        )
    sn, mac, _ip = _port_identity(port)
    # 上报方已把「适配器SN」与设备身份分开，但这次没有设备身份：
    # 原绑定若只是 comres-<适配器SN> 占位，说明它是拿桥的SN冒充设备，必须清掉。
    stale_placeholder = bool(
        port.get("usb_serial") and not sn and not mac and prev_device_id
        and _is_comres_placeholder(session, prev_device_id)
    )
    if (
        _is_auto_allocation(binding)
        and _allocation_marker_active(binding)
        and not drifted
        and not stale_placeholder
        and not prev_retired
    ):
        _renew_auto_lease_if_needed(binding)
        _retire_orphan_placeholders(session, port.get("usb_serial"))
        return {
            "basis": "keep_bound",
            "device_id": binding.bound_device_id,
            "allocated": False,
            "bound": True,
        }

    device, basis = target or _match_device(session, port, local_ip)
    # 旧端仍可用已确认的强身份；不能把桥接主机地址当作板卡身份。
    if basis in ("ip", "fp_ip") and (sn or mac):
        peers = session.query(Device).filter(Device.ip == _ip, Device.status.notin_(netid.INACTIVE)).all() if _ip else []
        if not peers:
            device, basis = None, "miss"
        else:
            device = _verified_ip_candidate(session, peers, port, netid.active_ids(session))
            if not device:
                return {"basis": "conflict", "device_id": prev_device_id,
                        "allocated": False, "bound": bool(prev_device_id)}
            basis = "adb_mac"
    if target is None and device and device.device_id in netid.active_ids(session):
        return {"basis": "in_use", "device_id": binding.bound_device_id,
                "allocated": False, "bound": bool(binding.bound_device_id)}

    def _keep_prev(why: str) -> dict:
        """重新匹配没结果/冲突时，保住原绑定，别把在用端口踢成未绑定。"""
        _renew_auto_lease_if_needed(binding)
        _audit(session, binding.node_id, "comres_match", result="keep_prev",
               detail={"com": binding.com_name, "com_key": binding.com_key,
                       "basis": why, "device_id": prev_device_id,
                       "sn": sn, "mac": mac})
        return {"basis": "keep_prev", "device_id": prev_device_id,
                "allocated": False, "bound": True}

    # 未命中：漂移场景保旧绑定；有设备身份 → 自动建档；否则进池
    if device is None:
        if drifted and prev_device_id:
            return _keep_prev("identity_drift_no_match")
        if port.get("usb_serial") and not sn and not mac:
            # 上报方明确区分了「适配器SN」，但这次没拿到设备身份：不造设备、不保留旧占位
            if prev_device_id:
                # 先解绑再 retire：占位设备只有在没有任何端口引用时才可 retired
                binding.auto_device_id = binding.bound_device_id = None
                binding.allocated_by = None
                binding.allocated_expire = None
                session.flush()
                _retire_superseded_placeholder(session, prev_device_id)
            _audit(session, binding.node_id, "comres_match", result="unknown_device",
                   detail={"com": binding.com_name, "com_key": binding.com_key,
                           "usb_serial": port.get("usb_serial")})
            return {"basis": "unknown_device", "device_id": None,
                    "allocated": False, "bound": False}
        if not sn and not mac:
            # t1203 历史指纹回退 B：本次无 sn/mac 且本轮未发生探测失败解绑时，
            # 用 binding.fingerprint_json 里的历史 identity.mac/sn 重跑匹配
            # （不用历史 ip）；未发生解绑时 unbind_done 恒为 False。
            if not unbind_done:
                fb = _history_identity_match(session, binding, local_ip)
                if fb is not None:
                    device, basis = fb
            if device is None:
                # 无 mac/sn：不走 IP 复活（IP 回退已收紧），也不新建
                _audit(session, binding.node_id, "comres_match",
                       result="miss", detail={
                           "com": binding.com_name, "com_key": binding.com_key,
                           "basis": "miss", "sn": sn, "mac": mac,
                           "ip": port.get("ip") or port.get("shell_ip") or local_ip,
                       })
                return {"basis": "miss", "device_id": None,
                        "allocated": False, "bound": False}

        # 排除 retired 的 _match_device 未命中：先查忽略名单，再试复用唯一 retired
        if device is None:
            _, _, port_ip = _port_identity(port)
            tomb_key = _tombstoned_identity(session, mac=mac, sn=sn)
            if tomb_key:
                # v0.54.36：用户手动移除的占位设备 → 跳过建档/复活，端口保持未绑定
                now = utcnow()
                last = _tombstone_audit_at.get(tomb_key)
                if last is None or (now - last).total_seconds() >= _TOMBSTONE_AUDIT_WINDOW_S:
                    _tombstone_audit_at[tomb_key] = now
                    _audit(session, binding.node_id, "comres_auto_skip_tombstoned",
                           result="skip", detail={
                               "com": binding.com_name, "com_key": binding.com_key,
                               "match_key": tomb_key, "sn": sn, "mac": mac,
                               "ip": port_ip,
                           })
                return {"basis": "tombstoned", "device_id": None,
                        "allocated": False, "bound": False}
            # 0.54.40：设备级未命中再查端口级——同端口换板/换 MAC 也不再建档
            port_key = _tombstoned_port(
                session, binding.node_id,
                usb_serial=port.get("usb_serial"),
                com_name=binding.com_name,
            )
            if port_key:
                now = utcnow()
                last = _tombstone_audit_at.get(port_key)
                if last is None or (now - last).total_seconds() >= _TOMBSTONE_AUDIT_WINDOW_S:
                    _tombstone_audit_at[port_key] = now
                    _audit(session, binding.node_id, "comres_auto_skip_port_tombstoned",
                           result="skip", detail={
                               "com": binding.com_name, "com_key": binding.com_key,
                               "match_key": port_key, "sn": sn, "mac": mac,
                               "usb_serial": port.get("usb_serial"),
                               "ip": port_ip,
                           })
                return {"basis": "port_tombstoned", "device_id": None,
                        "allocated": False, "bound": False}
            device = _reuse_retired_by_identity(
                session, mac=mac, sn=sn, ip=None if target else port_ip,
            )
            if device is not None:
                basis = "reused_retired"
            else:
                device = _create_device_from_port(session, port, actor=local_ip,
                                                  node_id=binding.node_id)
                basis = "created"
            netid.remember(session, device, netid.interfaces(port.get("fingerprint")))
            if ownership.full(session, binding, device.device_id):
                return dict(basis="conflict", device_id=None, allocated=False, bound=False)
            binding.bound_device_id = device.device_id
            _mark_allocated(binding, by=f"auto:{basis}")
            _audit(session, binding.node_id, "comres_device_register",
                   result="ok", detail={
                       "com": binding.com_name, "com_key": binding.com_key,
                       "basis": basis, "device_id": device.device_id,
                       "sn": device.sn, "mac": device.mac, "ip": device.ip,
                       "allocated_by": binding.allocated_by,
                       "allocated_expire": binding.allocated_expire.isoformat()
                       if binding.allocated_expire else None,
                   })
            return {"basis": basis, "device_id": device.device_id,
                    "allocated": False, "bound": True}

    # 已存在（含 reused_retired）：回填缺失字段
    filled = []

    # 冲突：该 device 已被其它端口绑定 → 本端口进池，不覆盖
    other = _other_binding_for_device(session, device.device_id, binding.id)
    if other is not None and drifted and prev_device_id:
        return _keep_prev(f"identity_drift_conflict:{other.node_id}/{other.com_name}")
    if other is not None:
        _audit(session, binding.node_id, "comres_device_register",
               result="conflict", detail={
                   "com": binding.com_name, "com_key": binding.com_key,
                   "basis": "conflict", "device_id": device.device_id,
                   "held_by_node": other.node_id, "held_by_com": other.com_name,
                   "held_by_com_key": other.com_key,
                   "sn": sn, "mac": mac, "filled": filled,
                   "warning": "device already bound elsewhere; left in pool",
               })
        return {
            "basis": "conflict",
            "device_id": None,
            "allocated": False,
            "bound": False,
            "conflict_device_id": device.device_id,
        }

    if ownership.full(session, binding, device.device_id) and binding.bound_device_id != device.device_id:
        return dict(basis="conflict", device_id=binding.bound_device_id, allocated=False, bound=bool(binding.bound_device_id))
    if basis == "adb_mac":
        # ADB 仅佐证 MAC，不能据此把未经证实的串口 SN 升格为主身份。
        device.mac = mac
        filled = ["mac"]
    else:
        filled = _fill_device_missing(session, device, port)
    netid.remember(session, device, netid.interfaces(port.get("fingerprint")))
    # 本端口已绑同一 device，或尚未绑定：幂等绑定 + auto 占位
    binding.bound_device_id = device.device_id
    if prev_device_id and prev_device_id != device.device_id:
        # 先落一次 flush 再回收占位，否则旧占位还被本端口引用着（count=1）
        session.flush()
        _retire_superseded_placeholder(session, prev_device_id)
    _mark_allocated(binding, by=f"auto:{basis}")
    _retire_orphan_placeholders(session, port.get("usb_serial"))
    # sn/mac/复活路径记 comres_device_register；纯 IP 命中仍走 comres_match
    if basis in ("sn", "mac", "fp_sn", "fp_mac", "reused_retired") or filled:
        _audit(session, binding.node_id, "comres_device_register",
               result="ok", detail={
                   "com": binding.com_name, "com_key": binding.com_key,
                   "basis": basis, "device_id": device.device_id,
                   "filled": filled,
                   "allocated_by": binding.allocated_by,
                   "allocated_expire": binding.allocated_expire.isoformat()
                   if binding.allocated_expire else None,
               })
    else:
        _audit(session, binding.node_id, "comres_match",
               result="ok", detail={
                   "com": binding.com_name, "com_key": binding.com_key,
                   "basis": basis, "device_id": device.device_id,
                   "allocated_by": binding.allocated_by,
                   "allocated_expire": binding.allocated_expire.isoformat()
                   if binding.allocated_expire else None,
               })
    return {"basis": basis, "device_id": device.device_id,
            "allocated": False, "bound": True}


def _auth_and_resolve_node(session, token: str, payload_node_id: str | None):
    node = wirelog._auth_node(session, token)
    if payload_node_id and payload_node_id != node.node_id:
        raise DomainError(
            "COMRES_NODE_MISMATCH",
            f"payload.node_id={payload_node_id} 与 token 节点 {node.node_id} 不一致",
        )
    return node


def _ports_response(items: list) -> list[dict]:
    """bindings 或冲突 dict 混排 → 响应 ports[]。"""
    now = utcnow()
    out = []
    for item in items:
        if isinstance(item, dict) and item.get("reason"):
            item.setdefault("allocated", False)
            item.setdefault("bound", False)
            out.append(item)
            continue
        b = item
        view = _port_allocated_view(b, now)
        row = {
            "com": view["com"],
            "slot": view["slot"],
            "endpoint": view["endpoint"],
            "allocated": view["allocated"],
            "bound": view["bound"],
            "allocated_by": view["allocated_by"],
            "allocated_expire": view["allocated_expire"],
            "tcp_port": b.tcp_port,
            "com_key": b.com_key,
            "health_state": b.health_state,
            "bound_device_id": view["bound_device_id"],
        }
        if b.detached_by_node:
            row["detached_by_node"] = True
        if b.allocated_by == "auto:provisional":
            row["provisional"] = True
        # 有值才带 reach_ok / link_state，避免污染老契约
        if b.reach_ok is not None:
            row["reach_ok"] = bool(b.reach_ok)
        if getattr(b, "link_state", None):
            row["link_state"] = b.link_state
        out.append(row)
    return out


def _reach_probe_snapshots(
    bindings: list[WireLogPortBinding],
    *,
    max_probe: int = REGISTER_REACH_MAX,
) -> list[dict]:
    """从 ORM 抽探测快照（id/com/slot/endpoint）；不含会话引用。"""
    out: list[dict] = []
    for b in bindings:
        ep = (b.endpoint or "").strip()
        if not ep or b.id is None:
            continue
        out.append({
            "id": int(b.id),
            "generation": b.last_checked_at,
            "prior_reach": b.reach_checked_at,
            "device": b.bound_device_id,
            "com": b.com_name,
            "slot": b.slot,
            "endpoint": ep,
        })
        if len(out) >= max_probe:
            break
    return out


def _reach_guard(snap):
    if not snap or "generation" not in snap:
        return ()
    b = WireLogPortBinding
    return (b.reach_checked_at == snap.get("prior_reach"),
            b.endpoint == snap["endpoint"], b.last_checked_at == snap["generation"],
            b.bound_device_id == snap["device"], b.health_state != "offline")


def _write_reach_row(
    binding_id: int,
    *,
    reach_ok: bool,
    reach_error: str | None,
    reach_checked_at,
    snapshot=None,
) -> bool | None:
    """独立短会话：单条 UPDATE reach_* + 立即 commit。异常上抛由调用方吞掉。

    reach_ok=True 时事件驱动恢复绑定的 offline 设备。
    """
    from app.db import SessionLocal
    from app.domain import serial_link as serial_link_svc

    s = SessionLocal()
    try:
        ownership.lock(s)
        result = s.execute(
            update(WireLogPortBinding)
            .where(WireLogPortBinding.id == int(binding_id))
            .where(*_reach_guard(snapshot))
            .values(
                reach_ok=bool(reach_ok),
                reach_error=reach_error,
                reach_checked_at=reach_checked_at,
            )
        )
        if not result.rowcount:
            return False
        if snapshot:
            serial_link_svc.reconcile_devices(s, [snapshot.get("device")])
        if reach_ok:
            binding = s.get(WireLogPortBinding, int(binding_id))
            if binding is not None:
                # 刷新 ORM 上的 reach_ok，供判活使用
                binding.reach_ok = True
                binding.reach_error = reach_error
                binding.reach_checked_at = reach_checked_at
                node = s.get(WireLogNode, binding.node_id)
                serial_link_svc.maybe_recover_binding_device(
                    s, binding, node, actor="system", reason="reach_ok",
                )
        s.commit()
    except Exception:
        s.rollback()
        raise
    finally:
        s.close()


def _probe_bindings_for_register(
    snapshots: list[dict],
    *,
    timeout: float = REGISTER_REACH_TIMEOUT_S,
    max_workers: int = REGISTER_REACH_WORKERS,
) -> dict:
    """事务外 TRES→endpoint 探测；短会话写回 reach_*；永不抛到调用方。

    ``snapshots``: ``[{id, com, slot, endpoint}, ...]``（主事务已 commit）。
    返回 ``{checked, ok, failed:[{com,slot,endpoint,error}], by_id:{id: {...}}}``。
    """
    empty: dict = {"checked": 0, "ok": 0, "failed": [], "by_id": {}}
    if not snapshots:
        return empty

    budget = max(0.2, float(timeout))
    workers = max(1, min(int(max_workers), len(snapshots)))
    probe_results: list[tuple[dict, bool, str | None]] = []
    try:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = {
                pool.submit(_tcp_probe, str(snap["endpoint"]), budget): snap
                for snap in snapshots
            }
            for fut in as_completed(futs):
                snap = futs[fut]
                ep = str(snap["endpoint"])
                try:
                    ok, err = fut.result()
                except Exception as exc:  # noqa: BLE001 - 探测不得拖垮 register
                    _LOG.debug(
                        "register reach probe exception com=%s ep=%s: %s",
                        snap.get("com"), ep, exc,
                    )
                    ok, err = False, "error"
                probe_results.append((snap, bool(ok), err))
    except Exception as exc:  # noqa: BLE001
        _LOG.debug("register reach pool failed: %s", exc)
        return empty

    now = utcnow()
    checked = 0
    ok_n = 0
    failed: list[dict] = []
    by_id: dict = {}
    for snap, ok, err in probe_results:
        ep = str(snap["endpoint"])
        reach_err = None if ok else (err or "error")
        try:
            if _write_reach_row(
                int(snap["id"]),
                reach_ok=ok,
                reach_error=reach_err,
                reach_checked_at=now, snapshot=snap,
            ) is False:
                continue
        except Exception as exc:  # noqa: BLE001
            _LOG.debug(
                "register reach writeback failed id=%s: %s", snap.get("id"), exc,
            )
            # 写回失败不阻断 register；也不记入 checked（库未更新）
            continue
        by_id[int(snap["id"])] = {
            "reach_ok": ok,
            "reach_error": reach_err,
            "reach_checked_at": now,
        }
        checked += 1
        if ok:
            ok_n += 1
        else:
            failed.append({
                "com": snap.get("com"),
                "slot": snap.get("slot"),
                "endpoint": ep,
                "error": reach_err,
            })
    return {"checked": checked, "ok": ok_n, "failed": failed, "by_id": by_id}


def _allocated_sql_predicate(now):
    """与 ``_is_allocated`` 对齐的 SQL 表达式（排除 auto:*）。"""
    return and_(
        WireLogPortBinding.allocated_by.isnot(None),
        not_(WireLogPortBinding.allocated_by.like("auto:%")),
        or_(
            WireLogPortBinding.allocated_expire.is_(None),
            WireLogPortBinding.allocated_expire > now,
        ),
    )


def _mark_absent_ports_offline(session: Session, node_id: str,
                               reported: list[WireLogPortBinding]) -> list[dict]:
    """本次 ports[] 未出现的既有绑定 → offline；保留绑定与设备关系。

    契约：register / 带 ports 的 heartbeat 为全量视图；空 ports 心跳不触发下线。
    有效占用（_is_allocated）的端口不置 offline——占用方续约期间宿主可停报存在性，
    物理在线仍归占用语义；未分配端口仍按「未上报即 offline」。

    1.2.4：单条 ``UPDATE ... WHERE node_id=? AND slot NOT IN (...)``，
    allocated 判断落在 SQL；不再 Python 逐行 flush。
    """
    session.flush()
    reported_slots = [int(b.slot) for b in reported if b.slot is not None]
    now = utcnow()
    allocated_pred = _allocated_sql_predicate(now)

    # 审计：先只读筛出将处理的行（不改 ORM），再单语句 UPDATE
    q = session.query(WireLogPortBinding).filter(
        WireLogPortBinding.node_id == node_id,
    )
    if reported_slots:
        q = q.filter(~WireLogPortBinding.slot.in_(reported_slots))
    candidates = q.all()
    protected = netid.protected_bindings(session, candidates, netid.active_ids(session)) if candidates else set()
    if protected:
        reported_slots.extend(b.slot for b in candidates if b.id in protected)
        candidates = [b for b in candidates if b.id not in protected]
    offlined: list[dict] = []
    for b in candidates:
        was = b.health_state
        if (was or "").lower() == "offline":
            continue
        detail = {
            "com": b.com_name,
            "com_key": b.com_key,
            "endpoint": b.endpoint,
            "was_health_state": was,
        }
        if _is_allocated(b, now):
            detail["allocated_by"] = b.allocated_by
            detail["allocated_expire"] = (
                b.allocated_expire.isoformat() if b.allocated_expire else None
            )
            _audit(session, node_id, "comres_port_skipped_allocated",
                   result="ok", detail=detail)
            continue
        _audit(session, node_id, "comres_port_offline", result="ok", detail=detail)
        offlined.append(detail)

    stmt = (
        update(WireLogPortBinding)
        .where(WireLogPortBinding.node_id == node_id)
        .where(WireLogPortBinding.health_state != "offline")
        .where(~allocated_pred)
        .values(health_state="offline")
    )
    if reported_slots:
        stmt = stmt.where(~WireLogPortBinding.slot.in_(reported_slots))
    session.execute(stmt)
    # 同步 identity map，避免同会话后续读到旧 health_state
    for b in candidates:
        if (b.health_state or "").lower() == "offline":
            continue
        if _is_allocated(b, now):
            continue
        if reported_slots and b.slot in reported_slots:
            continue
        b.health_state = "offline"
    return offlined


def _node_devices(session, node_id):
    return {did for did, in session.query(WireLogPortBinding.bound_device_id)
            .filter_by(node_id=node_id) if did}


def _apply_register_caps(node: WireLogNode, payload: dict) -> None:
    """注册 caps：缺失/None 保留已有 serial_control；显式声明才替换或清除。"""
    if "caps" not in payload or payload.get("caps") is None:
        existing = node.caps_json if isinstance(node.caps_json, dict) else None
        if isinstance(existing, dict) and "serial_control" in existing:
            _LOG.warning(
                "register omitted caps; keeping serial_control for node %s",
                node.node_id,
            )
        return
    caps = payload["caps"]
    if not isinstance(caps, dict):
        node.caps_json = caps
        return
    if "serial_control" in caps and caps.get("serial_control") is None:
        cleared = {k: v for k, v in caps.items() if k != "serial_control"}
        node.caps_json = cleared
        return
    # 带 caps 的正常注册按原语义替换整份清单（不含 serial_control 即清除）
    node.caps_json = caps


@ownership.serialized
def register(session: Session, token: str, payload: dict) -> dict:
    """节点注册 + 端口上报（全量 upsert）。响应带回 allocated。

    端点冲突的端口以 reason=endpoint_conflict 出现在 ports[]，不进池。
    """
    expire_allocations(session)
    ownership.lock(session)
    node = _auth_and_resolve_node(session, token, payload.get("node_id"))
    ownership.lock_nodes(session, [node.node_id])
    interval_s = resolve_heartbeat_interval_s(payload, node)
    now = utcnow()
    local_ip = payload.get("local_ip") or payload.get("ip")
    if local_ip:
        node.ip = str(local_ip).strip()
    if payload.get("sw_version"):
        node.sw_version = str(payload["sw_version"])
    _apply_register_caps(node, payload)
    if isinstance(payload.get("config"), dict):
        node.config_json = {**(node.config_json or {}), **payload["config"]}
    _merge_location_fields(node, payload)
    _write_app_version_fields(node, payload)
    _persist_heartbeat_interval(node, interval_s)
    node.last_heartbeat_at = now
    node.status = "online"

    affected = _node_devices(session, node.node_id)
    ports_in = validate_comres_ports(
        payload.get("ports") or [], local_ip=node.ip,
    )
    matches = []
    try:
        touched, probe_candidates = _bulk_upsert_comres_bindings(
            session, node, ports_in, node.ip,
        )
        from app.domain import node_res as node_res_svc
        from app.domain import serial_link as serial_link_svc
        for item, port in zip(touched, ports_in):
            if (not isinstance(item, dict) and port.get("_decision") != "in_use"
                    and not _is_allocated(item) and item.com_name == port.get("com")):
                node_res_svc.clear_tcp_com_detached(item)
        _plan_identity_batch(session, node, touched, ports_in)
        for binding, port in zip(touched, ports_in):
            if isinstance(binding, dict):
                matches.append({
                    "basis": "endpoint_conflict",
                    "reason": binding.get("reason"),
                })
                continue
            m = _apply_auto_match(session, binding, port, node.ip)
            matches.append(m)
            serial_link_svc.maybe_recover_binding_device(
                session, binding, node, port=port,
                actor="system", reason="register_link_ok",
            )
        real_bindings = [b for b in touched if not isinstance(b, dict)]
        if ports_in:
            _mark_absent_ports_offline(session, node.node_id, real_bindings)

        # 1.2.4：先落库 commit，再在事务外探测；探测/写回失败不阻断 register
        session.flush()
        for binding in real_bindings:
            if binding.bound_device_id and binding.reach_ok is None and binding not in probe_candidates:
                probe_candidates.append(binding)
        # A full re-registration can include unrelated active ports.
        protected_ids = netid.protected_bindings(session, real_bindings, netid.active_ids(session))
        probe_snap = _reach_probe_snapshots([
            b for b in probe_candidates
            if b.id not in protected_ids and not _is_allocated(b) and not b.detached_by_node
        ])

        if ports_in:
            serial_link_svc.reconcile_devices(session, affected | {b.bound_device_id for b in real_bindings})
        version_policy = resolve_version_policy(session, node, payload)
        _audit(session, node.node_id, "comres_register", actor=node.ip,
               detail={"ports": len(real_bindings), "matches": matches,
                       "heartbeat_interval_s": interval_s,
                       "reach_pending": len(probe_snap)})
        session.commit()
    except IntegrityError as exc:
        session.rollback()
        raise _integrity_port_conflict(exc, ports_in) from exc

    reach = _probe_bindings_for_register(probe_snap)
    by_id = reach.pop("by_id", {}) or {}
    for b in real_bindings:
        info = by_id.get(b.id) if b.id is not None else None
        if not info:
            continue
        session.expire(b)

    resp = {
        "ok": True,
        "node_id": node.node_id,
        "heartbeat_interval_s": interval_s,
        "ports": _ports_response(touched),
        "reach": {
            "checked": reach.get("checked", 0),
            "ok": reach.get("ok", 0),
            "failed": reach.get("failed") or [],
        },
    }
    if version_policy is not None:
        resp["version_policy"] = version_policy
    return resp


@ownership.serialized
def heartbeat(session: Session, token: str, payload: dict) -> dict:
    """周期心跳。带 ports[] 时按全量视图：未出现且未分配 → offline。

    有效占用端口未上报时保持原 health_state（comres_port_skipped_allocated）。
    无 ports 时仅刷新节点心跳并回该节点全部资源 allocated（不停报）。
    """
    expire_allocations(session)
    ownership.lock(session)
    node = _auth_and_resolve_node(session, token, payload.get("node_id"))
    ownership.lock_nodes(session, [node.node_id])
    interval_s = resolve_heartbeat_interval_s(payload, node)
    check_heartbeat_frequency(node.node_id, interval_s)
    now = utcnow()
    local_ip = payload.get("local_ip") or payload.get("ip")
    if local_ip:
        node.ip = str(local_ip).strip()
    if isinstance(payload.get("config"), dict):
        node.config_json = {**(node.config_json or {}), **payload["config"]}
    _merge_location_fields(node, payload)
    _write_app_version_fields(node, payload)
    _persist_heartbeat_interval(node, interval_s)
    node.last_heartbeat_at = now
    node.status = "online"

    affected = _node_devices(session, node.node_id)
    ports_in = validate_comres_ports(
        payload.get("ports") or [], local_ip=node.ip,
    )
    try:
        if ports_in:
            touched, _probe = _bulk_upsert_comres_bindings(
                session, node, ports_in, node.ip,
            )
            from app.domain import serial_link as serial_link_svc

            _plan_identity_batch(session, node, touched, ports_in)
            for binding, port in zip(touched, ports_in):
                if isinstance(binding, dict):
                    continue
                # 真实租用保持；auto 占位续 TTL；未占位则匹配
                _apply_auto_match(session, binding, port, node.ip)
                # t1661：链路 ok 时事件驱动恢复 offline 设备（不等巡检）
                serial_link_svc.maybe_recover_binding_device(
                    session, binding, node, port=port,
                    actor="system", reason="heartbeat_link_ok",
                )

            real_bindings = [b for b in touched if not isinstance(b, dict)]
            _mark_absent_ports_offline(session, node.node_id, real_bindings)
        else:
            # 无 ports 增量时仍回该节点全部资源的 allocated，便于节点同步停心跳
            touched = (session.query(WireLogPortBinding)
                       .filter_by(node_id=node.node_id).all())

        if ports_in:
            serial_link_svc.reconcile_devices(session, affected | {b.bound_device_id for b in real_bindings})
        version_policy = resolve_version_policy(session, node, payload)
        session.commit()
    except IntegrityError as exc:
        session.rollback()
        raise _integrity_port_conflict(exc, ports_in) from exc

    resp = {
        "ok": True,
        "node_id": node.node_id,
        "heartbeat_interval_s": interval_s,
        "ports": _ports_response(touched),
    }
    if version_policy is not None:
        resp["version_policy"] = version_policy
    return resp


@ownership.serialized
def unregister(session: Session, token: str, payload: dict) -> dict:
    """按 node_id + ip + com + endpoint 精确撤销，不整节点清空。"""
    expire_allocations(session)
    node = _auth_and_resolve_node(session, token, payload.get("node_id"))
    ports = payload.get("ports")
    if not ports:
        # 单端口扁平字段也接受
        if payload.get("com") or payload.get("endpoint") or payload.get("com_key"):
            ports = [payload]
        else:
            raise DomainError("COMRES_NO_PORTS", "unregister 需要 ports[] 或 com/endpoint")

    affected = _node_devices(session, node.node_id)
    removed = []
    absent = []
    busy = netid.active_ids(session)
    for port in ports:
        # 注销必须同时符合所有已给的身份条件。旧 endpoint 失配时不能
        # 回退到已复用的 COM/slot；仅传 COM 的旧版仍可按名称注销。
        if not isinstance(port, dict):
            raise DomainError("COMRES_BAD_PORT", "注销条目必须为对象")
        ep = _validate_endpoint(port.get("endpoint"))
        com = _port_com_name(port)
        key = str(port.get("com_key") or "").strip()
        q = session.query(WireLogPortBinding).filter_by(node_id=node.node_id)
        if com:
            q = q.filter_by(com_name=com)
        if key:
            q = q.filter_by(com_key=key)
        address = parse_endpoint(ep) if ep else None
        if address and not (com or key):
            q = q.filter_by(com_key=make_com_key(*address))
        if port.get("slot") is not None:
            try:
                q = q.filter_by(slot=int(port["slot"]))
            except (TypeError, ValueError, OverflowError) as exc:
                raise DomainError("COMRES_BAD_SLOT", "slot 必须为正整数") from exc
        elif not (ep or com or key):
            continue
        binding = q.populate_existing().one_or_none()
        if binding is None or (address and _parse_ip_port(binding.endpoint, None) != address):
            continue
        if _is_allocated(binding) or busy.intersection(netid.observed_devices(session, binding)):
            continue
        if port.get("temporary_absence") is True:
            binding.health_state = "offline"
            binding.reach_ok = False
            binding.reach_error = "temporarily_absent"
            absent.append(binding.com_name)
            continue
        # 保留匹配条件执行 DELETE，避免在读取与删除之间端口已被重新注册。
        current = q.filter_by(id=binding.id, endpoint=binding.endpoint)
        if not current.delete(synchronize_session="fetch"):
            continue
        removed.append({
            "com": binding.com_name, "com_key": binding.com_key,
            "endpoint": binding.endpoint, "slot": binding.slot,
        })

    from app.domain.serial_link import reconcile_devices
    reconcile_devices(session, affected)
    _audit(session, node.node_id, "comres_unregister", actor=node.ip,
           detail={"removed": removed, "requested": len(ports), "temporarily_absent": absent})
    session.commit()
    return {"ok": True, "node_id": node.node_id, "removed": removed}


@ownership.serialized
def allocated_heartbeat(session: Session, payload: dict,
                        actor: str | None = None) -> dict:
    """占用方续约。按 node_id + (com_key|endpoint|com) 定位资源，刷新 TTL。"""
    expire_allocations(session)
    node_id = payload.get("node_id")
    if not node_id:
        raise DomainError("COMRES_NO_NODE", "allocated-heartbeat 需要 node_id")
    node = session.get(WireLogNode, node_id)
    if node is None:
        raise DomainError("COMRES_NODE_NOT_FOUND", f"节点不存在: {node_id}")

    binding = _find_binding(
        session, node_id,
        com_key=payload.get("com_key"),
        slot=payload.get("slot"),
        com=payload.get("com") or payload.get("com_name"),
        endpoint=payload.get("endpoint"),
        ip=payload.get("ip") or payload.get("local_ip") or node.ip,
    )
    if binding is None:
        raise DomainError("COMRES_RESOURCE_NOT_FOUND", "资源不存在")

    from app.domain import node_res as node_res_svc
    node_res_svc.ensure_tcp_com_accessible(binding)

    if (binding.allocated_by or "").startswith("debug:") and _is_allocated(binding):
        raise DomainError("PORT_BUSY", "调试租约请统一续期")
    if not binding.bound_device_id and not binding.allocated_by:
        raise DomainError("COMRES_NOT_ALLOCATED", "资源未分配，无法续约")

    by = payload.get("allocated_by") or actor or binding.allocated_by or "lease-holder"
    ttl = payload.get("ttl_s")
    from app.domain.endpoint_update import require_available
    require_available(session, node_id)
    _mark_allocated(binding, by=str(by), ttl_s=ttl)
    _audit(session, node_id, "comres_allocated_heartbeat",
           actor=str(by), detail={
               "com": binding.com_name, "com_key": binding.com_key,
               "allocated_expire": binding.allocated_expire.isoformat()
               if binding.allocated_expire else None,
               "ttl_s": int(ttl if ttl is not None else ALLOCATED_TTL_S),
           })
    session.commit()
    return {
        "ok": True,
        "node_id": node_id,
        "com": binding.com_name,
        "com_key": binding.com_key,
        "allocated": True,
        "allocated_by": binding.allocated_by,
        "allocated_expire": binding.allocated_expire.isoformat()
        if binding.allocated_expire else None,
        "bound_device_id": binding.bound_device_id,
    }


def _inactive_reason(b: WireLogPortBinding, node: WireLogNode | None) -> str:
    hs = (b.health_state or "").lower()
    if hs == "superseded":
        return "endpoint_superseded"
    if hs == "stale":
        return "heartbeat_stale"
    if hs == "offline":
        return "port_offline"
    if node and (node.status or "") == "dormant":
        return "node_dormant"
    return hs or "inactive"


def _resource_item(b: WireLogPortBinding, node: WireLogNode | None, *,
                   allocated: bool, bound: bool, include_device: bool,
                   inactive: bool = False, now=None) -> dict:
    now = now or utcnow()
    hs = (b.health_state or "").lower()
    if inactive:
        state = hs if hs in _INACTIVE_HEALTH else "inactive"
    elif allocated:
        state = "allocated"
    elif bound:
        state = "bound"
    else:
        state = "pool"
    marker = _allocation_marker_active(b, now)
    item = {
        "node_id": b.node_id,
        "node_ip": node.ip if node else None,
        "node_status": node.status if node else None,
        "location": registered_location(node),
        "com": b.com_name,
        "com_key": b.com_key,
        "tcp_port": b.tcp_port,
        "endpoint": b.endpoint,
        "slot": b.slot,
        "health_state": b.health_state,
        "baud": b.baud,
        "allocated": allocated,
        "bound": bound,
        # 审计保留 allocated_by（含 auto:*），即使 allocated=false
        "allocated_by": b.allocated_by if marker else None,
        "allocated_at": (
            b.allocated_at.isoformat() if marker and b.allocated_at else None
        ),
        "allocated_expire": (
            b.allocated_expire.isoformat()
            if marker and b.allocated_expire else None
        ),
        "device_id": b.bound_device_id if include_device else None,
        "bound_device_id": b.bound_device_id if include_device else None,
        "state": state,
        "inactive": inactive,
        # reach_*：None/空 = 未测（勿当成失败）
        "reach_ok": b.reach_ok,
        "reach_error": b.reach_error,
        "reach_checked_at": (
            b.reach_checked_at.isoformat() if b.reach_checked_at else None
        ),
        "fingerprint": _parse_fingerprint_json(b.fingerprint_json),
        "fp_verdict": None,
    }
    fp = item["fingerprint"]
    if isinstance(fp, dict):
        item["fp_verdict"] = fp.get("verdict")
        # 便于资源池 sn/mac 列：优先 identity，其次 shell_*
        ident = fp.get("identity") if isinstance(fp.get("identity"), dict) else {}
        if not item.get("sn"):
            item["sn"] = (ident.get("sn") or None)
        if not item.get("mac"):
            item["mac"] = (ident.get("mac") or b.shell_mac or None)
        if not item.get("ip"):
            item["ip"] = (ident.get("ip") or b.shell_ip or None)
    else:
        if b.shell_mac:
            item["mac"] = b.shell_mac
        if b.shell_ip:
            item["ip"] = b.shell_ip
    if inactive:
        item["inactive_reason"] = _inactive_reason(b, node)
    return item


def get_port_fingerprint(session: Session, node_id: str, slot: int) -> dict:
    """单端口指纹查询；无指纹时 fingerprint/fp_verdict 为 null。"""
    binding = (session.query(WireLogPortBinding)
               .filter_by(node_id=node_id, slot=int(slot)).one_or_none())
    if binding is None:
        raise DomainError("COMRES_PORT_NOT_FOUND",
                          f"端口不存在: {node_id}/{slot}")
    fp = _parse_fingerprint_json(binding.fingerprint_json)
    return {
        "ok": True,
        "node_id": node_id,
        "slot": int(slot),
        "com": binding.com_name,
        "fingerprint": fp,
        "fp_verdict": fp.get("verdict") if isinstance(fp, dict) else None,
    }


def _classify_reach_error(exc: BaseException) -> str:
    """把 socket 异常归一为 reach_error 短码。"""
    if isinstance(exc, socket.gaierror):
        return "dns"
    if isinstance(exc, TimeoutError) or isinstance(exc, socket.timeout):
        return "timeout"
    en = getattr(exc, "errno", None)
    if en == errno.ECONNREFUSED:
        return "refused"
    if en in (errno.EHOSTUNREACH, errno.ENETUNREACH):
        return "no_route"
    if en == errno.ETIMEDOUT:
        return "timeout"
    if en is not None:
        return f"error:{en}"
    return f"error:{type(exc).__name__}"


def _tcp_probe(endpoint: str, timeout: float) -> tuple[bool, str | None]:
    """对 tcp://host:port 做 create_connection；返回 (ok, error_code)。

    不可达主机 ICMP 常被限速，单次易 TimeoutError；若首次为 timeout
    再试一次同预算，优先落到 no_route/refused。
    """
    try:
        host, port = parse_endpoint(endpoint)
    except SerialConfigError:
        return False, "error:bad_endpoint"
    budget = max(0.2, float(timeout))
    last_err = "timeout"
    for _attempt in range(2):
        try:
            with socket.create_connection((host, int(port)), timeout=budget):
                return True, None
        except Exception as exc:  # noqa: BLE001 - 归一后写库
            last_err = _classify_reach_error(exc)
            if last_err != "timeout":
                return False, last_err
    return False, last_err


def _reach_targets_snapshot(
    session: Session,
    node_id: str | None = None,
    slot: int | None = None,
) -> list[dict]:
    """只读快照：收集待探测端口（plain dict）；调用方应在事务外再探测。"""
    from app.domain.comres_prune import node_effectively_online

    now = utcnow()
    nodes = {n.node_id: n for n in session.query(WireLogNode).all()}
    q = session.query(WireLogPortBinding)
    if node_id:
        q = q.filter(WireLogPortBinding.node_id == str(node_id))
    if slot is not None:
        q = q.filter(WireLogPortBinding.slot == int(slot))
    if not node_id and slot is None:
        online_ids = [
            nid for nid, n in nodes.items()
            if node_effectively_online(n, now=now)
        ]
        if not online_ids:
            return []
        q = q.filter(WireLogPortBinding.node_id.in_(online_ids))

    rows = q.order_by(
        WireLogPortBinding.node_id, WireLogPortBinding.slot,
    ).all()
    out: list[dict] = []
    for b in rows:
        ep = (b.endpoint or "").strip()
        if not ep:
            continue
        node = nodes.get(b.node_id)
        if not node_effectively_online(node, now=now):
            continue
        out.append({
            "id": int(b.id),
            "generation": b.last_checked_at,
            "prior_reach": b.reach_checked_at,
            "device": b.bound_device_id,
            "node_id": b.node_id,
            "slot": b.slot,
            "com": b.com_name,
            "endpoint": ep,
        })
    return out


def _bulk_write_reach(mappings: list[dict]) -> None:
    """短事务批量回写 reach_*（事务内无网络调用）。失败上抛。"""
    if not mappings:
        return
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        ownership.lock(s)
        from app.domain.serial_link import reconcile_devices
        affected = set()
        for row in mappings:
            snap = row.get("snapshot")
            result = s.execute(update(WireLogPortBinding)
                .where(WireLogPortBinding.id == row["id"], *_reach_guard(snap))
                .values(**{k: v for k, v in row.items() if k.startswith("reach_")}))
            if result.rowcount and snap:
                affected.add(snap.get("device"))
        reconcile_devices(s, affected)
        s.commit()
    except Exception:
        s.rollback()
        raise
    finally:
        s.close()


def probe_reach(session: Session, node_id: str | None = None,
                slot: int | None = None, timeout: float = 1.5) -> dict:
    """TRES→endpoint TCP 可达性探测，写 wl_port_binding.reach_*。

    1.2.4 流程：读快照 → 事务外探测 → 短事务 bulk 回写（事务内无网络）。

    - 未限定 node_id/slot：只扫「有效 online」（心跳未超时）节点上有 endpoint 的端口
    - 限定 node_id/slot：按条件扫，但心跳已超时的节点跳过（避免把端口当在线刷新）
    返回 ``{checked, ok, failed:[{node_id,slot,com,endpoint,error}]}``。
    """
    snaps = _reach_targets_snapshot(session, node_id=node_id, slot=slot)
    if not snaps:
        return {"checked": 0, "ok": 0, "failed": []}

    now = utcnow()
    checked = 0
    ok_n = 0
    failed: list[dict] = []
    mappings: list[dict] = []
    for snap in snaps:
        ep = snap["endpoint"]
        ok, err = _tcp_probe(ep, timeout)
        reach_err = None if ok else (err or "error")
        mappings.append({
            "id": snap["id"], "snapshot": snap,
            "reach_ok": bool(ok),
            "reach_error": reach_err,
            "reach_checked_at": now,
        })
        checked += 1
        if ok:
            ok_n += 1
        else:
            failed.append({
                "node_id": snap["node_id"],
                "slot": snap["slot"],
                "com": snap["com"],
                "endpoint": ep,
                "error": reach_err,
            })

    if mappings:
        try:
            _bulk_write_reach(mappings)
        except Exception as exc:  # noqa: BLE001
            _LOG.warning("probe_reach writeback failed: %s", exc)
            return {"checked": 0, "ok": 0, "failed": []}
        # 调用方会话 identity map 可能仍持旧值；过期后下次查询读库
        try:
            session.expire_all()
        except Exception:  # noqa: BLE001
            pass

    return {"checked": checked, "ok": ok_n, "failed": failed}


def list_resources(session: Session, *, read_only: bool = False) -> dict:
    """资源视图三态：已分配 / 已绑定未分配 / 纯池 + inactive（灰显）。

    F6：``auto:*`` 占位计入 bound，不计入 allocated。
    在线视图契约：health_state=offline/stale/superseded 的端口从
    allocated/bound/pool 剔除，放入 inactive（绑定关系仍保留；再次上报可恢复）。

    可分配池仅含已授权节点端口：pending/rejected/revoked 不入池
    （存量无申请记录的节点视为已授权，兼容开放登记）。
    """
    from app.domain import comres_apply

    if not read_only:
        expire_allocations(session)
    nodes = {n.node_id: n for n in session.query(WireLogNode).all()}
    auth_map = comres_apply.auth_status_by_node(session)
    apply_rows = comres_apply.auth_rows_by_node(session)
    rows = (session.query(WireLogPortBinding)
            .order_by(WireLogPortBinding.node_id, WireLogPortBinding.slot)
            .all())
    now = utcnow()
    allocated, bound, pool, inactive = [], [], [], []
    for b in rows:
        node = nodes.get(b.node_id)
        if node is not None:
            auth_status, auth_source = comres_apply.resolve_node_auth(
                node, apply_rows.get(b.node_id))
        else:
            auth_status = auth_map.get(b.node_id) or "none"
            auth_source = "none" if auth_status == "none" else "apply"
        if not _is_online_binding(b):
            item = _resource_item(
                b, node, allocated=False, bound=_is_bound(b, now),
                include_device=True, inactive=True, now=now)
            item["auth_status"] = auth_status
            item["auth_source"] = auth_source
            inactive.append(item)
            continue
        is_alloc = _is_allocated(b, now)
        is_bound = _is_bound(b, now)
        if is_alloc:
            item = _resource_item(
                b, node, allocated=True, bound=True,
                include_device=True, now=now)
            item["auth_status"] = auth_status
            item["auth_source"] = auth_source
            allocated.append(item)
        elif is_bound:
            item = _resource_item(
                b, node, allocated=False, bound=True,
                include_device=True, now=now)
            item["auth_status"] = auth_status
            item["auth_source"] = auth_source
            bound.append(item)
        else:
            # 未授权节点端口不出现在可分配池（避免误领）
            if not comres_apply.is_node_pool_authorized(b.node_id, auth_map):
                continue
            item = _resource_item(
                b, node, allocated=False, bound=False,
                include_device=False, now=now)
            item["auth_status"] = auth_status
            item["auth_source"] = auth_source
            pool.append(item)
    all_items = allocated + bound + pool + inactive
    reach_total = len(all_items)
    reach_ok_n = sum(1 for x in all_items if x.get("reach_ok") is True)
    reach_fail_n = sum(1 for x in all_items if x.get("reach_ok") is False)
    return {
        "allocated": allocated, "bound": bound, "pool": pool,
        "inactive": inactive,
        "reach_summary": {
            "total": reach_total, "ok": reach_ok_n, "fail": reach_fail_n,
        },
    }


def console_url(session: Session, node_id: str, slot: int | None = None, *, include_token: bool = True) -> dict:
    """节点控制台地址（含 token 片段）。

    浏览器点开即可用，无需在页面上手工填 token：
    token 放在 URL fragment（``#t=``）里，不会进服务端日志/Referer，
    页面读取后写入 localStorage 并清掉 hash。
    """
    node = session.get(WireLogNode, node_id)
    if node is None:
        raise DomainError("NODE_NOT_FOUND", f"节点不存在: {node_id}")
    host = node.ip
    cfg = node.config_json or {}
    path = str(cfg.get("console_path") or "/")
    if not path.startswith("/"):
        path = "/" + path
    base = str(cfg.get("console_base_url") or "").strip()
    if base:
        url = base.rstrip("/") + path
    else:
        host = str(cfg.get("console_host") or "").strip() or host
        if not host:
            raise DomainError("NODE_NO_IP", f"节点 {node_id} 还没有上报 IP")
        http_port = int(cfg.get("http_port") or 8787)
        url = f"http://{host}:{http_port}{path}"
    if not include_token:
        return {"node_id": node_id, "url": url.partition("#")[0], "has_token": False, "slot": slot}
    token = (node.caps_json or {}).get("local_token")  # 节点上报的 serialhub 本地 token
    if not token and getattr(node, "token_cipher", None):
        try:
            from app.secret_crypto import decrypt_secret

            token = decrypt_secret(node.token_cipher)
        except Exception:  # noqa: BLE001 - 解密失败就退回无 token 地址
            token = None
    if token:
        url += f"#t={token}"
    return {"node_id": node_id, "url": url, "has_token": bool(token),
            "slot": slot}
