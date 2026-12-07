"""ADB exec：ANSI 剥离、keep_ansi、先 strip 后 truncate、exec-out 回退 shell。"""
from __future__ import annotations

import pytest

from app.constants import DeviceStatus, HealthLevel
from app.domain import adb_exec as adb_exec_svc
from app.migrations import migrate
from app.models import Device
from app.utils import utcnow


@pytest.fixture
def session(db):
    s = db.session()
    migrate(s)
    yield s
    s.close()


def _add_device(session, device_id: str, *, ip: str = "10.0.9.99") -> Device:
    now = utcnow()
    d = Device(
        device_id=device_id,
        display_name=device_id,
        model_class=None,
        status=DeviceStatus.AVAILABLE,
        health_level=HealthLevel.L3,
        owner="t",
        source="mock",
        ip=ip,
        adb_port=5555,
        created_at=now,
        last_seen_at=now,
    )
    session.add(d)
    session.commit()
    return d


def test_strip_ansi_sgr_cursor_osc():
    sgr = "\x1b[31mRED\x1b[0m"
    cursor = "\x1b[2J\x1b[Hclear"
    osc = "\x1b]0;title\x07hi"
    assert adb_exec_svc._strip_ansi(sgr) == "RED"
    assert adb_exec_svc._strip_ansi(cursor) == "clear"
    assert adb_exec_svc._strip_ansi(osc) == "hi"
    assert adb_exec_svc._strip_ansi("") == ""


def test_exec_strips_ansi_by_default(session, monkeypatch):
    _add_device(session, "dev_adb_ansi")
    colored = "\x1b[32mOK\x1b[0m\n"

    def fake_run(args, timeout_s):
        if args[:1] == ["connect"]:
            return 0, "connected", ""
        if "exec-out" in args:
            return 0, colored, "\x1b[31merr\x1b[0m"
        return 0, colored, ""

    monkeypatch.setattr(adb_exec_svc, "_run_adb", fake_run)
    out = adb_exec_svc.exec_shell(
        session, "dev_adb_ansi", command="echo OK",
        by="web:admin@t", email="admin@t", is_admin=True,
    )
    assert out["stdout"] == "OK\n"
    assert "\x1b" not in out["stdout"]
    assert out["stripped"] is True
    assert "stdout_raw" not in out


def test_keep_ansi_preserves_and_stdout_raw(session, monkeypatch):
    _add_device(session, "dev_adb_keep")
    colored = "\x1b[33mWARN\x1b[0m"

    def fake_run(args, timeout_s):
        if args[:1] == ["connect"]:
            return 0, "connected", ""
        return 0, colored, ""

    monkeypatch.setattr(adb_exec_svc, "_run_adb", fake_run)
    out = adb_exec_svc.exec_shell(
        session, "dev_adb_keep", command="echo W",
        keep_ansi=True,
        by="web:admin@t", email="admin@t", is_admin=True,
    )
    assert out["stdout"] == colored
    assert out["stdout_raw"] == colored
    assert out["stripped"] is False


def test_strip_before_truncate(session, monkeypatch):
    """先 strip 再 truncate：长 ANSI 不应把有效正文挤出窗口。"""
    _add_device(session, "dev_adb_cut")
    limit = adb_exec_svc.ADB_OUTPUT_LIMIT
    # 大量 CSI 前缀 + 超长正文；若先 truncate 再 strip，窗口几乎全是转义残留
    csi = "\x1b[31m" * 5000
    body = "Y" * (limit + 50)
    raw = csi + body

    def fake_run(args, timeout_s):
        if args[:1] == ["connect"]:
            return 0, "connected", ""
        return 0, raw, ""

    monkeypatch.setattr(adb_exec_svc, "_run_adb", fake_run)
    out = adb_exec_svc.exec_shell(
        session, "dev_adb_cut", command="cat",
        by="web:admin@t", email="admin@t", is_admin=True,
    )
    assert "\x1b" not in out["stdout"]
    assert out["stdout"] == ("Y" * limit)
    assert out["truncated"] is True
    # 对照：若先截断 raw，strip 后有效 Y 远少于 limit
    wrong = adb_exec_svc._strip_ansi(raw[:limit])
    assert len(wrong) < limit


def test_prefer_exec_out_then_fallback_shell(session, monkeypatch):
    _add_device(session, "dev_adb_fallback")
    calls: list[list[str]] = []

    def fake_run(args, timeout_s):
        calls.append(list(args))
        if args[:1] == ["connect"]:
            return 0, "connected", ""
        if "exec-out" in args:
            return 1, "", "error: unknown command exec-out"
        if "shell" in args:
            return 0, "from-shell", ""
        return 1, "", "unexpected"

    monkeypatch.setattr(adb_exec_svc, "_run_adb", fake_run)
    out = adb_exec_svc.exec_shell(
        session, "dev_adb_fallback", command="id",
        by="web:admin@t", email="admin@t", is_admin=True,
    )
    assert out["stdout"] == "from-shell"
    assert any("exec-out" in c for c in calls)
    assert any("shell" in c for c in calls)


def test_exec_out_success_skips_shell(session, monkeypatch):
    _add_device(session, "dev_adb_execout")
    calls: list[list[str]] = []

    def fake_run(args, timeout_s):
        calls.append(list(args))
        if args[:1] == ["connect"]:
            return 0, "connected", ""
        if "exec-out" in args:
            return 0, "uid=0", ""
        return 0, "should-not", ""

    monkeypatch.setattr(adb_exec_svc, "_run_adb", fake_run)
    out = adb_exec_svc.exec_shell(
        session, "dev_adb_execout", command="id",
        by="web:admin@t", email="admin@t", is_admin=True,
    )
    assert out["stdout"] == "uid=0"
    assert not any(c for c in calls if "shell" in c and "exec-out" not in c)


def test_exec_out_unavailable_on_error_closed():
    """1.0.4：部分 adbd 拒绝 exec-out 通道，返回 rc=255 + "error: closed"，须回退 shell。"""
    assert adb_exec_svc._exec_out_unavailable(255, "", "error: closed\n") is True
    # 正常业务错误不应误判回退
    assert adb_exec_svc._exec_out_unavailable(1, "", "ls: /nope: No such file or directory\n") is False
