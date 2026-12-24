"""Single-process, bounded, best-effort hints delivered only after successful node authentication."""

import logging
import threading
import time
import uuid
from datetime import datetime, timezone
from app.models import WireLogNode

LOG = logging.getLogger("tres.update_checks")
TTL = 900
COOLDOWN = 300
RESULTS = {
    "received",
    "checking",
    "current",
    "available",
    "waiting_idle",
    "scheduled",
    "disabled",
    "retry_later",
    "incompatible",
    "manual_required",
    "busy",
}
ACTIVE = {"queued", "delivered", "received", "checking"}


class UpdateChecks:
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.lock = threading.Lock()
        self.nodes = {}

    def _view(self, node_id, now):
        d = self.nodes.get(node_id, {})
        support = d.get("policy", "unsupported")
        if d and now - d["seen"] > TTL:
            support = "offline"
        state = d.get("state", "idle")
        age = now - d.get("start", -TTL)
        if state in ACTIVE and age >= TTL:
            state = "expired"
        return {
            "node_id": node_id,
            "policy": support,
            "state": state,
            "request_id": d.get("id"),
            "requested_at": d.get("requested_at"),
            "reported_at": d.get("reported_at"),
            "version": d.get("version"),
            "retry_after": max(0, int(COOLDOWN - age + 0.999)),
        }

    def status(self, node_id):
        with self.lock:
            return self._view(node_id, self.clock())

    def enqueue(self, db, node_id, actor):
        node = db.get(WireLogNode, node_id)
        if not node or node.status == "retired":
            return {"error": "NODE_NOT_FOUND"}
        with self.lock:
            now = self.clock()
            view = self._view(node_id, now)
            if view["policy"] != "enabled":
                return dict(view, error="UPDATE_CHECK_UNAVAILABLE")
            if view["state"] in ACTIVE or view["retry_after"]:
                return dict(view, coalesced=True)
            self.nodes[node_id].update(
                id=uuid.uuid4().hex,
                start=now,
                state="queued",
                requested_at=datetime.now(timezone.utc).isoformat(),
                reported_at=None,
            )
            result = self._view(node_id, now)
        LOG.info(
            "update check requested node=%s actor=%s request=%s",
            node_id,
            actor,
            result["request_id"],
        )
        return result

    def heartbeat(self, payload, reply):
        if not isinstance(reply, dict):
            return reply
        node = payload.get("node_id")
        if not isinstance(node, str) or not node:
            return reply
        policy = payload.get("update_check_v1")
        if not isinstance(policy, str) or policy not in (
            "enabled",
            "disabled",
            "manual",
        ):
            with self.lock:
                self.nodes.pop(node, None)
            return reply
        with self.lock:
            now = self.clock()
            entry = self.nodes.setdefault(node, {})
            version = payload.get("app_version")
            entry.update(
                policy=policy,
                seen=now,
                version=version[:32] if isinstance(version, str) else None,
            )
            view = self._view(node, now)
            if view["state"] not in ACTIVE:
                return reply
            ack = payload.get("update_check_ack")
            state = ack.get("state") if isinstance(ack, dict) else None
            if policy != "enabled":
                state = "disabled"
            elif not (
                isinstance(state, str)
                and state in RESULTS
                and ack.get("id") == entry["id"]
            ):
                state = None
            if state:
                entry.update(
                    state=state, reported_at=datetime.now(timezone.utc).isoformat()
                )
                return reply
            if view["state"] in ("queued", "delivered"):
                entry["state"] = "delivered"
                return dict(reply, update_check={"id": entry["id"], "node_id": node})
            return reply


checks = UpdateChecks()
