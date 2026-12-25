"""Persistent virtual wiring. Runtime leases remain independent of bindings."""
import hashlib
import json

from sqlalchemy import update
from sqlalchemy.exc import IntegrityError

from app.domain.catalog import DomainError
from app.domain.debug_device import BUSY, IDLE
from app.models import DebugDevice, DebugLease, DebugResourceBinding as Binding
from app.utils import utcnow


def key(row):
    # TCP addresses, inventory row IDs, display names and purpose are mutable.
    parts = [row["node_id"], row["kind"], row["key"].strip().casefold()]
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()


def ids(binding):
    return [binding.device_id, *binding.conflicts]


def create(did, row):
    return Binding(resource_key=key(row), device_id=did, node_id=row["node_id"],
                   resource_kind=row["kind"], resource_identity=row, conflicts=[],
                   created_at=utcnow(), updated_at=utcnow())


def backfill(session):
    """Reconcile old releases after upgrades/rollback without editing a profile or lease."""
    # API and worker may run startup migrations concurrently.
    if session.get_bind().dialect.name == "sqlite":
        session.execute(update(Binding).where(Binding.resource_key == "").values(resource_key=""))
    elif session.get_bind().dialect.name == "postgresql":
        from sqlalchemy import text
        session.execute(text("LOCK TABLE debug_resource_binding IN EXCLUSIVE MODE"))
    live = {p.device_id: p.resources for p in session.query(DebugDevice).order_by(DebugDevice.device_id)}
    for lease in session.query(DebugLease).filter(DebugLease.state.in_(BUSY)):
        live.setdefault(lease.device_id, lease.resources)
    wanted = {}
    for did, rows in live.items():
        for row in rows:
            k = key(row)
            if k not in wanted:
                wanted[k] = create(did, row)
            elif did not in ids(wanted[k]):
                wanted[k].conflicts.append(did)
    for b in session.query(Binding).with_for_update():
        new = wanted.pop(b.resource_key, None)
        if not new:
            session.delete(b)
        elif ids(b) != ids(new) or b.resource_identity != new.resource_identity:
            b.device_id, b.conflicts = new.device_id, new.conflicts
            b.resource_identity, b.updated_at = new.resource_identity, utcnow()
    session.add_all(wanted.values())
    session.flush()


def drop(session, did, keep=()):
    for b in session.query(Binding).order_by(Binding.resource_key).with_for_update().populate_existing():
        if did not in ids(b) or b.resource_key in keep:
            continue
        others = [d for d in ids(b) if d != did]
        if not others:
            session.delete(b)
        else:
            b.device_id, b.conflicts = others[0], others[1:]
            p = session.get(DebugDevice, b.device_id)
            if p:
                b.resource_identity = next(r for r in p.resources if key(r) == b.resource_key)
            b.updated_at = utcnow()
    session.flush()


def reject(detail=None):
    info = dict(code="RESOURCE_ALREADY_BOUND", can_apply=False)
    info.update(detail or {})
    message = "资源已绑定虚拟设备，请复用已有设备或向所有者获取认领码"
    if info.get("device_id"):
        message += " " + info["device_id"]
    raise DomainError("RESOURCE_ALREADY_BOUND", message, info)


def replace(session, did, rows):
    wanted = {key(r): r for r in rows}
    if len(wanted) != len(rows):
        reject()
    adapters = {r["adapter_key"] for r in rows if r.get("adapter_key")}
    for current in session.query(Binding).filter(Binding.node_id.in_({r["node_id"] for r in rows})):
        if (current.resource_key in wanted or current.resource_identity.get("adapter_key") in adapters):
            if ids(current) != [did]:
                reject()
    drop(session, did, wanted)
    for k, row in sorted(wanted.items()):
        b = session.get(Binding, k)
        if b is None:
            session.add(create(did, row))
        elif ids(b) != [did]:
            reject()
        else:
            b.resource_identity, b.updated_at = row, utcnow()
    try:
        session.flush()
    except IntegrityError as exc:
        session.rollback()
        raise DomainError("RESOURCE_ALREADY_BOUND", "资源被并发绑定，请刷新后复用") from exc


def _acl_visible(profile, auth, agent_label=None):
    from app.domain.debug_device import can_use
    return bool(auth and profile and can_use(profile, auth, agent_label))


