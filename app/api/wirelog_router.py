"""WireLog 北向路由（见 WIRELOG-DESIGN.md API-1..10）。

节点侧（register/heartbeat/report）用 Bearer node_token 鉴权；
管理侧用 TRES Web 会话（require_login / require_admin）。
"""
from __future__ import annotations

import asyncio
import json
import logging
import secrets
import socket as _socket
import urllib.error
import urllib.request

from fastapi import (APIRouter, Body, Depends, Header, HTTPException, Response,
                     WebSocket)
from sqlalchemy.orm import Session

from app.api.endpoint_version import endpoint_payload
from app.db import SessionLocal, get_session
from app.domain import comres, comres_apply, serial_probe, wirelog
from app.domain.catalog import DomainError
from app.domain.comres import _parse_ip_port
from app.domain.prober_uart import RAW_TCP_AUTH
from app.models import Credential, Principal, WireLogNode, WireLogPortBinding
from app.serial_tcp import SerialConfigError, parse_endpoint
from app.utils import utcnow
from app import web_auth

logger = logging.getLogger(__name__)

# 端侧 deskserialhub 换行设置透传（短超时，避免拖住 TRES 请求）
_SHELL_NL_CONNECT_TIMEOUT_S = 3.0
_SHELL_NL_READ_TIMEOUT_S = 3.0
_SHELL_NL_HTTP_TIMEOUT_S = _SHELL_NL_CONNECT_TIMEOUT_S + _SHELL_NL_READ_TIMEOUT_S
_DISPLAY_NEWLINE_VALUES = frozenset({"auto", "normalize", "raw"})
_ENTER_NEWLINE_VALUES = frozenset({"cr", "lf", "crlf"})


def _mark_shell_online_after_tcp(node_id: str, slot: int) -> None:
    """TCP 连上后独立短事务自愈 shell_reachable（不影响 ws 主流程）。

    失败静默（仅 warning）；不得复用 ws 生命周期内的 session。
    t1661：会话开始即事件驱动恢复绑定的 offline 设备。
    """
    s = SessionLocal()
    try:
        binding = (s.query(WireLogPortBinding)
                   .filter_by(node_id=node_id, slot=int(slot)).one_or_none())
        if binding is None:
            return
        binding.shell_reachable = True
        binding.health_state = "online"
        binding.last_checked_at = utcnow()
        from app.domain import serial_link as serial_link_svc

        node = s.get(WireLogNode, node_id)
        serial_link_svc.maybe_recover_binding_device(
            s, binding, node, actor="system", reason="shell_session_start",
        )
        s.commit()
    except Exception:  # noqa: BLE001 - 自愈不得打断 shell
        logger.warning(
            "shell_reachable self-heal failed node=%s slot=%s",
            node_id, slot, exc_info=True,
        )
        try:
            s.rollback()
        except Exception:  # noqa: BLE001
            pass
    finally:
        s.close()


def _shell_write_access(session, node: WireLogNode) -> tuple[bool, str, str]:
    """节点已授权(approved)即可写；返回 (can_write, write_mode, reason)。"""
    apply_row = comres_apply.auth_rows_by_node(session).get(node.node_id)
    auth_status, _auth_source = comres_apply.resolve_node_auth(node, apply_row)
    if auth_status == "approved":
        return True, "rw", "节点已授权，默认读写"
    return False, "ro", "节点未授权，只读"


def _shell_lease_write_access(
    session, binding: WireLogPortBinding | None, ident: dict | None
) -> tuple[bool, str, str]:
    """若 binding 绑了设备：必须持有该设备活跃租约才能写。

    admin 无租约时自动短租（ensure_web_admin_lease）；BUSY/LOCKED/ACL 等不抢占，降级只读。
    未绑定设备时不做租约门禁（COMRes 节点页直开串口仍走节点授权口径）。
    """
    if binding is None or not (binding.bound_device_id or "").strip():
        return True, "rw", ""
    device_id = binding.bound_device_id
    email = (ident or {}).get("email") or ""
    role = (ident or {}).get("role") or ""
    from app.constants import LeaseState
    from app.models import Lease

    lease = (
        session.query(Lease)
        .filter(Lease.device_id == device_id, Lease.state.in_(LeaseState.ACTIVE))
        .first()
    )
    if lease is not None:
        holder = lease.principal.email if lease.principal else None
        if holder and holder != email:
            return False, "ro", f"设备已被 {holder} 租用，不可写串口"
        return True, "rw", "持有设备租约，可写"

    no_lease_msg = f"设备 {device_id} 无活跃租约；请先在 Web 申请短租后再写串口"
    if role == "admin" and ident is not None:
        from app.domain import leasing
        from app.security import AuthContext

        principal = session.get(Principal, ident.get("principal_id"))
        credential = session.get(Credential, ident.get("credential_id"))
        if principal is None or credential is None:
            return False, "ro", no_lease_msg
        auth = AuthContext(
            principal=principal,
            credential=credential,
            email=email,
            is_admin=True,
        )
        try:
            leasing.ensure_web_admin_lease(session, auth, device_id)
            return True, "rw", "admin 自动租约"
        except DomainError as e:
            return False, "ro", e.message or no_lease_msg
    return False, "ro", no_lease_msg

