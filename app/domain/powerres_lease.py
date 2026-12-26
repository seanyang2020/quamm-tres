"""PowerRes 通道业务租约（0.54.42）。

语义（评审 power-32ch C 节）：
- 仅当 (node_id, power_dev, channel) 存在 PowerResBinding 时，/action 与
  /reboot-test 才要求 lease；无 binding → admin 直操作（保留审计）。
- 同一通道同时只允许一条 active 租约；同 holder 重复 acquire = 幂等续约。
- TTL 默认 300s（RES_POWERRES_LEASE_TTL_SEC 可配）。
- 到期惰性失效：读/acquire 时顺手把过期的 active 行置 expired。
- 与串口帧互斥 hold_key（powerres:{node}:{dev}:{ch} + acquire_wait）职责不同：
  lease 表达「通道我在调试」（分钟级），帧锁只覆盖动作执行窗口（秒级）。
"""
from __future__ import annotations

import logging
import uuid

from sqlalchemy.orm import Session

from app.config import settings
from app.domain import audit, endpoint_update, serial_ownership
from app.domain.catalog import DomainError
from app.models import PowerResBinding, PowerResLease
from app.utils import utcnow

logger = logging.getLogger(__name__)

STATE_ACTIVE = "active"
STATE_RELEASED = "released"
STATE_EXPIRED = "expired"

REASON_FORCED_BY_NODE = "forced_by_node"


def default_ttl_sec() -> int:
    return max(1, int(settings.powerres_lease_ttl_sec))


def _channel_filter(q, node_id: str, power_dev: str, channel: int):
    return q.filter(
        PowerResLease.node_id == node_id,
        PowerResLease.power_dev == power_dev,
        PowerResLease.channel == channel,
    )


def _active_lease(
    session: Session, node_id: str, power_dev: str, channel: int
) -> PowerResLease | None:
    return _channel_filter(
        session.query(PowerResLease),
        node_id, power_dev, channel,
    ).filter(PowerResLease.state == STATE_ACTIVE).populate_existing().one_or_none()


def _audit(
    session: Session,
    action: str,
    node_id: str,
    power_dev: str,
    channel: int,
    holder: str,
    **extra,
) -> None:
    detail = {
        "node_id": node_id,
        "power_dev": power_dev,
        "channel": channel,
        "holder": holder,
        **{k: v for k, v in extra.items() if v is not None},
    }
    audit.record(session, actor=holder, action=action, detail=detail)


def _record_lease_event(session: Session, lease: PowerResLease, event: str) -> None:
    """0.54.46（P1-6）：租约事件写 change_log（op=lease，最小载荷）。

    同事务追加、由调用方提交；失败只记 WARN，不影响主流程。
    """
    from app.domain import powerres

    try:
        with session.begin_nested():
            powerres.record_change_event(
                session, lease.node_id, lease.power_dev, lease.channel, "lease", event,
            )
    except Exception:
        logger.warning(
            "powerres lease change event failed: %s ch=%s/%s/%s",
            event, lease.node_id, lease.power_dev, lease.channel,
            exc_info=True,
        )


def _lock_node(session, node_id, *, admission=False):
    serial_ownership.lock(session)
    if admission:
        endpoint_update.require_available(session, node_id)
    else:
        # Updates must not prevent release or cleanup.
        endpoint_update._locked_window(session, node_id)


