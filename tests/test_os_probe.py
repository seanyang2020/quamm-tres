"""1.2.10：固件类型识别链（假 shell 输出）。"""
from __future__ import annotations

from app.db_source import _DBV_MARK
from app.domain.os_probe import (
    detect_os,
    extract_version,
    normalize_version,
    probe_device_os,
)


def _shell_map(mapping: dict[str, tuple[int, str] | str]):
    """按命令前缀/精确匹配返回 (rc, out)。"""

    def shell(cmd: str):
        for key, val in mapping.items():
            if cmd == key or cmd.startswith(key):
                if isinstance(val, tuple):
                    return val
                return 0, val
        return 1, f"not found: {cmd}"

    return shell


def test_detect_android():
    sh = _shell_map({
        "getprop ro.build.version.release": "13\n",
    })
    r = detect_os(sh)
    assert r["os_kind"] == "android"
    assert r["confidence"] == 95
    hits = [e for e in r["evidence"] if e["hit"]]
    assert any(e["rule"] == "android_getprop_release" for e in hits)
    assert all("snippet" in e and "cmd" in e and "rule" in e for e in r["evidence"])


def test_detect_linux_xos_with_db_marker():
    sh = _shell_map({
        "getprop ro.build.version.release": (1, "getprop: not found\n"),
        "cat /proc/version": "Linux version 4.19.0 (xos@build) #1 SMP\n",
        "ls -1 /.DB_*": "/.DB_qm10xd_198_20261201\n",
        "cat /system/version": (1, "cat: can't open '/system/version': No such file\n"),
    })
    r = detect_os(sh)
    assert r["os_kind"] == "linux_xos"
    assert r["confidence"] == 95
    assert any(e["rule"] == "xos_db_marker" and e["hit"] for e in r["evidence"])


def test_detect_linux_without_xos_marker():
    sh = _shell_map({
        "getprop ro.build.version.release": (1, ""),
        "cat /proc/version": "Linux version 5.15.0-generic\n",
        "ls -1 /.DB_*": (1, ""),
        "cat /system/version": (1, ""),
    })
    r = detect_os(sh)
    assert r["os_kind"] == "linux"
    assert r["confidence"] == 70


def test_detect_nuttx():
    sh = _shell_map({
        "getprop ro.build.version.release": (1, ""),
        "cat /proc/version": (1, "cat: /proc/version: No such file\n"),
        "uname -a": "NuttX 12.3.0 abcdef board\n",
    })
    r = detect_os(sh)
    assert r["os_kind"] == "nuttx"
    assert r["confidence"] == 90
    assert any(e["rule"] == "nuttx_uname" and e["hit"] for e in r["evidence"])


def test_detect_rtthread():
    sh = _shell_map({
        "getprop ro.build.version.release": (1, ""),
        "cat /proc/version": (1, ""),
        "uname -a": (1, "uname: not found\n"),
        "version": "RT-Thread 5.0.2\nmsh >\n",
    })
    r = detect_os(sh)
    assert r["os_kind"] == "rtthread"
    assert r["confidence"] == 90
    assert any(e["rule"] == "rtthread_version" and e["hit"] for e in r["evidence"])


def test_extract_android_version():
    sh = _shell_map({
        "getprop ro.build.display.id": "TP1A.220624.014\n",
        "getprop ro.build.fingerprint": "brand/device:13/TP1A:user/release-keys\n",
        "getprop ro.build.version.release": "13\n",
        "getprop ro.build.date": "Fri Jun 24 2022\n",
    })
    v = extract_version("android", sh)
    assert v["os_version"] == "TP1A.220624.014"
    assert v["android_version"] == "13"
    assert v["fw_build_id"] and "brand/device" in v["fw_build_id"]
    assert v["source"] == "android_getprop"


def test_extract_linux_xos_db_marker():
    body = f".DB_10xd_ld_198_20261207\n{_DBV_MARK}\n{_DBV_MARK}\n"

    def shell(cmd: str):
        # extract 用的是合并 _DBV_SHELL
        if "ls -1 /.DB_*" in cmd:
            return 0, body
        return 1, ""

    v = extract_version("linux_xos", shell)
    assert v["source"] == "db_marker"
    assert v["os_version"] == "198"
    assert v["fw_build_id"] == ".DB_10xd_ld_198_20261207"


def test_extract_nuttx_and_rt():
    sh_n = _shell_map({
        "version": "NuttX version 12.3.0\n",
        "uname -v": "build-abc\n",
    })
    vn = extract_version("nuttx", sh_n)
    assert vn["os_version"] == "12.3.0"
    assert vn["fw_build_id"] == "build-abc"

    sh_r = _shell_map({"version": "RT-Thread 5.0.2\n"})
    vr = extract_version("rtthread", sh_r)
    assert vr["os_version"] == "5.0.2"


def test_normalize_version_samples():
    assert normalize_version("V1.00.01.125") == "1.0.1.125"
    assert normalize_version("1.0.0.198") == "1.0.0.198"
    assert normalize_version("2.0.3.117") == "2.0.3.117"
    assert normalize_version("V1.00.00.951") == "1.0.0.951"
    assert normalize_version("") is None
    assert normalize_version("no-version-here") is None


def test_probe_device_os_combines(monkeypatch):
    sh = _shell_map({
        "getprop ro.build.version.release": "13\n",
        "getprop ro.build.display.id": "Pixel\n",
        "getprop ro.build.fingerprint": "fp\n",
        "getprop ro.build.date": "today\n",
    })
    r = probe_device_os("10.0.0.1", 5555, shell=sh)
    assert r["os_kind"] == "android"
    assert r["confidence"] == 95
    assert r["os_version"] == "Pixel"
    assert any(e["hit"] for e in r["evidence"])
