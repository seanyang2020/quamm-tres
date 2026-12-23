"""状态与枚举常量。"""
from __future__ import annotations

import logging
from pathlib import Path

logger = logging.getLogger(__name__)

# /api/version 的 name：产品展示名统一为 Quamm TRES（网页 title / MCP server name / README / 邮件）。
APP_NAME = "Quamm TRES"
QMFLASH_TOKEN_PREFIX = "qmf_"

# VERSION 文件相对 app 包的位置（仓库根）
_VERSION_FILE = Path(__file__).resolve().parent.parent / "VERSION"

# 异常/待修复：pending 超过该天数未转正，列为「待清理」
PENDING_CLEANUP_DAYS = 30

# Agent 接入契约版本（v0.18）：要求 Agent 自报 agent_info 并按窗口发 res_heartbeat。
# 服务端在 res_health / 心跳响应中回传，Agent 发现落后即触发升级；不升级则心跳超时被回收。
AGENT_CONTRACT_VERSION = 2
AGENT_REQUIRED_FIELDS = ("agent_info", "heartbeat")


def _resolve_version() -> tuple[str, str]:
    """三级降级解析版本号，返回 ``(version, source)``。

    优先级：代码内兜底常量（code）→ 仓库根 VERSION（file）→ unknown。
    文件缺失/为空不再抛错：发版目录偶尔只同步了一半，/api/version 必须保持 200。
    """
    try:
        from app import _version as code_version

        code_value = (getattr(code_version, "__version__", "") or "").strip()
    except Exception:  # 模块缺失等极端情况也走降级
        code_value = ""
    if code_value:
        return code_value, "code"

    try:
        file_value = _VERSION_FILE.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        file_value = ""
    if file_value:
        return file_value, "file"

    logger.warning("版本号全部来源不可用（code/VERSION 均为空），降级为 unknown")
    return "unknown", "unknown"


def get_version() -> str:
    """返回版本号字符串（兼容 seed/MCP 等只取字符串的既有调用方）。"""
    return _resolve_version()[0]


def version_info() -> dict:
    """/api/version 的统一口径。stage 由版本前缀推导：0.x 为 pre-release。

    ``version_source`` 为新增字段：code | file | unknown，供前端/运维判断版本来源。
    """
    v, source = _resolve_version()
    stage = "pre-release" if v.startswith("0.") else "stable"
    return {"version": v, "name": APP_NAME, "stage": stage, "version_source": source}


class DeviceStatus:
    AVAILABLE = "available"
    OCCUPIED = "occupied"
    PENDING = "pending"                # 已登记但探不到 / 非 L3，不进可用池
    PENDING_REMOVAL = "pending_removal"  # 有活动租约，挂待下架
    RETIRED = "retired"
    # v0.54.37：用户手动移除 COMRes 自动占位设备 → 已忽略（不再自动登记）；
    # 与 retired（真退役）语义分离，不写 retired_at，可在忽略名单恢复。
    IGNORED = "ignored"
    OFFLINE = "offline"
    MAINTENANCE = "maintenance"

    # 可用池（可被申请）
    POOL = {AVAILABLE}


class HealthLevel:
    L0 = "L0"  # ICMP 不通
    L1 = "L1"  # 端口不通
    L2 = "L2"  # unauthorized
    L3 = "L3"  # shell 可用


class LeaseState:
    GRANTED = "GRANTED"
    EXPIRING = "EXPIRING"   # TTL 到期，宽限期内
    RESERVED = "RESERVED"   # 队首 offer 确认窗口
    RELEASED = "RELEASED"
    EXPIRED = "EXPIRED"     # 宽限期结束强制回收
    FORCED = "FORCED"       # 管理员强制回收

    # 仍占用设备的活跃态（参与并发上限与唯一性）
    ACTIVE = {GRANTED, EXPIRING, RESERVED}


class QueueState:
    QUEUED = "QUEUED"
    OFFERED = "OFFERED"
    GRANTED = "GRANTED"
    CANCELLED = "CANCELLED"
    EXPIRED = "EXPIRED"


class NoticeStatus:
    PENDING = "pending"
    SENT = "sent"
    DELIVERED = "delivered"
    FAILED = "failed"
    TIMEOUT = "timeout"
    ACKED = "acked"


class NoticeType:
    DEVICE_OFFLINE = "device_offline"
    DEVICE_RECOVERED = "device_recovered"
    DEVICE_UNREGISTERED = "device_unregistered"
    PATROL_STALLED = "patrol_stalled"
    CREDENTIAL_EXPIRING = "credential_expiring"
    LEASE_EXPIRED = "lease_expired"
    QUEUE_WOKEN = "queue_woken"


class RegisterChannel:
    ADMIN_WEB = "admin_web"
    MCP_AGENT = "mcp_agent"
    WIRELOG_UART = "wirelog_uart"
    # v0.32：经 PC/WireLog 宿主注册的串口资源落地成的设备
    SERIAL_HOST = "serial_host"
    # COMRes：节点经 /api/comres 上报 sn/mac 自动建档
    COMRES_TCP = "comres_tcp"


class ProbeSource:
    """设备/探测来源。生产只允许 real/serial；mock 仅开发测试显式放行。"""

    REAL = "real"
    SERIAL = "serial"
    MOCK = "mock"
    UNKNOWN = "unknown"

    PRODUCTION_SOURCES = frozenset({REAL, SERIAL})
    ALL_SOURCES = frozenset({REAL, SERIAL, MOCK, UNKNOWN})


# 可申请状态（available 且在池内、L3）
def is_claimable(status: str, health: str, allow_suspect: bool = False) -> bool:
    """设备是否可被申请。

    - status 必须是 available（offline/pending/occupied 都不行）
    - L3（ok）始终可申请
    - L1/L2（degraded/suspect）默认不可申请；allow_suspect=True 时才放行
    - L0（不可达）永远不可申请，即使打开降级开关
    """
    if status != DeviceStatus.AVAILABLE:
        return False
    if health == HealthLevel.L3:
        return True
    if allow_suspect and health in (HealthLevel.L1, HealthLevel.L2):
        return True
    return False
