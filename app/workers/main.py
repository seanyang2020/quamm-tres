"""巡检 worker（独立进程，见 05 §6、06 S12）。

定时任务：
- 租约到期扫描（10s）：GRANTED->EXPIRING->EXPIRED 强制回收
- offer 超时扫描（10s）：队首 60s 未确认顺延
- 巡检（默认 30min）：L0-L3 探测，suspect/offline/恢复
- 凭据到期提醒（24h）
- 截图全局 prune（1h，v0.24）：按保留天数/总数上限清理，best-effort
生产用 PostgreSQL 时靠 advisory lock 保证单实例（见 05 §7.4），SQLite 单进程演示不重复执行。
"""
from __future__ import annotations

import logging

from apscheduler.schedulers.background import BackgroundScheduler

from app.config import settings
from app.db import SessionLocal, init_db
from app.domain import leasing, patrol, credentials
from app.domain.probe import setup_prober_from_settings
from app.constants import DeviceStatus
from app.models import Device
from app.runtime_config import get_runtime_value
from app.utils import utcnow
from app.seed import seed_product_types

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
logger = logging.getLogger("quamm-tres.worker")


def _lease_scan_job() -> None:
    session = SessionLocal()
    try:
        from app.domain import debug
        debug.sweep(session)
        scan = leasing.expire_scan(session)
        offer_timeout = leasing.offer_timeout_scan(session)
        heartbeat_lost = leasing.heartbeat_scan(session)
        # 兜底自愈：occupied 但已无任何有效占用（无 ACTIVE 租约、无窗口内 OFFERED 票）→ available
        orphan_fixed = leasing.orphan_scan(session)
        if scan.get("expired") or offer_timeout or heartbeat_lost or orphan_fixed:
            logger.info(
                "lease scan: expiring=%s expired=%s offer_timeout=%s heartbeat_lost=%s orphan_recovered=%s",
                scan.get("expiring"), scan.get("expired"), offer_timeout, heartbeat_lost, orphan_fixed,
            )
    except Exception:  # noqa: BLE001
        logger.exception("lease scan failed")
        session.rollback()
    finally:
        session.close()


def _serial_token_job() -> None:
    """v0.30：租约串口派生票 pending 重试（日志机恢复/心跳上报后补签）。"""
    session = SessionLocal()
    try:
        from app.domain import serial_token

        done = serial_token.retry_pending(session)
        if done:
            logger.info("serial token retry: granted=%s", done)
    except Exception:  # noqa: BLE001
        logger.exception("serial token retry failed")
        session.rollback()
    finally:
        session.close()


def _serial_lifecycle_job() -> None:
    """P0-2：串口 release/extend 未确认重试，不阻塞回收主流程。"""
    session = SessionLocal()
    try:
        from app.domain import lease_serial

        done = lease_serial.retry_pending_lifecycle(session)
        if done:
            logger.info("serial lifecycle retry: cleared=%s", done)
    except Exception:  # noqa: BLE001
        logger.exception("serial lifecycle retry failed")
        session.rollback()
    finally:
        session.close()


def _patrol_job() -> None:
    session = SessionLocal()
    try:
        run = patrol.run_patrol_round(session, mode="full")
        logger.info(
            "patrol done: mode=%s scanned=%s l3=%s suspect=%s offline=%s",
            run.mode, run.scanned_count, run.l3_count, run.suspect_count, run.offline_count,
        )
    except Exception:  # noqa: BLE001
        logger.exception("patrol failed")
        session.rollback()
    finally:
        session.close()


# v0.28：pending 设备专项巡检。用户口径：待检设备每 10 分钟探测一次（可在线调）。
# 每分钟滴答一次，按运行时间隔判定是否该跑，避免改设置要重启 worker。
_last_pending_patrol_at = None


def _pending_patrol_job() -> None:
    global _last_pending_patrol_at
    session = SessionLocal()
    try:
        interval = int(get_runtime_value(session, "pending_patrol_interval_minutes"))
        now = utcnow()
        if _last_pending_patrol_at is not None:
            elapsed = (now - _last_pending_patrol_at).total_seconds()
            if elapsed < max(60, interval * 60 - 5):
                return
        # v0.30.1：待检 + 离线设备一起快轮询。
        # 离线设备原先只能等 30 分钟全量巡检（且 worker 重启会错开一轮），
        # 设备恢复上线后最久 30 分钟才被找回；改为与 pending 一起 10 分钟一轮。
        recover_ids = [
            d.device_id
            for d in session.query(Device)
            .filter(Device.status.in_([DeviceStatus.PENDING, DeviceStatus.OFFLINE]))
            .order_by(Device.created_at.asc())
            .all()
        ]
        _last_pending_patrol_at = now
        if not recover_ids:
            return
        run = patrol.run_patrol_round(session, device_ids=recover_ids, mode="recover")
        logger.info(
            "recover patrol done: mode=%s scanned=%s l3=%s (interval=%smin)",
            run.mode, run.scanned_count, run.l3_count, interval,
        )
    except Exception:  # noqa: BLE001
        logger.exception("pending patrol failed")
        session.rollback()
    finally:
        session.close()