def expire_lazy(
    session: Session,
    node_id: str | None = None,
    *, commit: bool = True, locked: bool = False,
) -> int:
    """惰性失效：expire_at < now 的 active 行置 expired（可限定单节点）。

    0.54.46（P0-2）：到期时写 op=lease 事件并**显式 commit**——GET 读路径
    （/inventory、/changes 经 list_leases 调到这里）原先只 flush 不 commit，
    增量前端租约列永不更新。读路径写库若失败仅 WARN（容忍，不影响只读响应）。
    """
    now = utcnow()
    q = session.query(PowerResLease).filter(
        PowerResLease.state == STATE_ACTIVE,
        PowerResLease.expire_at < now,
    )
    if node_id:
        q = q.filter(PowerResLease.node_id == node_id)
    if not locked:
        # Read-only listings need no write lock unless cleanup is pending.
        with session.no_autoflush:
            nodes = sorted({nid for nid, in q.with_entities(PowerResLease.node_id)})
        if not nodes:
            return 0
        for nid in nodes:
            _lock_node(session, nid)
        q = q.filter(PowerResLease.node_id.in_(nodes))
    n = 0
    for lease in q.populate_existing().all():
        lease.state = STATE_EXPIRED
        lease.updated_at = now
        n += 1
        _audit(
            session, "powerres_lease_expired",
            lease.node_id, lease.power_dev, lease.channel, lease.holder,
            lease_id=lease.lease_id,
        )
        _record_lease_event(session, lease, "expire")
    if n and not commit:
        session.flush()
    elif n:
        try:
            session.commit()
        except Exception:
            session.rollback()
            logger.warning(
                "powerres lease expire commit failed (node=%s, n=%d)",
                node_id, n, exc_info=True,
            )
    return n


def locked_channel(session, node_id, power_dev, channel):
    """Read the channel only after serial ownership and node admission locks."""
    from app.domain import node_res
    _lock_node(session, node_id, admission=True)
    inv = node_res.ensure_powercom_accessible(session, node_id, power_dev, channel)
    binding = (session.query(PowerResBinding).filter_by(
        node_id=node_id, power_dev=power_dev, channel=channel)
        .populate_existing().with_for_update().one_or_none())
    return inv, binding


def acquire(
    session: Session,
    node_id: str,
    power_dev: str,
    channel: int,
    holder: str,
    *,
    ttl_sec: int | None = None,
    created_by: str | None = None,
    reason: str | None = None,
    commit: bool = True,
    _force: bool = False,
) -> dict:
    """获取/续约租约；被他人持有 → 409 POWERRES_LEASE_HELD（detail 带 holder/expire_at）。"""
    node_id = str(node_id or "").strip()
    power_dev = str(power_dev or "").strip()
    holder = str(holder or "").strip()
    if not node_id or not power_dev or not holder:
        raise DomainError("POWERRES_BAD_PAYLOAD", "node_id/power_dev/holder 不能为空")
    try:
        channel = int(channel)
    except (TypeError, ValueError) as e:
        raise DomainError("POWERRES_BAD_PAYLOAD", f"非法 channel: {channel!r}") from e

    inv, binding = locked_channel(session, node_id, power_dev, channel)
    if inv is None:
        raise DomainError("POWERRES_UNKNOWN_CHANNEL", "通道不存在")
    if not inv.registered:
        raise DomainError("POWERRES_UNREGISTERED", "通道未注册")
    if binding is not None and not binding.enabled:
        raise DomainError("POWER_DISABLED", "通道已停用")

    ttl = default_ttl_sec() if ttl_sec in (None, "") else int(ttl_sec)
    if ttl < 1 or ttl > 86400:
        raise DomainError("POWERRES_BAD_PAYLOAD", f"非法 ttl_sec: {ttl}")

    expire_lazy(session, node_id=node_id, commit=False, locked=True)
    now = utcnow()
    existing = _active_lease(session, node_id, power_dev, channel)
    if holder.startswith("debug:"):
        raise DomainError("POWERRES_LEASE_HELD", "调试租约请统一续期或释放")
    previous = existing.holder if existing else None
    if _force and existing and existing.holder != holder:
        if existing.holder.startswith("debug:"):
            raise DomainError("POWERRES_LEASE_HELD", "调试租约请整组释放")
        existing.state = STATE_RELEASED
        existing.reason = str(reason)[:256]
        existing.updated_at = now
        _audit(session, "powerres_forced_release_by_admin", node_id, power_dev, channel,
               previous, lease_id=existing.lease_id, by=holder, reason=reason)
        _record_lease_event(session, existing, "forced_release")
        session.flush()
        existing = None
    if existing is not None and existing.holder != holder:
        raise DomainError(
            "POWERRES_LEASE_HELD",
            f"通道 {power_dev} CH{channel} 已被 {existing.holder} 租用",
            {
                "holder": existing.holder,
                "expire_at": existing.expire_at.isoformat() if existing.expire_at else None,
            },
        )
    if existing is not None:
        # 同 holder：幂等续约
        existing.ttl_sec = ttl
        existing.expire_at = _expire_at(now, ttl)
        existing.updated_at = now
        if reason:
            existing.reason = str(reason)[:256]
        lease = existing
        _audit(
            session, "powerres_lease_renewed",
            node_id, power_dev, channel, holder,
            lease_id=lease.lease_id, ttl_sec=ttl,
        )
        _record_lease_event(session, lease, "renew")
    else:
        lease = PowerResLease(
            lease_id=uuid.uuid4().hex,
            node_id=node_id,
            power_dev=power_dev,
            channel=channel,
            holder=holder,
            ttl_sec=ttl,
            expire_at=_expire_at(now, ttl),
            state=STATE_ACTIVE,
            created_by=created_by,
            reason=(str(reason)[:256] if reason else None),
            created_at=now,
            updated_at=now,
        )
        session.add(lease)
        _audit(
            session, "powerres_lease_acquired",
            node_id, power_dev, channel, holder,
            lease_id=lease.lease_id, ttl_sec=ttl,
        )
        _record_lease_event(session, lease, "acquire")
    if commit:
        session.commit()
    else:
        session.flush()
    result = _lease_dict(lease)
    if _force:
        result["prev_holder"] = previous
    return result


