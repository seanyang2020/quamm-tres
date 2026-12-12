"""固件类型（os_kind）识别链 + 品类身份（v1.2.11）。

纯函数 + 可注入 ``shell(cmd) -> (rc, out)``，便于单测。
实机校准（5.2/5.3）优先于早期假设：
- 无 ``/.DB_*``；XOS marker = ``/system/version`` 以 ``DB_`` 开头，或 ``/etc/build-info`` 含 ``project=``
- 不用 ``uname`` 做 OS/时间判定（liteIPC 无此命令）→ 一律 ``cat /proc/version``
- 版本顺序：``/system/version`` → ``/etc/version`` → ``/etc/build-info`` → TRES DB → 空
"""
from __future__ import annotations

import json
import logging
import re
import subprocess
from typing import Any, Callable, Mapping

from app.db_source import (
    _first_usable_version_line,
    _parse_system_version_fields,
)
from app.domain import firmware_family as fwfam

logger = logging.getLogger(__name__)

ShellFn = Callable[[str], tuple[int, str]]

OS_KIND_ANDROID = "android"
OS_KIND_LINUX_XOS = "linux_xos"
OS_KIND_LINUX = "linux"
OS_KIND_NUTTX = "nuttx"
OS_KIND_RTTHREAD = "rtthread"
OS_KIND_UNKNOWN = "unknown"

DEFAULT_VERSION_PATTERN = r"[Vv]?(\d+(?:\.\d+){1,3})"

_SNIPPET_MAX = 120

# 机型 → os_kind 回填映射（方案 2.3 + 5.4/5.5：QMA1=linux、bmglass=nuttx(manual)）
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
    "QMA1开发板": OS_KIND_LINUX,
    # CM55 无 MMU，既定 RTOS=NuttX；回填 source=manual（见 backfill）
    "bmglass": OS_KIND_NUTTX,
}

# 回填时 os_kind_source 写 manual（用户决策，非 product_type 自动归口）
PRODUCT_TYPE_OS_KIND_MANUAL_SOURCE: frozenset[str] = frozenset({"bmglass"})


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
        if low.startswith("/bin/sh:"):
            continue
        # dump/分段泄漏的 section 头
        if s.startswith("---"):
            continue
        return s
    return None


def _system_version_is_xos(text: str | None) -> bool:
    line = _first_nonempty_line(text)
    return bool(line and line.startswith("DB_"))


def read_build_info(shell: ShellFn) -> dict[str, str]:
    """解析 ``/etc/build-info`` 为 dict；无文件/空 → {}。"""
    cmd = "cat /etc/build-info 2>/dev/null"
    _rc, out = _shell_out(shell, cmd)
    return _parse_build_info_text(out)


def _parse_build_info_text(out: str | None) -> dict[str, str]:
    result: dict[str, str] = {}
    for line in (out or "").replace("\r", "\n").split("\n"):
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        low = line.lower()
        if "not found" in low or "no such file" in low:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        if key:
            result[key] = val.strip()
    return result


