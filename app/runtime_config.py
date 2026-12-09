"""运行时配置助手（v0.16）：settings 表 KV 覆盖 pydantic 默认，改完立即生效。

SMTP 仍由 mailer 单独管理（smtp.* 前缀）；此处只覆盖业务白名单键。
"""
from __future__ import annotations

import json
from typing import Any

from sqlalchemy.orm import Session

from app.config import settings as pydantic_settings
from app.models import Setting
from app.utils import utcnow

# 白名单：键 -> 类型与可选范围（int 校验 min/max；bool 无范围）
RUNTIME_SPECS: dict[str, dict[str, Any]] = {
    "patrol_interval_minutes": {"type": "int", "min": 1, "max": 1440},
    # v0.28：pending 设备专项巡检间隔（待检设备频繁探测，尽快转正）
    "pending_patrol_interval_minutes": {"type": "int", "min": 1, "max": 1440},
    # v0.28：探测后端可在线切换（real/mock）；mock 仅当 allow_mock_probe=True 时可供 device_probe
    "probe_backend": {"type": "str", "min_length": 4, "max_length": 8, "choices": ["real", "mock"]},
    "allow_mock_probe": {"type": "bool"},
    "patrol_fail_threshold": {"type": "int", "min": 1, "max": 100},
    "holder_concurrency_limit": {"type": "int", "min": 1, "max": 20},
    "allow_apply_when_suspect": {"type": "bool"},
    "lease_ttl_minutes": {"type": "int", "min": 1, "max": 1440},
    "lease_grace_minutes": {"type": "int", "min": 0, "max": 1440},
    "lease_max_minutes": {"type": "int", "min": 1, "max": 10080},
    "offer_window_seconds": {"type": "int", "min": 5, "max": 3600},
    "credential_valid_days": {"type": "int", "min": 1, "max": 3650},
    "heartbeat_required": {"type": "bool"},
    "heartbeat_interval_minutes": {"type": "int", "min": 1, "max": 1440},
    "heartbeat_miss_grace_minutes": {"type": "int", "min": 0, "max": 1440},
    # v0.24 截图保留策略（设置-截图存储在线修改）
    "screenshot_max_per_device": {"type": "int", "min": 1, "max": 1000},
    "screenshot_retention_days": {"type": "int", "min": 1, "max": 3650},
    "screenshot_total_max": {"type": "int", "min": 1, "max": 100000},
    "screenshot_cleanup_on_release": {"type": "bool"},
    # 端口敲门：总开关 + 默认码/超时 + 按项目名单
    "pending_auto_recover_enabled": {"type": "bool"},
    "pending_knock_eventcode": {"type": "str", "min_length": 3, "max_length": 6, "digits": True},
    "pending_knock_timeout": {"type": "int", "min": 5, "max": 30},
    "knock_projects": {"type": "json", "max_items": 100},
}

RUNTIME_KEYS = frozenset(RUNTIME_SPECS)

_KNOCK_ENTRY_KEYS = frozenset({
    "match", "device_type", "project_name", "eventcode", "wait_timeout",
})
_KNOCK_MATCHES = frozenset({"type", "project", "any"})


def _pydantic_default(key: str) -> Any:
    return getattr(pydantic_settings, key)


def _parse_bool(raw: Any) -> bool:
    if isinstance(raw, bool):
        return raw
    return str(raw).strip().lower() in ("1", "true", "yes", "on")


def _parse_stored(key: str, raw: str | None) -> Any:
    spec = RUNTIME_SPECS[key]
    if raw is None or raw == "":
        return _pydantic_default(key)
    if spec["type"] == "bool":
        return _parse_bool(raw)
    if spec["type"] == "str":
        return str(raw)
    if spec["type"] == "json":
        return json.loads(raw)
    return int(raw)


