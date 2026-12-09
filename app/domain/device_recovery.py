"""端口敲门（port knock）拉起设备端 adbd。

算法与 adbscan.generate_knock_sequence 一致：事件码逐位左轮转；3 位码额外 +1000。
例：2223 → [2223, 2232, 2322, 3222]。序列内间隔 0.5s；多轮时轮间 ≥4s；整次总预算 45s。
"""
from __future__ import annotations

import socket
import subprocess
import time
from typing import Any

from app.constants import DeviceStatus

# 内存态：每台 IP 最近一次敲门时间戳，用于冷却，避免每轮巡检重复敲门。
_last_knock: dict[str, float] = {}
KNOCK_COOLDOWN_SECONDS = 600
KNOCK_MAX_ROUNDS = 3
KNOCK_ROUND_GAP_SECONDS = 4.0
KNOCK_SEQUENCE_INTERVAL = 0.5
KNOCK_TOTAL_BUDGET_S = 45
KNOCK_WAIT_MIN = 5
KNOCK_WAIT_MAX = 30


def generate_knock_sequence(eventcode: str) -> list[int]:
    """由事件码生成端口敲门序列（逐位轮转）。"""
    if not eventcode.isdigit():
        raise ValueError(f"事件码必须为纯数字：{eventcode}")
    digits = len(eventcode)
    if digits < 3 or digits > 6:
        raise ValueError(f"事件码长度须为 3–6 位：{digits}")
    rotation_count = digits if digits <= 4 else 5
    sequence: list[int] = []
    current = eventcode
    for i in range(rotation_count):
        port = int(current) + 1000 if digits == 3 else int(current)
        sequence.append(port)
        if i < rotation_count - 1:
            current = current[1:] + current[0]
    return sequence


def ping_ok(host: str) -> bool:
    """ICMP 可达（Linux ping，单次、2s 超时）。"""
    try:
        proc = subprocess.run(
            ["ping", "-c", "1", "-W", "2", host],
            capture_output=True, timeout=6,
        )
        return proc.returncode == 0
    except Exception:
        return False


def tcp_open(host: str, port: int, timeout: float = 1.0) -> bool:
    """目标 TCP 端口是否已有服务监听。"""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _send_knock(host: str, ports: list[int], interval: float = KNOCK_SEQUENCE_INTERVAL) -> None:
    for i, port in enumerate(ports):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(0.5)
        # connect_ex 不抛异常：敲门本就是向关闭端口发起连接尝试。
        sock.connect_ex((host, port))
        sock.close()
        if i < len(ports) - 1:
            time.sleep(interval)


def clamp_wait_timeout(value: int | float | None, default: int = 10) -> int:
    """单轮等待钳制到 5–30。"""
    try:
        iv = int(default if value is None else value)
    except (TypeError, ValueError):
        iv = default
    return max(KNOCK_WAIT_MIN, min(KNOCK_WAIT_MAX, iv))


def knock_entry_match(entry: dict | None) -> str:
    """解析条目 match；缺省按 project；老写法 project_name='*' 视为 any。"""
    if not isinstance(entry, dict):
        return "project"
    raw = str(entry.get("match") or "").strip().lower()
    if raw in ("type", "project", "any"):
        return raw
    if str(entry.get("project_name") or "").strip() == "*":
        return "any"
    return "project"


def extract_device_type(device) -> str | None:
    """从 device 取 type_code：product_type → device_type → model_class。"""
    if device is None:
        return None
    pt = getattr(device, "product_type", None)
    if isinstance(pt, str) and pt.strip():
        return pt.strip()
    if pt is not None:
        code = getattr(pt, "type_code", None)
        if code is not None and str(code).strip():
            return str(code).strip()
    for attr in ("device_type", "model_class"):
        val = getattr(device, attr, None)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def lookup_knock_entry(
    projects: list | None,
    project_name: str | None = None,
    *,
    device_type: str | None = None,
    allow_wildcard: bool = False,
) -> dict | None:
    """匹配优先级：device_type 精确 → project_name 精确 → any（仅 allow_wildcard）。

    缺 device_type 时退化为仅 project（及可选 any），不抛错。
    """
    items = [e for e in (projects or []) if isinstance(e, dict)]
    dt = (device_type or "").strip()
    name = (project_name or "").strip()
    if dt:
        for entry in items:
            if knock_entry_match(entry) != "type":
                continue
            if str(entry.get("device_type") or "").strip() == dt:
                return entry
    if name:
        for entry in items:
            if knock_entry_match(entry) != "project":
                continue
            if str(entry.get("project_name") or "").strip() == name:
                return entry
    if allow_wildcard:
        for entry in items:
            if knock_entry_match(entry) == "any":
                return entry
    return None


