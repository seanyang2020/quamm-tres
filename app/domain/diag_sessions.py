"""远程诊断 v1：会话状态机、独立认证与审计。

本模块不挂公共入口、不读生产配置、不打开串口、不改租约。
存储、时钟、节点上下文、身份校验与审计均可注入。
时间一律 UTC ISO 8601；缺失值为 null。
"""
from __future__ import annotations

import json
import os
import threading
import uuid
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

QUEUE_TTL_S = 120
TRACE_TTL_DEFAULT_S = 600
TRACE_TTL_MAX_S = 1800
SNAPSHOT_TTL_DEFAULT_S = 120
SNAPSHOT_TTL_MAX_S = 1800

MODES = frozenset({"snapshot", "trace"})
STATES = frozenset({
    "queued",
    "claimed",
    "collecting",
    "completed",
    "rejected",
    "revoked",
    "expired",
    "failed",
})
TERMINAL_STATES = frozenset({
    "completed",
    "rejected",
    "revoked",
    "expired",
    "failed",
})
ACTIVE_STATES = frozenset({"queued", "claimed", "collecting"})

ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    "queued": frozenset({"claimed", "rejected", "revoked", "expired", "failed"}),
    "claimed": frozenset({"collecting", "rejected", "revoked", "expired", "failed"}),
    "collecting": frozenset({"completed", "revoked", "expired", "failed"}),
    "completed": frozenset(),
    "rejected": frozenset(),
    "revoked": frozenset(),
    "expired": frozenset(),
    "failed": frozenset(),
}

