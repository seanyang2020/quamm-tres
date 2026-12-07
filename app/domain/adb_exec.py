"""ADB 调试执行：adb connect + adb shell（人工调试，非命令白名单）。

鉴权对齐 serial.check_access：默认 admin 或设备活跃租约持有人；
Web 入口可传 allow_admin_bypass=False 强制要求租约。
明显破坏性命令需 body.confirm=true，否则 ADB_CONFIRM_REQUIRED。
"""
from __future__ import annotations

import re
import subprocess
import time
from typing import Any

from sqlalchemy.orm import Session

from app.domain import audit
from app.domain import serial as serial_svc
from app.domain.catalog import DomainError
from app.models import Device

# 1.0.3：与 prober_real 共用同一套 adb 解析（避免 /usr/bin/adb 1.0.39 与
# platform-tools 新版 server 互杀，导致 exec 报 "error: closed"）
from app.domain.prober_real import ADB_BIN  # noqa: E402
ADB_OUTPUT_LIMIT = 64 * 1024
ADB_CMD_AUDIT_LIMIT = 512
ADB_TIMEOUT_MS_DEFAULT = 15000
ADB_TIMEOUT_MS_MIN = 1000
ADB_TIMEOUT_MS_MAX = 60000

# 命中且无 confirm 时拒绝执行（可调常量）
ADB_DANGEROUS_RE = re.compile(
    r"(?:\breboot\b|\brm\s|\bmkfs\b|\bfastboot\b|\bflash\b|\bwipe\b|\bformat\b)",
    re.IGNORECASE,
)

# CSI / SGR / 光标 / OSC 等常见 ANSI（先 strip 再 truncate，避免截出半个转义）
_ANSI_RE = re.compile(
    r"(?:"
    r"\x1B\[[0-?]*[ -/]*[@-~]"  # CSI（含 SGR / 光标）
    r"|\x1B\][^\x07\x1B]*(?:\x07|\x1B\\)"  # OSC … BEL / ST
    r"|\x1B[@-Z\\-_]"  # 单字节 Fe
    r")"
)


def _strip_ansi(text: str) -> str:
    if not text:
        return ""
    return _ANSI_RE.sub("", text)


def _truncate(text: str, limit: int = ADB_OUTPUT_LIMIT) -> tuple[str, bool]:
    if text is None:
        return "", False
    if len(text) <= limit:
        return text, False
    return text[:limit], True


def _exec_out_unavailable(rc: int, out: str, err: str) -> bool:
    """旧 adb / 异常宿主无 exec-out 时回退 shell。"""
    blob = f"{out}\n{err}".lower()
    if rc == 127:
        return True
    if "unknown command" in blob and "exec-out" in blob:
        return True
    if "exec-out" in blob and ("not found" in blob or "unknown" in blob):
        return True
    # 1.0.4：部分 Quamm XOS adbd（如 172.16.60.175）接受连接但直接拒绝 exec-out 通道，
    # 表现为 "error: closed"（rc=255、stdout 空）。此时必须回退 shell，否则调试全挂。
    if "error: closed" in blob:
        return True
    return False


def _clamp_timeout_ms(timeout_ms: int | None) -> int:
    if timeout_ms is None:
        return ADB_TIMEOUT_MS_DEFAULT
    try:
        v = int(timeout_ms)
    except (TypeError, ValueError) as e:
        raise DomainError(
            "ADB_BAD_PAYLOAD",
            f"timeout_ms 非法: {timeout_ms!r}",
        ) from e
    if v < ADB_TIMEOUT_MS_MIN or v > ADB_TIMEOUT_MS_MAX:
        raise DomainError(
            "ADB_BAD_PAYLOAD",
            f"timeout_ms 须在 {ADB_TIMEOUT_MS_MIN}–{ADB_TIMEOUT_MS_MAX}",
            {"timeout_ms": v},
        )
    return v


def _requires_confirm(command: str) -> bool:
    return bool(ADB_DANGEROUS_RE.search(command or ""))


