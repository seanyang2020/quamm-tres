"""固件类型（os_kind）识别链（v1.2.10）。

纯函数 + 可注入 ``shell(cmd) -> (rc, out)``，便于单测。
判定顺序与置信度见方案 2.2；版本抽取按 family 分流。
linux_xos 复用 ``db_source.device_db_version``（不破坏既有契约）。
"""
from __future__ import annotations

import json
import logging
import re
import subprocess
from typing import Any, Callable, Mapping

from app.db_source import (
    _DBV_SHELL,
    _first_usable_version_line,
    _parse_system_version_fields,
    _split_dbv_shell_output,
    device_db_version,
)

logger = logging.getLogger(__name__)

ShellFn = Callable[[str], tuple[int, str]]

OS_KIND_ANDROID = "android"
OS_KIND_LINUX_XOS = "linux_xos"
OS_KIND_LINUX = "linux"
OS_KIND_NUTTX = "nuttx"
OS_KIND_RTTHREAD = "rtthread"
OS_KIND_UNKNOWN = "unknown"

# 默认版本抽取：可选 V/v 前缀 + 2~4 段数字
DEFAULT_VERSION_PATTERN = r"[Vv]?(\d+(?:\.\d+){1,3})"

_SNIPPET_MAX = 120

# 机型 → os_kind 回填映射（方案 2.3；开发板 / bmglass 需人工确认，不自动写）
PRODUCT_TYPE_OS_KIND: dict[str, str] = {
    "framex": OS_KIND_LINUX_XOS,
    "framex_106D": OS_KIND_LINUX_XOS,
    "liteIPC": OS_KIND_LINUX_XOS,
    "esl2": OS_KIND_LINUX_XOS,
    "esl2_hk": OS_KIND_LINUX_XOS,
    "esl2_skw": OS_KIND_LINUX_XOS,
    "study_lv": OS_KIND_LINUX_XOS,
    "nxf7e": OS_KIND_LINUX_XOS,
    "moto_lh": OS_KIND_LINUX_XOS,
    "moto_ld": OS_KIND_LINUX_XOS,
    "北觅 IPC": OS_KIND_LINUX_XOS,
    "宝位": OS_KIND_LINUX_XOS,
    "qm10xv_full": OS_KIND_LINUX_XOS,
    "qm10xh_full": OS_KIND_LINUX_XOS,
    "qm10xd_full": OS_KIND_LINUX_XOS,
    "安卓平板_Q312": OS_KIND_ANDROID,
    "Android-phone": OS_KIND_ANDROID,
}


def _snippet(text: str | None, limit: int = _SNIPPET_MAX) -> str:
    s = (text or "").replace("\r", "\n").strip()
    s = re.sub(r"\s+", " ", s)
    if len(s) > limit:
        return s[: limit - 1] + "…"
    return s


def _evidence(rule: str, cmd: str, out: str | None, hit: bool) -> dict:
    return {
        "rule": rule,
        "cmd": cmd,
        "snippet": _snippet(out),
        "hit": bool(hit),
    }


def _shell_out(shell: ShellFn, cmd: str) -> tuple[int, str]:
    try:
        rc, out = shell(cmd)
        return int(rc), out if out is not None else ""
    except Exception as e:  # noqa: BLE001 — 探测路径永不抛
        logger.debug("os_probe shell failed cmd=%s: %s", cmd, e)
        return 1, str(e)