def resolve_knock_cfg(
    session,
    project_name: str | None = None,
    device_status: str | None = None,
    *,
    device_type: str | None = None,
    allow_wildcard: bool = False,
) -> dict[str, Any] | None:
    """解析事件码与单轮等待；无命中返回 None。

    - 名单非空：type → project →（仅注册探测）any。
    - 名单空：兼容降级——仅 ``PENDING`` 用全局 pending_knock_*。
    """
    from app.runtime_config import get_runtime_value

    projects = get_runtime_value(session, "knock_projects") or []
    entry = lookup_knock_entry(
        projects,
        project_name,
        device_type=device_type,
        allow_wildcard=allow_wildcard,
    )
    default_code = str(get_runtime_value(session, "pending_knock_eventcode"))
    default_wait = clamp_wait_timeout(get_runtime_value(session, "pending_knock_timeout"))
    if entry is not None:
        code = entry.get("eventcode") or default_code
        wait = entry.get("wait_timeout")
        match = knock_entry_match(entry)
        return {
            "eventcode": str(code),
            "wait_timeout": clamp_wait_timeout(wait, default=default_wait),
            "match": match,
            "project_name": str(entry.get("project_name") or ""),
            "device_type": str(entry.get("device_type") or ""),
        }
    if not projects and device_status == DeviceStatus.PENDING:
        return {
            "eventcode": default_code,
            "wait_timeout": default_wait,
            "match": "project",
            "project_name": (project_name or "").strip() or None,
            "device_type": (device_type or "").strip() or None,
            "legacy_pending": True,
        }
    return None


def should_knock_for(
    session,
    device=None,
    *,
    source: str | None = None,
    project_name: str | None = None,
    device_type: str | None = None,
    device_status: str | None = None,
    allow_wildcard: bool = False,
) -> bool:
    """是否应对该设备尝试 knock（与 probe / patrol 快路径共用）。

    条件：非 mock 的 real 源 + 总开关开启 + 名单命中（或 PENDING 兼容降级）。
    """
    from app.runtime_config import get_runtime_value

    if device is not None:
        source = device.source
        project_name = getattr(device, "project_name", None)
        device_status = getattr(device, "status", None)
        if device_type is None:
            device_type = extract_device_type(device)
    src = (source or "real").strip().lower()
    if src == "mock" or src not in ("real", "adb"):
        return False
    if not bool(get_runtime_value(session, "pending_auto_recover_enabled")):
        return False
    return resolve_knock_cfg(
        session,
        project_name,
        device_status,
        device_type=device_type,
        allow_wildcard=allow_wildcard,
    ) is not None


