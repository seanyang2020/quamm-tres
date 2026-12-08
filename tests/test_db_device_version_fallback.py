"""1.1.1：device_db_version 在无 /.DB_* 时兜底 /system/version|/etc/version。"""
from __future__ import annotations

import pytest

from app import db_source

SYS_LINE = "DB_V1.0.0-default_5f21098-unknown_unknown_20261207_094359"
ETC_LINE = "DB_V1.0.0-default_abcdef0-unknown_unknown_20261101_120000"
MARK = db_source._DBV_MARK


def _shell_out(marker: str = "", system: str = "", etc: str = "") -> str:
    return f"{marker}{MARK}{system}{MARK}{etc}"


def _stub_adb(monkeypatch, shell_body: str | None = None, *, raise_on_shell: bool = False):
    calls: list[list[str]] = []

    def fake_adb(addr, cmd, timeout=8):
        calls.append(list(cmd))
        if cmd[:1] == ["connect"] or (len(cmd) >= 1 and cmd[0] == "connect"):
            return 0, ""
        # connect path uses ["connect", addr]
        if "connect" in cmd:
            return 0, ""
        if raise_on_shell and "shell" in cmd:
            raise RuntimeError("adb exploded")
        if shell_body is None:
            return 1, "adb failed"
        return 0, shell_body

    monkeypatch.setattr(db_source, "_adb", fake_adb)
    return calls


def test_system_version_fallback_parses_build_fields(monkeypatch):
    body = _shell_out(system=SYS_LINE + "\n")
    _stub_adb(monkeypatch, body)
    r = db_source.device_db_version("172.16.60.197", 5555)
    assert r["version"] is None
    assert r["files"] == []
    assert r["system_version"] == SYS_LINE
    assert r["raw"] == SYS_LINE
    assert r["build_id"] == "5f21098"
    assert r["built_at"] == "20261207_094359"
    assert r["source"] == "system_version"
    assert "detail" not in r


def test_db_marker_keeps_legacy_contract(monkeypatch):
    marker = ".DB_10xd_ld_181_20261207\n.DB_other_10\n"
    body = _shell_out(marker=marker, system=SYS_LINE + "\n")
    _stub_adb(monkeypatch, body)
    r = db_source.device_db_version("10.0.0.1", 5555, project="10xd_ld")
    assert r["version"] == 181
    assert r["source"] == "db_marker"
    assert r["detail"]["project"] == "10xd_ld"
    assert r["detail"]["file"] == ".DB_10xd_ld_181_20261207"
    assert len(r["all"]) == 1
    # 有 marker 时不附带 system_*（旧键集 + source）
    assert "system_version" not in r
    assert "files" not in r


def test_etc_version_used_when_system_missing(monkeypatch):
    body = _shell_out(system="cat: can't open '/system/version': No such file\n", etc=ETC_LINE + "\n")
    _stub_adb(monkeypatch, body)
    r = db_source.device_db_version("10.0.0.2")
    assert r["version"] is None
    assert r["source"] == "system_version"
    assert r["raw"] == ETC_LINE
    assert r["build_id"] == "abcdef0"
    assert r["built_at"] == "20261101_120000"


def test_adb_total_failure_returns_minimal_none(monkeypatch):
    _stub_adb(monkeypatch, shell_body=None, raise_on_shell=True)
    r = db_source.device_db_version("10.0.0.3")
    assert r["ip"] == "10.0.0.3"
    assert r["version"] is None
    assert r["files"] == []
    assert r["source"] == "none"
    assert r["system_version"] is None
    assert r["raw"] is None
    assert r["build_id"] is None
    assert r["built_at"] is None


def test_unparseable_raw_does_not_invent_version(monkeypatch):
    body = _shell_out(system="not-a-db-version-string\n")
    _stub_adb(monkeypatch, body)
    r = db_source.device_db_version("10.0.0.4")
    assert r["version"] is None
    assert r["source"] == "system_version"
    assert r["raw"] == "not-a-db-version-string"
    assert r["build_id"] is None
    assert r["built_at"] is None


def test_empty_outputs_source_none(monkeypatch):
    body = _shell_out()
    _stub_adb(monkeypatch, body)
    r = db_source.device_db_version("10.0.0.5")
    assert r["source"] == "none"
    assert r["version"] is None
    assert r["files"] == []
