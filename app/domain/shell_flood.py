"""串口 shell 下行洪水保护：重复行折叠 + 行速率限制 + 单帧上限。

仅作用于 TRES → 浏览器的展示流；不改写对端 TCP/串口字节，不影响上行写操作。
折叠/限流可能省略重复展示，原始串口流仍完整到达 TRES（本层只是少转发到 WS）。
"""
from __future__ import annotations

import time
from dataclasses import dataclass


@dataclass(frozen=True)
class ShellFloodConfig:
    """可配置阈值；默认偏保守，正常交互几乎无感。"""

    enabled: bool = True
    # 连续相同行超过该次数后开始折叠（含首次已展示的次数）
    fold_after: int = 2
    # 向浏览器放出的完整行上限（滑动 1s 窗口）
    max_lines_per_sec: float = 40.0
    # 单次 WS out 帧最大字节（UTF-8）
    max_frame_bytes: int = 8192
    # 折叠进行中每隔 N 行刷新一次「重复 ×N」提示
    fold_refresh_every: int = 100


def config_from_settings(settings) -> ShellFloodConfig:
    """从 app.config.Settings 读取 RES_SHELL_FLOOD_*。"""
    return ShellFloodConfig(
        enabled=bool(getattr(settings, "shell_flood_enabled", True)),
        fold_after=max(1, int(getattr(settings, "shell_flood_fold_after", 2) or 2)),
        max_lines_per_sec=max(
            1.0, float(getattr(settings, "shell_flood_max_lines_per_sec", 40.0) or 40.0)
        ),
        max_frame_bytes=max(
            256, int(getattr(settings, "shell_flood_max_frame_bytes", 8192) or 8192)
        ),
        fold_refresh_every=max(
            1, int(getattr(settings, "shell_flood_fold_refresh_every", 100) or 100)
        ),
    )


class ShellFloodFilter:
    """流式过滤器：feed(text) → 若干可直接发给前端的 out 片段。"""

    def __init__(self, cfg: ShellFloodConfig | None = None, *, clock=None):
        self.cfg = cfg or ShellFloodConfig()
        self._clock = clock or time.monotonic
        self._buf = ""
        self._last_line: str | None = None  # 不含换行
        self._streak = 0
        self._folded = 0  # 当前 streak 内已折叠（未展示）行数
        self._fold_notice_open = False
        self._emit_times: list[float] = []
        self._rate_dropped = 0
        self._rate_notice_at = 0.0

    def feed(self, text: str) -> list[str]:
        if not text:
            return []
        if not self.cfg.enabled:
            return self._split_frames(text)

        self._buf += text
        out: list[str] = []
        while True:
            nl = self._buf.find("\n")
            if nl < 0:
                break
            raw_line = self._buf[: nl + 1]  # 含 \n（前面可能有 \r）
            self._buf = self._buf[nl + 1 :]
            piece = self._handle_line(raw_line)
            if piece:
                out.append(piece)
        if not out:
            return []
        return self._split_frames("".join(out))

    def flush(self) -> list[str]:
        """连接结束时冲出尾部残行与折叠提示。"""
        if not self.cfg.enabled:
            tail = self._buf
            self._buf = ""
            return self._split_frames(tail) if tail else []

        parts: list[str] = []
        notice = self._close_fold()
        if notice:
            parts.append(notice)
        if self._buf:
            # 无换行的残片：仍做一次限流判断后放出
            emit = self._maybe_rate_allow(self._buf)
            if emit:
                parts.append(self._buf)
            self._buf = ""
        if not parts:
            return []
        return self._split_frames("".join(parts))

    # ---- internals ----

    def _line_body(self, raw_line: str) -> str:
        """去掉行尾 \\r?\\n，用于相等比较与折叠计数。"""
        if raw_line.endswith("\r\n"):
            return raw_line[:-2]
        if raw_line.endswith("\n"):
            return raw_line[:-1]
        return raw_line

    def _handle_line(self, raw_line: str) -> str:
        body = self._line_body(raw_line)
        if self._last_line is not None and body == self._last_line:
            self._streak += 1
            if self._streak <= self.cfg.fold_after:
                return self._emit_line(raw_line)
            self._folded += 1
            self._fold_notice_open = True
            if self._folded == 1 or (self._folded % self.cfg.fold_refresh_every == 0):
                return self._fold_notice(refresh=True)
            return ""

        # 行内容变化：先收口旧折叠，再放新行
        parts: list[str] = []
        closed = self._close_fold()
        if closed:
            parts.append(closed)
        self._last_line = body
        self._streak = 1
        self._folded = 0
        emitted = self._emit_line(raw_line)
        if emitted:
            parts.append(emitted)
        return "".join(parts)

    def _emit_line(self, raw_line: str) -> str:
        if self._maybe_rate_allow(raw_line):
            return raw_line
        return ""

    def _maybe_rate_allow(self, _raw: str) -> bool:
        now = self._clock()
        window = 1.0
        self._emit_times = [t for t in self._emit_times if now - t < window]
        limit = self.cfg.max_lines_per_sec
        if len(self._emit_times) < limit:
            self._emit_times.append(now)
            return True
        self._rate_dropped += 1
        return False

    def _fold_notice(self, *, refresh: bool) -> str:
        # 折叠提示本身也占额度，避免提示再刷爆
        msg = (
            f"\r\n\x1b[90m… 重复 ×{self._streak}"
            f"（已折叠 {self._folded} 行）\x1b[0m\r\n"
        )
        if refresh and not self._maybe_rate_allow(msg):
            # 额度满时仍允许极低频率提示：距上次提示 >1s 则强制放一条
            now = self._clock()
            if now - self._rate_notice_at < 1.0:
                return ""
            self._rate_notice_at = now
        return msg

    def _close_fold(self) -> str:
        if not self._fold_notice_open or self._folded <= 0:
            self._fold_notice_open = False
            self._folded = 0
            return ""
        msg = (
            f"\r\n\x1b[90m… 重复 ×{self._streak}"
            f"（已折叠 {self._folded} 行）\x1b[0m\r\n"
        )
        self._fold_notice_open = False
        self._folded = 0
        # 收口提示尽量发出；限流满则仍发（用户需要看到折叠结束）
        return msg

    def _split_frames(self, text: str) -> list[str]:
        cap = self.cfg.max_frame_bytes
        if len(text.encode("utf-8", "replace")) <= cap:
            return [text] if text else []
        out: list[str] = []
        buf: list[str] = []
        size = 0
        for ch in text:
            b = len(ch.encode("utf-8", "replace"))
            if buf and size + b > cap:
                out.append("".join(buf))
                buf = [ch]
                size = b
            else:
                buf.append(ch)
                size += b
        if buf:
            out.append("".join(buf))
        return out