def knock_probe(
    host: str,
    eventcode: str,
    adb_port: int = 5555,
    wait_timeout: int = 10,
    max_rounds: int = KNOCK_MAX_ROUNDS,
    round_gap: float = KNOCK_ROUND_GAP_SECONDS,
    sequence_interval: float = KNOCK_SEQUENCE_INTERVAL,
    use_cooldown: bool = True,
    total_budget_s: float = KNOCK_TOTAL_BUDGET_S,
) -> dict:
    """多轮敲门；总预算内任一轮 adb 就绪即返回。

    返回 dict 含 adb_ready / recovered / already_up / skipped / rounds_attempted /
    sequence / round_results / elapsed_s / error 等。
    """
    wait_timeout = clamp_wait_timeout(wait_timeout)
    max_rounds = max(1, min(int(max_rounds), KNOCK_MAX_ROUNDS))

    if tcp_open(host, adb_port):
        return {
            "already_up": True,
            "adb_ready": True,
            "recovered": False,
            "rounds_attempted": 0,
            "sequence": [],
            "round_results": [],
            "elapsed_s": 0.0,
        }

    now = time.time()
    if use_cooldown and host in _last_knock and now - _last_knock[host] < KNOCK_COOLDOWN_SECONDS:
        return {
            "skipped": "cooldown",
            "adb_ready": False,
            "recovered": False,
            "wait_seconds": int(KNOCK_COOLDOWN_SECONDS - (now - _last_knock[host])),
            "rounds_attempted": 0,
            "sequence": [],
            "round_results": [],
            "elapsed_s": 0.0,
        }

    try:
        ports = generate_knock_sequence(eventcode)
    except ValueError as exc:
        return {
            "recovered": False,
            "adb_ready": False,
            "error": str(exc),
            "rounds_attempted": 0,
            "sequence": [],
            "round_results": [],
            "elapsed_s": 0.0,
        }

    _last_knock[host] = now
    started = time.time()
    round_results: list[dict] = []
    rounds_attempted = 0
    budget_exhausted = False

    for r in range(1, max_rounds + 1):
        elapsed = time.time() - started
        if elapsed >= total_budget_s:
            budget_exhausted = True
            break

        rounds_attempted = r
        _send_knock(host, ports, interval=sequence_interval)

        round_wait = min(float(wait_timeout), max(0.0, total_budget_s - (time.time() - started)))
        deadline = time.time() + round_wait
        ready = False
        while time.time() < deadline:
            if tcp_open(host, adb_port):
                ready = True
                break
            # 轮询间隔 1s，但不超过剩余预算
            remaining = min(1.0, deadline - time.time(), total_budget_s - (time.time() - started))
            if remaining <= 0:
                break
            time.sleep(remaining)

        waited = time.time() - started
        round_results.append({"round": r, "ready": ready, "waited_s": round(waited, 3)})
        if ready:
            return {
                "recovered": True,
                "adb_ready": True,
                "already_up": False,
                "rounds_attempted": rounds_attempted,
                "sequence": ports,
                "round_results": round_results,
                "elapsed_s": round(time.time() - started, 3),
            }

        if r < max_rounds:
            elapsed = time.time() - started
            if elapsed >= total_budget_s:
                budget_exhausted = True
                break
            gap = min(float(round_gap), max(0.0, total_budget_s - elapsed))
            if gap < float(round_gap):
                # 剩余预算不够完整轮间间隔 → 不再开新一轮
                budget_exhausted = True
                break
            # 轮间结束后若已无预算，下轮 for 头会 break
            time.sleep(gap)

    err = f"敲门 {rounds_attempted} 轮后 adb 未就绪"
    if budget_exhausted:
        err += f"（总预算 {int(total_budget_s)}s 用尽）"
    else:
        err += f"（{wait_timeout}s/轮）"
    return {
        "recovered": False,
        "adb_ready": False,
        "already_up": False,
        "rounds_attempted": rounds_attempted,
        "sequence": ports,
        "round_results": round_results,
        "elapsed_s": round(time.time() - started, 3),
        "error": err,
        "budget_exhausted": budget_exhausted,
    }


def knock_recover(
    host: str,
    eventcode: str,
    adb_port: int = 5555,
    wait_timeout: int = 30,
    use_cooldown: bool = True,
) -> dict:
    """兼容旧单轮 API：等价 ``knock_probe(..., max_rounds=1)``。"""
    return knock_probe(
        host,
        eventcode,
        adb_port=adb_port,
        wait_timeout=clamp_wait_timeout(wait_timeout),
        max_rounds=1,
        use_cooldown=use_cooldown,
    )


def reset_cooldown() -> None:
    """测试用：清空冷却记录。"""
    _last_knock.clear()