def snapshot(session, inventory, auth=None, node_id=None, management=False, agent_label=None):
    live = {key(r): r for r, _ in inventory.values()}
    profiles = {p.device_id: p for p in session.query(DebugDevice)}
    states = {l.device_id: l.state for l in session.query(DebugLease).filter(DebugLease.state.in_(BUSY))}
    bindings = {b.resource_key: b for b in session.query(Binding)}
    bound = []
    for k, b in bindings.items():
        if node_id and b.node_id != node_id:
            continue
        p = profiles.get(b.device_id)
        allowed = _acl_visible(p, auth, agent_label)
        visible = allowed or (auth is None and p and p.node_id == node_id)
        row = live.get(k)
        saved = b.resource_identity
        item = dict(row) if row else {f: saved.get(f) for f in (
            "kind", "key", "node_id", "node_name", "resource_id", "com", "power_dev", "channel")}
        state = "CONFLICT" if b.conflicts else states.get(b.device_id, "IDLE")
        can_apply = bool(allowed and state == "IDLE" and p and p.expires_at > utcnow() and
                         all(key(r) in live and matches(r, live[key(r)]) and
                             key(r) in bindings and ids(bindings[key(r)]) == [p.device_id] for r in p.resources))
        item.update(state=state, can_apply=can_apply, online=bool(row),
                    identity_changed=bool(row and not matches(saved, row)))
        if visible and p:
            item.update(device_id=p.device_id, name=p.resources[0]["device_name"])
        if can_apply:
            item["recommended_action"] = dict(tool="res_apply", device_id=p.device_id)
        bound.append(item)
    available = []
    adapters = {b.resource_identity.get("adapter_key"): b for b in bindings.values()}
    for k, row in live.items():
        if k in bindings:
            continue
        if row.get("adapter_key") and row["adapter_key"] in adapters:
            original = adapters[row["adapter_key"]]
            item = dict(row, state="IDENTITY_CHANGED", identity_changed=True, can_apply=False)
            owner = profiles.get(original.device_id)
            if _acl_visible(owner, auth, agent_label):
                item["device_id"] = original.device_id
            bound.append(item)
        else:
            available.append(row)
    return dict(available_resources=available, bound_resources=bound)


def matches(saved, live):
    return (saved["resource_id"] == live["resource_id"] or
            bool(saved.get("reuse_key") and saved["reuse_key"] == live.get("reuse_key")))


def lookup(session, rows, auth=None, agent_label=None):
    """Owner or ACL-visible users can reuse an exact set. No subset escalation."""
    from app.domain.debug_device import can_use
    keys = {key(r) for r in rows}
    found = session.query(Binding).filter(Binding.resource_key.in_(keys)).all()
    if not found:
        return None
    devices = {did for b in found for did in ids(b)}
    if not auth or len(devices) != 1:
        reject()
    did = devices.pop()
    p = session.get(DebugDevice, did)
    allowed = bool(p and can_use(p, auth, agent_label))
    if not allowed:
        reject()
    previous = session.get(DebugLease, p.lease_id)
    own = p.principal_id == auth.principal.id
    hint = dict(device_id=did)
    if not previous or previous.state not in IDLE or p.expires_at <= utcnow():
        reject(hint)
    live = {key(r): r for r in rows}
    if keys != {key(r) for r in p.resources}:
        reject(dict(hint, recommended_action=dict(tool="res_debug_resources")))
    if not all(matches(r, live[key(r)]) for r in p.resources):
        reject(dict(hint, identity_changed=True))
    if not own:
        reject(dict(hint, recommended_action=dict(tool="res_apply", device_id=did)))
    return did


def serial_bound(session, port):
    from app.domain.node_res import KIND_TCP_COM
    return bool(port.com_name and session.get(Binding, key(dict(
        node_id=port.node_id, kind=KIND_TCP_COM, key=port.com_name))))


def check_unavailable(session, inventory, requested):
    """An active lease removes the live row. Still explain stale create requests."""
    if not isinstance(requested, list) or not all(isinstance(x, str) for x in requested):
        return
    missing = set(requested).difference(inventory)
    if missing and any(b.resource_identity["resource_id"] in missing for b in session.query(Binding)):
        reject()
