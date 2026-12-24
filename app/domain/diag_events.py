"""远程诊断 v1：结构化事件缓冲、白名单提取与会话绑定校验。

本模块不访问串口、不落盘、不读生产配置。时钟、授权回调与快照构建全部由调用方注入。
事件信封只保留白名单字段；原始串口、凭据、任意命令和文件读取一律拒绝。
"""
from __future__ import annotations

import json
import re
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterable, Mapping, Protocol

# 排队默认 120 秒；跟踪默认 600 秒，上限 1800 秒。
QUEUE_TTL_S = 120
TRACE_TTL_S = 600
TRACE_TTL_MAX_S = 1800

MAX_EVENTS = 2000
MAX_AGE_S = 15 * 60
RATE_BYTES_PER_S = 32 * 1024
SESSION_QUOTA_BYTES = 5 * 1024 * 1024
MAX_BATCH = 200
DEFAULT_READ_LIMIT = 100
MAX_READ_LIMIT = 500
MAX_FIELD_LEN = 128
SNAPSHOT_MAX_BYTES = 256 * 1024

EVENT_FIELDS = (
    "session_id",
    "boot_id",
    "seq",
    "ts_utc",
    "com",
    "stage",
    "result",
    "reason_code",
)
SNAPSHOT_PORT_FIELDS = (
    "com",
    "selected",
    "online",
    "tcp",
    "identity_state",
    "skip_reason",
    "binding",
)
SESSION_BIND_FIELDS = (
    "session_id",
    "site",
    "node_id",
    "distro",
    "boot_id",
    "ports",
    "wiring_generation",
    "operator",
    "mode",
    "expires_at",
    "state",
)
SESSION_MODES = frozenset({"snapshot", "trace"})
SESSION_STATES = frozenset({
    "queued",
    "claimed",
    "collecting",
    "completed",
    "rejected",
    "revoked",
    "expired",
    "failed",
})
WRITABLE_STATES = frozenset({"claimed", "collecting"})
TERMINAL_STATES = frozenset({
    "completed",
    "rejected",
    "revoked",
    "expired",
    "failed",
})

# 出现即整批拒绝。未知但非禁键的字段按白名单丢弃。
FORBIDDEN_KEYS = frozenset({
    "raw",
    "serial_raw",
    "serial",
    "rx",
    "tx",
    "hex",
    "bytes",
    "payload_raw",
    "token",
    "node_token",
    "local_token",
    "password",
    "passwd",
    "secret",
    "cookie",
    "authorization",
    "credential",
    "credentials",
    "command",
    "cmd",
    "shell",
    "argv",
    "script",
    "exec",
    "file",
    "path",
    "filepath",
    "filename",
    "content",
    "file_content",
    "url",
    "host",
    "ip",
    "address",
})

TCP_FIELDS = frozenset({"listening", "assigned", "port"})
BINDING_FIELDS = frozenset({"bound", "state", "device_id"})

_ISO_Z = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$"
)


class Clock(Protocol):
    def now(self) -> datetime: ...

    def monotonic(self) -> float: ...


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(timezone.utc)

    def monotonic(self) -> float:
        import time

        return time.monotonic()


class DiagEventError(ValueError):
    """事件或快照未通过白名单/绑定校验。"""


class SessionAuthError(PermissionError):
    """未知或过期授权。"""


AuthorizeSession = Callable[[Any, str, str], Mapping[str, Any]]
BuildSnapshot = Callable[[Iterable[str], Any], Mapping[str, Any]]


