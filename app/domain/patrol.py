"""巡检与健康（见 02 I 域、11 §2、06 链路 C）。

- 单轮失败标 suspect（health 降级为 L1/L2/L0，status 仍 available，但不再可申请）
- 连续 N 轮失败判 offline，发通知给维护责任人
- 恢复 L3 自动转 available（health 回到 L3/ok），并发"已恢复"通知
- 掉线不改租约（巡检只改健康状态，见 11 §5 边界 2）

巡检按 device.source 分流探测后端（probe.probe_device(source=...)）：
source=mock 走模拟设备 HTTP /probe，source=real 走真实 XOS ADB 文件探测。
可用池口径由 constants.is_claimable 统一：默认只有 status=available 且
health_level=L3 的设备可申请；settings.allow_apply_when_suspect=True 时
额外放行 L1/L2，但 L0 永不进池。
"""
from __future__ import annotations

from sqlalchemy.orm import Session

from app.config import settings
from app.runtime_config import get_runtime_value
from app.constants import DeviceStatus, HealthLevel, LeaseState
from app.domain import audit
from app.domain.notices import notify_device_offline, notify_device_recovered
from app.domain import device_recovery as recovery
from concurrent.futures import ThreadPoolExecutor

from app.domain.probe import ProbeResult, RealXosProber, probe_device
from app.domain.prober_real import tcp_port_open
from app.models import Device, Lease, PatrolRun, WireLogNode, WireLogPortBinding
from app.utils import new_run_id, utcnow


def _persist_eng_config(device, result) -> None:
    """把探测到的工程配置指纹写进 device.eng_config（JSON 文本）。

    老固件无 build-info/config.gz 时 extra 里这两项为 None，此时不覆盖原值。
    """
    import json as _json

    extra = (result.extra or {})
    build_info = extra.get("build_info") or {}
    eng_config = extra.get("eng_config") or {}
    if not build_info and not eng_config:
        return
    payload = {}
    if build_info:
        payload["build_info"] = build_info
    if eng_config:
        payload["eng_config"] = eng_config
    device.eng_config = _json.dumps(payload, ensure_ascii=False, sort_keys=True)


def _has_active_lease(session: Session, device_id: str) -> bool:
    return (
        session.query(Lease)
        .filter(Lease.device_id == device_id, Lease.state.in_(LeaseState.ACTIVE))
        .first()
        is not None
    )