def renew(
    session: Session,
    node_id: str,
    power_dev: str,
    channel: int,
    holder: str,
    *,
    ttl_sec: int | None = None,
) -> dict:
    """续约：须由当前 holder 发起；无 active 租约 → POWERRES_LEASE_HELD。"""
    node_id = str(node_id or "").strip()
    power_dev = str(power_dev or "").strip()
    holder = str(holder or "").strip()
    if not node_id or not power_dev or not holder:
        raise DomainError("POWERRES_BAD_PAYLOAD", "node_id/power_dev/holder 不能为空")
    try:
        channel = int(channel)
    except (TypeError, ValueError) as e:
        raise DomainError("POWERRES_BAD_PAYLOAD", f"非法 channel: {channel!r}") from e
    ttl = default_ttl_sec() if ttl_sec in (None, "") else int(ttl_sec)
    if ttl < 1 or ttl > 86400:
        raise DomainError("POWERRES_BAD_PAYLOAD", f"非法 ttl_sec: {ttl}")

    if holder.startswith("debug:"):
        raise DomainError("POWERRES_LEASE_HELD", "调试租约请统一续期或释放")
    lease = _get_active_or_fail(session, node_id, power_dev, channel, holder)
    now = utcnow()
    lease.ttl_sec = ttl
    lease.expire_at = _expire_at(now, ttl)
    lease.updated_at = now
    _audit(
        session, "powerres_lease_renewed",
        node_id, power_dev, channel, holder,
        lease_id=lease.lease_id, ttl_sec=ttl,
    )
    _record_lease_event(session, lease, "renew")
    session.commit()
    return _lease_dict(lease)


def release(
    session: Session,
    node_id: str,
    power_dev: str,
    channel: int,
    holder: str,
    *,
    reason: str | None = None,
) -> dict:
    """释放：holder 匹配才放；不匹配 → 409（带当前 holder）。"""
    node_id = str(node_id or "").strip()
    power_dev = str(power_dev or "").strip()
    holder = str(holder or "").strip()
    if not node_id or not power_dev or not holder:
        raise DomainError("POWERRES_BAD_PAYLOAD", "node_id/power_dev/holder 不能为空")
    try:
        channel = int(channel)
    except (TypeError, ValueError) as e:
        raise DomainError("POWERRES_BAD_PAYLOAD", f"非法 channel: {channel!r}") from e

    if holder.startswith("debug:"):
        raise DomainError("POWERRES_LEASE_HELD", "调试租约请统一续期或释放")
    lease = _get_active_or_fail(session, node_id, power_dev, channel, holder)
    lease.state = STATE_RELEASED
    lease.updated_at = utcnow()
    if reason:
        lease.reason = str(reason)[:256]
    _audit(
        session, "powerres_lease_released",
        node_id, power_dev, channel, holder,
        lease_id=lease.lease_id, reason=reason,
    )
    _record_lease_event(session, lease, "release")
    session.commit()
    return _lease_dict(lease)


