"""Web 会话签名密钥解析（1.2.7）。

分层约定：
- 代码层：只有解析算法与文件权限要求，不存任何密钥值；
- 配置层：``RES_SESSION_SECRET`` / ``WEB_SESSION_SECRET`` 或 ``RES_SESSION_SECRET_FILE``；
- 数据层：``<RES_DATA_DIR>/session_secret.key``，首次启动生成 0600 的随机密钥；
- 运行时：进程内缓存，避免每个请求读盘。

优先取显式配置；未配置时生成并落盘，保证重启后会话仍然有效（不静默使用公开默认值）。
"""
from __future__ import annotations

import logging
import os
import secrets
from pathlib import Path

from app.config import settings

logger = logging.getLogger(__name__)

FILE_NAME = "session_secret.key"
_CACHE: str | None = None


def secret_path() -> Path:
    """密钥文件路径：显式配置优先，否则落在数据目录。"""
    if settings.session_secret_file.strip():
        return Path(settings.session_secret_file).expanduser()
    return Path(settings.data_dir).expanduser() / FILE_NAME


def _read_or_create(path: Path) -> str:
    try:
        text = path.read_text(encoding="utf-8").strip()
        if text:
            return text
    except FileNotFoundError:
        pass
    path.parent.mkdir(parents=True, exist_ok=True)
    text = secrets.token_urlsafe(48)
    path.write_text(text + "\n", encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:  # Windows 等不支持 chmod 的场景忽略
        pass
    logger.warning(
        "未配置会话密钥，已生成并写入 %s（0600）。多实例部署请用 RES_SESSION_SECRET 统一配置。",
        path,
    )
    return text


def get_session_secret() -> str:
    """当前生效的会话签名密钥（env > 密钥文件 > 首次生成）。"""
    global _CACHE
    if _CACHE:
        return _CACHE
    explicit = settings.session_secret.strip()
    _CACHE = explicit or _read_or_create(secret_path())
    return _CACHE


def describe_source() -> str:
    """密钥来源描述（供 /api/health 观测，不返回密钥本身）。"""
    if settings.session_secret.strip():
        return "env"
    return f"file:{secret_path()}"


def reset_cache() -> None:
    """测试用：清空进程内缓存。"""
    global _CACHE
    _CACHE = None
