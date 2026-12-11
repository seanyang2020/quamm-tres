"""SMTP 配置与发信（v0.11）：配置存 settings 表，可在线修改 + 发测试邮件 + 发接入凭据。

所有 SMTP 网络操作都带 15s 超时，避免挂起。纯文本邮件正文 = MCP 配置 JSON + 使用说明。
"""
from __future__ import annotations

import json
import smtplib
from email.message import EmailMessage

from sqlalchemy.orm import Session

from app.config import settings
from app.models import Setting
from app.utils import utcnow

# 1.2.7：不再内置任何 SMTP 地址 / 账号 / 密码（旧版本曾把个人邮箱凭据写进代码）。
# 取值链：settings 表 smtp.*（在线可改）> 环境变量；都为空即视为"未配置"。
SMTP_KEYS = ("server", "port", "user", "password", "use_ssl", "from")
SMTP_DEFAULTS: dict[str, str] = {key: "" for key in SMTP_KEYS}


class SmtpNotConfigured(RuntimeError):
    """SMTP 未配置：server / user 为空。"""


def is_smtp_configured(cfg: dict[str, str]) -> bool:
    """判断配置是否足够发信（server + user 必须有值）。"""
    return bool((cfg.get("server") or "").strip() and (cfg.get("user") or "").strip())
SMTP_TIMEOUT = 15  # 秒；所有 socket 操作限时

CREDENTIAL_SUBJECT = "【Quamm TRES】你的设备申请凭据"


def _as_bool(value) -> bool:
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def get_smtp_config(session: Session) -> dict[str, str]:
    cfg = dict(SMTP_DEFAULTS)
    for row in session.query(Setting).filter(Setting.key.like("smtp.%")).all():
        cfg[row.key[len("smtp.") :]] = row.value or ""
    return cfg


def save_smtp_config(session: Session, payload: dict) -> dict[str, str]:
    for key in SMTP_KEYS:
        if key not in payload:
            continue
        value = str(payload[key])
        row = session.get(Setting, f"smtp.{key}")
        if row is None:
            session.add(Setting(key=f"smtp.{key}", value=value, updated_at=utcnow()))
        else:
            row.value = value
            row.updated_at = utcnow()
    session.commit()
    return get_smtp_config(session)


def build_mcp_config(token: str) -> dict:
    """单个 token 对应的 mcpServers 配置（发信正文与「拷贝 MCP 配置」共用同一口径）。"""
    return {
        "mcpServers": {
            "quamm-tres": {
                "url": settings.mcp_public_url,
                "headers": {"Authorization": f"Bearer {token}"},
            }
        }
    }


def mcp_config_text(token: str) -> str:
    """可拷贝的 mcpServers JSON 文本（缩进 2，ensure_ascii=False）。"""
    return json.dumps(build_mcp_config(token), ensure_ascii=False, indent=2)


def build_credential_body(token: str, note: str | None = None) -> str:
    lines = [
        "你好，这是 Quamm TRES（测试资源分配管理系统）的接入凭据。",
        "将以下 MCP 配置填入你的 AI Agent 即可申请 ADB 测试设备：",
        "",
        mcp_config_text(token),
        "",
        "使用：Agent 调用 res_list_products / res_apply / res_release 即可申请释放设备。",
        "本 token 有效期 90 天，到期前管理员会续期。",
    ]
    if note:
        lines += ["", "备注：" + note]
    return "\n".join(lines)


def send_mail(
    session: Session,
    to: str,
    subject: str,
    body: str,
    cfg: dict[str, str] | None = None,
) -> None:
    cfg = cfg or get_smtp_config(session)
    if not is_smtp_configured(cfg):
        raise SmtpNotConfigured(
            "SMTP 未配置：请在设置页「SMTP 配置」填写 server / user / password，或设置 RES_SMTP_* 环境变量"
        )

    server = (cfg.get("server") or "").strip()
    port = int(cfg.get("port") or 465)
    user = (cfg.get("user") or "").strip()
    password = (cfg.get("password") or "").strip()

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = (cfg.get("from") or "").strip() or user
    msg["To"] = to
    msg.set_content(body)

    if _as_bool(cfg.get("use_ssl", "true")):
        with smtplib.SMTP_SSL(server, port, timeout=SMTP_TIMEOUT) as smtp:
            smtp.login(user, password)
            smtp.send_message(msg)
    else:
        with smtplib.SMTP(server, port, timeout=SMTP_TIMEOUT) as smtp:
            smtp.ehlo()
            try:
                smtp.starttls()
                smtp.ehlo()
            except smtplib.SMTPException:
                pass
            if user:
                smtp.login(user, password)
            smtp.send_message(msg)