def run_patrol_round(
    session: Session, device_ids: list[str] | None = None, mode: str = "full",
) -> PatrolRun:
    started = utcnow()
    q = session.query(Device).filter(Device.status != DeviceStatus.RETIRED)
    if device_ids:
        q = q.filter(Device.device_id.in_(device_ids))
    devices = q.all()

    # v0.30.1：先对 real 源设备做并发 TCP 端口预检（socket，2s 窗口），
    # 端口不通的设备直接在下面的循环里按 L0 记账，不再每台吃满 adb connect 超时。
    # 只有端口通的设备才真正进入 adb 采集；mock 源完全不做预检。
    port_open: dict[str, bool] = {}
    real_devices = [d for d in devices if d.ip and d.source == "real"]
    if real_devices:
        with ThreadPoolExecutor(max_workers=min(16, max(1, len(real_devices)))) as pool:
            flags = list(pool.map(
                lambda d: tcp_port_open(d.ip, d.adb_port or 5555), real_devices,
            ))
        port_open = {d.device_id: ok for d, ok in zip(real_devices, flags)}

    l3 = suspect = offline = 0
    failures: list[dict] = []

    for d in devices:
        # 双通道设备（source=serial 或已挂串口）：ADB 优先，失败回落串口。
        # 这样「串口先建机、后补 ADB」和「已有设备补挂串口」都能判活。
        has_serial = (
            session.query(WireLogPortBinding)
            .filter(WireLogPortBinding.bound_device_id == d.device_id)
            .first()
        ) is not None
        if d.source == "serial" or has_serial:
            result = None
            if d.ip:
                adb = RealXosProber().probe(
                    d.ip, d.adb_port or 5555,
                    timeout=settings.probe_timeout_seconds,
                )
                if adb.reachable_l3:
                    result = adb
            if result is None:
                result = _serial_device_result(session, d)
        elif not d.ip:
            continue
        # device 表的 ip/adb_port 即探测地址；端口缺失时按 ip:5555 组。
        # 按 device.source 分流：mock 永远走 HTTP /probe，real 走 adb 读文件。
        elif d.source == "real" and port_open.get(d.device_id) is False:
            # 端口不通：直接用 L0 结果记账，跳过 adb（pending 的敲门恢复分支仍会照常尝试）。
            # 端口不通：直接 L0，并带上可读原因（与 RealXosProber 口径一致）
            port = d.adb_port or 5555
            result = ProbeResult(
                level=HealthLevel.L0,
                error=f"ADB 端口 {port} 不可达（网络不通或 adbd 未监听）",
            )
        else:
            result = probe_device(
                d.ip, d.adb_port or 5555,
                timeout=settings.probe_timeout_seconds,
                source=d.source, session=session, device_id=d.device_id,
            )
        d.last_probe_at = utcnow()
        # v0.14：真实设备探测顺带读到的固件版本回填（读不到则保留原值）
        probed_version = (result.extra or {}).get("firmware_version")
        if probed_version:
            d.firmware_version = probed_version
        # v0.31：工程名回填。探测早已在 extra.project_name 返回，此前从未落库，
        # 导致设备表/MCP 的 project_name 永远为空，配置检查只能靠 model_class 猜。
        probed_project = (result.extra or {}).get("project_name")
        if probed_project:
            d.project_name = probed_project
        _persist_eng_config(d, result)

        if result.reachable_l3:
            d.health_level = HealthLevel.L3
            was_offline = d.status == DeviceStatus.OFFLINE
            was_pending = d.status == DeviceStatus.PENDING
            d.consecutive_failures = 0
            d.last_seen_at = utcnow()
            d.last_probe_error = None  # 成功清空失败原因
            if d.status == DeviceStatus.PENDING:
                d.status = DeviceStatus.AVAILABLE  # 转正（10 §5）
                audit.record(session, actor="system", action="auto_promote", device_id=d.device_id)
            elif was_offline:
                if _has_active_lease(session, d.device_id):
                    d.status = DeviceStatus.OCCUPIED
                else:
                    d.status = DeviceStatus.AVAILABLE
                notify_device_recovered(session, d, d.owner)
                audit.record(session, actor="system", action="recovered", device_id=d.device_id)
            l3 += 1
        else:
            d.health_level = result.level
            d.consecutive_failures += 1
            # v0.54.28：巡检失败也落库可读原因（与手动探测同源字段）
            err = getattr(result, "error", None) or (result.extra or {}).get("error")
            d.last_probe_error = (str(err).strip()[:512] if err else None)
            if d.status == DeviceStatus.PENDING:
                # 仍探不到：对 real 且 ping 通的设备尝试端口敲门自动恢复（拉起 adbd）
                if (
                    get_runtime_value(session, "pending_auto_recover_enabled")
                    and d.source == "real"
                    and recovery.ping_ok(d.ip)
                ):
                    rec = recovery.knock_recover(
                        d.ip,
                        str(get_runtime_value(session, "pending_knock_eventcode")),
                        adb_port=d.adb_port or 5555,
                        wait_timeout=int(get_runtime_value(session, "pending_knock_timeout")),
                    )
                    audit.record(
                        session, actor="system", action="pending_knock_recover",
                        device_id=d.device_id, detail=rec,
                    )
                    if rec.get("adb_ready"):
                        r2 = probe_device(
                            d.ip, d.adb_port or 5555,
                            timeout=settings.probe_timeout_seconds, source=d.source,
                        )
                        if r2.reachable_l3:
                            d.health_level = HealthLevel.L3
                            d.consecutive_failures = 0
                            d.last_seen_at = utcnow()
                            d.status = DeviceStatus.AVAILABLE
                            d.last_probe_at = utcnow()
                            l3 += 1
                            audit.record(
                                session, actor="system", action="auto_promote",
                                device_id=d.device_id,
                            )
            elif d.status in (DeviceStatus.AVAILABLE, DeviceStatus.OFFLINE):
                if d.consecutive_failures < int(get_runtime_value(session, "patrol_fail_threshold")):
                    suspect += 1
                else:
                    if d.status != DeviceStatus.OFFLINE:
                        d.status = DeviceStatus.OFFLINE
                        notify_device_offline(session, d, d.owner)
                        audit.record(
                            session, actor="system", action="patrol_offline",
                            device_id=d.device_id, detail={"level": result.level},
                        )
                        offline += 1
                    else:
                        offline += 1
            failures.append({"device_id": d.device_id, "level": result.level, "fails": d.consecutive_failures})

    ended = utcnow()
    run = PatrolRun(
        run_id=new_run_id(),
        started_at=started,
        ended_at=ended,
        duration_ms=int((ended - started).total_seconds() * 1000),
        scanned_count=len(devices),
        l3_count=l3,
        suspect_count=suspect,
        offline_count=offline,
        failures=failures,
        created_at=ended,
        mode=mode or "full",
    )
    session.add(run)
    session.commit()
    return run


def _serial_device_result(session: Session, d: Device):
    """只提供串口的设备：采信宿主上报的串口可达性，不在 TRES 侧重复连串口。

    资源在人家机器上（PC 或日志机），TRES 主动去连既越权也没必要；
    宿主每轮 heartbeat/register 上报 ports[].shell_reachable（实测能否收到回包）。
    """
    b = (
        session.query(WireLogPortBinding)
        .filter(WireLogPortBinding.bound_device_id == d.device_id)
        .order_by(WireLogPortBinding.slot)
        .first()
    )
    if b is None:
        return ProbeResult(level=HealthLevel.L0, extra={"reason": "no_binding"})
    node = session.get(WireLogNode, b.node_id)
    if node is None or node.status != "online":
        return ProbeResult(level=HealthLevel.L0,
                           extra={"reason": "serial_host_not_online",
                                  "node": b.node_id})
    if b.shell_reachable or (b.health_state or "").lower() in ("online", "probed"):
        return ProbeResult(
            level=HealthLevel.L3,
            extra={"serial_endpoint": b.endpoint, "com": b.com_name,
                   "via": "serial_host"},
        )
    return ProbeResult(level=HealthLevel.L0,
                       extra={"reason": "serial_unreachable",
                              "com": b.com_name, "endpoint": b.endpoint})