def _validate_knock_projects(value: Any) -> tuple[Any | None, str | None]:
    """校验 knock 名单；老数据无 match 按 project；project_name='*' 规范化为 any。"""
    if isinstance(value, str):
        try:
            value = json.loads(value) if value.strip() else []
        except json.JSONDecodeError:
            return None, "knock_projects 须为合法 JSON 数组"
    if not isinstance(value, list):
        return None, "knock_projects 须为数组"
    max_items = int(RUNTIME_SPECS["knock_projects"].get("max_items", 100))
    if len(value) > max_items:
        return None, f"knock_projects 最多 {max_items} 项"
    seen: set[tuple[str, str]] = set()
    any_count = 0
    out: list[dict] = []
    for i, item in enumerate(value):
        if not isinstance(item, dict):
            return None, f"knock_projects[{i}] 须为对象"
        unknown = set(item.keys()) - _KNOCK_ENTRY_KEYS
        if unknown:
            return None, f"knock_projects[{i}] 含未知字段：{', '.join(sorted(unknown))}"

        raw_match = item.get("match")
        if raw_match is None or raw_match == "":
            match = "project"
        else:
            match = str(raw_match).strip().lower()
        if match not in _KNOCK_MATCHES:
            return None, f"knock_projects[{i}].match 须为 type / project / any"

        device_type = str(item.get("device_type") or "").strip()
        project_name = str(item.get("project_name") or "").strip()

        # 老写法 project_name="*" → 规范化为 match=any
        if match == "project" and project_name == "*":
            match = "any"
            project_name = ""

        if match == "type":
            if not device_type or len(device_type) > 64:
                return None, f"knock_projects[{i}].device_type 须为 1–64 字符"
            if project_name:
                return None, f"knock_projects[{i}] match=type 时不得填 project_name"
            key = device_type
        elif match == "project":
            if not project_name or len(project_name) > 128:
                return None, f"knock_projects[{i}].project_name 须为 1–128 字符"
            if device_type:
                return None, f"knock_projects[{i}] match=project 时不得填 device_type"
            key = project_name
        else:  # any
            if device_type or project_name:
                return None, f"knock_projects[{i}] match=any 时不得填 device_type / project_name"
            key = "*"
            any_count += 1

        uniq = (match, key)
        if uniq in seen:
            return None, f"knock_projects 中重复：match={match}，键={key}"
        seen.add(uniq)

        entry: dict[str, Any] = {"match": match}
        if match == "type":
            entry["device_type"] = device_type
        elif match == "project":
            entry["project_name"] = project_name

        if "eventcode" in item and item["eventcode"] is not None and item["eventcode"] != "":
            code = str(item["eventcode"]).strip()
            if not (code.isdigit() and 3 <= len(code) <= 6):
                return None, f"knock_projects[{i}].eventcode 须为 3–6 位数字"
            entry["eventcode"] = code
        if "wait_timeout" in item and item["wait_timeout"] is not None and item["wait_timeout"] != "":
            try:
                if isinstance(item["wait_timeout"], bool):
                    raise ValueError("bool")
                wt = int(item["wait_timeout"])
            except (TypeError, ValueError):
                return None, f"knock_projects[{i}].wait_timeout 须为整数"
            if wt < 5 or wt > 30:
                return None, f"knock_projects[{i}].wait_timeout 须在 5–30 之间"
            entry["wait_timeout"] = wt
        out.append(entry)
    if any_count > 1:
        return None, "knock_projects 中 match=any（通配 *）至多一条"
    return out, None


def validate_runtime_value(key: str, value: Any) -> tuple[Any | None, str | None]:
    """校验并规范化单个值。成功返回 (normalized, None)，失败返回 (None, 错误说明)。"""
    if key not in RUNTIME_SPECS:
        return None, f"不支持的配置键：{key}"
    spec = RUNTIME_SPECS[key]
    if spec["type"] == "bool":
        if isinstance(value, bool):
            return value, None
        if isinstance(value, (int, float)) and value in (0, 1):
            return bool(value), None
        if isinstance(value, str) and value.strip().lower() in (
            "0", "1", "true", "false", "yes", "no", "on", "off",
        ):
            return _parse_bool(value), None
        return None, f"{key} 须为布尔值"
    if spec["type"] == "json":
        if key == "knock_projects":
            return _validate_knock_projects(value)
        return None, f"{key} 未实现 json 校验"
    # str
    if spec["type"] == "str":
        if not isinstance(value, str):
            return None, f"{key} 须为字符串"
        sv = value.strip()
        lo = spec.get("min_length", 0)
        hi = spec.get("max_length", 1024)
        if len(sv) < lo or len(sv) > hi:
            return None, f"{key} 长度须在 {lo}–{hi} 之间"
        if spec.get("digits") and not sv.isdigit():
            return None, f"{key} 须为纯数字"
        choices = spec.get("choices")
        if choices and sv not in choices:
            return None, f"{key} 须为 {', '.join(choices)} 之一"
        return sv, None
    # int
    try:
        if isinstance(value, bool):
            raise ValueError("bool is not int")
        iv = int(value)
    except (TypeError, ValueError):
        return None, f"{key} 须为整数"
    lo, hi = spec["min"], spec["max"]
    if iv < lo or iv > hi:
        return None, f"{key} 须在 {lo}–{hi} 之间（当前 {iv}）"
    return iv, None


def get_runtime_value(session: Session, key: str, default: Any = None) -> Any:
    """读运行时值：DB KV 覆盖 pydantic 默认；default 显式传入时优先于 pydantic。"""
    if key not in RUNTIME_SPECS:
        if default is not None:
            return default
        raise KeyError(key)
    row = session.get(Setting, key)
    if row is not None and row.value is not None and row.value != "":
        try:
            return _parse_stored(key, row.value)
        except (TypeError, ValueError, json.JSONDecodeError):
            pass
    if default is not None:
        return default
    return _pydantic_default(key)


def set_runtime_value(session: Session, key: str, value: Any) -> Any:
    """校验后写入 settings 表（不 commit）。返回规范化后的值；非法抛 ValueError。"""
    normalized, err = validate_runtime_value(key, value)
    if err:
        raise ValueError(err)
    # bool 必须按真实值存 true/false：否则 False 也会被写成一个 "true"，
    # 导致 allow_apply_when_suspect / heartbeat_required / screenshot_cleanup_on_release
    # 等开关「关不掉」。
    if isinstance(normalized, bool):
        stored = "true" if normalized else "false"
    elif isinstance(normalized, (list, dict)):
        stored = json.dumps(normalized, ensure_ascii=False, separators=(",", ":"))
    else:
        stored = str(normalized)
    row = session.get(Setting, key)
    if row is None:
        session.add(Setting(key=key, value=stored, updated_at=utcnow()))
    else:
        row.value = stored
        row.updated_at = utcnow()
    return normalized


def runtime_public_view(session: Session) -> dict[str, Any]:
    """GET/PUT /settings 中业务字段视图（不含 location_rule / product_types）。"""
    return {key: get_runtime_value(session, key) for key in RUNTIME_SPECS}