router = APIRouter(prefix="/wirelog")


def _bearer(authorization: str | None) -> str:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="缺少 Bearer token")
    return authorization.split(" ", 1)[1].strip()


def _domain_http(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except DomainError as e:
        if "UNAUTHORIZED" in e.code:
            status = 401
        elif "NOT_FOUND" in e.code:
            status = 404
        elif "CONFLICT" in e.code:
            status = 409
        else:
            status = 400
        raise HTTPException(status_code=status, detail={
            "code": e.code, "message": e.message, "detail": e.detail})


# ---------------- 节点侧（API-1..3，响应带 HMAC 签名头）

def _signed(session, token, payload, data):
    nonce = str(payload.get("nonce") or secrets.token_hex(8))
    try:
        body, headers = wirelog.sign_response(session, token, nonce, data)
    except DomainError as e:
        status = 401 if "UNAUTHORIZED" in e.code else 400
        raise HTTPException(status_code=status, detail={
            "code": e.code, "message": e.message})
    return Response(content=body, media_type="application/json", headers=headers)


@router.post("/register")
def register(authorization: str | None = Header(default=None),
             payload: dict = Depends(endpoint_payload),
             session: Session = Depends(get_session)):
    token = _bearer(authorization)
    data = _domain_http(wirelog.register, session, token, payload)
    return _signed(session, token, payload, data)


@router.post("/heartbeat")
def heartbeat(authorization: str | None = Header(default=None),
              payload: dict = Depends(endpoint_payload),
              session: Session = Depends(get_session)):
    token = _bearer(authorization)
    data = _domain_http(wirelog.heartbeat, session, token, payload)
    return _signed(session, token, payload, data)


@router.post("/report")
def report(authorization: str | None = Header(default=None),
           payload: dict = Depends(endpoint_payload),
           session: Session = Depends(get_session)):
    token = _bearer(authorization)
    data = _domain_http(wirelog.report_event, session, token, payload)
    return _signed(session, token, payload, data)


# ---------------- 管理侧（API-4..10）

@router.get("/nodes")
def nodes(session: Session = Depends(get_session),
          _id=Depends(web_auth.require_login)):
    return wirelog.list_nodes(session)


@router.get("/nodes/{node_id}")
def node_detail(node_id: str, session: Session = Depends(get_session),
                _id=Depends(web_auth.require_login)):
    return _domain_http(wirelog.get_node, session, node_id, include_token=not _id.assist_id)


@router.get("/device/{device_id}/bindings")
def device_wl_bindings(device_id: str, session: Session = Depends(get_session),
                       _id=Depends(web_auth.require_login)):
    return wirelog.device_bindings(session, device_id)


@router.put("/nodes/{node_id}/config")
def put_config(node_id: str, payload: dict = Body(...),
               session: Session = Depends(get_session),
               identity=Depends(web_auth.require_admin)):
    return _domain_http(wirelog.set_config, session, node_id,
                        payload, identity.email)


@router.get("/association-options")
def association_options(device_id: str, session: Session = Depends(get_session),
                        node_id: str | None = None, q: str | None = None,
                        identity=Depends(web_auth.require_admin)):
    from app.domain import association
    return _domain_http(association.options, session, device_id, node_id=node_id, q=q)


@router.post("/nodes/{node_id}/force-bind")
def force_bind(node_id: str, payload: dict = Body(...), session: Session = Depends(get_session),
               identity=Depends(web_auth.require_admin)):
    return _domain_http(wirelog.force_bind, session, node_id, payload, identity.email)


@router.post("/nodes/{node_id}/bind")
def post_bind(node_id: str, payload: dict = Body(default={}),
              session: Session = Depends(get_session),
              identity=Depends(web_auth.require_admin)):
    return _domain_http(wirelog.bind_port, session, node_id,
                        payload.get("slot"), payload.get("device_id"),
                        identity.email, confirm=payload.get("confirm") is True,
                        expected=payload if "expected_device_id" in payload or payload.get("unbind") else None,
                        unbind=payload.get("unbind") is True)


@router.post("/enroll", dependencies=[Depends(web_auth.forbid_temporary)])
def post_enroll(payload: dict = Body(default={}),
                session: Session = Depends(get_session),
                identity=Depends(web_auth.require_admin)):
    """[deprecated t942] 开放登记发放节点。

    管理面「发放新节点」入口已移除；请走 ``POST /api/comres/apply``。
    本接口保留兼容旧脚本 / MCP；不要从新 UI 调用。
    """
    payload = payload or {}
    return wirelog.enroll(
        session,
        adb_address=payload.get("adb_address") or None,
        operator=identity.email,
        display_name=payload.get("display_name"),
        model_class=payload.get("model_class") or "esl2_hk")


@router.post("/nodes/{node_id}/uart-register")
def post_uart_register(node_id: str, payload: dict = Body(default={}),
                       session: Session = Depends(get_session),
                       identity=Depends(web_auth.require_login)):
    return _domain_http(wirelog.uart_register, session, node_id,
                        payload.get("slot"), identity.email,
                        payload.get("position_code"), payload.get("owner"))


@router.post("/nodes/{node_id}/retire")
def post_retire(node_id: str, session: Session = Depends(get_session),
                identity=Depends(web_auth.require_admin)):
    return _domain_http(wirelog.retire_node, session, node_id, identity.email)


@router.delete("/nodes/{node_id}")
def delete_node(node_id: str, session: Session = Depends(get_session),
                identity=Depends(web_auth.require_admin)):
    return _domain_http(wirelog.delete_node, session, node_id, identity.email)


@router.post("/nodes/{node_id}/purge")
def post_purge_node(node_id: str, session: Session = Depends(get_session),
                    identity=Depends(web_auth.require_admin)):
    """一键「退役并删除」：未 retired 先补 retire，再级联硬删（仅 admin）。"""
    return _domain_http(wirelog.purge_node, session, node_id, identity.email)

# ---------------- 浏览器串口 shell（WebSocket ↔ serialhub raw TCP，v0.29.3）

SHELL_CONNECT_TIMEOUT_S = 5.0
SHELL_LOGIN_TIMEOUT_S = 6.0
SHELL_MAX_BUFFER_HINT = 256 * 1024


def _caps_dict(node) -> dict:
    caps = node.caps_json
    if isinstance(caps, dict):
        return caps
    if isinstance(caps, str) and caps.strip().startswith("{"):
        try:
            return json.loads(caps)
        except ValueError:
            return {}
    return {}


def _resolve_shell_target(node, binding, slot: int) -> tuple[str, int, str]:
    """解析串口 shell 的 (host, port, endpoint)。

    优先级：
    1. binding.endpoint（tcp://host:port，COMRes PC 串口）
    2. binding.tcp_port + (binding.shell_ip / node.shell_ip / node.ip)
    3. caps.raw_tcp_port + slot-1（板侧 wireserialhub 老节点）
    """
    if binding is not None:
        ep = (binding.endpoint or "").strip()
        if ep:
            host, port = _parse_ip_port(ep, None)
            if host and port is not None:
                return str(host), int(port), f"tcp://{host}:{int(port)}"
            # endpoint 非空但 _parse_ip_port 吞掉了异常时，再走 parse_endpoint 显式失败回退
            try:
                host, port = parse_endpoint(ep)
                return str(host), int(port), f"tcp://{host}:{int(port)}"
            except SerialConfigError:
                pass
        if binding.tcp_port is not None:
            host = (
                (getattr(binding, "shell_ip", None) or "").strip()
                or (getattr(node, "shell_ip", None) or "").strip()
                or (node.ip or "").strip()
                or None
            )
            if host:
                port = int(binding.tcp_port)
                return host, port, f"tcp://{host}:{port}"

    caps = _caps_dict(node)
    base_port = int(caps.get("raw_tcp_port") or 9001)
    port = base_port + (int(slot) - 1)
    host = (node.ip or "").strip()
    return host, port, f"tcp://{host}:{port}"


def _ws_identity(session, ws):
    """WebSocket 里的登录态校验（cookie 与 HTTP 同源，逻辑对齐 optional_identity）。"""
    data = web_auth.read_session(ws.cookies.get(web_auth.SESSION_COOKIE))
    identity = web_auth.session_identity(session, data)
    if not identity:
        return None
    return {"email": identity.email, "role": identity.role, "credential_id": identity.credential_id,
            "principal_id": identity.principal_id, "assist_id": identity.assist_id}


@router.websocket("/nodes/{node_id}/ports/{slot}/shell")
async def node_port_shell(ws: WebSocket, node_id: str, slot: int):
    """把浏览器接到日志机某一路串口的 raw TCP 交互口（简易版 serial-bridge lsb）。

    协议：serialhub 默认 ``raw_tcp_auth=0``，raw TCP 端口是**裸串口字节流**——
    连上即可收发，没有 ``login:`` 提示、也不认 ``WRITE`` 控制语义，与 PC 端宿主程序一致。
    仅当目标日志机仍配 ``raw_tcp_auth=1``（``RAW_TCP_AUTH=True``）才走旧的
    ``login: -> token -> OK -> WRITE -> WRITE OK`` 流程。

    前端消息（JSON）：上行 ``{"type":"data","data":"..."}``；下行
    ``{"type":"out","data":"..."}`` / ``{"type":"status",...}`` / ``{"type":"error",...}``。
    """
    await ws.accept()

    def send(obj):
        return ws.send_text(json.dumps(obj, ensure_ascii=False))

    sock = None
    reach_fail = None
    can_write = False
    write_mode = "ro"
    write_reason = ""
    bound_device_id = ""
    shell_ident: dict | None = None
    session = SessionLocal()
    try:
        ident = _ws_identity(session, ws)
        if ident is None:
            await send({"type": "error", "message": "未登录或会话已失效，请重新登录"})
            await ws.close(code=4401)
            return
        shell_ident = {
            "email": ident.get("email"),
            "role": ident.get("role"),
            "principal_id": ident.get("principal_id"),
            "credential_id": ident.get("credential_id"),
        }
        node = session.get(WireLogNode, node_id)
        if node is None or not node.ip:
            await send({"type": "error", "message": "日志机不存在或未上报 IP"})
            await ws.close(code=4404)
            return
        binding = (session.query(WireLogPortBinding)
                   .filter_by(node_id=node_id, slot=int(slot)).one_or_none())
        caps = _caps_dict(node)
        token = str(caps.get("local_token") or "")
        host, port, endpoint = _resolve_shell_target(node, binding, int(slot))
        tty = binding.tty_name if binding is not None else None
        baud = binding.baud if binding is not None else None
        com_name = binding.com_name if binding is not None else None
        node_ok, write_mode, write_reason = _shell_write_access(session, node)
        lease_ok, lease_mode, lease_reason = _shell_lease_write_access(
            session, binding, ident
        )
        can_write = bool(node_ok and lease_ok)
        if not lease_ok:
            write_mode, write_reason = lease_mode, lease_reason
        bound_device_id = (
            (binding.bound_device_id or "").strip() if binding is not None else ""
        )
        node_name = node.display_name or node.node_id
        # t969：打开前先做 TRES→endpoint 可达性探测，避免等 TCP 超时才报错
        reach = comres.probe_reach(
            session, node_id=node_id, slot=int(slot), timeout=1.5)
        reach_fail = (reach.get("failed") or [None])[0] if reach.get("checked") else None
    finally:
        session.close()

    if reach_fail is not None:
        err_code = reach_fail.get("error") or "error"
        ep = reach_fail.get("endpoint") or endpoint
        await send({
            "type": "error",
            "code": "UNREACHABLE",
            "message": (
                f"TRES 到该节点不可达（{err_code}）：{ep}，请检查网段/路由"
            ),
        })
        await ws.close(code=1011)
        return

    loop = asyncio.get_running_loop()
    sock = _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM)
    sock.setblocking(False)
    try:
        await asyncio.wait_for(loop.sock_connect(sock, (host, port)),
                               timeout=SHELL_CONNECT_TIMEOUT_S)
    except Exception as exc:                     # noqa: BLE001 - 统一报给前端
        sock.close()
        await send({"type": "error",
                    "message": (f"连不上串口服务器 {endpoint}"
                                f"（node={node_name}, slot={int(slot)},"
                                f" com={com_name or '-'}）：{exc}")})
        await ws.close(code=1011)
        return

    # 0.54.49：连上即自愈 shell_reachable（独立短事务，失败不影响 ws）
    _mark_shell_online_after_tcp(node_id, int(slot))

    await send({"type": "status", "state": "tcp", "endpoint": endpoint,
                "node": node_name, "slot": int(slot), "tty": tty, "baud": baud,
                "can_write": bool(can_write), "write_mode": write_mode,
                "message": write_reason if not can_write else ""})

    async def read_until(needle: str, timeout: float) -> str:
        buf = b""
        deadline = loop.time() + timeout
        while loop.time() < deadline:
            remain = max(0.05, deadline - loop.time())
            try:
                chunk = await asyncio.wait_for(loop.sock_recv(sock, 4096), timeout=remain)
            except asyncio.TimeoutError:
                break
            if not chunk:
                break
            buf += chunk
            if needle and needle in buf.decode("utf-8", "replace"):
                break
        return buf.decode("utf-8", "replace")

    try:
        if not RAW_TCP_AUTH:
            # 裸 TCP：连上即是串口字节流。送一个回车唤醒 shell 并吃掉可能残留的半行，
            # 然后直接进入交互（写权限由节点授权态决定）。
            await loop.sock_sendall(sock, b"\r")
            await asyncio.sleep(0.2)
            tail = await read_until("", 0.3)
            if tail:
                await send({"type": "out", "data": tail})
            await send({"type": "status", "state": "ready",
                        "can_write": bool(can_write), "write_mode": write_mode,
                        "message": "" if can_write else write_reason})
        else:
            banner = await read_until("login:", 3.0)
            if banner:
                await send({"type": "out", "data": banner})
            if token:
                await loop.sock_sendall(sock, (token + "\n").encode())
                resp = await read_until("OK", SHELL_LOGIN_TIMEOUT_S)
                if resp:
                    await send({"type": "out", "data": resp})
                if "OK" not in resp:
                    await send({"type": "status", "state": "login-failed",
                                "message": "serialhub 登录失败（local_token 可能已轮换）"})
            if can_write:
                await loop.sock_sendall(sock, b"WRITE\n")
                resp = await read_until("WRITE OK", SHELL_LOGIN_TIMEOUT_S)
                if resp:
                    await send({"type": "out", "data": resp})
                writable = "WRITE OK" in resp
                await send({"type": "status",
                            "state": "ready" if writable else "readonly",
                            "can_write": writable,
                            "write_mode": "rw" if writable else "ro",
                            "message": ("" if writable
                                        else "写锁未拿到（可能被其它会话占用），当前只读")})
            else:
                await send({"type": "status", "state": "ready", "can_write": False,
                            "write_mode": "ro", "message": write_reason})
    except Exception as exc:                     # noqa: BLE001
        sock.close()
        await send({"type": "error", "message": f"串口接入阶段失败：{exc}"})
        await ws.close(code=1011)
        return

    async def pump_out():
        while True:
            chunk = await loop.sock_recv(sock, 4096)
            if not chunk:
                await send({"type": "status", "state": "closed",
                            "message": "串口连接已关闭"})
                return
            await send({"type": "out", "data": chunk.decode("utf-8", "replace")})

    async def pump_in():
        while True:
            raw = await ws.receive_text()
            try:
                msg = json.loads(raw)
            except ValueError:
                msg = {"type": "data", "data": raw}
            kind = msg.get("type")
            if kind == "data":
                # 每次写前再验：节点授权 +（若绑了设备）活跃租约持有人
                allow = can_write
                deny_reason = write_reason
                if bound_device_id:
                    s2 = SessionLocal()
                    try:
                        node2 = s2.get(WireLogNode, node_id)
                        binding2 = (s2.query(WireLogPortBinding)
                                    .filter_by(node_id=node_id, slot=int(slot))
                                    .one_or_none())
                        ok_node, _, reason_node = (
                            _shell_write_access(s2, node2)
                            if node2 is not None
                            else (False, "ro", "节点不存在")
                        )
                        ok_lease, _, reason_lease = _shell_lease_write_access(
                            s2, binding2, shell_ident,
                        )
                        allow = bool(ok_node and ok_lease)
                        deny_reason = (
                            reason_lease if not ok_lease
                            else (reason_node if not ok_node else "")
                        )
                    finally:
                        s2.close()
                if not allow:
                    await send({"type": "status", "state": "ready",
                                "can_write": False, "write_mode": "ro",
                                "message": deny_reason or "只读"})
                    continue
                payload = str(msg.get("data") or "")
                if payload:
                    await loop.sock_sendall(sock, payload.encode())
            elif kind == "ping":
                await send({"type": "pong"})

    async def watch_temporary_session():
        while True:
            await asyncio.sleep(3)
            with SessionLocal() as check:
                if not _ws_identity(check, ws):
                    return

    tasks = [asyncio.create_task(pump_out()), asyncio.create_task(pump_in())]
    if ident.get("assist_id"):
        tasks.append(asyncio.create_task(watch_temporary_session()))
    try:
        done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for t in tasks:
            if t not in done:
                t.cancel()
    except Exception:                            # noqa: BLE001
        pass
    finally:
        for t in tasks:
            t.cancel()
        try:
            sock.close()
        except OSError:
            pass
        try:
            await ws.close()
        except Exception:                        # noqa: BLE001
            pass