def _credential_expiry_job() -> None:
    session = SessionLocal()
    try:
        result = credentials.credential_expiry_scan(session)
        if result["notified"]:
            logger.info("credential expiry notice: %s", result)
    except Exception:  # noqa: BLE001
        logger.exception("credential expiry scan failed")
        session.rollback()
    finally:
        session.close()


def _screenshot_prune_job() -> None:
    """v0.24 全局截图 prune（best-effort，不阻塞其它周期任务）。"""
    session = SessionLocal()
    try:
        from app import screenshot_lifecycle

        result = screenshot_lifecycle.prune_global(session, actor="system")
        if result["retention_deleted"] or result["total_deleted"]:
            logger.info("screenshot prune: %s", result)
    except Exception:  # noqa: BLE001
        logger.exception("screenshot prune failed")
        session.rollback()
    finally:
        session.close()


def _cache_prune_job() -> None:
    """v0.28.3 缓存回收：DB 源包/解压目录 + 刷机 downloads/logs（best-effort）。"""
    try:
        from app import cache_prune

        result = cache_prune.prune_all()
        logger.info(
            "cache prune: freed=%s (%s -> %s)",
            result["freed_human"], result["before_total_human"], result["after_total_human"],
        )
    except Exception:  # noqa: BLE001
        logger.exception("cache prune failed")


def _powerres_diagnostics_job() -> None:
    from app.domain import powerres
    try:
        with SessionLocal() as session:
            counts = powerres.diagnostics(session)["counts"]
            if any(n for key, n in counts.items() if key != "channels"):
                logger.warning("powerres diagnostics: %s", counts)
    except Exception:
        logger.exception("powerres diagnostics failed")


def _comres_prune_job() -> None:
    """t942：COMRes 无效资源定时清理（默认每小时；可关）。"""
    if not getattr(settings, "comres_prune_enabled", True):
        return
    session = SessionLocal()
    try:
        from app.domain import comres_prune

        result = comres_prune.prune_maintenance(session, dry_run=False, actor="worker")
        if result.get("applied_count"):
            logger.info("comres prune: applied=%s counts=%s",
                        result.get("applied_count"), result.get("counts"))
    except Exception:  # noqa: BLE001
        logger.exception("comres prune failed")
        session.rollback()
    finally:
        session.close()


# 1.2.3：reach job 变更日志快照（ok/fail 数或 failed 集合变化才 info）
_last_reach_log: tuple | None = None


def _log_reach_job_if_changed(result: dict) -> None:
    """有变化才 info，否则 debug，避免 60s 一轮刷屏。"""
    global _last_reach_log
    checked = int(result.get("checked") or 0)
    if not checked:
        logger.debug("comres reach: checked=0")
        return
    ok = int(result.get("ok") or 0)
    failed = result.get("failed") or []
    fail_n = len(failed)
    failed_keys = frozenset(
        (f.get("node_id"), f.get("slot"), f.get("error")) for f in failed
    )
    snap = (ok, fail_n, failed_keys)
    msg = "comres reach: checked=%s ok=%s fail=%s"
    args = (checked, ok, fail_n)
    if _last_reach_log is None or snap != _last_reach_log:
        logger.info(msg, *args)
        _last_reach_log = snap
    else:
        logger.debug(msg + " (unchanged)", *args)


def _comres_reach_job() -> None:
    """t969 / 1.2.3：对 online 节点端口做 TRES→endpoint TCP 可达性探测（默认 60s；可关）。"""
    if not getattr(settings, "comres_reach_enabled", True):
        return
    session = SessionLocal()
    try:
        from app.domain import comres

        result = comres.probe_reach(session, timeout=1.5)
        _log_reach_job_if_changed(result)
    except Exception:  # noqa: BLE001
        logger.exception("comres reach probe failed")
        session.rollback()
    finally:
        session.close()


