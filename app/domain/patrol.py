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
    from app.domain.serial_link import _json_obj
    payload = _json_obj(device.eng_config) or {}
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

    for did in [item.device_id for item in devices]:
        # 巡检可能持续数分钟，按当前接线及租约重新判断，避免使用轮次开始时的旧状态。
        d = session.get(Device, did, populate_existing=True)
        if d is None or d.status in (DeviceStatus.RETIRED, DeviceStatus.IGNORED):
            continue
        before = (d.ip, d.adb_port, d.status, d.locked, d.last_probe_at)
        # 双通道设备（source=serial 或已挂串口）：ADB 优先，失败回落串口。
        # 这样「串口先建机、后补 ADB」和「已有设备补挂串口」都能判活。
        has_serial = (
            session.query(WireLogPortBinding)
            .filter(WireLogPortBinding.bound_device_id == d.device_id)
            .first()
        ) is not None
        from app.domain import serial_link
        serial_probe = False
        adb_ok = None
        if serial_link.serial_required(d) or d.source == "serial" or has_serial:
            result = None
            if d.ip:
                adb = RealXosProber().probe(
                    d.ip, d.adb_port or 5555,
                    timeout=settings.probe_timeout_seconds,
                )
                adb_ok = adb.reachable_l3
                if adb_ok:
                    result = adb
            if result is None:
                serial_probe = True
        elif not d.ip:
            continue
        # device 表的 ip/adb_port 即探测地址；端口缺失时按 ip:5555 组。
        # 按 device.source 分流：mock 永远走 HTTP /probe，real 走 adb 读文件。
        elif (
            d.source == "real"
            and port_open.get(d.device_id) is False
            and not recovery.should_knock_for(session, d, allow_wildcard=False)
        ):
            # 端口不通且不可 knock：直接 L0 记账，跳过 adb connect 超时。
            # 可 knock 的设备必须走 probe_device，否则会吞掉敲门（ping 通但 5555 未监听）。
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
                project_name=d.project_name,
                device_type=recovery.extract_device_type(d),
                device_status=d.status,
                use_knock_cooldown=True,
            )
            knock_detail = (result.extra or {}).get("knock")
            if knock_detail:
                audit.record(
                    session, actor="system", action="pending_knock_recover",
                    device_id=d.device_id, detail=knock_detail,
                )
        d = serial_link.lock_device(session, did)
        if d is None or (d.ip, d.adb_port, d.status, d.locked, d.last_probe_at) != before:
            session.rollback()
            continue
        if serial_probe:
            result = _serial_device_result(session, d)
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
        if adb_ok is not None or d.source == "real":
            verified = result.reachable_l3 if adb_ok is None else adb_ok
            serial_link.record_adb_probe(d, d.last_probe_at if verified else None, result)
            if verified:
                from app.domain.device_review import auto_classify
                auto_classify(session, d, result)

        if (result.reachable_l3 and d.status == DeviceStatus.OFFLINE
                and not serial_link.permits_offline_recovery(session, d)):
            result = ProbeResult(level=HealthLevel.L0, error="缺少有效的离线恢复证据")
        if result.reachable_l3:
            d.health_level = HealthLevel.L3
            was_offline = d.status == DeviceStatus.OFFLINE
            was_pending = d.status == DeviceStatus.PENDING
            d.consecutive_failures = 0
            d.last_seen_at = utcnow()
            d.last_probe_error = None  # 成功清空失败原因
            if d.status == DeviceStatus.PENDING and not d.locked and not serial_link.serial_required(d):
                d.status = DeviceStatus.AVAILABLE  # 转正（10 §5）
                audit.record(session, actor="system", action="auto_promote", device_id=d.device_id)
            elif was_offline and not d.locked:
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
            # knock 已在 probe_device 内统一处理；此处不再二次 knock_recover。
            if not d.locked and d.status in (DeviceStatus.AVAILABLE, DeviceStatus.OFFLINE):
                if not serial_link.serial_required(d) and d.consecutive_failures < int(get_runtime_value(session, "patrol_fail_threshold")):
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

        # 通知等操作会触发 flush。进入下一台的网络 I/O 前必须释放 SQLite 写锁。
        session.commit()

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
    """只提供串口的设备：判活只认链路，不把 probe/health_state 当在线依据。

    链路：node online 且（reach_ok / shell_reachable / link_state=ok 且新鲜）。
    旧节点无 link_state 时退回 reach_ok/shell_reachable。不在 TRES 侧重复连串口。
    """
    from app.domain.serial_link import serial_device_probe_result

    return serial_device_probe_result(session, d)