# ---------------- 端侧换行设置透传（deskserialhub /api/ports → TRES → shell.html）

def _shell_nl_ident(identity: web_auth.WebIdentity) -> dict:
    return {
        "email": identity.email,
        "role": identity.role,
        "principal_id": identity.principal_id,
        "credential_id": identity.credential_id,
    }


def _shell_nl_hub_base(node: WireLogNode) -> str | None:
    """解析 deskserialhub HTTP 基址；不回显 token。"""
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


def _shell_nl_local_token(node: WireLogNode) -> str:
    caps = _caps_dict(node)
    return str(caps.get("local_token") or "").strip()


def _shell_nl_http(
    method: str,
    url: str,
    token: str,
    *,
    payload: dict | None = None,
) -> tuple[int, object | None, str | None]:
    """短超时调端侧 HTTP。返回 (status, json_or_None, error_message)。

    凭据只用于请求头，不得写入日志/响应。
    """
    data = None
    headers = {
        "Accept": "application/json",
        "X-Auth-Token": token,
        "Authorization": "Bearer " + token,
    }
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(  # noqa: S310 - 内网节点
            req, timeout=_SHELL_NL_HTTP_TIMEOUT_S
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


def _shell_nl_ports_list(body: object | None) -> list:
    if isinstance(body, list):
        return body
    if isinstance(body, dict):
        ports = body.get("ports")
        if isinstance(ports, list):
            return ports
    return []


def _shell_nl_port_com(port: dict) -> str:
    raw = (
        port.get("com")
        or port.get("com_name")
        or port.get("port_name")
        or port.get("name")
        or port.get("tty")
        or ""
    )
    return str(raw).strip()


def _shell_nl_find_port(ports: list, com_name: str) -> dict | None:
    want = (com_name or "").strip().lower()
    if not want:
        return None
    for p in ports:
        if not isinstance(p, dict):
            continue
        if _shell_nl_port_com(p).lower() == want:
            return p
    return None


def _shell_nl_pick_fields(port: dict) -> tuple[str, str]:
    display = str(port.get("display_newline") or "auto").strip().lower()
    enter = str(port.get("enter_newline") or "cr").strip().lower()
    if display not in _DISPLAY_NEWLINE_VALUES:
        display = "auto"
    if enter not in _ENTER_NEWLINE_VALUES:
        enter = "cr"
    return display, enter


def _shell_nl_resolve_port(
    session: Session, node_id: str, slot: int
) -> tuple[WireLogNode, WireLogPortBinding, str, str, dict]:
    """定位节点/绑定/com_name，并 GET 端侧 /api/ports 找到匹配端口。

    成功返回 (node, binding, hub_base, token, port_obj)。
    失败直接抛 HTTPException / 返回 JSONResponse 经由调用方处理——此处统一 raise。
    """
    node = session.get(WireLogNode, node_id)
    if node is None:
        raise HTTPException(
            status_code=404,
            detail={"code": "NODE_NOT_FOUND", "message": f"节点不存在: {node_id}"},
        )
    binding = (
        session.query(WireLogPortBinding)
        .filter_by(node_id=node_id, slot=int(slot))
        .one_or_none()
    )
    if binding is None:
        raise HTTPException(
            status_code=404,
            detail={
                "code": "BINDING_NOT_FOUND",
                "message": f"端口不存在: node={node_id} slot={int(slot)}",
            },
        )
    com_name = (binding.com_name or "").strip()
    if not com_name:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "COM_NAME_MISSING",
                "message": "绑定缺少 com_name，无法匹配端侧端口",
            },
        )

    hub_base = _shell_nl_hub_base(node)
    token = _shell_nl_local_token(node)
    if not hub_base or not token:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "ENDPOINT_UNREACHABLE",
                "message": "节点未上报 hub 地址或 local_token，无法读端侧换行设置",
            },
        )

    status, body, err = _shell_nl_http("GET", f"{hub_base}/api/ports", token)
    if status == 0:
        raise HTTPException(
            status_code=503,
            detail={"code": "ENDPOINT_UNREACHABLE", "message": err or "端侧不可达"},
        )
    if status < 200 or status >= 300:
        raise HTTPException(
            status_code=502,
            detail={
                "code": "ENDPOINT_ERROR",
                "message": err or f"端侧 GET /api/ports 失败 (HTTP {status})",
            },
        )
    if err and body is None:
        raise HTTPException(
            status_code=502,
            detail={"code": "ENDPOINT_ERROR", "message": err},
        )

    ports = _shell_nl_ports_list(body)
    port = _shell_nl_find_port(ports, com_name)
    if port is None:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "PORT_NOT_MATCHED",
                "message": f"端侧 /api/ports 中未找到 com_name={com_name}",
            },
        )
    sn = str(port.get("sn") or "").strip()
    if not sn:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "PORT_SN_MISSING",
                "message": f"端侧端口 {com_name} 缺少 sn，无法写 params",
            },
        )
    return node, binding, hub_base, token, port


