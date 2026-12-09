"""设备探测抽象（见 04 §8.4 四级探测、10 §2）。

全系统只有这一处探测入口：设备注册（catalog.device_probe）与巡检
（patrol.run_patrol_round）共用探测，避免两条路径判定不一致。

按 device.source 分流（巡检 / 明确指定来源的探测）：
- ``real``（生产默认）：真实 Quamm XOS 设备的 ADB 文件探测（app.domain.prober_real.RealXosProber）。
  XOS 不是标准 Android、无 getprop，靠 cat /etc/product_name 等读文件采集，绝不调用 getprop。
- ``mock``：GET http://<host>:<port>/probe，解析模拟设备返回的
  model / mac / serial(sn) / asset_tag 等字段；仅开发/测试，且须 allow_mock_probe。

settings.probe_backend 决定"按 IP 探测"（device_probe，尚无 device 记录时）的
全局默认后端：real / mock。巡检则强制按每台设备的 source 分流，保证既有
mock 设备永远走 HTTP /probe，不会被全局 real 后端误伤。
未知 backend 不再静默回退 mock，由 build_prober 抛 ValueError。

地址约定：device 表已有 ip / adb_port（即探测地址）就直接用；
没有端口时统一按 ip:5555 组装。调用方只传 host/port，不需要感知后端。
"""
from __future__ import annotations

import json
import logging
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Protocol

from app.constants import HealthLevel
from app.domain.prober_real import RealXosProber

logger = logging.getLogger(__name__)

DEFAULT_ADB_PORT = 5555


@dataclass
class ProbeResult:
    level: str  # L0 / L1 / L2 / L3
    mac: str | None = None
    sn: str | None = None
    model: str | None = None
    android_version: str | None = None
    build_fingerprint: str | None = None
    asset_tag: str | None = None
    # v0.54.28：可读失败原因（TCP 不通 / unauthorized / shell 无响应等）；成功为 None
    error: str | None = None
    extra: dict = field(default_factory=dict)

    @property
    def reachable_l3(self) -> bool:
        return self.level == HealthLevel.L3

    @property
    def serial(self) -> str | None:
        """serial 与 sn 同义，便于按协议字段名读取。"""
        return self.sn


class Prober(Protocol):
    def probe(self, host: str, port: int, timeout: int = 5) -> ProbeResult: ...


class DualChannelProber:
    """ADB 优先、uart 兜底，两路任一可达即 L3（ADR-9）。"""

    def __init__(self):
        self._adb = RealXosProber()

    def probe(self, host: str, port: int, timeout: int = 5) -> ProbeResult:
        return self._adb.probe(host, port, timeout)

    def probe_dual(self, host, port, timeout=5, session=None,
                   device_id=None, full=False) -> ProbeResult:
        adb_res = self._adb.probe(host, port, timeout)
        adb_res.extra = {**(adb_res.extra or {}), "adb_reachable": adb_res.reachable_l3}
        if adb_res.reachable_l3 or session is None or not device_id:
            return adb_res
        from app.domain.prober_uart import UartProber

        uart_res = UartProber().probe_via_device(session, device_id,
                                                 timeout=timeout, full=full)
        uart_res.extra = {**(uart_res.extra or {}),
                          "adb_reachable": False,
                          "uart_reachable": uart_res.reachable_l3}
        return uart_res



class MockProber:
    """模拟设备探测后端（测试 / 演示默认）。

    模拟设备协议：GET http://host:port/probe ->
    {"level": "L3", "mac": ..., "sn"/"serial": ..., "model": ..., "asset_tag": ...}
    L0 = 连接失败（设备不在线）；L1/L2 = 设备在线但返回对应 level。
    """

    def probe(self, host: str, port: int, timeout: int = 5) -> ProbeResult:
        url = f"http://{host}:{port or DEFAULT_ADB_PORT}/probe"
        try:
            with urllib.request.urlopen(url, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, ConnectionError, TimeoutError, OSError) as e:
            logger.debug("mock probe unreachable %s:%s: %s", host, port, e)
            return ProbeResult(level=HealthLevel.L0)
        except Exception as e:  # noqa: BLE001
            logger.warning("mock probe error %s:%s: %s", host, port, e)
            return ProbeResult(level=HealthLevel.L0)

        level = data.get("level", HealthLevel.L3)
        if level != HealthLevel.L3:
            return ProbeResult(level=level)

        return ProbeResult(
            level=HealthLevel.L3,
            mac=data.get("mac"),
            sn=data.get("sn") or data.get("serial"),
            model=data.get("model"),
            android_version=data.get("android_version"),
            build_fingerprint=data.get("build_fingerprint"),
            asset_tag=data.get("asset_tag"),
        )


# 兼容旧引用。
HttpProber = MockProber                 # mock 后端旧名
AdbProber = RealXosProber              # 真实后端旧名（现为 XOS 文件探测，无 getprop）


_prober: Prober | None = None


