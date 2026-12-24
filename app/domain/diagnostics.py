"""Read-only diagnostic sessions. No serial, lease, TCP listener or power control."""

import hashlib
import hmac
import json
import logging
import os
import re
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

from .diag_events import EventBuffer, sanitize_event, sanitize_snapshot, DiagEventError
from .diag_sessions import (
    DiagError as DiagError,
    DiagSessionService,
    MemoryStore,
    ACTIVE_STATES,
    transition,
    isoformat_utc,
)

log = logging.getLogger("tres.diagnostics.audit")
COM = re.compile(r"COM[1-9][0-9]{0,4}")
IDENT = re.compile(r"[A-Za-z0-9_.:-]{1,96}")


def valid_origin(origin: str) -> bool:
    try:
        parsed = urlsplit(origin)
        return bool(
            parsed.scheme == "https"
            and parsed.hostname
            and parsed.port != 0
            and origin == "https://" + parsed.netloc
            and re.fullmatch(r"[A-Za-z0-9.-]+(?::[0-9]{1,5})?", parsed.netloc)
        )
    except ValueError:
        return False


def load_registry():
    path = os.getenv("TRES_DIAGNOSTICS_CONFIG")
    if not path:
        return {}
    try:
        cfg = json.loads(Path(path).read_text("utf-8"))
        if not cfg.get("enabled") or not IDENT.fullmatch(cfg["site"]):
            return {}
        origins = cfg["origins"]
        if (
            not isinstance(origins, list)
            or not origins
            or not all(isinstance(x, str) and valid_origin(x) for x in origins)
        ):
            return {}
        pairs = cfg["nodes"]
        hashes = [row["sha256"] for row in pairs.values()]
        if len(set(hashes)) != len(hashes) or not all(
            re.fullmatch("[0-9a-f]{64}", x) for x in hashes
        ):
            return {}
        if not all(row["edition"] in ("main", "feat") for row in pairs.values()):
            return {}
        return cfg
    except (KeyError, TypeError, AttributeError, OSError, ValueError):
        log.error("invalid diagnostic registry, disabled")
        return {}


class AuditStore(MemoryStore):
    def append_audit(self, record):
        log.info(
            "diag %s", json.dumps({k: v for k, v in record.items() if k != "reason"})
        )