def isoformat_utc(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_utc(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    text = str(value).strip()
    if not _ISO_Z.match(text):
        raise DiagEventError("ts_utc 必须为 UTC ISO 8601")
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    parsed = datetime.fromisoformat(text)
    return parsed.astimezone(timezone.utc)


def _norm_key(key: Any) -> str:
    return str(key).strip().lower()


def _walk_forbidden(obj: Any, path: str = "") -> None:
    if isinstance(obj, Mapping):
        for key, val in obj.items():
            nk = _norm_key(key)
            here = f"{path}.{nk}" if path else nk
            if nk in FORBIDDEN_KEYS:
                raise DiagEventError(f"拒绝禁传字段: {here}")
            _walk_forbidden(val, here)
    elif isinstance(obj, (list, tuple)):
        for i, item in enumerate(obj):
            _walk_forbidden(item, f"{path}[{i}]")


def _clip_text(value: Any, field_name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise DiagEventError(f"{field_name} 必须为字符串或 null")
    text = value.strip()
    if text == "":
        return None
    if len(text) > MAX_FIELD_LEN:
        raise DiagEventError(f"{field_name} 超过长度上限")
    return text


def _require_seq(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise DiagEventError("seq 必须为正整数")
    if value < 1:
        raise DiagEventError("seq 从 1 开始")
    return value


def sanitize_event(raw: Any, *, session: Mapping[str, Any]) -> dict[str, Any]:
    """提取事件信封白名单；禁传字段直接拒绝。缺失值填 null。"""
    if not isinstance(raw, Mapping):
        raise DiagEventError("事件必须为对象")
    _walk_forbidden(raw)
    event = {name: raw.get(name) for name in EVENT_FIELDS}
    seq = _require_seq(event.get("seq"))
    session_id = _clip_text(event.get("session_id"), "session_id")
    if not session_id:
        raise DiagEventError("session_id 缺失")
    if session_id != session["session_id"]:
        raise DiagEventError("session_id 与授权会话不一致")
    boot_id = _clip_text(event.get("boot_id"), "boot_id")
    if boot_id is None:
        boot_id = session["boot_id"]
    if boot_id != session["boot_id"]:
        raise DiagEventError("boot_id 与授权会话不一致")
    com = _clip_text(event.get("com"), "com")
    ports = tuple(session.get("ports") or ())
    if com is not None and com not in ports:
        raise DiagEventError("端口不在会话范围内")
    ts = event.get("ts_utc")
    ts_utc = None if ts in (None, "") else isoformat_utc(parse_utc(ts))
    return {
        "session_id": session_id,
        "boot_id": boot_id,
        "seq": seq,
        "ts_utc": ts_utc,
        "com": com,
        "stage": _clip_text(event.get("stage"), "stage"),
        "result": _clip_text(event.get("result"), "result"),
        "reason_code": _clip_text(event.get("reason_code"), "reason_code"),
    }


def _sanitize_tcp(value: Any) -> Any:
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, str):
        return _clip_text(value, "tcp")
    if isinstance(value, Mapping):
        _walk_forbidden(value)
        extra_ok = {k: value.get(k) for k in TCP_FIELDS if k in value}
        out: dict[str, Any] = {}
        for key in TCP_FIELDS:
            if key not in extra_ok:
                out[key] = None
                continue
            item = extra_ok[key]
            if item is None or isinstance(item, (bool, int)):
                out[key] = item
            else:
                out[key] = _clip_text(item, f"tcp.{key}")
        return out
    raise DiagEventError("tcp 字段类型不受支持")


def _sanitize_binding(value: Any) -> Any:
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, str):
        return _clip_text(value, "binding")
    if isinstance(value, Mapping):
        _walk_forbidden(value)
        out: dict[str, Any] = {}
        for key in BINDING_FIELDS:
            item = value.get(key) if key in value else None
            if item is None or isinstance(item, bool):
                out[key] = item
            else:
                out[key] = _clip_text(item, f"binding.{key}")
        return out
    raise DiagEventError("binding 字段类型不受支持")


def sanitize_snapshot(raw: Any) -> dict[str, Any]:
    """快照只保留 ports 白名单字段，缺失值为 null。"""
    if raw is None:
        return {"ports": []}
    if not isinstance(raw, Mapping):
        raise DiagEventError("快照必须为对象")
    _walk_forbidden(raw)
    ports_raw = raw.get("ports")
    if ports_raw is None:
        ports_raw = []
    if not isinstance(ports_raw, list):
        raise DiagEventError("snapshot.ports 必须为数组")
    ports: list[dict[str, Any]] = []
    for row in ports_raw:
        if not isinstance(row, Mapping):
            raise DiagEventError("端口快照必须为对象")
        _walk_forbidden(row)
        item = {name: None for name in SNAPSHOT_PORT_FIELDS}
        item.update({
            "com": _clip_text(row.get("com"), "com"),
            "selected": _as_bool_or_null(row.get("selected"), "selected"),
            "online": _as_bool_or_null(row.get("online"), "online"),
            "tcp": _sanitize_tcp(row.get("tcp")),
            "identity_state": _clip_text(row.get("identity_state"), "identity_state"),
            "skip_reason": _clip_text(row.get("skip_reason"), "skip_reason"),
            "binding": _sanitize_binding(row.get("binding")),
        })
        ports.append(item)
    snap = {"ports": ports}
    encoded = json.dumps(snap, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(encoded) > SNAPSHOT_MAX_BYTES:
        raise DiagEventError("快照超过 256 KiB 上限")
    return snap


def _as_bool_or_null(value: Any, field_name: str) -> bool | None:
    if value is None or isinstance(value, bool):
        return value
    raise DiagEventError(f"{field_name} 必须为布尔或 null")


def take_snapshot(build_snapshot: BuildSnapshot, ports: Iterable[str], cache: Any) -> dict[str, Any]:
    """调用注入的 build_snapshot，再做白名单提取。"""
    raw = build_snapshot(ports, cache)
    return sanitize_snapshot(raw)


def normalize_session_mapping(raw: Any, *, session_id: str, clock: Clock) -> dict[str, Any]:
    """授权回调必须返回完整可信会话映射；缺字段视为未知授权。"""
    if not isinstance(raw, Mapping):
        raise SessionAuthError("授权映射无效")
    mapping = dict(raw)
    # 兼容集成层可能使用的别名，内部统一到规范字段。
    if "site" not in mapping and mapping.get("site_id") is not None:
        mapping["site"] = mapping.get("site_id")
    if "distro" not in mapping and mapping.get("edition") is not None:
        mapping["distro"] = mapping.get("edition")
    if "wiring_generation" not in mapping and mapping.get("wire_generation") is not None:
        mapping["wiring_generation"] = mapping.get("wire_generation")
    missing = [name for name in SESSION_BIND_FIELDS if mapping.get(name) in (None, "", [])]
    # ports 允许空列表以外的缺失；空 ports 仍算已绑定。
    missing = [name for name in missing if not (name == "ports" and mapping.get("ports") == [])]
    if missing:
        raise SessionAuthError("会话绑定不完整")
    if mapping.get("session_id") != session_id:
        raise SessionAuthError("会话编号不一致")
    mode = mapping.get("mode")
    state = mapping.get("state")
    if mode not in SESSION_MODES or state not in SESSION_STATES:
        raise SessionAuthError("会话模式或状态未知")
    ports = mapping.get("ports")
    if not isinstance(ports, (list, tuple)):
        raise SessionAuthError("ports 绑定无效")
    expires = parse_utc(mapping.get("expires_at"))
    if expires is None:
        raise SessionAuthError("缺少有效期")
    now = clock.now()
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    expired = now >= expires
    return {
        "session_id": mapping["session_id"],
        "site": str(mapping["site"]),
        "node_id": str(mapping["node_id"]),
        "distro": str(mapping["distro"]),
        "boot_id": str(mapping["boot_id"]),
        "ports": [str(p) for p in ports],
        "wiring_generation": mapping["wiring_generation"],
        "operator": str(mapping["operator"]),
        "mode": mode,
        "expires_at": isoformat_utc(expires),
        "state": "expired" if expired and state not in TERMINAL_STATES else state,
        "expired": expired,
    }


def authorize_or_reject(
    authorize_session: AuthorizeSession,
    principal: Any,
    session_id: str,
    action: str,
    clock: Clock,
) -> dict[str, Any]:
    """未知授权一律拒绝。回调抛 PermissionError 时原样上抛。"""
    if authorize_session is None:
        raise SessionAuthError("未注入授权回调")
    if principal is None or principal == "":
        raise SessionAuthError("未知授权")
    try:
        raw = authorize_session(principal, session_id, action)
    except PermissionError:
        raise
    except Exception as exc:  # noqa: BLE001 - 授权失败不得泄露内部细节
        raise SessionAuthError("未知授权") from exc
    if raw is None:
        raise SessionAuthError("未知授权")
    return normalize_session_mapping(raw, session_id=session_id, clock=clock)


def _event_nbytes(event: Mapping[str, Any]) -> int:
    return len(json.dumps(event, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


@dataclass
class EventBuffer:
    """内存事件缓冲。read(after, limit) 返回 {events, ack_seq, gap}。"""

    clock: Clock = field(default_factory=SystemClock)
    max_events: int = MAX_EVENTS
    max_age_s: int = MAX_AGE_S
    rate_bytes_per_s: int = RATE_BYTES_PER_S
    quota_bytes: int = SESSION_QUOTA_BYTES
    _events: dict[tuple[str, int], dict[str, Any]] = field(default_factory=dict)
    _order: list[tuple[str, int]] = field(default_factory=list)
    _dropped: int = 0
    _lost_seqs: set[int] = field(default_factory=set)
    _bytes_total: int = 0
    _window_start: float | None = None
    _window_bytes: int = 0
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def ack_seq(self) -> int:
        seqs = {seq for (_boot, seq) in self._events}
        n = 0
        while (n + 1) in seqs:
            n += 1
        return n

    def _prune_locked(self) -> None:
        now = self.clock.now()
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        cutoff = now - timedelta(seconds=self.max_age_s)
        keep: list[tuple[str, int]] = []
        for key in self._order:
            event = self._events.get(key)
            if event is None:
                continue
            ts = event.get("ts_utc")
            stale = False
            if ts:
                try:
                    stale = parse_utc(ts) < cutoff
                except DiagEventError:
                    stale = False
            if stale:
                self._events.pop(key, None)
                self._dropped += 1
                self._lost_seqs.add(key[1])
                continue
            keep.append(key)
        self._order = keep
        while len(self._order) > self.max_events:
            old = self._order.pop(0)
            self._events.pop(old, None)
            self._dropped += 1
            self._lost_seqs.add(old[1])

    def _rate_allow_locked(self, nbytes: int) -> bool:
        now_m = self.clock.monotonic()
        if self._window_start is None or (now_m - self._window_start) >= 1.0:
            self._window_start = now_m
            self._window_bytes = 0
        if self._bytes_total + nbytes > self.quota_bytes:
            return False
        if self._window_bytes + nbytes > self.rate_bytes_per_s:
            return False
        self._window_bytes += nbytes
        self._bytes_total += nbytes
        return True

    def ingest_sanitized(self, events: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
        accepted: list[dict[str, Any]] = []
        dropped = 0
        with self._lock:
            self._prune_locked()
            for raw in events:
                event = dict(raw)
                key = (str(event["boot_id"]), int(event["seq"]))
                if key in self._events:
                    continue
                nbytes = _event_nbytes(event)
                if not self._rate_allow_locked(nbytes):
                    dropped += 1
                    self._dropped += 1
                    self._lost_seqs.add(int(event["seq"]))
                    continue
                self._events[key] = event
                self._order.append(key)
                self._lost_seqs.discard(int(event["seq"]))
                accepted.append(event)
            self._prune_locked()
            view = self._read_locked(after=0, limit=self.max_events)
            view["accepted"] = accepted
            view["dropped"] = dropped
            return view

    def _gap_locked(self, after: int) -> bool:
        pending_lost = {seq for seq in self._lost_seqs if seq > after}
        if pending_lost:
            return True
        seqs = {seq for (_boot, seq) in self._events}
        if not seqs:
            return bool(self._dropped)
        hi = max(seqs)
        lo = max(after + 1, 1)
        for seq in range(lo, hi + 1):
            if seq not in seqs:
                return True
        return False

    def _read_locked(self, after: int, limit: int) -> dict[str, Any]:
        self._prune_locked()
        after_n = 0 if after in (None, "") else int(after)
        if after_n < 0:
            after_n = 0
        limit_n = DEFAULT_READ_LIMIT if limit in (None, "") else int(limit)
        if limit_n < 1:
            limit_n = 1
        cap = max(self.max_events, MAX_READ_LIMIT)
        limit_n = min(limit_n, cap)
        rows = [self._events[key] for key in self._order if key in self._events and key[1] > after_n]
        rows.sort(key=lambda item: item["seq"])
        page = [dict(item) for item in rows[:limit_n]]
        return {
            "events": page,
            "ack_seq": self.ack_seq(),
            "gap": self._gap_locked(after_n),
        }

    def read(self, after: int = 0, limit: int = DEFAULT_READ_LIMIT) -> dict[str, Any]:
        with self._lock:
            return self._read_locked(after, limit)

    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                "count": len(self._events),
                "dropped": self._dropped,
                "bytes_total": self._bytes_total,
            }


class DiagEventService:
    """中心端事件服务：逐批授权，未授权不建缓存。"""

    def __init__(
        self,
        *,
        authorize_session: AuthorizeSession,
        clock: Clock | None = None,
        buffer_factory: Callable[[], EventBuffer] | None = None,
    ) -> None:
        self.authorize_session = authorize_session
        self.clock = clock or SystemClock()
        self._buffer_factory = buffer_factory or (lambda: EventBuffer(clock=self.clock))
        self._buffers: dict[str, EventBuffer] = {}
        self._snapshots: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()

    def known_sessions(self) -> list[str]:
        with self._lock:
            return sorted(self._buffers)

    def _buffer_for(self, session_id: str) -> EventBuffer:
        with self._lock:
            buf = self._buffers.get(session_id)
            if buf is None:
                buf = self._buffer_factory()
                self._buffers[session_id] = buf
            return buf

    def authorize(self, principal: Any, session_id: str, action: str) -> dict[str, Any]:
        return authorize_or_reject(
            self.authorize_session, principal, session_id, action, self.clock
        )

    def ingest(
        self,
        *,
        principal: Any,
        session_id: str,
        payload: Mapping[str, Any],
        action: str = "events.write",
    ) -> dict[str, Any]:
        session = self.authorize(principal, session_id, action)
        if session.get("expired") or session["state"] == "expired":
            raise SessionAuthError("会话已过期")
        if session["state"] not in WRITABLE_STATES:
            raise SessionAuthError("当前状态不可写入事件")
        if not isinstance(payload, Mapping):
            raise DiagEventError("请求体必须为对象")
        _walk_forbidden(payload)
        events_raw = payload.get("events", [])
        if events_raw is None:
            events_raw = []
        if not isinstance(events_raw, list):
            raise DiagEventError("events 必须为数组")
        if len(events_raw) > MAX_BATCH:
            raise DiagEventError("单批事件数量超限")
        sanitized = [sanitize_event(item, session=session) for item in events_raw]
        snapshot = None
        if "snapshot" in payload:
            snapshot = sanitize_snapshot(payload.get("snapshot"))
        buf = self._buffer_for(session_id)
        result = buf.ingest_sanitized(sanitized)
        if snapshot is not None:
            with self._lock:
                self._snapshots[session_id] = snapshot
        return {
            "events": list(result.get("accepted") or []),
            "ack_seq": result["ack_seq"],
            "gap": result["gap"],
        }

    def read_events(
        self,
        *,
        principal: Any,
        session_id: str,
        after: int = 0,
        limit: int = DEFAULT_READ_LIMIT,
        action: str = "events.read",
    ) -> dict[str, Any]:
        session = self.authorize(principal, session_id, action)
        if session.get("expired") or session["state"] == "expired":
            raise SessionAuthError("会话已过期")
        limit_n = DEFAULT_READ_LIMIT if limit in (None, "") else int(limit)
        limit_n = max(1, min(limit_n, MAX_READ_LIMIT))
        with self._lock:
            buf = self._buffers.get(session_id)
        if buf is None:
            return {"events": [], "ack_seq": 0, "gap": False}
        return buf.read(after, limit_n)

    def get_snapshot(self, *, principal: Any, session_id: str) -> dict[str, Any] | None:
        self.authorize(principal, session_id, "events.read")
        with self._lock:
            snap = self._snapshots.get(session_id)
            return None if snap is None else json.loads(json.dumps(snap))

    def drop_session(self, session_id: str) -> None:
        with self._lock:
            self._buffers.pop(session_id, None)
            self._snapshots.pop(session_id, None)