def detect_os(shell: ShellFn) -> dict:
    """按方案 2.2 顺序判定 os_kind；全部步骤写入 evidence。

    返回 ``{os_kind, confidence, evidence:[{rule, cmd, snippet, hit}]}``。
    """
    evidence: list[dict] = []

    # 1. Android
    cmd = "getprop ro.build.version.release"
    _rc, out = _shell_out(shell, cmd)
    release = _first_nonempty_line(out)
    hit = bool(release)
    evidence.append(_evidence("android_getprop_release", cmd, out, hit))
    if hit:
        return {"os_kind": OS_KIND_ANDROID, "confidence": 95, "evidence": evidence}

    # 2/3. Linux (+ XOS marker)
    cmd = "cat /proc/version"
    _rc, proc_ver = _shell_out(shell, cmd)
    is_linux = "Linux version" in (proc_ver or "")
    evidence.append(_evidence("linux_proc_version", cmd, proc_ver, is_linux))

    if is_linux:
        cmd_db = "ls -1 /.DB_* 2>/dev/null"
        _rc, db_out = _shell_out(shell, cmd_db)
        has_db = False
        for line in (db_out or "").replace("\r", "\n").split("\n"):
            s = line.strip()
            if not s:
                continue
            base = s.rsplit("/", 1)[-1]
            if base.startswith(".DB_") or s.startswith(".DB_"):
                has_db = True
                break
        evidence.append(_evidence("xos_db_marker", cmd_db, db_out, has_db))

        cmd_sys = "cat /system/version 2>/dev/null"
        _rc, sys_out = _shell_out(shell, cmd_sys)
        has_sys = bool(_first_usable_version_line(sys_out))
        evidence.append(_evidence("xos_system_version", cmd_sys, sys_out, has_sys))

        if has_db or has_sys:
            return {
                "os_kind": OS_KIND_LINUX_XOS,
                "confidence": 95,
                "evidence": evidence,
            }
        return {"os_kind": OS_KIND_LINUX, "confidence": 70, "evidence": evidence}

    # 4. NuttX
    cmd = "uname -a"
    _rc, uname_out = _shell_out(shell, cmd)
    hit_nuttx = "NuttX" in (uname_out or "")
    evidence.append(_evidence("nuttx_uname", cmd, uname_out, hit_nuttx))
    if hit_nuttx:
        return {"os_kind": OS_KIND_NUTTX, "confidence": 90, "evidence": evidence}

    # 5. RT-Thread
    cmd = "version"
    _rc, ver_out = _shell_out(shell, cmd)
    hit_rt = (
        "RT-Thread" in (ver_out or "")
        or "msh >" in (ver_out or "")
        or "msh>" in (ver_out or "")
    )
    evidence.append(_evidence("rtthread_version", cmd, ver_out, hit_rt))
    if not hit_rt:
        # 再扫一遍 uname 输出里是否已带 RT-Thread / msh
        hit_rt = (
            "RT-Thread" in (uname_out or "")
            or "msh >" in (uname_out or "")
            or "msh>" in (uname_out or "")
        )
        evidence.append(_evidence("rtthread_uname", "uname -a", uname_out, hit_rt))
    if hit_rt:
        return {"os_kind": OS_KIND_RTTHREAD, "confidence": 90, "evidence": evidence}

    # 6. unknown
    return {"os_kind": OS_KIND_UNKNOWN, "confidence": 0, "evidence": evidence}


def _first_nonempty_line(text: str | None) -> str | None:
    for line in (text or "").replace("\r", "\n").split("\n"):
        s = line.strip()
        if not s:
            continue
        low = s.lower()
        if "not found" in low or "no such file" in low or low.startswith("cat:"):
            continue
        if "error" == low or low.startswith("/system/bin/sh:"):
            continue
        return s
    return None


def normalize_version(raw: str | None, pattern: str | None = None) -> str | None:
    """用 version_pattern 抽数字段并去掉段内前导零；抽不出返回 None。

    例：``V1.00.01.125 → 1.0.1.125``；不做猜测性改写。
    """
    text = (raw or "").strip()
    if not text:
        return None
    pat = (pattern or "").strip() or DEFAULT_VERSION_PATTERN
    try:
        m = re.search(pat, text)
    except re.error:
        return None
    if not m:
        return None
    captured = m.group(1) if m.lastindex else m.group(0)
    captured = (captured or "").strip()
    if not captured:
        return None
    parts = captured.split(".")
    norm_parts: list[str] = []
    for p in parts:
        if p.isdigit():
            norm_parts.append(str(int(p)))
        else:
            # 非纯数字段：保留原样（避免误伤）
            norm_parts.append(p)
    return ".".join(norm_parts) if norm_parts else None


def _extract_android(shell: ShellFn) -> dict:
    props = {
        "display_id": "getprop ro.build.display.id",
        "fingerprint": "getprop ro.build.fingerprint",
        "release": "getprop ro.build.version.release",
        "date": "getprop ro.build.date",
    }
    values: dict[str, str | None] = {}
    for key, cmd in props.items():
        _rc, out = _shell_out(shell, cmd)
        values[key] = _first_nonempty_line(out)

    os_version = values["display_id"] or values["release"]
    return {
        "os_version": os_version,
        "fw_build_id": values["fingerprint"],
        "fw_built_at": values["date"],
        "android_version": values["release"],
        "source": "android_getprop",
        "_raw_for_norm": os_version or values["release"],
    }