EVENT_ENVELOPE_FIELDS = (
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
BINDING_FIELDS = (
    "device_id",
    "slot",
    "generation",
    "wiring_generation",
    "bound",
)
SESSION_VIEW_FIELDS = (
    "session_id",
    "state",
    "expires_at",
    "queue_expires_at",
    "site",
    "node_id",
    "edition",
    "boot_id",
    "ports",
    "wiring_generation",
    "operator",
    "mode",
    "reason",
    "ticket_ref",
    "created_at",
    "claimed_at",
    "collected_at",
    "completed_at",
    "reject_reason",
    "fail_reason",
    "snapshot",
    "ack_seq",
    "gap",
)

FORBIDDEN_KEYS = frozenset({
    "token",
    "node_token",
    "local_token",
    "password",
    "passwd",
    "secret",
    "cookie",
    "credential",
    "credentials",
    "authorization",
    "auth",
    "command",
    "cmd",
    "shell",
    "raw",
    "serial",
    "serial_data",
    "rx",
    "tx",
    "file",
    "filepath",
    "path",
    "filename",
    "content",
    "env",
    "environ",
    "config",
    "url",
    "href",
    "script",
})

OPERATOR_ACTIONS = frozenset({
    "create",
    "view",
    "stop",
    "read_events",
    "subscribe",
})
NODE_ACTIONS = frozenset({
    "claim",
    "ingest",
    "stop",
    "view",
    "upload",
    "reject",
})
ALL_ACTIONS = OPERATOR_ACTIONS | NODE_ACTIONS | frozenset({"heartbeat"})

SNAPSHOT_BYTES_BUDGET = 256 * 1024
EVENT_RATE_BUDGET = 32 * 1024
SESSION_BYTES_BUDGET = 5 * 1024 * 1024

_default_service: "DiagSessionService | None" = None
_default_lock = threading.Lock()


class DiagError(Exception):
    """诊断域错误。status 供 HTTP 层映射。"""

    def __init__(self, code: str, message: str, status: int = 400, detail: Any = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.detail = detail


class UtcClock:
    """默认真时钟，返回 timezone-aware UTC。"""

    def now(self) -> datetime:
        return datetime.now(timezone.utc)


class MemoryStore:
    """进程内会话与事件存储。"""

    def __init__(self) -> None:
        self._sessions: dict[str, dict] = {}
        self._events: dict[str, list[dict]] = {}
        self._audit: list[dict] = []
        self._lock = threading.RLock()

    def get_session(self, session_id: str) -> dict | None:
        with self._lock:
            rec = self._sessions.get(session_id)
            return deepcopy(rec) if rec is not None else None

    def put_session(self, record: dict) -> None:
        with self._lock:
            self._sessions[record["session_id"]] = deepcopy(record)

    def list_sessions(self) -> list[dict]:
        with self._lock:
            return [deepcopy(v) for v in self._sessions.values()]

    def get_events(self, session_id: str) -> list[dict]:
        with self._lock:
            return deepcopy(self._events.get(session_id, []))

    def put_events(self, session_id: str, events: list[dict]) -> None:
        with self._lock:
            self._events[session_id] = deepcopy(events)

    def append_audit(self, record: dict) -> None:
        with self._lock:
            self._audit.append(deepcopy(record))

    def list_audit(self) -> list[dict]:
        with self._lock:
            return deepcopy(self._audit)


class FileStore(MemoryStore):
    """临时目录 JSON 存储。每个会话一份记录，审计追加写。"""

    def __init__(self, root: str | os.PathLike[str]) -> None:
        super().__init__()
        self.root = Path(root)
        self.sessions_dir = self.root / "sessions"
        self.events_dir = self.root / "events"
        self.audit_path = self.root / "audit.jsonl"
        self.sessions_dir.mkdir(parents=True, exist_ok=True)
        self.events_dir.mkdir(parents=True, exist_ok=True)
        self._load()

    def _load(self) -> None:
        for path in self.sessions_dir.glob("*.json"):
            rec = json.loads(path.read_text(encoding="utf-8"))
            self._sessions[rec["session_id"]] = rec
        for path in self.events_dir.glob("*.json"):
            session_id = path.stem
            self._events[session_id] = json.loads(path.read_text(encoding="utf-8"))
        if self.audit_path.exists():
            for line in self.audit_path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    self._audit.append(json.loads(line))

    def _atomic_write(self, path: Path, payload: Any) -> None:
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)

    def put_session(self, record: dict) -> None:
        super().put_session(record)
        with self._lock:
            self._atomic_write(
                self.sessions_dir / f"{record['session_id']}.json",
                record,
            )

    def put_events(self, session_id: str, events: list[dict]) -> None:
        super().put_events(session_id, events)
        with self._lock:
            self._atomic_write(self.events_dir / f"{session_id}.json", events)

    def append_audit(self, record: dict) -> None:
        super().append_audit(record)
        with self._lock:
            with self.audit_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")


class EventBuffer:
    """端侧/中心共用的事件缓冲读取接口。"""

    def __init__(self, events: Iterable[dict] | None = None) -> None:
        self._events: list[dict] = []
        self._ack_seq = 0
        self._gap = False
        for item in events or []:
            self.append(item)

    def append(self, event: dict) -> bool:
        seq = event.get("seq")
        if not isinstance(seq, int) or seq < 1:
            raise DiagError("DIAG_INVALID_EVENT", "seq 必须从 1 开始的整数")
        if seq <= self._ack_seq:
            return False
        if seq > self._ack_seq + 1:
            self._gap = True
        self._events.append(deepcopy(event))
        if seq == self._ack_seq + 1:
            self._ack_seq = seq
            while True:
                nxt = self._ack_seq + 1
                if any(e.get("seq") == nxt for e in self._events):
                    self._ack_seq = nxt
                else:
                    break
        self._events.sort(key=lambda e: int(e.get("seq") or 0))
        return True

    def read(self, after: int = 0, limit: int = 100) -> dict:
        after = int(after or 0)
        limit = max(1, int(limit or 100))
        items = [deepcopy(e) for e in self._events if int(e.get("seq") or 0) > after]
        sliced = items[:limit]
        return {
            "events": sliced,
            "ack_seq": self._ack_seq,
            "gap": bool(self._gap),
        }


def isoformat_utc(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    else:
        value = value.astimezone(timezone.utc)
    text = value.replace(microsecond=0).isoformat().replace("+00:00", "Z")
    if text.endswith("Z"):
        return text
    return text + "Z"


def parse_utc(value: str | datetime | None) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    text = str(value).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def can_transition(src: str, dst: str) -> bool:
    return dst in ALLOWED_TRANSITIONS.get(src, frozenset())


def transition(src: str, dst: str) -> str:
    """状态转换接口。非法转换抛 DiagError。"""
    if src not in STATES or dst not in STATES:
        raise DiagError("DIAG_INVALID_STATE", f"未知状态 {src!r} -> {dst!r}")
    if src == dst:
        return dst
    if not can_transition(src, dst):
        raise DiagError(
            "DIAG_ILLEGAL_TRANSITION",
            f"不允许从 {src} 转到 {dst}",
            status=409,
        )
    return dst


def _contains_forbidden(value: Any) -> str | None:
    if isinstance(value, dict):
        for key, nested in value.items():
            lowered = str(key).strip().lower()
            if lowered in FORBIDDEN_KEYS:
                return lowered
            found = _contains_forbidden(nested)
            if found:
                return found
    elif isinstance(value, (list, tuple)):
        for item in value:
            found = _contains_forbidden(item)
            if found:
                return found
    return None


def reject_unsafe_payload(payload: Any) -> None:
    found = _contains_forbidden(payload)
    if found:
        raise DiagError(
            "DIAG_FORBIDDEN_FIELD",
            f"拒绝敏感或越权字段: {found}",
            status=400,
        )


def _nullify(value: Any) -> Any:
    if value == "":
        return None
    return value


def sanitize_binding(binding: Any) -> dict | None:
    if binding is None:
        return None
    if not isinstance(binding, dict):
        return None
    reject_unsafe_payload(binding)
    out = {}
    for key in BINDING_FIELDS:
        out[key] = _nullify(binding.get(key)) if key in binding else None
    return out


def sanitize_snapshot(snapshot: Any) -> dict:
    """只保留快照白名单字段。"""
    if snapshot is None:
        return {"ports": []}
    if not isinstance(snapshot, dict):
        raise DiagError("DIAG_INVALID_SNAPSHOT", "快照必须是对象")
    reject_unsafe_payload(snapshot)
    ports_in = snapshot.get("ports")
    if ports_in is None:
        ports_in = []
    if not isinstance(ports_in, list):
        raise DiagError("DIAG_INVALID_SNAPSHOT", "snapshot.ports 必须是数组")
    ports = []
    for item in ports_in:
        if not isinstance(item, dict):
            raise DiagError("DIAG_INVALID_SNAPSHOT", "端口快照必须是对象")
        reject_unsafe_payload(item)
        row = {}
        for key in SNAPSHOT_PORT_FIELDS:
            if key == "binding":
                row[key] = sanitize_binding(item.get("binding"))
            elif key in item:
                row[key] = _nullify(item.get(key))
            else:
                row[key] = None
        ports.append(row)
    extra = set(snapshot.keys()) - {"ports"}
    if extra:
        # 顶层多余字段直接丢弃，不回传
        pass
    return {"ports": ports}


def sanitize_event(event: Any, *, session_id: str, boot_id: str | None) -> dict:
    if not isinstance(event, dict):
        raise DiagError("DIAG_INVALID_EVENT", "事件必须是对象")
    reject_unsafe_payload(event)
    seq = event.get("seq")
    if not isinstance(seq, int) or seq < 1:
        raise DiagError("DIAG_INVALID_EVENT", "seq 必须从 1 开始")
    incoming_session = event.get("session_id") or session_id
    if incoming_session != session_id:
        raise DiagError("DIAG_SESSION_MISMATCH", "事件 session_id 不匹配", status=409)
    incoming_boot = event.get("boot_id")
    if boot_id and incoming_boot and incoming_boot != boot_id:
        raise DiagError("DIAG_BOOT_MISMATCH", "boot_id 变化，会话结束", status=409)
    result = event.get("result")
    if isinstance(result, dict) and "ports" in result:
        result = sanitize_snapshot(result)
    out = {key: None for key in EVENT_ENVELOPE_FIELDS}
    out["session_id"] = session_id
    out["boot_id"] = incoming_boot if incoming_boot is not None else boot_id
    out["seq"] = seq
    out["ts_utc"] = event.get("ts_utc")
    out["com"] = _nullify(event.get("com"))
    out["stage"] = _nullify(event.get("stage"))
    out["result"] = result if "result" in event else None
    out["reason_code"] = _nullify(event.get("reason_code"))
    if out["ts_utc"] is not None:
        parsed = parse_utc(out["ts_utc"])
        out["ts_utc"] = isoformat_utc(parsed) if parsed else None
    return out


def heartbeat_hint(pending: bool) -> dict:
    """普通心跳仅附加待取提示，不含密钥、地址或命令。"""
    return {"diag_pending": bool(pending)}


def bind_service(service: "DiagSessionService | None") -> None:
    global _default_service
    with _default_lock:
        _default_service = service


def get_bound_service() -> "DiagSessionService":
    with _default_lock:
        if _default_service is None:
            raise DiagError("DIAG_NOT_CONFIGURED", "诊断会话服务未注入", status=503)
        return _default_service


def authorize_session(principal: Any, session_id: str | None, action: str) -> dict:
    """中心授权回调。返回可信会话映射；拒绝抛 PermissionError。"""
    return get_bound_service().authorize_session(principal, session_id, action)


def _principal_kind(principal: Any) -> str:
    if not isinstance(principal, dict):
        raise PermissionError("未知授权")
    kind = principal.get("kind")
    ident = principal.get("id")
    if kind not in {"operator", "node"} or not ident:
        raise PermissionError("未知授权")
    if principal.get("revoked"):
        raise PermissionError("授权已撤销")
    return kind


class DiagSessionService:
    """会话状态机。所有外部依赖注入。"""

    def __init__(
        self,
        *,
        store: MemoryStore | None = None,
        clock: Any | None = None,
        lookup_node: Callable[[str], dict | None] | None = None,
        identity_checker: Callable[[dict, str | None, str], bool] | None = None,
        audit_sink: Callable[[dict], None] | None = None,
        id_factory: Callable[[], str] | None = None,
        queue_ttl_s: int = QUEUE_TTL_S,
    ) -> None:
        self.store = store or MemoryStore()
        self.clock = clock or UtcClock()
        self.lookup_node = lookup_node
        self.identity_checker = identity_checker
        self.audit_sink = audit_sink
        self.id_factory = id_factory or (lambda: "diag_" + uuid.uuid4().hex[:16])
        self.queue_ttl_s = int(queue_ttl_s)
        self._lock = threading.RLock()

    def now(self) -> datetime:
        value = self.clock.now() if hasattr(self.clock, "now") else self.clock()
        if isinstance(value, datetime):
            if value.tzinfo is None:
                return value.replace(tzinfo=timezone.utc)
            return value.astimezone(timezone.utc)
        raise DiagError("DIAG_INVALID_CLOCK", "时钟必须返回 datetime")

    def _audit(self, **fields: Any) -> None:
        record = {
            "ts_utc": isoformat_utc(self.now()),
            "actor": fields.get("actor"),
            "action": fields.get("action"),
            "session_id": fields.get("session_id"),
            "node_id": fields.get("node_id"),
            "ports": fields.get("ports"),
            "ticket_ref": fields.get("ticket_ref"),
            "result": fields.get("result"),
            "bytes": fields.get("bytes"),
            "reason": fields.get("reason"),
        }
        self.store.append_audit(record)
        if self.audit_sink is not None:
            self.audit_sink(deepcopy(record))

    def _node_context(self, node_id: str) -> dict:
        if self.lookup_node is None:
            raise DiagError("DIAG_NOT_CONFIGURED", "节点上下文未注入", status=503)
        ctx = self.lookup_node(node_id)
        if not ctx:
            raise DiagError("DIAG_NODE_UNKNOWN", "未知节点", status=404)
        return ctx

    def _ttl_for(self, mode: str, ttl: Any) -> int:
        if mode == "trace":
            default, maximum = TRACE_TTL_DEFAULT_S, TRACE_TTL_MAX_S
        else:
            default, maximum = SNAPSHOT_TTL_DEFAULT_S, SNAPSHOT_TTL_MAX_S
        if ttl is None:
            return default
        try:
            value = int(ttl)
        except (TypeError, ValueError) as exc:
            raise DiagError("DIAG_INVALID_TTL", "ttl 必须是正整数秒") from exc
        if value <= 0:
            raise DiagError("DIAG_INVALID_TTL", "ttl 必须是正整数秒")
        if value > maximum:
            raise DiagError("DIAG_INVALID_TTL", f"ttl 超过上限 {maximum} 秒")
        return value

    def _expire_record(self, record: dict) -> dict:
        if record["state"] in TERMINAL_STATES:
            return record
        now = self.now()
        queue_deadline = parse_utc(record.get("queue_expires_at"))
        session_deadline = parse_utc(record.get("expires_at"))
        expired = False
        reason = None
        if record["state"] == "queued" and queue_deadline and now >= queue_deadline:
            expired = True
            reason = "queue_timeout"
        elif session_deadline and now >= session_deadline:
            expired = True
            reason = "session_timeout"
        if expired:
            record["state"] = transition(record["state"], "expired")
            record["fail_reason"] = reason
            record["completed_at"] = isoformat_utc(now)
            self.store.put_session(record)
            self._audit(
                actor="system",
                action="expire",
                session_id=record["session_id"],
                node_id=record["node_id"],
                ports=record["ports"],
                ticket_ref=record.get("ticket_ref"),
                result="expired",
                reason=reason,
            )
        return record

    def expire_due(self) -> list[str]:
        changed = []
        with self._lock:
            for rec in self.store.list_sessions():
                before = rec["state"]
                after = self._expire_record(rec)
                if after["state"] != before:
                    changed.append(after["session_id"])
        return changed

    def _active_for_node(self, node_id: str) -> dict | None:
        for rec in self.store.list_sessions():
            rec = self._expire_record(rec)
            if rec.get("node_id") == node_id and rec.get("state") in ACTIVE_STATES:
                return rec
        return None

    def _load(self, session_id: str) -> dict:
        rec = self.store.get_session(session_id)
        if rec is None:
            raise DiagError("DIAG_NOT_FOUND", "会话不存在", status=404)
        return self._expire_record(rec)

    def _public_view(self, record: dict) -> dict:
        view = {key: None for key in SESSION_VIEW_FIELDS}
        for key in SESSION_VIEW_FIELDS:
            if key in record:
                view[key] = deepcopy(record.get(key))
        return view

    def _trusted_mapping(self, record: dict) -> dict:
        return {
            "session_id": record["session_id"],
            "state": record["state"],
            "site": record.get("site"),
            "node_id": record.get("node_id"),
            "edition": record.get("edition"),
            "boot_id": record.get("boot_id"),
            "ports": list(record.get("ports") or []),
            "wiring_generation": record.get("wiring_generation"),
            "operator": record.get("operator"),
            "mode": record.get("mode"),
            "expires_at": record.get("expires_at"),
            "ticket_ref": record.get("ticket_ref"),
        }

    def authorize_session(self, principal: Any, session_id: str | None, action: str) -> dict:
        """返回可信会话映射。未知授权或越权抛 PermissionError。"""
        kind = _principal_kind(principal)
        if action not in ALL_ACTIONS:
            raise PermissionError("未知动作")
        if self.identity_checker is not None:
            allowed = self.identity_checker(principal, session_id, action)
            if not allowed:
                raise PermissionError("身份校验拒绝")
        if action == "create":
            if kind != "operator":
                raise PermissionError("仅操作者可创建会话")
            if not principal.get("site"):
                raise PermissionError("未知授权")
            return {"principal": principal.get("id"), "action": action, "kind": kind}

        if not session_id:
            raise PermissionError("缺少会话")
        record = self.store.get_session(session_id)
        if record is None:
            raise PermissionError("会话不可用")
        record = self._expire_record(record)

        if kind == "operator":
            if action not in OPERATOR_ACTIONS and action != "heartbeat":
                raise PermissionError("操作者无权执行该动作")
            site = principal.get("site")
            if not site or site != record.get("site"):
                raise PermissionError("跨站点越权")
        else:
            if action not in NODE_ACTIONS:
                raise PermissionError("节点无权执行该动作")
            node_id = principal.get("node_id") or principal.get("id")
            if node_id != record.get("node_id"):
                raise PermissionError("跨节点越权")
            if principal.get("site") and record.get("site") and principal.get("site") != record.get("site"):
                raise PermissionError("跨站点越权")

        return self._trusted_mapping(record)

    def create_session(
        self,
        principal: Any,
        *,
        node_id: str,
        ports: list,
        mode: str,
        reason: str,
        ticket_ref: str,
        ttl: Any = None,
    ) -> dict:
        with self._lock:
            self.authorize_session(principal, None, "create")
            if not node_id or not isinstance(node_id, str):
                raise DiagError("DIAG_INVALID", "node_id 必填")
            if not isinstance(ports, list) or not ports:
                raise DiagError("DIAG_INVALID", "ports 必须是非空数组")
            clean_ports = []
            for item in ports:
                if not isinstance(item, str) or not item.strip():
                    raise DiagError("DIAG_INVALID", "ports 元素必须是端口名")
                clean_ports.append(item.strip())
            if mode not in MODES:
                raise DiagError("DIAG_INVALID", "mode 仅支持 snapshot 或 trace")
            if not isinstance(reason, str) or not reason.strip():
                raise DiagError("DIAG_INVALID", "reason 必填")
            if not isinstance(ticket_ref, str) or not ticket_ref.strip():
                raise DiagError("DIAG_INVALID", "ticket_ref 必填")
            ctx = self._node_context(node_id)
            if principal.get("site") != ctx.get("site"):
                raise PermissionError("跨站点越权")
            if self._active_for_node(node_id) is not None:
                raise DiagError("DIAG_NODE_BUSY", "该节点已有进行中的诊断会话", status=409)

            now = self.now()
            ttl_s = self._ttl_for(mode, ttl)
            session_id = self.id_factory()
            record = {
                "session_id": session_id,
                "state": "queued",
                "site": ctx.get("site"),
                "node_id": node_id,
                "edition": ctx.get("edition"),
                "boot_id": ctx.get("boot_id"),
                "ports": clean_ports,
                "wiring_generation": ctx.get("wiring_generation"),
                "operator": principal.get("id"),
                "mode": mode,
                "reason": reason.strip(),
                "ticket_ref": ticket_ref.strip(),
                "created_at": isoformat_utc(now),
                "queue_expires_at": isoformat_utc(now + timedelta(seconds=self.queue_ttl_s)),
                "expires_at": isoformat_utc(now + timedelta(seconds=ttl_s)),
                "claimed_at": None,
                "collected_at": None,
                "completed_at": None,
                "reject_reason": None,
                "fail_reason": None,
                "snapshot": None,
                "ack_seq": 0,
                "gap": False,
                "ttl_s": ttl_s,
                "online_at_create": ctx.get("online"),
            }
            self.store.put_session(record)
            self.store.put_events(session_id, [])
            self._audit(
                actor=principal.get("id"),
                action="create",
                session_id=session_id,
                node_id=node_id,
                ports=clean_ports,
                ticket_ref=ticket_ref.strip(),
                result="queued",
                reason=reason.strip(),
            )
            return {
                "session_id": session_id,
                "state": "queued",
                "expires_at": record["expires_at"],
            }

    def claim(
        self,
        principal: Any,
        *,
        node_id: str,
        session_id: str | None = None,
        boot_id: str | None = None,
        edition: str | None = None,
        wiring_generation: Any = None,
        reject: bool = False,
        reject_reason: str | None = None,
    ) -> dict:
        with self._lock:
            kind = _principal_kind(principal)
            if kind != "node":
                raise PermissionError("仅端侧可领取任务")
            principal_node = principal.get("node_id") or principal.get("id")
            if not node_id or principal_node != node_id:
                raise PermissionError("跨节点越权")

            if session_id:
                record = self._load(session_id)
            else:
                record = None
                for rec in self.store.list_sessions():
                    rec = self._expire_record(rec)
                    if rec.get("node_id") == node_id and rec.get("state") == "queued":
                        record = rec
                        break
                if record is None:
                    raise DiagError("DIAG_NOT_FOUND", "没有可领取的诊断任务", status=404)

            self.authorize_session(principal, record["session_id"], "reject" if reject else "claim")
            if record["node_id"] != node_id:
                raise PermissionError("跨节点越权")
            if record["state"] in TERMINAL_STATES:
                raise DiagError("DIAG_SESSION_CLOSED", f"会话已{record['state']}", status=409)
            if record["state"] != "queued":
                raise DiagError("DIAG_ALREADY_CLAIMED", "任务已被领取", status=409)

            if reject:
                record["state"] = transition(record["state"], "rejected")
                record["reject_reason"] = reject_reason or "node_rejected"
                record["completed_at"] = isoformat_utc(self.now())
                self.store.put_session(record)
                self._audit(
                    actor=principal.get("id"),
                    action="reject",
                    session_id=record["session_id"],
                    node_id=node_id,
                    ports=record["ports"],
                    ticket_ref=record.get("ticket_ref"),
                    result="rejected",
                    reason=record["reject_reason"],
                )
                return self._public_view(record)

            claim_boot = boot_id or principal.get("boot_id")
            claim_edition = edition or principal.get("edition")
            claim_wire = wiring_generation
            if claim_wire is None:
                claim_wire = principal.get("wiring_generation")
            if not claim_boot or not claim_edition or claim_wire is None:
                raise DiagError("DIAG_INVALID_CLAIM", "领取须提供 boot_id、edition、wiring_generation")
            if record.get("boot_id") and record["boot_id"] != claim_boot:
                record["state"] = transition(record["state"], "failed")
                record["fail_reason"] = "boot_id_mismatch"
                record["completed_at"] = isoformat_utc(self.now())
                self.store.put_session(record)
                raise DiagError("DIAG_BOOT_MISMATCH", "启动标识不匹配，会话失败", status=409)
            if record.get("edition") and record["edition"] != claim_edition:
                raise DiagError("DIAG_EDITION_MISMATCH", "发行版不匹配", status=409)
            if (
                record.get("wiring_generation") is not None
                and record.get("wiring_generation") != claim_wire
            ):
                record["state"] = transition(record["state"], "failed")
                record["fail_reason"] = "wiring_changed"
                record["completed_at"] = isoformat_utc(self.now())
                self.store.put_session(record)
                raise DiagError("DIAG_WIRING_MISMATCH", "接线代次变化，会话失败", status=409)

            record["boot_id"] = claim_boot
            record["edition"] = claim_edition
            record["wiring_generation"] = claim_wire
            record["state"] = transition(record["state"], "claimed")
            record["claimed_at"] = isoformat_utc(self.now())
            self.store.put_session(record)
            self._audit(
                actor=principal.get("id"),
                action="claim",
                session_id=record["session_id"],
                node_id=node_id,
                ports=record["ports"],
                ticket_ref=record.get("ticket_ref"),
                result="claimed",
            )
            return {
                "session_id": record["session_id"],
                "state": record["state"],
                "expires_at": record["expires_at"],
                "node_id": record["node_id"],
                "ports": list(record["ports"]),
                "mode": record["mode"],
                "edition": record["edition"],
                "boot_id": record["boot_id"],
                "wiring_generation": record["wiring_generation"],
                "actions": ["snapshot"] if record["mode"] == "snapshot" else ["trace"],
                "budget": {
                    "snapshot_bytes": SNAPSHOT_BYTES_BUDGET,
                    "event_bytes_per_sec": EVENT_RATE_BUDGET,
                    "session_bytes": SESSION_BYTES_BUDGET,
                },
            }

    def get_session(self, principal: Any, session_id: str) -> dict:
        with self._lock:
            self.authorize_session(principal, session_id, "view")
            record = self._load(session_id)
            self._audit(
                actor=principal.get("id"),
                action="view",
                session_id=session_id,
                node_id=record.get("node_id"),
                ports=record.get("ports"),
                ticket_ref=record.get("ticket_ref"),
                result=record.get("state"),
            )
            return self._public_view(record)

    def stop(self, principal: Any, session_id: str, reason: str | None = None) -> dict:
        with self._lock:
            mapping = self.authorize_session(principal, session_id, "stop")
            record = self._load(session_id)
            if record["state"] in TERMINAL_STATES:
                raise DiagError("DIAG_SESSION_CLOSED", f"会话已{record['state']}", status=409)
            record["state"] = transition(record["state"], "revoked")
            record["fail_reason"] = reason or "stopped"
            record["completed_at"] = isoformat_utc(self.now())
            self.store.put_session(record)
            self._audit(
                actor=principal.get("id"),
                action="stop",
                session_id=session_id,
                node_id=mapping.get("node_id"),
                ports=mapping.get("ports"),
                ticket_ref=mapping.get("ticket_ref"),
                result="revoked",
                reason=record["fail_reason"],
            )
            return self._public_view(record)

    def ingest_events(
        self,
        principal: Any,
        session_id: str,
        payload: dict,
    ) -> dict:
        with self._lock:
            self.authorize_session(principal, session_id, "ingest")
            reject_unsafe_payload(payload)
            record = self._load(session_id)
            if record["state"] not in {"claimed", "collecting"}:
                raise DiagError("DIAG_SESSION_CLOSED", "当前状态不能接收事件", status=409)
            events_in = payload.get("events") if isinstance(payload, dict) else None
            if events_in is None:
                events_in = []
            if not isinstance(events_in, list):
                raise DiagError("DIAG_INVALID_EVENT", "events 必须是数组")

            stored = self.store.get_events(session_id)
            buf = EventBuffer(stored)
            accepted_snapshot = None
            fail_reason = None
            for raw in events_in:
                event = sanitize_event(
                    raw,
                    session_id=session_id,
                    boot_id=record.get("boot_id"),
                )
                if record.get("boot_id") and event.get("boot_id") and event["boot_id"] != record["boot_id"]:
                    fail_reason = "boot_id_mismatch"
                    break
                com = event.get("com")
                if com and com not in record.get("ports", []):
                    raise DiagError("DIAG_PORT_SCOPE", "事件端口超出授权范围", status=403)
                buf.append(event)
                if event.get("stage") == "snapshot" and isinstance(event.get("result"), dict):
                    accepted_snapshot = sanitize_snapshot(event["result"])
                if event.get("stage") in {"failed", "error"}:
                    fail_reason = event.get("reason_code") or "collect_failed"
                if event.get("stage") in {"done", "completed"} and record["mode"] == "trace":
                    record["_complete_trace"] = True

            if fail_reason == "boot_id_mismatch":
                record["state"] = transition(record["state"], "failed")
                record["fail_reason"] = fail_reason
                record["completed_at"] = isoformat_utc(self.now())
                self.store.put_session(record)
                raise DiagError("DIAG_BOOT_MISMATCH", "boot_id 变化，会话结束", status=409)

            if record["state"] == "claimed":
                record["state"] = transition(record["state"], "collecting")
            record["collected_at"] = isoformat_utc(self.now())
            snapshot_view = buf.read(after=0, limit=max(1, len(buf._events) or 1))
            record["ack_seq"] = snapshot_view["ack_seq"]
            record["gap"] = bool(snapshot_view["gap"] or payload.get("gap"))
            if accepted_snapshot is not None:
                record["snapshot"] = accepted_snapshot
            if fail_reason:
                record["state"] = transition(record["state"], "failed")
                record["fail_reason"] = fail_reason
                record["completed_at"] = isoformat_utc(self.now())
            elif record["mode"] == "snapshot" and accepted_snapshot is not None:
                record["state"] = transition(record["state"], "completed")
                record["completed_at"] = isoformat_utc(self.now())
            elif record.pop("_complete_trace", False):
                record["state"] = transition(record["state"], "completed")
                record["completed_at"] = isoformat_utc(self.now())

            events_now = buf.read(after=0, limit=max(1, len(buf._events) or 1))["events"]
            self.store.put_events(session_id, events_now)
            self.store.put_session(record)
            encoded = json.dumps(events_in, ensure_ascii=False).encode("utf-8")
            self._audit(
                actor=principal.get("id"),
                action="ingest",
                session_id=session_id,
                node_id=record.get("node_id"),
                ports=record.get("ports"),
                ticket_ref=record.get("ticket_ref"),
                result=record.get("state"),
                bytes=len(encoded),
            )
            return {
                "events": events_now,
                "ack_seq": record["ack_seq"],
                "gap": bool(record["gap"]),
            }

    def read_events(
        self,
        principal: Any,
        session_id: str,
        after: int = 0,
        limit: int = 100,
    ) -> dict:
        with self._lock:
            self.authorize_session(principal, session_id, "read_events")
            record = self._load(session_id)
            stored = self.store.get_events(session_id)
            buf = EventBuffer()
            # 直接按已存事件读取，保留缺口标记
            buf._events = deepcopy(stored)
            buf._ack_seq = int(record.get("ack_seq") or 0)
            buf._gap = bool(record.get("gap"))
            result = buf.read(after=after, limit=limit)
            encoded = json.dumps(result["events"], ensure_ascii=False).encode("utf-8")
            self._audit(
                actor=principal.get("id"),
                action="read_events",
                session_id=session_id,
                node_id=record.get("node_id"),
                ports=record.get("ports"),
                ticket_ref=record.get("ticket_ref"),
                result=record.get("state"),
                bytes=len(encoded),
            )
            return result

    def heartbeat_for_node(self, node_id: str) -> dict:
        with self._lock:
            pending = False
            rec = self._active_for_node(node_id)
            if rec is not None and rec.get("state") == "queued":
                pending = True
            return heartbeat_hint(pending)

    def apply_transition(self, session_id: str, to_state: str, reason: str | None = None) -> dict:
        with self._lock:
            record = self._load(session_id)
            record["state"] = transition(record["state"], to_state)
            if to_state in TERMINAL_STATES:
                record["completed_at"] = isoformat_utc(self.now())
                if to_state == "failed":
                    record["fail_reason"] = reason
                if to_state == "rejected":
                    record["reject_reason"] = reason
            self.store.put_session(record)
            return self._public_view(record)
