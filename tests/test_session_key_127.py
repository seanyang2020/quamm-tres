"""会话签名密钥：env 优先 / 缺省时生成密钥文件且复用（1.2.7）。

背景：旧版 ``session_secret`` 有代码内默认值，等于把签名密钥公开，任何知道该串的人
都能离线伪造 admin 会话 cookie。这里锁定"不再使用公开默认值"的行为。
"""
from __future__ import annotations

import os
import stat

from app import session_key
from app.config import settings


def _reset(monkeypatch, tmp_path, secret="", secret_file=""):
    monkeypatch.setattr(settings, "session_secret", secret, raising=False)
    monkeypatch.setattr(settings, "session_secret_file", secret_file, raising=False)
    monkeypatch.setattr(settings, "data_dir", str(tmp_path), raising=False)
    session_key.reset_cache()


def test_env_secret_wins(monkeypatch, tmp_path):
    _reset(monkeypatch, tmp_path, secret="from-env-1234")
    assert session_key.get_session_secret() == "from-env-1234"
    assert session_key.describe_source() == "env"
    assert not (tmp_path / session_key.FILE_NAME).exists()


def test_generates_file_once_and_reuses(monkeypatch, tmp_path):
    _reset(monkeypatch, tmp_path)
    first = session_key.get_session_secret()
    assert len(first) >= 32
    path = tmp_path / session_key.FILE_NAME
    assert path.exists()
    # 语内缓存 + 重启（清缓存）后一致
    assert session_key.get_session_secret() == first
    session_key.reset_cache()
    assert session_key.get_session_secret() == first
    if os.name == "posix":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_never_falls_back_to_public_default(monkeypatch, tmp_path):
    _reset(monkeypatch, tmp_path)
    secret = session_key.get_session_secret()
    assert secret != "quamm-tres-local-session-secret"


def test_explicit_secret_file(monkeypatch, tmp_path):
    target = tmp_path / "nested" / "custom.key"
    _reset(monkeypatch, tmp_path, secret_file=str(target))
    session_key.get_session_secret()
    assert target.exists()
    assert session_key.describe_source().endswith("custom.key")