def _extract_linux_xos_via_shell(shell: ShellFn) -> dict:
    """用 shell 跑与 device_db_version 相同的合并命令，复用其解析辅助函数。"""
    import os as _os

    _rc, out = _shell_out(shell, _DBV_SHELL)
    marker_out, system_out, etc_out = _split_dbv_shell_output(out)
    files = []
    for line in marker_out.splitlines():
        s = line.strip()
        if not s:
            continue
        base = _os.path.basename(s)
        if base.startswith(".DB_"):
            files.append(base)
    found = []
    for f in files:
        m = re.match(r"\.DB_(.+?)_(\d+)(?:_(\d+))?$", f)
        if m:
            found.append(
                {
                    "project": m.group(1),
                    "version": int(m.group(2)),
                    "timestamp": m.group(3),
                    "file": f,
                }
            )
    if found:
        top = max(found, key=lambda x: x["version"])
        os_version = str(top["version"])
        return {
            "os_version": os_version,
            "fw_build_id": top.get("file"),
            "fw_built_at": top.get("timestamp"),
            "source": "db_marker",
            "_raw_for_norm": os_version,
        }

    raw_line = _first_usable_version_line(system_out) or _first_usable_version_line(etc_out)
    if raw_line:
        fields = _parse_system_version_fields(raw_line)
        return {
            "os_version": fields.get("raw") or raw_line,
            "fw_build_id": fields.get("build_id"),
            "fw_built_at": fields.get("built_at"),
            "source": "system_version",
            "_raw_for_norm": fields.get("raw") or raw_line,
        }
    return {
        "os_version": None,
        "fw_build_id": None,
        "fw_built_at": None,
        "source": "none",
        "_raw_for_norm": None,
    }


def _extract_linux_xos_via_dbv(ip: str, port: int) -> dict:
    """直接调用 device_db_version（真实设备路径）。"""
    r = device_db_version(ip, port)
    source = r.get("source") or "none"
    if source == "db_marker":
        ver = r.get("version")
        detail = r.get("detail") or {}
        os_version = str(ver) if ver is not None else None
        return {
            "os_version": os_version,
            "fw_build_id": detail.get("file"),
            "fw_built_at": detail.get("timestamp"),
            "source": "db_marker",
            "_raw_for_norm": os_version,
        }
    if source == "system_version":
        raw = r.get("raw") or r.get("system_version")
        return {
            "os_version": raw,
            "fw_build_id": r.get("build_id"),
            "fw_built_at": r.get("built_at"),
            "source": "system_version",
            "_raw_for_norm": raw,
        }
    return {
        "os_version": None,
        "fw_build_id": None,
        "fw_built_at": None,
        "source": "none",
        "_raw_for_norm": None,
    }


def _extract_nuttx(shell: ShellFn) -> dict:
    cmd = "version"
    _rc, ver_out = _shell_out(shell, cmd)
    os_version = _parse_nuttx_version(ver_out) or _first_nonempty_line(ver_out)

    cmd2 = "uname -v"
    _rc, uname_v = _shell_out(shell, cmd2)
    build = _first_nonempty_line(uname_v)

    return {
        "os_version": os_version,
        "fw_build_id": build,
        "fw_built_at": None,
        "source": "nuttx_version",
        "_raw_for_norm": os_version,
    }


def _parse_nuttx_version(text: str | None) -> str | None:
    if not text:
        return None
    # 常见：NuttX 12.3.0 ... 或 version: 12.3
    m = re.search(r"NuttX\s+(\d+(?:\.\d+){0,3})", text, re.I)
    if m:
        return m.group(1)
    m = re.search(r"\b(\d+\.\d+(?:\.\d+)?)\b", text)
    return m.group(1) if m else None


def _extract_rtthread(shell: ShellFn) -> dict:
    cmd = "version"
    _rc, ver_out = _shell_out(shell, cmd)
    os_version = _parse_rt_version(ver_out) or _first_nonempty_line(ver_out)
    return {
        "os_version": os_version,
        "fw_build_id": None,
        "fw_built_at": None,
        "source": "rtthread_version",
        "_raw_for_norm": os_version,
    }


def _parse_rt_version(text: str | None) -> str | None:
    if not text:
        return None
    m = re.search(r"RT-Thread\s+(\d+(?:\.\d+){0,3})", text, re.I)
    if m:
        return m.group(1)
    m = re.search(r"\b(\d+\.\d+(?:\.\d+)?)\b", text)
    return m.group(1) if m else None


def extract_version(
    os_kind: str,
    shell: ShellFn,
    *,
    version_pattern: str | None = None,
    ip: str | None = None,
    port: int = 5555,
    use_device_db_version: bool = False,
) -> dict:
    """按 family 抽取版本。

    返回 ``{os_version, fw_build_id, fw_built_at, firmware_version, source}``；
    Android 额外带 ``android_version``。
    ``use_device_db_version=True`` 且提供 ip 时，linux_xos 走 ``device_db_version()``。
    """
    kind = (os_kind or OS_KIND_UNKNOWN).strip() or OS_KIND_UNKNOWN
    raw: dict
    if kind == OS_KIND_ANDROID:
        raw = _extract_android(shell)
    elif kind == OS_KIND_LINUX_XOS:
        if use_device_db_version and ip:
            raw = _extract_linux_xos_via_dbv(ip, port)
        else:
            raw = _extract_linux_xos_via_shell(shell)
    elif kind == OS_KIND_NUTTX:
        raw = _extract_nuttx(shell)
    elif kind == OS_KIND_RTTHREAD:
        raw = _extract_rtthread(shell)
    elif kind == OS_KIND_LINUX:
        # 非 XOS Linux：只做无害探测，不强填版本
        cmd = "uname -a"
        _rc, out = _shell_out(shell, cmd)
        line = _first_nonempty_line(out)
        raw = {
            "os_version": line,
            "fw_build_id": None,
            "fw_built_at": None,
            "source": "uname",
            "_raw_for_norm": line,
        }
    else:
        raw = {
            "os_version": None,
            "fw_build_id": None,
            "fw_built_at": None,
            "source": "none",
            "_raw_for_norm": None,
        }

    firmware_version = normalize_version(raw.get("_raw_for_norm"), version_pattern)
    out = {
        "os_version": raw.get("os_version"),
        "fw_build_id": raw.get("fw_build_id"),
        "fw_built_at": raw.get("fw_built_at"),
        "firmware_version": firmware_version,
        "source": raw.get("source") or "none",
    }
    if "android_version" in raw:
        out["android_version"] = raw["android_version"]
    return out