@router.get("/nodes/{node_id}/ports/{slot}/shell-newline")
def get_shell_newline(
    node_id: str,
    slot: int,
    session: Session = Depends(get_session),
    identity=Depends(web_auth.require_login),
):
    """透传读端侧换行设置；端侧权威，TRES 不落库、不编造默认值冒充。"""
    _ = identity  # 登录即可读
    try:
        _node, _binding, _base, _token, port = _shell_nl_resolve_port(
            session, node_id, int(slot)
        )
    except HTTPException:
        raise
    display, enter = _shell_nl_pick_fields(port)
    sn = str(port.get("sn") or "").strip()
    return {
        "display_newline": display,
        "enter_newline": enter,
        "source": "endpoint",
        "sn": sn,
    }


@router.put("/nodes/{node_id}/ports/{slot}/shell-newline")
def put_shell_newline(
    node_id: str,
    slot: int,
    payload: dict = Body(default={}),
    session: Session = Depends(get_session),
    identity=Depends(web_auth.require_login),
):
    """透传写端侧换行设置；鉴权口径与 shell can_write 一致（节点授权 + 租约）。"""
    node = session.get(WireLogNode, node_id)
    if node is None:
        raise HTTPException(
            status_code=404,
            detail={"code": "NODE_NOT_FOUND", "message": f"节点不存在: {node_id}"},
        )
    binding = (
        session.query(WireLogPortBinding)
        .filter_by(node_id=node_id, slot=int(slot))
        .one_or_none()
    )
    if binding is None:
        raise HTTPException(
            status_code=404,
            detail={
                "code": "BINDING_NOT_FOUND",
                "message": f"端口不存在: node={node_id} slot={int(slot)}",
            },
        )

    ident = _shell_nl_ident(identity)
    node_ok, write_mode, write_reason = _shell_write_access(session, node)
    lease_ok, lease_mode, lease_reason = _shell_lease_write_access(
        session, binding, ident
    )
    can_write = bool(node_ok and lease_ok)
    if not can_write:
        reason = lease_reason if not lease_ok else write_reason
        raise HTTPException(
            status_code=403,
            detail={
                "code": "SHELL_WRITE_DENIED",
                "message": reason or "无写权限",
                "write_mode": lease_mode if not lease_ok else write_mode,
            },
        )

    payload = payload or {}
    display = str(payload.get("display_newline") or "").strip().lower()
    enter = str(payload.get("enter_newline") or "").strip().lower()
    if display not in _DISPLAY_NEWLINE_VALUES or enter not in _ENTER_NEWLINE_VALUES:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "INVALID_NEWLINE",
                "message": (
                    "display_newline 须为 auto|normalize|raw；"
                    "enter_newline 须为 cr|lf|crlf"
                ),
            },
        )

    _node, _binding, hub_base, token, port = _shell_nl_resolve_port(
        session, node_id, int(slot)
    )
    sn = str(port.get("sn") or "").strip()
    body = {"display_newline": display, "enter_newline": enter}
    status, resp_body, err = _shell_nl_http(
        "PUT", f"{hub_base}/api/ports/{sn}/params", token, payload=body
    )
    if status == 0:
        raise HTTPException(
            status_code=503,
            detail={"code": "ENDPOINT_UNREACHABLE", "message": err or "端侧不可达"},
        )
    if status < 200 or status >= 300:
        raise HTTPException(
            status_code=502,
            detail={
                "code": "ENDPOINT_REJECTED",
                "message": err or f"端侧拒绝写入 (HTTP {status})",
            },
        )

    # 优先用端侧回显；否则用请求值
    out_display, out_enter = display, enter
    if isinstance(resp_body, dict):
        if resp_body.get("display_newline") is not None:
            out_display = str(resp_body.get("display_newline")).strip().lower() or display
        if resp_body.get("enter_newline") is not None:
            out_enter = str(resp_body.get("enter_newline")).strip().lower() or enter
        # 有的端侧把字段嵌在 port / params 下
        nested = resp_body.get("port") or resp_body.get("params")
        if isinstance(nested, dict):
            if nested.get("display_newline") is not None:
                out_display = str(nested.get("display_newline")).strip().lower() or display
            if nested.get("enter_newline") is not None:
                out_enter = str(nested.get("enter_newline")).strip().lower() or enter
    if out_display not in _DISPLAY_NEWLINE_VALUES:
        out_display = display
    if out_enter not in _ENTER_NEWLINE_VALUES:
        out_enter = enter
    return {
        "display_newline": out_display,
        "enter_newline": out_enter,
        "source": "endpoint",
        "sn": sn,
    }


