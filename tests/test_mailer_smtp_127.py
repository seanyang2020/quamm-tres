"""SMTP 配置：不再内置地址/账号/密码；未配置时明确报错（1.2.7）。"""
from __future__ import annotations

import pytest

from app import mailer


def test_no_builtin_host_or_credentials():
    assert mailer.SMTP_DEFAULTS == {key: "" for key in mailer.SMTP_KEYS}
    blob = " ".join(f"{k}={v}" for k, v in mailer.SMTP_DEFAULTS.items())
    assert "quaming.com" not in blob
    assert "smtp.exmail.qq.com" not in blob


def test_is_smtp_configured():
    assert not mailer.is_smtp_configured({})
    assert not mailer.is_smtp_configured({"server": "smtp.example.com"})
    assert mailer.is_smtp_configured({"server": "smtp.example.com", "user": "a@example.com"})


def test_send_mail_without_config_raises(monkeypatch):
    cfg = {"server": "", "port": "", "user": "", "password": "", "use_ssl": "true", "from": ""}
    with pytest.raises(mailer.SmtpNotConfigured) as exc:
        mailer.send_mail(session=None, to="a@example.com", subject="s", body="b", cfg=cfg)
    assert "SMTP 未配置" in str(exc.value)


def test_send_mail_uses_configured_from(monkeypatch):
    """配置齐全时不应回退到任何代码内置发件人。"""
    sent = {}

    class _Fake:
        def __init__(self, *a, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def login(self, user, password):
            sent["login"] = (user, password)

        def send_message(self, msg):
            sent["from"] = msg["From"]

    monkeypatch.setattr(mailer.smtplib, "SMTP_SSL", _Fake)
    cfg = {"server": "smtp.example.com", "port": "465", "user": "u@example.com",
           "password": "p", "use_ssl": "true", "from": ""}
    mailer.send_mail(session=None, to="a@example.com", subject="s", body="b", cfg=cfg)
    assert sent["login"] == ("u@example.com", "p")
    assert sent["from"] == "u@example.com"