def detect_os(shell: ShellFn) -> dict:
    """按校准后的顺序判定 os_kind；全部步骤写入 evidence。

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

    # 2/3. Linux (+ XOS marker)：只用 /proc/version，不用 uname
    cmd = "cat /proc/version"
    _rc, proc_ver = _shell_out(shell, cmd)
    is_linux = "Linux version" in (proc_ver or "")
    evidence.append(_evidence("linux_proc_version", cmd, proc_ver, is_linux))

    if is_linux:
        # 可选：记录 /.DB_*（实机通常不存在，不作必要条件）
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
        has_sys_db = _system_version_is_xos(sys_out)
        evidence.append(_evidence("xos_system_version_db_prefix", cmd_sys, sys_out, has_sys_db))

        cmd_bi = "cat /etc/build-info 2>/dev/null"
        _rc, bi_out = _shell_out(shell, cmd_bi)
        bi = _parse_build_info_text(bi_out)
        has_bi = bool(bi.get("project"))
        evidence.append(_evidence("xos_build_info_project", cmd_bi, bi_out, has_bi))

        if has_db or has_sys_db or has_bi:
            return {
                "os_kind": OS_KIND_LINUX_XOS,
                "confidence": 95,
                "evidence": evidence,
            }

        # Ubuntu / 通用 Linux（如 QMA1）
        cmd_os = "cat /etc/os-release 2>/dev/null"
        _rc, os_out = _shell_out(shell, cmd_os)
        is_ubuntu = "Ubuntu" in (os_out or "") or "ID=ubuntu" in (os_out or "")
        evidence.append(_evidence("linux_os_release", cmd_os, os_out, is_ubuntu))
        conf = 95 if is_ubuntu else 70
        return {"os_kind": OS_KIND_LINUX, "confidence": conf, "evidence": evidence}

    # 4. NuttX — 仅在非 Linux 时尝试；优先 /proc 失败后的提示，兼容假 shell
    cmd = "cat /proc/version 2>/dev/null; echo; uname -a 2>/dev/null"
    # 分开：先试可能含 NuttX 的命令输出（单测用 uname -a）
    cmd_u = "uname -a"
    _rc, uname_out = _shell_out(shell, cmd_u)
    hit_nuttx = "NuttX" in (uname_out or "")
    evidence.append(_evidence("nuttx_uname", cmd_u, uname_out, hit_nuttx))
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
        hit_rt = (
            "RT-Thread" in (uname_out or "")
            or "msh >" in (uname_out or "")
            or "msh>" in (uname_out or "")
        )
        evidence.append(_evidence("rtthread_uname", "uname -a", uname_out, hit_rt))
    if hit_rt:
        return {"os_kind": OS_KIND_RTTHREAD, "confidence": 90, "evidence": evidence}

    return {"os_kind": OS_KIND_UNKNOWN, "confidence": 0, "evidence": evidence}


def normalize_version(raw: str | None, pattern: str | None = None) -> str | None:
    """用 version_pattern 抽数字段并去掉段内前导零；抽不出返回 None。"""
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
            norm_parts.append(p)
    return ".".join(norm_parts) if norm_parts else None


def _getprop(shell: ShellFn, key: str) -> str | None:
    _rc, out = _shell_out(shell, f"getprop {key}")
    return _first_nonempty_line(out)


def _extract_android(shell: ShellFn) -> dict:
    props = {
        "display_id": "ro.build.display.id",
        "fingerprint": "ro.build.fingerprint",
        "release": "ro.build.version.release",
        "date": "ro.build.date",
        "sdk": "ro.build.version.sdk",
    }
    values: dict[str, str | None] = {k: _getprop(shell, v) for k, v in props.items()}
    os_version = values["display_id"] or values["release"]
    return {
        "os_version": os_version,
        "fw_build_id": values["fingerprint"],
        "fw_built_at": values["date"],
        "android_version": values["release"],
        "os_sdk": values["sdk"],
        "source": "android_getprop",
        "_raw_for_norm": os_version or values["release"],
    }


def _extract_linux_xos(shell: ShellFn, *, db_fallback: str | None = None) -> dict:
    """版本顺序：/system/version → /etc/version → build-info → TRES DB → 空。"""
    cmd = "cat /system/version 2>/dev/null"
    _rc, sys_out = _shell_out(shell, cmd)
    raw_line = _first_usable_version_line(sys_out)
    if raw_line:
        fields = _parse_system_version_fields(raw_line)
        return {
            "os_version": fields.get("raw") or raw_line,
            "fw_build_id": fields.get("build_id"),
            "fw_built_at": fields.get("built_at"),
            "source": "system_version",
            "_raw_for_norm": fields.get("raw") or raw_line,
        }

    cmd = "cat /etc/version 2>/dev/null"
    _rc, etc_out = _shell_out(shell, cmd)
    raw_line = _first_usable_version_line(etc_out)
    if raw_line:
        fields = _parse_system_version_fields(raw_line)
        return {
            "os_version": fields.get("raw") or raw_line,
            "fw_build_id": fields.get("build_id"),
            "fw_built_at": fields.get("built_at"),
            "source": "etc_version",
            "_raw_for_norm": fields.get("raw") or raw_line,
        }

    bi = read_build_info(shell)
    if bi.get("project_git") or bi.get("built_at"):
        # framex 等无 version 文件：用 git+built_at 拼可读串，或仅置字段
        git = bi.get("project_git") or ""
        built = bi.get("built_at") or ""
        os_version = f"{git}@{built}" if git and built else (git or built or None)
        return {
            "os_version": os_version,
            "fw_build_id": git or None,
            "fw_built_at": built or None,
            "source": "build_info",
            "_raw_for_norm": os_version,
        }

    if db_fallback:
        return {
            "os_version": db_fallback,
            "fw_build_id": None,
            "fw_built_at": None,
            "source": "tres_db",
            "_raw_for_norm": db_fallback,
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
    # 不用 uname -v（可能不存在）；build 串从 version 输出兜底
    return {
        "os_version": os_version,
        "fw_build_id": None,
        "fw_built_at": None,
        "source": "nuttx_version",
        "_raw_for_norm": os_version,
    }


def _parse_nuttx_version(text: str | None) -> str | None:
    if not text:
        return None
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
    db_fallback: str | None = None,
) -> dict:
    """按 family 抽取版本。

    返回 ``{os_version, fw_build_id, fw_built_at, firmware_version, source}``。
    """
    kind = (os_kind or OS_KIND_UNKNOWN).strip() or OS_KIND_UNKNOWN
    if kind == OS_KIND_ANDROID:
        raw = _extract_android(shell)
    elif kind == OS_KIND_LINUX_XOS:
        raw = _extract_linux_xos(shell, db_fallback=db_fallback)
    elif kind == OS_KIND_NUTTX:
        raw = _extract_nuttx(shell)
    elif kind == OS_KIND_RTTHREAD:
        raw = _extract_rtthread(shell)
    elif kind == OS_KIND_LINUX:
        # 非 XOS：用 /proc/version（不用 uname）
        cmd = "cat /proc/version"
        _rc, out = _shell_out(shell, cmd)
        line = _first_nonempty_line(out)
        raw = {
            "os_version": line,
            "fw_build_id": None,
            "fw_built_at": None,
            "source": "proc_version",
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
    if raw.get("android_version") is not None:
        out["android_version"] = raw["android_version"]
    if raw.get("os_sdk") is not None:
        out["os_sdk"] = raw["os_sdk"]
    return out


def _read_product_name(shell: ShellFn) -> str | None:
    _rc, out = _shell_out(shell, "cat /etc/product_name 2>/dev/null")
    return _first_nonempty_line(out)


def _read_board_id(shell: ShellFn) -> str | None:
    _rc, out = _shell_out(shell, "cat /proc/cmdline 2>/dev/null")
    m = re.search(r"\bboardid=([^\s]+)", out or "")
    return m.group(1) if m else None


def _read_android_props(shell: ShellFn) -> dict[str, str | None]:
    keys = [
        ("brand", "ro.product.brand"),
        ("name", "ro.product.name"),
        ("device", "ro.product.device"),
        ("model", "ro.product.model"),
        ("board_platform", "ro.board.platform"),
        ("build_type", "ro.build.type"),
        ("build_tags", "ro.build.tags"),
        ("build_id", "ro.build.id"),
        ("incremental", "ro.build.version.incremental"),
        ("date_utc", "ro.build.date.utc"),
        ("release", "ro.build.version.release"),
        ("sdk", "ro.build.version.sdk"),
        ("display_id", "ro.build.display.id"),
        ("fingerprint", "ro.build.fingerprint"),
    ]
    return {alias: _getprop(shell, prop) for alias, prop in keys}


def verify_binding(
    *,
    project: str | None,
    product_name: str | None = None,
    board_id: str | None = None,
) -> dict:
    """设备↔family 绑定校验：product_name / boardid 与 build-info project 不一致 → mismatch。"""
    proj = (project or "").strip()
    pname = (product_name or "").strip()
    bid = (board_id or "").strip()
    if not proj:
        return {
            "verdict": "unknown",
            "project": project,
            "product_name": product_name,
            "board_id": board_id,
            "reason": "no_project",
        }
    # product_name 与 project 大小写不敏感比对；boardid 仅当 product_name 空时参与
    if pname:
        if pname.lower() == proj.lower() or pname.lower().startswith(proj.lower()):
            return {
                "verdict": "ok",
                "project": project,
                "product_name": product_name,
                "board_id": board_id,
                "reason": "product_name_match",
            }
        return {
            "verdict": "mismatch",
            "project": project,
            "product_name": product_name,
            "board_id": board_id,
            "reason": "product_name_ne_project",
        }
    if bid:
        # boardid（如 V03）通常不是 project 名；有 boardid 无 product_name 时不硬判 mismatch
        return {
            "verdict": "ok",
            "project": project,
            "product_name": product_name,
            "board_id": board_id,
            "reason": "boardid_present_no_product_name",
        }
    return {
        "verdict": "unknown",
        "project": project,
        "product_name": product_name,
        "board_id": board_id,
        "reason": "no_runtime_token",
    }


def resolve_identity(
    shell: ShellFn,
    product_type: Any = None,
    db_config: Mapping[str, Any] | None = None,
    *,
    os_kind: str | None = None,
    detected: Mapping[str, Any] | None = None,
) -> dict:
    """解析固件身份：family/build key + binding verdict + 原始字段。

    ``db_config`` 优先（TRES fingerprinted 指纹）；运行时探测只做绑定校验。
    """
    det = detected or detect_os(shell)
    kind = (os_kind or det.get("os_kind") or OS_KIND_UNKNOWN).strip()

    if kind == OS_KIND_ANDROID:
        props = _read_android_props(shell)
        ident = fwfam.identity_from_android_props(props)
        binding = {"verdict": "ok", "reason": "android_runtime"}
        return {
            **ident,
            "binding": binding,
            "build_info": None,
            "confidence": int(det.get("confidence") or 95),
            "evidence": list(det.get("evidence") or []),
        }

    if kind in (OS_KIND_LINUX_XOS, OS_KIND_LINUX):
        bi = read_build_info(shell)
        pname = _read_product_name(shell)
        board_id = _read_board_id(shell)
        # db_config 优先作为权威品类源
        ident = fwfam.identity_from_linux_config(
            bi,
            board_id=board_id,
            product_name=pname,
            os_kind=kind,
            db_config=db_config,
        )
        # 若完全无 config，用 product_type / product_name 兜底
        if not (db_config or bi):
            pt_code = None
            if product_type is not None:
                if isinstance(product_type, Mapping):
                    pt_code = product_type.get("type_code") or product_type.get("defconfig")
                else:
                    pt_code = getattr(product_type, "type_code", None) or getattr(
                        product_type, "defconfig", None
                    )
            project = pname or board_id or (str(pt_code) if pt_code else None)
            ident = fwfam.identity_from_linux_config(
                {"project": project} if project else {},
                board_id=board_id,
                product_name=pname,
                os_kind=kind,
                db_config=None,
            )
        binding = verify_binding(
            project=ident.get("project"),
            product_name=pname,
            board_id=board_id,
        )
        # os-release 可读名（linux 非 XOS）
        if kind == OS_KIND_LINUX and not ident.get("project"):
            _rc, os_out = _shell_out(shell, "cat /etc/os-release 2>/dev/null")
            m = re.search(r'^PRETTY_NAME="?([^"\n]+)"?', os_out or "", re.M)
            pretty = m.group(1).strip() if m else "linux"
            ident = fwfam.identity_from_linux_config(
                {"project": pretty.split()[0] if pretty else "linux"},
                os_kind=OS_KIND_LINUX,
            )
            ident["fw_family_label"] = fwfam.linux_family_label(
                project=pretty.split()[0] if pretty else "linux",
                os_kind=OS_KIND_LINUX,
            )
        return {
            **ident,
            "product_name": pname,
            "board_id": board_id,
            "binding": binding,
            "build_info": bi or None,
            "confidence": int(det.get("confidence") or 70),
            "evidence": list(det.get("evidence") or []),
        }

    # nuttx / rt / unknown：降级，不编造
    label = {
        OS_KIND_NUTTX: "NuttX·unknown",
        OS_KIND_RTTHREAD: "RT·unknown",
    }.get(kind, "待识别")
    key = fwfam._sha1_parts(kind, label)
    return {
        "os_kind": kind,
        "fw_family_key": key,
        "fw_family_label": label,
        "fw_build_key": key,
        "fw_build_id": None,
        "fw_built_at": None,
        "binding": {"verdict": "unknown", "reason": "unsupported_os"},
        "build_info": None,
        "confidence": int(det.get("confidence") or 0),
        "evidence": list(det.get("evidence") or []),
    }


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
    db_config: Mapping[str, Any] | None = None,
    db_fallback_version: str | None = None,
) -> dict:
    """组合 detect_os + extract_version + resolve_identity。"""
    sh = shell or make_adb_shell(ip, port)
    detected = detect_os(sh)
    pattern = _pt_field(product_type, "version_pattern")
    ver = extract_version(
        detected["os_kind"],
        sh,
        version_pattern=pattern,
        db_fallback=db_fallback_version,
    )
    ident = resolve_identity(
        sh,
        product_type=product_type,
        db_config=db_config,
        os_kind=detected["os_kind"],
        detected=detected,
    )
    # 版本优先 extract；android identity 也可带 os_version
    os_version = ver.get("os_version") or ident.get("os_version")
    display = fwfam.format_firmware_display(
        ident.get("fw_family_label"),
        os_version,
        os_kind=detected["os_kind"],
    )
    result = {
        "os_kind": detected["os_kind"],
        "confidence": detected["confidence"],
        "evidence": detected["evidence"],
        "os_version": os_version,
        "fw_build_id": ver.get("fw_build_id") or ident.get("fw_build_id"),
        "fw_built_at": ver.get("fw_built_at") or ident.get("fw_built_at"),
        "firmware_version": ver.get("firmware_version"),
        "source": ver.get("source"),
        "fw_family_key": ident.get("fw_family_key"),
        "fw_family_label": ident.get("fw_family_label"),
        "fw_build_key": ident.get("fw_build_key"),
        "product_brand": ident.get("product_brand"),
        "product_name": ident.get("product_name"),
        "product_device": ident.get("product_device"),
        "product_model": ident.get("product_model"),
        "board_platform": ident.get("board_platform"),
        "board_id": ident.get("board_id"),
        "build_config": ident.get("build_config"),
        "build_info": ident.get("build_info"),
        "binding": ident.get("binding"),
        "firmware_display": display,
        "os_sdk": ver.get("os_sdk") or ident.get("os_sdk"),
    }
    if ver.get("android_version") is not None:
        result["android_version"] = ver["android_version"]
    elif ident.get("android_version") is not None:
        result["android_version"] = ident["android_version"]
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
    device.os_sdk = result.get("os_sdk")
    device.fw_build_id = result.get("fw_build_id")
    device.fw_built_at = result.get("fw_built_at")
    device.fw_build_key = result.get("fw_build_key")
    device.fw_family_key = result.get("fw_family_key")
    device.fw_family_label = result.get("fw_family_label")
    device.product_brand = result.get("product_brand")
    device.product_name = result.get("product_name")
    device.product_device = result.get("product_device")
    device.product_model = result.get("product_model")
    device.board_platform = result.get("board_platform")
    device.board_id = result.get("board_id")
    bc = result.get("build_config")
    if bc is not None:
        if isinstance(bc, str):
            try:
                parsed = json.loads(bc)
            except (ValueError, TypeError):
                parsed = None
            if isinstance(parsed, dict):
                parsed = {**parsed, "source": "getprop"}
                device.build_config = json.dumps(parsed, ensure_ascii=False)
            else:
                device.build_config = bc
        elif isinstance(bc, dict):
            device.build_config = json.dumps(
                {**bc, "source": "getprop"}, ensure_ascii=False
            )
        else:
            device.build_config = json.dumps(bc, ensure_ascii=False)
    # 把 binding 并入 evidence 尾部，便于详情展示
    evidence = list(result.get("evidence") or [])
    binding = result.get("binding")
    if binding:
        evidence.append(
            {
                "rule": "binding_verdict",
                "cmd": "verify_binding",
                "snippet": json.dumps(binding, ensure_ascii=False),
                "hit": binding.get("verdict") == "ok",
            }
        )
    device.probe_confidence = int(result.get("confidence") or 0)
    device.probe_evidence = evidence_to_json(evidence)
    fw = result.get("firmware_version")
    if fw:
        device.firmware_version = fw
    android_ver = result.get("android_version")
    if android_ver:
        device.android_version = android_ver
    fp = result.get("fw_build_id")
    if result.get("os_kind") == OS_KIND_ANDROID and fp:
        device.build_fingerprint = fp