# ------------------------------------ v0.32 TCP COM 资源接入（PC 宿主 / 独立串口设备）

@router.post("/nodes/provision", dependencies=[Depends(web_auth.forbid_temporary)])
def post_provision_host(payload: dict = Body(default={}),
                        session: Session = Depends(get_session),
                        identity=Depends(web_auth.require_admin)):
    """[deprecated t942] 给 PC 端串口宿主签发接入凭据。

    管理面入口已移除；请走 ``POST /api/comres/apply``。保留兼容测试/脚本。
    """
    return _domain_http(
        wirelog.provision_host, session,
        display_name=payload.get("display_name"),
        model_class=payload.get("model_class"),
        operator=identity.email,
        note=payload.get("note"),
    )


@router.get("/serial-resources")
def get_serial_resources(node_id: str | None = None,
                         session: Session = Depends(get_session),
                         identity=Depends(web_auth.require_login)):
    return {"resources": wirelog.list_serial_resources(session, node_id)}


@router.post("/nodes/{node_id}/slots/{slot}/probe-serial")
def post_probe_serial(node_id: str, slot: int,
                      session: Session = Depends(get_session),
                      identity=Depends(web_auth.require_admin)):
    """手动探测一路串口：直连 TCP COM，回读提示符并补指纹（管理员）。"""
    return _domain_http(serial_probe.probe_binding, session, node_id, slot,
                        actor=identity.email)


@router.post("/nodes/{node_id}/slots/{slot}/create-device")
def post_create_serial_device(node_id: str, slot: int,
                              payload: dict = Body(default={}),
                              session: Session = Depends(get_session),
                              identity=Depends(web_auth.require_admin)):
    """从一路串口建机：写回指纹身份，命中现有设备则只挂串口（ADB 可后补）。"""
    return _domain_http(
        wirelog.create_device_from_binding, session, node_id, slot,
        owner=payload.get("owner"),
        display_name=payload.get("display_name"),
        position_code=payload.get("position_code"),
        actor=identity.email,
        model_class=payload.get("model_class"),
        mac=payload.get("mac"),
        sn=payload.get("sn"),
        ip=payload.get("ip"),
        share_scope=payload.get("share_scope"),
        allowed_emails=payload.get("allowed_emails"),
        allowed_agent_labels=payload.get("allowed_agent_labels"),
    )


@router.post("/nodes/{node_id}/slots/{slot}/detach")
def post_detach_serial_slot(node_id: str, slot: int,
                            session: Session = Depends(get_session),
                            identity=Depends(web_auth.require_admin)):
    return _domain_http(wirelog.detach_binding, session, node_id, slot,
                        actor=identity.email)