def release_forced_by_node(
    session: Session,
    node_id: str,
    power_dev: str,
    channel: int,
) -> list[dict]:
    """节点强制解注册时释放该通道全部 active 租约（reason=forced_by_node）。"""
    leases = _channel_filter(
        session.query(PowerResLease), node_id, power_dev, channel
    ).filter(PowerResLease.state == STATE_ACTIVE).all()
    out: list[dict] = []
    for lease in leases:
        holder = lease.holder
        if holder.startswith("debug:") and lease.expire_at > utcnow():
            # Keep the reservation through transient hotplug or node re-registration.
            # Only a whole-group release can relinquish a protected channel.
            continue
        lease.state = STATE_RELEASED
        lease.reason = REASON_FORCED_BY_NODE
        lease.updated_at = utcnow()
        out.append(_lease_dict(lease))
        _audit(
            session, "powerres_forced_release_by_node",
            node_id, power_dev, channel, holder,
            lease_id=lease.lease_id, reason=REASON_FORCED_BY_NODE,
        )
        _record_lease_event(session, lease, "forced_release")
    if out:
        session.flush()
    return out


def force_steal(
    session: Session,
    node_id: str,
    power_dev: str,
    channel: int,
    holder: str,
    reason: str,
    *,
    ttl_sec: int | None = None,
    commit: bool = True,
) -> dict:
    """强制释放和申请共享同一锁与事务。"""
    return acquire(
        session, node_id, power_dev, channel, holder,
        ttl_sec=ttl_sec, created_by=holder, reason=reason, _force=True, commit=commit,
    )


def list_leases(
    session: Session,
    node_id: str,
    *,
    power_dev: str | None = None,
    include_history: bool = False,
) -> list[dict]:
    expire_lazy(session, node_id=node_id)
    q = session.query(PowerResLease).filter(PowerResLease.node_id == node_id)
    if power_dev:
        q = q.filter(PowerResLease.power_dev == power_dev)
    if not include_history:
        q = q.filter(PowerResLease.state == STATE_ACTIVE)
    rows = q.order_by(PowerResLease.power_dev, PowerResLease.channel).all()
    return [_lease_dict(l) for l in rows]


def active_lease_dict(
    session: Session, node_id: str, power_dev: str, channel: int
) -> dict | None:
    expire_lazy(session, node_id=node_id)
    lease = _active_lease(session, node_id, power_dev, channel)
    return _lease_dict(lease) if lease is not None else None


def _get_active_or_fail(
    session: Session, node_id: str, power_dev: str, channel: int, holder: str
) -> PowerResLease:
    _lock_node(session, node_id)
    expire_lazy(session, node_id=node_id, commit=False, locked=True)
    lease = _active_lease(session, node_id, power_dev, channel)
    if lease is None:
        _audit(session, "powerres_lease_denied",
               node_id, power_dev, channel, holder, reason="no_active_lease")
        session.commit()
        raise DomainError(
            "POWERRES_LEASE_HELD",
            f"通道 {power_dev} CH{channel} 无 active 租约",
            {"holder": None, "expire_at": None},
        )
    if lease.holder != holder:
        _audit(session, "powerres_lease_denied",
               node_id, power_dev, channel, holder,
               reason="holder_mismatch", actual_holder=lease.holder)
        session.commit()
        raise DomainError(
            "POWERRES_LEASE_HELD",
            f"通道 {power_dev} CH{channel} 已被 {lease.holder} 租用",
            {
                "holder": lease.holder,
                "expire_at": lease.expire_at.isoformat() if lease.expire_at else None,
            },
        )
    return lease


def _expire_at(now, ttl: int):
    from datetime import timedelta
    return now + timedelta(seconds=ttl)


def _lease_dict(l: PowerResLease) -> dict:
    return {
        "lease_id": l.lease_id,
        "node_id": l.node_id,
        "power_dev": l.power_dev,
        "channel": l.channel,
        "holder": l.holder,
        "ttl_sec": l.ttl_sec,
        "expire_at": l.expire_at.isoformat() if l.expire_at else None,
        "state": l.state,
        "reason": l.reason,
        "created_at": l.created_at.isoformat() if l.created_at else None,
        "updated_at": l.updated_at.isoformat() if l.updated_at else None,
    }
