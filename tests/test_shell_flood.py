"""shell 下行洪水保护：折叠 / 限流 / 分帧。"""
from __future__ import annotations

from app.domain.shell_flood import ShellFloodConfig, ShellFloodFilter


class _Clock:
    def __init__(self, t: float = 0.0):
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, dt: float) -> None:
        self.t += dt


def _join(parts: list[str]) -> str:
    return "".join(parts)


def test_disabled_passthrough():
    f = ShellFloodFilter(ShellFloodConfig(enabled=False))
    text = "_alloc: \r\n" * 50
    assert _join(f.feed(text)) == text


def test_fold_consecutive_identical_lines():
    clock = _Clock()
    f = ShellFloodFilter(
        ShellFloodConfig(fold_after=2, max_lines_per_sec=1000, fold_refresh_every=1000),
        clock=clock,
    )
    # 5 行相同：前 2 行原样，后 3 行折叠
    blob = "_alloc: \r\n" * 5
    out = _join(f.feed(blob))
    # 切换到不同行触发收口
    out += _join(f.feed("ok\r\n"))
    assert out.count("_alloc: \r\n") == 2
    assert "重复 ×5" in out
    assert "已折叠 3 行" in out
    assert out.endswith("ok\r\n") or "ok\r\n" in out


def test_fold_refresh_periodic():
    clock = _Clock()
    f = ShellFloodFilter(
        ShellFloodConfig(
            fold_after=1, max_lines_per_sec=10000, fold_refresh_every=3,
        ),
        clock=clock,
    )
    # fold_after=1 → 第 1 行展示，其后全部折叠；每 3 折叠行刷新一次
    out = _join(f.feed("_alloc: \r\n" * 7))
    out += _join(f.flush())
    assert out.count("_alloc: \r\n") == 1
    assert out.count("已折叠") >= 2  # 至少 fold=3 与收口


def test_rate_limit_caps_lines_per_sec():
    clock = _Clock(0.0)
    f = ShellFloodFilter(
        ShellFloodConfig(
            fold_after=100,  # 不折叠，专测限流
            max_lines_per_sec=5,
            fold_refresh_every=9999,
        ),
        clock=clock,
    )
    # 同秒内 20 行不同内容
    blob = "".join(f"line-{i}\r\n" for i in range(20))
    out = _join(f.feed(blob))
    assert out.count("\n") == 5
    # 下一秒再放
    clock.advance(1.1)
    out2 = _join(f.feed("".join(f"next-{i}\r\n" for i in range(3))))
    assert out2.count("\n") == 3


def test_incomplete_line_buffered():
    f = ShellFloodFilter(ShellFloodConfig(fold_after=2, max_lines_per_sec=1000))
    assert f.feed("_all") == []
    assert f.feed("oc: ") == []
    out = _join(f.feed("\r\n"))
    assert out == "_alloc: \r\n"


def test_frame_byte_cap():
    f = ShellFloodFilter(
        ShellFloodConfig(enabled=False, max_frame_bytes=20),
    )
    text = "abcdefghij" * 5  # 50 bytes
    parts = f.feed(text)
    assert len(parts) >= 2
    assert all(len(p.encode()) <= 20 for p in parts)
    assert _join(parts) == text


def test_crlf_and_lf_both_fold():
    clock = _Clock()
    f = ShellFloodFilter(
        ShellFloodConfig(fold_after=2, max_lines_per_sec=1000),
        clock=clock,
    )
    out = _join(f.feed("hi\n" * 4))
    out += _join(f.feed("bye\n"))
    assert out.count("hi\n") == 2
    assert "重复 ×4" in out
