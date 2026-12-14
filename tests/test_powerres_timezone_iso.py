"""1.2.23：时间字段必须输出带 Z 的 UTC ISO8601。

动机：SQLite 取回的是 naive datetime，裸 isoformat() 无时区后缀，浏览器
Date.parse 按本地时区解析，把 5 分钟的陈旧算成 481 分钟（8 小时偏移）。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from app.domain.powerres import _channel_stale_info, _utc_iso_z


def test_utc_iso_z_none() -> None:
    assert _utc_iso_z(None) is None


def test_utc_iso_z_naive_is_utc() -> None:
    text = _utc_iso_z(datetime(2026, 12, 14, 10, 48, 47, 110636))
    assert text == "2026-12-14T10:48:47.110636Z"


def test_utc_iso_z_aware_converted() -> None:
    dt = datetime(2026, 12, 14, 18, 48, 47, tzinfo=timezone(timedelta(hours=8)))
    assert _utc_iso_z(dt) == "2026-12-14T10:48:47Z"


def test_utc_iso_z_string_passthrough() -> None:
    assert _utc_iso_z("2026-12-14T10:48:47") == "2026-12-14T10:48:47Z"
    assert _utc_iso_z("2026-12-14T10:48:47Z") == "2026-12-14T10:48:47Z"


class _Row:
    def __init__(self, updated_at):
        self.updated_at = updated_at
        self.state = "off"


def test_stale_since_carries_z() -> None:
    row = _Row(datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=2))
    stale, since = _channel_stale_info(row)
    assert stale is True
    assert since.endswith("Z"), since