def make_adb_shell(ip: str, port: int = 5555, timeout: int = 8) -> ShellFn:
    """构造经 adb 的 shell(cmd)；（rc, out）；全程 GNU timeout 包裹。"""
    addr = f"{ip}:{port}"
    t = max(1, min(int(timeout), 60))

    def _adb(cmd_args: list[str], to: int) -> tuple[int, str]:
        full = ["timeout", str(to), "adb", *cmd_args]
        try:
            p = subprocess.run(
                full, capture_output=True, text=True, timeout=to + 2, check=False,
            )
            return p.returncode, (p.stdout or "") + (p.stderr or "")
        except subprocess.TimeoutExpired:
            return 124, "adb 超时"
        except (FileNotFoundError, OSError) as e:
            return 127, str(e)

    # 先 connect（失败也不抛，后续 shell 会失败并进 evidence）
    _adb(["connect", addr], min(t, 15))

    def shell(cmd: str) -> tuple[int, str]:
        return _adb(["-s", addr, "shell", cmd], t)

    return shell


def _pt_field(product_type: Any, name: str) -> Any:
    if product_type is None:
        return None
    if isinstance(product_type, Mapping):
        return product_type.get(name)
    return getattr(product_type, name, None)


def probe_device_os(
    ip: str,
    port: int = 5555,
    product_type: Any = None,
    *,
    shell: ShellFn | None = None,
) -> dict:
    """组合 detect_os + extract_version；真实路径默认走 adb shell。

    ``product_type`` 可传 ORM / dict，取其 ``version_pattern``。
    返回 ``{os_kind, confidence, evidence, os_version, fw_build_id,
    fw_built_at, firmware_version, source, ...}``。
    """
    sh = shell or make_adb_shell(ip, port)
    detected = detect_os(sh)
    pattern = _pt_field(product_type, "version_pattern")
    # 真实设备：linux_xos 走 device_db_version；单测注入 shell 时不强制
    use_dbv = shell is None and detected["os_kind"] == OS_KIND_LINUX_XOS
    ver = extract_version(
        detected["os_kind"],
        sh,
        version_pattern=pattern,
        ip=ip,
        port=port,
        use_device_db_version=use_dbv,
    )
    result = {
        "os_kind": detected["os_kind"],
        "confidence": detected["confidence"],
        "evidence": detected["evidence"],
        "os_version": ver.get("os_version"),
        "fw_build_id": ver.get("fw_build_id"),
        "fw_built_at": ver.get("fw_built_at"),
        "firmware_version": ver.get("firmware_version"),
        "source": ver.get("source"),
    }
    if ver.get("android_version") is not None:
        result["android_version"] = ver["android_version"]
    return result


def evidence_to_json(evidence: list[dict] | None) -> str | None:
    if not evidence:
        return None
    return json.dumps(evidence, ensure_ascii=False)


def apply_probe_to_device(device: Any, result: Mapping[str, Any]) -> None:
    """把 probe_device_os 结果写回 Device ORM（os_kind_source='probe'）。"""
    device.os_kind = result.get("os_kind") or OS_KIND_UNKNOWN
    device.os_kind_source = "probe"
    device.os_version = result.get("os_version")
    device.fw_build_id = result.get("fw_build_id")
    device.fw_built_at = result.get("fw_built_at")
    device.probe_confidence = int(result.get("confidence") or 0)
    device.probe_evidence = evidence_to_json(result.get("evidence"))
    fw = result.get("firmware_version")
    if fw:
        device.firmware_version = fw
    android_ver = result.get("android_version")
    if android_ver:
        device.android_version = android_ver
    fp = result.get("fw_build_id")
    if result.get("os_kind") == OS_KIND_ANDROID and fp:
        device.build_fingerprint = fp