def build_prober(backend: str | None) -> Prober:
    """按配置构造探测后端；未知值抛 ValueError（不再静默回退 mock）。"""
    value = (backend or "real").strip().lower()
    if value in ("real", "adb"):
        return RealXosProber()
    if value in ("mock", "http"):
        return MockProber()
    raise ValueError(f"illegal probe_backend={backend!r}; expected real|mock")


def set_prober(prober: Prober | None) -> None:
    global _prober
    _prober = prober


def get_prober() -> Prober:
    """取当前全局探测后端；未显式初始化时按配置懒加载（默认 real）。"""
    global _prober
    if _prober is None:
        from app.config import settings

        _prober = build_prober(settings.probe_backend)
    return _prober


def get_prober_for(source: str | None) -> Prober:
    """按 device.source 选择探测后端（巡检按台分流，不受全局 backend 影响）。

    - ``real``：真实 XOS ADB 文件探测
    - ``mock``：强制走模拟设备 HTTP /probe（即使全局 backend=real 也不受影响）
    - 未标注（None）：沿用全局 prober（兼容旧库与测试里 set_prober 注入）
    """
    s = (source or "").strip().lower()
    if s == "real":
        return RealXosProber()
    if s == "mock":
        return MockProber()
    return get_prober()


def probe_device(
    host: str, port: int = DEFAULT_ADB_PORT, timeout: int = 5, source: str | None = None,
    session=None, device_id: str | None = None, full: bool = False,
    *,
    project_name: str | None = None,
    device_type: str | None = None,
    device_status: str | None = None,
    allow_wildcard_knock: bool | None = None,
    knock: bool | None = None,
    use_knock_cooldown: bool | None = None,
) -> ProbeResult:
    """探测一台设备；给出 source 时按台分流，否则用全局后端。

    给出 session + device_id 且为 real 通道时走双通道：ADB 优先、uart 兜底。

    keyword-only（默认 None，旧调用点行为不变）：
      - project_name / device_type / device_status：knock 名单匹配
        （type → project → any；缺 device_type 退化为 project）
      - allow_wildcard_knock：True 时允许 knock_projects 中 any/``*``（仅注册前探测）
      - knock=False：禁止敲门（敲后重探防递归）
      - use_knock_cooldown：None 时默认 True（巡检）；手动/注册/申请传 False
    """
    if session is not None and device_id and (source or "").lower() in ("real", "adb"):
        result = DualChannelProber().probe_dual(
            host, port, timeout, session=session, device_id=device_id, full=full)
    else:
        result = get_prober_for(source).probe(host, port, timeout)

    if knock is False or result.reachable_l3 or session is None:
        return result

    src = (source or "").strip().lower()
    if src == "mock":
        return result

    from app.domain import device_recovery as recovery

    adb_port = port or DEFAULT_ADB_PORT
    # 端口已在监听（含 unauthorized/L2）→ 敲门无意义
    if recovery.tcp_open(host, adb_port):
        return result
    if not recovery.ping_ok(host):
        return result

    wildcard = bool(allow_wildcard_knock) if allow_wildcard_knock is not None else False
    if not recovery.should_knock_for(
        session,
        source=source or "real",
        project_name=project_name,
        device_type=device_type,
        device_status=device_status,
        allow_wildcard=wildcard,
    ):
        return result

    cfg = recovery.resolve_knock_cfg(
        session,
        project_name,
        device_status,
        device_type=device_type,
        allow_wildcard=wildcard,
    )
    if cfg is None:
        return result

    cooldown = True if use_knock_cooldown is None else bool(use_knock_cooldown)
    kr = recovery.knock_probe(
        host,
        str(cfg["eventcode"]),
        adb_port=adb_port,
        wait_timeout=int(cfg["wait_timeout"]),
        use_cooldown=cooldown,
    )
    result.extra = {**(result.extra or {}), "knock": kr}
    if not kr.get("adb_ready"):
        knock_err = kr.get("error") or "敲门未拉起 adbd"
        rounds = kr.get("rounds_attempted") or 0
        suffix = f"敲门{rounds}轮仍未起: {knock_err}"
        if result.error:
            result.error = f"{result.error}; {suffix}"[:512]
        else:
            result.error = suffix[:512]
        return result

    # 就绪后重探，禁止再 knock
    result2 = probe_device(
        host, port, timeout=timeout, source=source,
        session=session, device_id=device_id, full=full,
        knock=False,
    )
    result2.extra = {**(result2.extra or {}), "knock": kr}
    return result2


def setup_prober_from_settings(session=None) -> None:
    """设定全局探测后端。v0.28：传入 session 时优先用运行时配置（设置页可在线切换）。"""
    from app.config import settings

    backend = settings.probe_backend
    if session is not None:
        try:
            from app.runtime_config import get_runtime_value

            backend = str(get_runtime_value(session, "probe_backend") or backend)
        except Exception:  # noqa: BLE001  老库/缺表时退回静态配置
            backend = settings.probe_backend
    set_prober(build_prober(backend))
