"""硬编码守卫：凭据字面量规则 + 豁免清单（1.2.7）。"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "check_no_hardcoded_hosts.py"


def _load():
    spec = importlib.util.spec_from_file_location("guard_hosts", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["guard_hosts"] = mod
    spec.loader.exec_module(mod)
    return mod


def test_credential_literal_detected(tmp_path):
    guard = _load()
    # 旧版 mailer 的写法必须被拦下
    f = tmp_path / "bad.py"
    f.write_text('SMTP = {"password": "ap4GnmEokHb73s9j"}\n', encoding="utf-8")
    hits = guard._scan_text(f)
    assert hits and hits[0][1] == "凭据"


def test_placeholder_values_ignored(tmp_path):
    guard = _load()
    f = tmp_path / "ok.py"
    f.write_text(
        'password = ""\nsecret = "xxx"\napi_key = "${API_KEY}"\ntoken = "{{ token }}"\n',
        encoding="utf-8",
    )
    assert guard._scan_text(f) == []


def test_repo_guard_passes():
    guard = _load()
    base = SCRIPT.parent.parent
    assert guard.main(["prog"]) == 0
    assert (base / "scripts" / "guard_allowlist.txt").exists()