def _baseline_refresh_job() -> None:
    """v1.2.15：每日刷新 XOS Daily 基线（RES_BASELINE_AUTO_REFRESH=0 可关）。"""
    import os

    if os.environ.get("RES_BASELINE_AUTO_REFRESH", "").strip() == "0":
        return
    if not getattr(settings, "baseline_auto_refresh", True):
        return
    session = SessionLocal()
    try:
        from app.domain import baseline as baseline_svc

        base = baseline_svc.default_daily_base()
        if not base:
            logger.warning("baseline refresh skipped: no daily base URL")
            return
        result = baseline_svc.refresh_xos_baselines(
            session, base, updated_by="worker"
        )
        logger.info(
            "baseline refresh: updated=%s unmatched=%s failed=%s",
            len(result.get("updated") or []),
            len(result.get("unmatched_projects") or []),
            len(result.get("failed") or []),
        )
    except Exception:  # noqa: BLE001
        logger.exception("baseline refresh failed")
        session.rollback()
    finally:
        session.close()


def run_worker() -> None:
    init_db()
    with SessionLocal() as session:
        # v0.30：worker 可能先于 API 启动，幂等补列后再跑扫描
        from app.migrations import migrate

        migrate(session)
        seed_product_types(session)
    with SessionLocal() as session:
        setup_prober_from_settings(session)

    scheduler = BackgroundScheduler()
    scheduler.add_job(_lease_scan_job, "interval", seconds=settings.lease_scan_seconds, id="lease_scan")
    scheduler.add_job(_patrol_job, "interval", minutes=settings.patrol_interval_minutes, id="patrol")
    # v0.28：待检设备每 10 分钟探测一次（运行时 pending_patrol_interval_minutes 可调）
    scheduler.add_job(_pending_patrol_job, "interval", minutes=1, id="pending_patrol")
    # v0.30：串口派生票 pending 重试（每分钟滴答，命中量通常为 0）
    scheduler.add_job(_serial_token_job, "interval", seconds=60, id="serial_token_retry")
    scheduler.add_job(_serial_lifecycle_job, "interval", seconds=15, id="serial_lifecycle_retry")
    scheduler.add_job(_credential_expiry_job, "interval", hours=24, id="credential_expiry")
    # v0.24：截图全局保留策略（每小时一次，best-effort，独立线程不阻塞其它任务）
    scheduler.add_job(_powerres_diagnostics_job, "interval", hours=1, id="powerres_diagnostics")
    scheduler.add_job(_screenshot_prune_job, "interval", hours=1, id="screenshot_prune")
    # v0.28.3：缓存回收（默认 6 小时一次；DB 源包/解压目录、刷机下载/日志）
    scheduler.add_job(
        _cache_prune_job, "interval",
        hours=max(1, settings.cache_prune_interval_hours), id="cache_prune",
    )
    # t942：COMRes 无效资源清理（默认 60s；scheduler 最小 30s）
    if getattr(settings, "comres_prune_enabled", True):
        interval_s = max(30, int(getattr(settings, "comres_prune_interval_s", 60) or 60))
        scheduler.add_job(
            _comres_prune_job, "interval", seconds=interval_s, id="comres_prune",
        )
    # t969 / 1.2.3：TRES→endpoint 可达性（默认 60s）
    if getattr(settings, "comres_reach_enabled", True):
        reach_s = max(30, int(getattr(settings, "comres_reach_interval_s", 60) or 60))
        scheduler.add_job(
            _comres_reach_job, "interval", seconds=reach_s, id="comres_reach",
        )
    # v1.2.15：XOS 固件基线每日 04:10；RES_BASELINE_AUTO_REFRESH=0 关闭
    import os

    if (
        getattr(settings, "baseline_auto_refresh", True)
        and os.environ.get("RES_BASELINE_AUTO_REFRESH", "").strip() != "0"
    ):
        from apscheduler.triggers.cron import CronTrigger

        scheduler.add_job(
            _baseline_refresh_job,
            CronTrigger(hour=4, minute=10),
            id="baseline_refresh",
        )
    scheduler.start()
    logger.info("worker started (lease_scan=%ss, patrol=%smin)", settings.lease_scan_seconds, settings.patrol_interval_minutes)

    # 重启后立即对账：DB 是状态唯一事实源，停机期间到期/心跳超时的租约立刻回收，
    # 有效租约保持 GRANTED；不依赖 TTL 猜测或 Agent 重新上报。
    try:
        _lease_scan_job()
        logger.info("startup reconciliation done")
    except Exception:  # noqa: BLE001
        logger.exception("startup reconciliation failed")

    try:
        import time

        while True:
            time.sleep(3600)
    except (KeyboardInterrupt, SystemExit):
        scheduler.shutdown()


if __name__ == "__main__":
    run_worker()