class Runtime:
    def __init__(self, registry):
        self.cfg = registry
        self.nodes = registry.get("nodes", {})
        self.live = {}
        self.receipts = {}
        self.budgets = {}
        self.buffers = {}
        self.lock = threading.RLock()
        self.service = DiagSessionService(
            store=AuditStore(), lookup_node=self.lookup, identity_checker=self.check
        )

    def lookup(self, node):
        info = self.live.get(node)
        if info and time.monotonic() - info["seen"] < 180:
            return info
        return None

    def hint(self, payload, reply):
        # Never hold up COMRes on a diagnostics reader or a full log queue.
        if (
            not self.nodes
            or not isinstance(reply, dict)
            or not self.lock.acquire(False)
        ):
            return reply
        try:
            node = payload.get("node_id")
            if node not in self.nodes:
                return reply
            hint = payload.get("diag_v1")
            if (
                not isinstance(hint, dict)
                or hint.get("edition") != self.nodes[node]["edition"]
            ):
                self.live.pop(node, None)
                return reply
            boot, wire = hint.get("boot_id"), hint.get("wiring_generation")
            ports = hint.get("ports")
            if not (
                isinstance(ports, list)
                and len(ports) <= 256
                and all(isinstance(p, str) and COM.fullmatch(p) for p in ports)
                and all(isinstance(x, str) and IDENT.fullmatch(x) for x in (boot, wire))
            ):
                return reply
            self.live[node] = dict(
                boot_id=boot,
                wiring_generation=wire,
                site=self.cfg["site"],
                edition=hint["edition"],
                online=True,
                ports=ports,
                seen=time.monotonic(),
            )
            observed = {
                p["com"]: p
                for p in payload.get("ports", [])
                if isinstance(p, dict) and p.get("com") in ports
            }
            ack = {
                p["com"]: p
                for p in reply.get("ports", [])
                if isinstance(p, dict) and p.get("com") in ports
            }
            rows = {}
            for com, sent in observed.items():
                receipt = ack.get(com, {})
                state = (
                    "detached"
                    if receipt.get("detached_by_node")
                    else "rejected"
                    if receipt.get("reason")
                    else "provisional"
                    if receipt.get("provisional")
                    else None
                )
                identity = sent.get("identity_state")
                rows[com] = dict(
                    com=com,
                    selected=True,
                    tcp=bool(sent.get("endpoint")),
                    online=sent.get("online")
                    if isinstance(sent.get("online"), bool)
                    else None,
                    identity_state=identity
                    if identity in ("unknown", "fresh")
                    else None,
                    binding=dict(
                        state=state,
                        bound=receipt.get("bound")
                        if isinstance(receipt.get("bound"), bool)
                        else None,
                    ),
                )
            self.receipts[node] = (boot, wire, isoformat_utc(self.service.now()), rows)
            return {**reply, **self.service.heartbeat_for_node(node)}
        except Exception:
            return reply
        finally:
            self.lock.release()

    def node(self, token):
        if not token or len(token) < 32:
            raise PermissionError()
        digest = hashlib.sha256(token.encode()).hexdigest()
        for node, row in self.nodes.items():
            if hmac.compare_digest(row["sha256"], digest):
                return dict(id=node, node_id=node, site=self.cfg["site"], kind="node")
        raise PermissionError()

    def operator(self, subject):
        if not self.nodes or not subject:
            raise PermissionError()
        return dict(id=subject, site=self.cfg["site"], kind="operator")

    def check(self, actor, sid, action):
        if not sid:
            return action == "create"
        rec = self.service.store.get_session(sid)
        if not rec:
            return False
        if actor["kind"] == "operator":
            if actor["id"] != rec["operator"]:
                return False
            return action not in {"read_events", "subscribe"} or rec["state"] not in {
                "revoked",
                "rejected",
                "failed",
                "expired",
            }
        ctx = self.lookup(rec["node_id"])
        return bool(
            ctx
            and all(
                ctx[k] == rec[k] for k in ("boot_id", "wiring_generation", "edition")
            )
        )

    def start(self, actor, node_id, ports, mode, reason, ticket_ref, ttl=None):
        with self.lock:
            info = self.lookup(node_id) if isinstance(node_id, str) else None
            if (
                mode not in ("snapshot", "trace")
                or not info
                or not isinstance(ports, list)
                or not 1 <= len(ports) <= 32
                or not all(isinstance(p, str) and p in info["ports"] for p in ports)
            ):
                raise PermissionError("节点未配对、离线或端口不在近期快照中")
            if (
                not isinstance(ticket_ref, str)
                or not IDENT.fullmatch(ticket_ref)
                or not isinstance(reason, str)
                or len(reason) > 256
            ):
                raise PermissionError("工单或原因无效")
            store = self.service.store
            self.service.expire_due()
            # Restart invalidates all authorizations. Retain only bounded, sanitized results in memory.
            for sid, rec in list(store._sessions.items()):
                if rec["state"] not in ACTIVE_STATES and len(store._sessions) >= 64:
                    store._sessions.pop(sid)
                    store._events.pop(sid, None)
                    self.budgets.pop(sid, None)
                    self.buffers.pop(sid, None)
            if len(store._sessions) >= 64:
                raise PermissionError("诊断会话已满")
            return self.service.create_session(
                actor,
                node_id=node_id,
                ports=ports,
                mode=mode,
                reason=reason,
                ticket_ref=ticket_ref,
                ttl=ttl,
            )

    def claim(self, actor, body):
        with self.lock:
            result = self.service.claim(
                actor,
                node_id=actor["id"],
                boot_id=body.get("boot_id"),
                edition=body.get("distro"),
                wiring_generation=body.get("wiring_generation"),
            )
            if not result or not result.get("session_id"):
                return result
            rec = self.service.store.get_session(result["session_id"])
            return dict(
                result,
                site_id=rec["site"],
                operator=rec["operator"],
                distro=rec["edition"],
            )

    def status(self, actor, sid):
        with self.lock:
            data = self.service.get_session(actor, sid)
            if data["state"] not in {"claimed", "collecting", "completed"}:
                data.pop("snapshot", None)
            latest = self.receipts.get(data["node_id"])
            if latest and latest[:2] == (data["boot_id"], data["wiring_generation"]):
                data["center"] = dict(
                    collected_at=latest[2],
                    ports=[
                        latest[3].get(com, dict(com=com, skip_reason="not_reported"))
                        for com in data["ports"]
                    ],
                )
            return data

    def stop(self, actor, sid):
        with self.lock:
            return self.service.stop(actor, sid)

    def read(self, actor, sid, after=0, limit=100):
        with self.lock:
            ctx = self.service.authorize_session(actor, sid, "read_events")
            if ctx["state"] in ("expired", "failed", "revoked", "rejected"):
                raise PermissionError()
            buf = self.buffers.get(sid)
            result = (
                buf.read(max(after, 0), min(max(1, limit), 200))
                if buf
                else dict(events=[], ack_seq=0, gap=False)
            )
            self.service._audit(
                actor=actor["id"],
                action="read_events",
                session_id=sid,
                node_id=ctx["node_id"],
                result="ok",
            )
            return result

    def authorize(self, principal, session_id, action):
        if (
            not principal
            or principal.get("kind") != "node"
            or action not in ("stream.publish", "events.write")
        ):
            raise PermissionError()
        with self.lock:
            return self.service.authorize_session(principal, session_id, "ingest")

    def ingest(self, *, principal, session_id, payload, action="events.write"):
        with self.lock:
            ctx = self.authorize(principal, session_id, action)
            size = len(json.dumps(payload, ensure_ascii=False).encode())
            used = self.budgets.get(session_id, 0) + size
            if size > 300 * 1024 or used > 5 * 1024 * 1024:
                raise PermissionError()
            events = payload.get("events")
            if not isinstance(events, list) or len(events) > 64:
                raise PermissionError()
            if ctx["state"] not in {"claimed", "collecting"} or not events:
                raise PermissionError()
            try:
                clean = [sanitize_event(e, session=ctx) for e in events]
                snap = (
                    sanitize_snapshot(payload["snapshot"])
                    if payload.get("snapshot") is not None
                    else None
                )
            except (DiagEventError, ValueError, TypeError, OverflowError):
                raise PermissionError() from None
            if snap:
                if len(snap["ports"]) > len(ctx["ports"]):
                    raise PermissionError()
                for row in snap["ports"]:
                    if (
                        row["com"] not in ctx["ports"]
                        or row["identity_state"] not in (None, "unknown", "fresh")
                        or row["skip_reason"]
                        not in (
                            None,
                            "busy",
                            "no_listener",
                            "offline",
                            "remap",
                            "disabled",
                            "power",
                            "not_selected",
                            "not_shared",
                            "skipped",
                        )
                        or not isinstance(row["tcp"], (bool, type(None)))
                    ):
                        raise PermissionError()
                    binding = row.get("binding")
                    row["binding"] = (
                        {"bound": binding.get("bound")}
                        if isinstance(binding, dict)
                        and isinstance(binding.get("bound"), bool)
                        else None
                    )
            for event in clean:
                if event["seq"] > 1000000 or any(
                    x is not None and not IDENT.fullmatch(x)
                    for x in (event["stage"], event["result"], event["reason_code"])
                ):
                    raise PermissionError()
            buf = self.buffers.setdefault(session_id, EventBuffer())
            result = buf.ingest_sanitized(clean)
            self.budgets[session_id] = used
            rec = self.service.store.get_session(session_id)
            if rec["state"] == "claimed":
                rec["state"] = transition("claimed", "collecting")
            rec.update(
                ack_seq=result["ack_seq"],
                gap=bool(payload.get("gap") or result["gap"]),
                collected_at=isoformat_utc(self.service.now()),
            )
            if snap and not rec.get("snapshot"):
                rec["snapshot"] = snap
                if rec["mode"] == "snapshot":
                    rec["state"] = transition("collecting", "completed")
                    rec["completed_at"] = rec["collected_at"]
            self.service.store.put_session(rec)
            self.service._audit(
                actor=principal["id"],
                session_id=session_id,
                action="ingest",
                result=rec["state"],
                node_id=rec["node_id"],
                bytes=size,
            )
            return dict(ack_seq=result["ack_seq"], gap=rec["gap"])


runtime = Runtime(load_registry())