def _run_adb(args: list[str], timeout_s: float) -> tuple[int, str, str]:
    """跑一条 adb；GNU timeout + subprocess 双保险。返回 (rc, stdout, stderr)。

    rc=124 表示超时（与 GNU timeout 约定一致）。
    """
    timeout_s = max(1.0, float(timeout_s))
    # GNU timeout 用整数秒；不足 1s 已抬到 1
    gnu_s = max(1, int(round(timeout_s)))
    full = ["timeout", str(gnu_s), ADB_BIN, *args]
    try:
        proc = subprocess.run(
            full,
            capture_output=True,
            text=True,
            timeout=gnu_s + 2,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return 124, "", "adb 超时"
    except FileNotFoundError:
        return 127, "", f"{ADB_BIN} 未找到"
    except OSError as e:
        return 127, "", str(e)
    return (
        int(proc.returncode or 0),
        proc.stdout or "",
        proc.stderr or "",
    )


def _looks_unauthorized(*texts: str) -> bool:
    blob = " ".join(texts).lower()
    return "unauthorized" in blob or "offline" in blob


def _require_access(
    session: Session,
    device_id: str,
    *,
    email: str,
    is_admin: bool,
    allow_admin_bypass: bool = True,
) -> None:
    try:
        serial_svc.check_access(
            session,
            device_id,
            email=email,
            is_admin=is_admin,
            allow_admin_bypass=allow_admin_bypass,
        )
    except DomainError as e:
        if e.code in ("NO_LEASE", "FORBIDDEN", "ACCESS_DENIED"):
            raise DomainError(
                "ADB_NOT_ALLOWED",
                f"无权限在 {device_id} 上执行 ADB（需该设备活跃租约"
                + ("或管理员" if allow_admin_bypass else "")
                + "）",
                {"device_id": device_id, "cause": e.code},
            ) from e
        raise


def _audit_exec(
    session: Session,
    *,
    actor: str,
    device_id: str,
    command: str,
    rc: int | None,
    duration_ms: int,
    result: str,
    error_code: str | None = None,
) -> None:
    audit.record(
        session,
        actor=actor,
        action="adb_exec",
        device_id=device_id,
        detail={
            "command": (command or "")[:ADB_CMD_AUDIT_LIMIT],
            "rc": rc,
            "duration_ms": duration_ms,
            "result": result,
            "error_code": error_code,
        },
    )
    session.commit()


def exec_shell(
    session: Session,
    device_id: str,
    *,
    command: str,
    timeout_ms: int | None = None,
    confirm: bool = False,
    keep_ansi: bool = False,
    by: str,
    email: str,
    is_admin: bool,
    allow_admin_bypass: bool = True,
) -> dict[str, Any]:
    """对设备执行 ``adb connect`` + ``exec-out``（回退 ``shell``）。"""
    cmd = str(command or "").strip()
    if not cmd:
        raise DomainError("ADB_BAD_PAYLOAD", "command 必填")

    device = session.get(Device, device_id)
    if device is None:
        raise DomainError("NOT_FOUND", f"设备不存在: {device_id}")

    addr = device.adb_address
    if not addr:
        raise DomainError(
            "ADB_NO_ENDPOINT",
            f"{device_id} 无 adb_address（缺 ip）",
            {"device_id": device_id},
        )

    _require_access(
        session,
        device_id,
        email=email,
        is_admin=is_admin,
        allow_admin_bypass=allow_admin_bypass,
    )

    if _requires_confirm(cmd) and not confirm:
        raise DomainError(
            "ADB_CONFIRM_REQUIRED",
            "该命令可能破坏性较大，请传 confirm=true 后重试",
            {"command": cmd[:ADB_CMD_AUDIT_LIMIT]},
        )

    timeout_ms_v = _clamp_timeout_ms(timeout_ms)
    timeout_s = timeout_ms_v / 1000.0
    t0 = time.monotonic()

    # 1) connect（已连接时 adb 通常幂等成功）
    crc, cout, cerr = _run_adb(["connect", addr], timeout_s=min(timeout_s, 15.0))
    connect_blob = f"{cout}\n{cerr}"
    if crc == 124:
        duration_ms = int((time.monotonic() - t0) * 1000)
        _audit_exec(
            session, actor=by, device_id=device_id, command=cmd,
            rc=124, duration_ms=duration_ms, result="fail",
            error_code="ADB_TIMEOUT",
        )
        raise DomainError("ADB_TIMEOUT", f"adb connect {addr} 超时")
    if _looks_unauthorized(cout, cerr):
        duration_ms = int((time.monotonic() - t0) * 1000)
        _audit_exec(
            session, actor=by, device_id=device_id, command=cmd,
            rc=crc, duration_ms=duration_ms, result="fail",
            error_code="ADB_UNAUTHORIZED",
        )
        raise DomainError(
            "ADB_UNAUTHORIZED",
            f"设备 {addr} unauthorized/offline",
            {"stdout": cout[:512], "stderr": cerr[:512]},
        )
    low = connect_blob.lower()
    if crc != 0 and "connected" not in low and "already connected" not in low:
        duration_ms = int((time.monotonic() - t0) * 1000)
        _audit_exec(
            session, actor=by, device_id=device_id, command=cmd,
            rc=crc, duration_ms=duration_ms, result="fail",
            error_code="ADB_CONNECT_FAILED",
        )
        raise DomainError(
            "ADB_CONNECT_FAILED",
            f"adb connect {addr} 失败 (rc={crc})",
            {"stdout": cout[:512], "stderr": cerr[:512]},
        )

    # 2) 优先 exec-out（无 pty，ls 不上色）；不可用时回退 shell
    remaining = max(1.0, timeout_s - (time.monotonic() - t0))
    src, sout, serr = _run_adb(
        ["-s", addr, "exec-out", "sh", "-c", cmd],
        timeout_s=remaining,
    )
    if src == 124:
        duration_ms = int((time.monotonic() - t0) * 1000)
        _audit_exec(
            session, actor=by, device_id=device_id, command=cmd,
            rc=124, duration_ms=duration_ms, result="fail",
            error_code="ADB_TIMEOUT",
        )
        raise DomainError("ADB_TIMEOUT", f"adb exec-out 超时（{timeout_ms_v}ms）")

    if _exec_out_unavailable(src, sout, serr):
        remaining = max(1.0, timeout_s - (time.monotonic() - t0))
        src, sout, serr = _run_adb(["-s", addr, "shell", cmd], timeout_s=remaining)
        if src == 124:
            duration_ms = int((time.monotonic() - t0) * 1000)
            _audit_exec(
                session, actor=by, device_id=device_id, command=cmd,
                rc=124, duration_ms=duration_ms, result="fail",
                error_code="ADB_TIMEOUT",
            )
            raise DomainError("ADB_TIMEOUT", f"adb shell 超时（{timeout_ms_v}ms）")

    duration_ms = int((time.monotonic() - t0) * 1000)

    if _looks_unauthorized(sout, serr):
        _audit_exec(
            session, actor=by, device_id=device_id, command=cmd,
            rc=src, duration_ms=duration_ms, result="fail",
            error_code="ADB_UNAUTHORIZED",
        )
        raise DomainError(
            "ADB_UNAUTHORIZED",
            f"设备 {addr} unauthorized/offline",
            {"stdout": sout[:512], "stderr": serr[:512]},
        )

    # 先 strip 再 truncate（顺序不能反）
    stripped = not keep_ansi
    out_src = sout if keep_ansi else _strip_ansi(sout)
    err_src = serr if keep_ansi else _strip_ansi(serr)
    out, out_cut = _truncate(out_src)
    err, err_cut = _truncate(err_src)
    truncated = out_cut or err_cut
    result = "ok" if src == 0 else "fail"

    _audit_exec(
        session, actor=by, device_id=device_id, command=cmd,
        rc=src, duration_ms=duration_ms, result=result,
    )

    payload: dict[str, Any] = {
        "result": result,
        "rc": src,
        "stdout": out,
        "stderr": err,
        "duration_ms": duration_ms,
        "truncated": truncated,
        "stripped": stripped,
    }
    if keep_ansi:
        payload["stdout_raw"] = out
    return payload
