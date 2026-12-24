"""Short-lived QMFlash grants. Only canonical serial RPCs reach FastMCP."""
import json

from app.domain.lease_serial import targets
from app.models import Credential, DebugLease, LoginAssist, Principal
from app.security import AuthContext, AuthError
from app.utils import hash_token, utcnow


def require(condition):
    if not condition:
        raise AuthError("QMFlash serial permission required", 403)


async def read_rpc(scope, receive):
    require(scope["method"] == "POST" and not scope.get("query_string"))
    body = bytearray()
    while True:
        part = await receive()
        require(part["type"] == "http.request")
        body.extend(part.get("body", b""))
        require(len(body) <= 16384)
        if not part.get("more_body"):
            break
    try:
        rpc = json.loads(body)
    except (ValueError, RecursionError):
        raise AuthError("Invalid QMFlash request", 400)
    require(isinstance(rpc, dict) and rpc.get("method") == "tools/call")
    params = rpc.get("params")
    require(isinstance(params, dict) and isinstance(params.get("arguments"), dict))
    return rpc


def authorize(db, token, rpc):
    now = utcnow()
    grant = db.query(LoginAssist).filter_by(client="QMFlash Windows", state="active",
        browser_hash=hash_token(token)).filter(LoginAssist.expires_at > now).first()
    if not grant:
        raise AuthError("QMFlash authorization expired")
    cred = db.get(Credential, grant.credential_id)
    if not cred or cred.revoked or (cred.expires_at and cred.expires_at <= now):
        raise AuthError("QMFlash credential expired")
    person = db.get(Principal, cred.principal_id)
    require(person and person.status == "active")
    auth = AuthContext(person, cred, person.email, False, qmflash_scope=True)
    name = rpc["params"].get("name")
    args = rpc["params"]["arguments"]
    purpose = "QMFlash " + grant.id
    if name == "res_serial_targets":
        require(set(args) <= {"include_catalog"} and isinstance(args.get("include_catalog", False), bool))
    elif name == "res_serial_stream":
        require(set(args) <= {"endpoint", "resource_id"} and isinstance(args.get("endpoint"), str))
    elif name == "res_debug_apply":
        ids = args.get("resource_ids")
        require(set(args) <= {"purpose", "expected_minutes", "resource_ids"}
                and isinstance(ids, list) and len(ids) == 1)
        require(any(p["resource_id"] == ids[0] and p["state"] == "available"
                    for p in targets(db, auth)["ports"]))
        args.update(purpose=purpose, expected_minutes=60)
    elif name in ("res_heartbeat", "res_release"):
        require(set(args) <= {"lease_id", "reason"} and isinstance(args.get("lease_id"), str))
        lease = db.get(DebugLease, args["lease_id"])
        require(lease and lease.credential_id == cred.id and lease.purpose == purpose)
    else:
        raise AuthError("Tool outside QMFlash scope", 403)
    return auth


def replay(receive, rpc):
    # Forward exactly what was validated, including server-owned lease purpose.
    body = json.dumps(rpc).encode()

    async def once():
        nonlocal body
        if body is None:
            return await receive()
        payload, body = body, None
        return {"type": "http.request", "body": payload, "more_body": False}

    return once
