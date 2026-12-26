"""MCP Server：quamm-tres（32 个工具，streamable HTTP，单实例）。

鉴权由 McpAuthMiddleware 完成；工具内 require_auth() 取当前身份。
res_admin 仅管理员可用（运行时校验），普通 token 调用返回 FORBIDDEN。
"""
from __future__ import annotations

import logging

from fastmcp import FastMCP

from app.config import settings
from app.runtime_config import get_runtime_value
from app.constants import AGENT_CONTRACT_VERSION, AGENT_REQUIRED_FIELDS, get_version
from app.db import SessionLocal
from app.domain import catalog, credentials, feedback, flash, leasing
from app.domain.catalog import DomainError
from app import db_source, screenshot
from app.models import Credential, Device, Lease, Notice, PatrolRun, Principal, QueueEntry
from app.security import AuthError, require_auth
from app.domain import build_servers as buildsvc, lease_serial
from app.mcp import device_queries
from app import sdk_build
from app.roadmap import list_roadmap
from app.utils import utcnow

mcp = FastMCP(
    "quamm-tres",
    instructions=(
        "测试设备资源分配中心。先 res_apply 拿租约和 adb_address，再 adb connect，"
        "用完 res_release。长任务到期前调 res_renew 续约。"
    ),
)

logger = logging.getLogger("quamm-tres.mcp")


def _err(e: DomainError) -> dict:
    """DomainError → MCP tool 错误 dict。resource_detached 透传稳定 code，不吞不重试。"""
    out = {"error": e.code, "message": e.message, **(e.detail or {})}
    # 1.2.0：与 HTTP body.error 对齐，显式带 code=resource_detached
    if e.code == "resource_detached":
        out["code"] = "resource_detached"
    return out


def _guard(fn, *args, **kwargs):
    """带身份调用领域函数（session + auth）。"""
    try:
        auth = require_auth()
        session = SessionLocal()
        try:
            # 中间件解析身份后已关闭其会话，credential/principal 处于游离态；
            # 合并到当前会话，否则对 agent_label 等字段的修改不会被提交。
            auth.credential = session.merge(auth.credential)
            auth.principal = session.merge(auth.principal)
            return fn(session, auth, *args, **kwargs)
        finally:
            session.close()
    except DomainError as e:
        return _err(e)
    except AuthError as e:
        return {"error": "AUTH", "message": e.message}


def _guard_ro(fn, *args, **kwargs):
    """只读调用领域函数（仅 session）。"""
    try:
        session = SessionLocal()
        try:
            return fn(session, *args, **kwargs)
        finally:
            session.close()
    except DomainError as e:
        return _err(e)


# ---------- 只读 / 目录 ----------

@mcp.tool()
def res_list_products(keyword: str | None = None, only_available: bool = False) -> list[dict]:
    """查看机型字典及各机型余量（总数/可用/占用）。"""
    return _guard_ro(catalog.list_products, keyword=keyword, only_available=only_available)


@mcp.tool()
def res_product_types(include_disabled: bool = False) -> list[dict]:
    """列机型/品类字典（含能力位、工程元数据与在池设备数）。

    能力位 has_screen/has_led 用于申请时按能力匹配；与设备实测 eng_config
    互为补充（实测优先）。
    """
    from app.models import ProductType

    session = SessionLocal()
    try:
        q = session.query(ProductType)
        if not include_disabled:
            q = q.filter(ProductType.enabled == True)  # noqa: E712
        rows = q.order_by(ProductType.type_code.asc()).all()
        out = []
        for pt in rows:
            counts = {"total": 0, "available": 0, "occupied": 0, "offline": 0, "pending": 0}
            for d in session.query(Device).filter(
                Device.model_class == pt.type_code, Device.status != "retired"
            ).all():
                counts["total"] += 1
                if d.status in counts:
                    counts[d.status] += 1
            from app import db_source as _dbs

            out.append(
                {
                    "type_code": pt.type_code,
                    "display_name": pt.display_name,
                    "has_screen": pt.has_screen,
                    "has_led": pt.has_led,
                    "serial_count": pt.serial_count,
                    "adb_port": pt.adb_port,
                    "enabled": pt.enabled,
                    "model_pattern": pt.model_pattern,
                    "defconfig": pt.defconfig,
                    "db_project_name": getattr(pt, "db_project_name", None),
                    "flash_method": catalog.normalize_flash_method(
                        getattr(pt, "flash_method", None)
                    ),
                    "feature_filter": _dbs.parse_feature_filter(
                        getattr(pt, "feature_filter", None)
                    )
                    or None,
                    "devices": counts,
                }
            )
        return out
    finally:
        session.close()


@mcp.tool()
def res_product_type_upsert(
    type_code: str,
    display_name: str,
    has_screen: bool = False,
    has_led: bool = False,
    adb_port: int = 5555,
    serial_count: int = 0,
    enabled: bool = True,
    model_pattern: str | None = None,
    defconfig: str | None = None,
    sdk_repo_cmd: str | None = None,
    build_cmd: str | None = None,
    image_path: str | None = None,
    db_project_name: str | None = None,
    flash_method: str | None = None,
    feature_filter: str | None = None,
    notes: str | None = None,
    chip_model: str | None = None,
    float_abi: str | None = None,
    has_fpu: bool | None = None,
    build_server_id: str | None = None,
    new_type_code: str | None = None,
) -> dict:
    """新增或更新机型/品类（仅管理员）。

    已存在的 type_code 视为更新，不存在则新增。new_type_code 用于改主键：
    会级联迁移已有设备的 model_class、刷机任务与排队记录，再删旧行。
    flash_method: db|image|unsupported；feature_filter 为 JSON 数组或逗号分隔关键字；
    db_project_name 支持工程名/相对路径/URL/局域网地址（保存前归一化）。
    """
    from app.models import ProductType, FlashJob, QueueEntry

    auth = require_auth()
    if not auth.is_admin:
        return {"error": "FORBIDDEN", "message": "仅管理员可维护机型字典"}

    code = (type_code or "").strip()
    if not code:
        return {"error": "INVALID_ARGUMENT", "message": "type_code 不能为空"}
    if len(code) > 64:
        return {"error": "INVALID_ARGUMENT", "message": "type_code 过长（最多 64 字符）"}
    if not all(c.isalnum() or c in "_.-" for c in code):
        return {
            "error": "INVALID_ARGUMENT",
            "message": "type_code 只能包含字母、数字、下划线、点、连字符",
        }
    name = (display_name or "").strip()
    if not name:
        return {"error": "INVALID_ARGUMENT", "message": "display_name 不能为空"}

    session = SessionLocal()
    try:
        pt = session.get(ProductType, code)
        created = pt is None
        if created:
            # created_at 是 NOT NULL 且无服务端默认值，新增时必须显式给
            pt = ProductType(type_code=code, display_name=name, created_at=utcnow())
            session.add(pt)
        pt.display_name = name
        pt.has_screen = bool(has_screen)
        pt.has_led = bool(has_led)
        pt.adb_port = int(adb_port or 5555)
        pt.serial_count = int(serial_count or 0)
        pt.enabled = bool(enabled)
        for field, value in (
            ("model_pattern", model_pattern),
            ("defconfig", defconfig),
            ("sdk_repo_cmd", sdk_repo_cmd),
            ("build_cmd", build_cmd),
            ("image_path", image_path),
            ("notes", notes),
            ("chip_model", chip_model),
            ("float_abi", float_abi),
            ("build_server_id", build_server_id),
        ):
            if value is not None:
                setattr(pt, field, value)
        if db_project_name is not None:
            pt.db_project_name = catalog.normalize_db_project_name(db_project_name)
        if flash_method is not None:
            pt.flash_method = catalog.normalize_flash_method(flash_method)
        if feature_filter is not None:
            pt.feature_filter = catalog.normalize_feature_filter(feature_filter)
        if has_fpu is not None:
            pt.has_fpu = bool(has_fpu)
        session.flush()

        moved = {"devices": 0, "flash_jobs": 0, "queue_entries": 0}
        new_code = (new_type_code or "").strip()
        if new_code and new_code != code:
            if len(new_code) > 64 or not all(c.isalnum() or c in "_.-" for c in new_code):
                session.rollback()
                return {"error": "INVALID_ARGUMENT", "message": "new_type_code 不合法"}
            if session.get(ProductType, new_code) is not None:
                session.rollback()
                return {
                    "error": "CONFLICT",
                    "message": f"机型 {new_code} 已存在",
                }
            data = {c.name: getattr(pt, c.name) for c in ProductType.__table__.columns}
            data["type_code"] = new_code
            session.add(ProductType(**data))
            session.flush()
            moved["devices"] = (
                session.query(Device)
                .filter(Device.model_class == code)
                .update({"model_class": new_code}, synchronize_session=False)
            )
            moved["flash_jobs"] = (
                session.query(FlashJob)
                .filter(FlashJob.product_type == code)
                .update({"product_type": new_code}, synchronize_session=False)
            )
            moved["queue_entries"] = (
                session.query(QueueEntry)
                .filter(QueueEntry.target_type == "product", QueueEntry.target_code == code)
                .update({"target_code": new_code}, synchronize_session=False)
            )
            session.expunge(pt)
            session.delete(pt)
            code = new_code

        session.commit()
        row = session.get(ProductType, code)
        return {
            "ok": True,
            "type_code": code,
            "created": created,
            "renamed_from": type_code if new_code and new_code != (type_code or "").strip() else None,
            "migrated": moved,
            "effective": {
                "display_name": row.display_name if row else name,
                "has_screen": row.has_screen if row else bool(has_screen),
                "has_led": row.has_led if row else bool(has_led),
                "adb_port": row.adb_port if row else int(adb_port or 5555),
                "enabled": row.enabled if row else bool(enabled),
                "chip_model": getattr(row, "chip_model", None) if row else chip_model,
                "float_abi": getattr(row, "float_abi", None) if row else float_abi,
                "has_fpu": getattr(row, "has_fpu", None) if row else has_fpu,
            },
        }
    except Exception as exc:  # noqa: BLE001
        session.rollback()
        return {"error": "INTERNAL", "message": str(exc)[:200]}
    finally:
        session.close()


@mcp.tool()
def res_list_devices(
    model_class: str | None = None,
    status: str | None = None,
    limit: int = 100,
    claimable_only: bool = True,
    device_type: str = "all",
    include_force_claimable: bool = True,
) -> list[dict]:
    """列出普通设备和本人可见的虚拟设备，默认仅可申请。device_type 可选 all、physical、virtual。
    默认含可离线上电申请的实体设备，include_force_claimable=false 关闭。
    查看在租设备传 claimable_only=false。虚拟设备 model_class 为 debug，使用完整 device_id 申请。
    """
    return _guard(
        device_queries.list_devices, _serial_list_devices, device_type=device_type,
        include_force_claimable=include_force_claimable,
        model_class=model_class,
        status=status,
        limit=limit,
        claimable_only=claimable_only,
    )


@mcp.tool()
def res_config_audit() -> dict:
    """全池工程配置体检（只读）：覆盖率、机型-配置错配、重复登记、指纹分布。

    回答「池里现在哪些设备带的固件能自证配置」：
    - fingerprinted/legacy/unknown 三态与覆盖率（按全池、按在线两种口径）
    - duplicate_groups：同 IP 或同 config_sha256 的重复登记
    - mismatches：登记机型与实况矛盾、或实际 defconfig 与机型期望不符
    - by_defconfig / git_versions：同配置不同 sha、固件版本分布
    """
    from app.db import SessionLocal
    from app.domain import consistency

    session = SessionLocal()
    try:
        return consistency.audit_pool(session)
    finally:
        session.close()


@mcp.tool()
def res_list_positions() -> list[dict]:
    """查询所有已注册设备的位置清单（含 IP / ADB 地址 / 责任人 / 状态）。

    位置为描述性文本（工位/会议室/机架机位等），按位置排序；
    用于按物理位置找设备，或核对哪些设备尚未登记位置。
    """
    return _guard_ro(catalog.list_positions)


@mcp.tool()
def res_device_info(device_id: str) -> dict:
    """查询 dev_ 普通设备或当前身份按共享权限可见的 DBG- 虚拟设备，含通道、share_scope 和可申请状态。power_channels[].note 是用户备注，可供选择操作参考。"""
    return _guard(device_queries.device_info, _serial_device_info, device_id)


@mcp.tool()
def res_my_leases() -> list[dict]:
    """本人全部活跃租约，含 device_type、display_name、remaining_seconds、ADB、串口和电源通道。power_channels[].note 是用户备注，可供选择操作参考。"""
    return _guard(device_queries.my_leases)


# ---------- 申请 / 续约 / 释放 ----------

@mcp.tool()
def res_apply(
    agent_info: str,
    product_type: str | None = None,
    device_id: str | None = None,
    target: str | None = None,
    purpose: str | None = None,
    expected_minutes: int | None = None,
    priority: int = 0,
    require: dict | None = None,
    force_offline: bool = False,
) -> dict:
    """申请设备（两种方式二选一）。

    显式实体 device_id 可直接申请 force_claimable 离线设备，兼容 force_offline=True。
    不排队，获得租约后按 power_hint 调用 res_serial_action(action_key="power_on", slot=有效槽位)。

    - product_type="moto_ld"：按机型池申请，该机型任意 available 设备空闲即分配；
      全被占则进该机型的等待队列（同机型的人共用一个队列）。
    - device_id="xxx"：指定具体某台设备。使用 res_debug_resources 返回的空闲 DBG- ID 可复用配置并获取新租约（含按共享权限可见的他人设备）。
    - target="xxx"：旧单参数用法（device_id 或 type_code），保留兼容历史客户端。
    - agent_info（必填）：调用方 Agent 名称/版本，如 "WorkBuddy/1.2"；缺失会被拒绝。
    - require（v0.31，可选）：按能力自动挑设备，不必指定 device_id。支持键：
      screen/lcd/touch/wifi/ethernet（bool）、wifi_chip（如 "sv6256"）、
      hw_version_min（整数下限）。能力取设备实测的 /etc/config.gz 指纹，
      老固件无指纹时回退机型声明的 has_screen，未知不排除。

    返回 GRANTED 或 QUEUED。GRANTED 的 serial_channels 中查 capabilities.tools。
    如有 serial_channels[].recovery，ADB 不通时可按其步骤核对串口恢复条件。
    使用 source.slot、source.node_id 和 lease.lease_id 调用列出的工具，纯 TCP 通道无端侧控制。
    power_channels[].note 是用户备注，可供选择操作参考。
    """
    if not force_offline and (device_id or target or "").startswith("DBG-"):
        from app.domain import debug
        return _guard(debug.apply, device_id=device_id or target, purpose=purpose,
                      minutes=expected_minutes, agent_info=agent_info)
    return _guard(
        leasing.apply,
        force_offline=force_offline,
        target=target,
        product_type=product_type,
        device_id=device_id,
        purpose=purpose,
        expected_minutes=expected_minutes,
        priority=priority,
        agent_info=agent_info,
        require=require,
    )


@mcp.tool()
def res_debug_resources(node_id: str | None = None) -> dict:
    """先查 devices，优先 res_apply(device_id=...)。available_resources 才可新建，bound_resources 已绑定，禁止绕过绑定。devices 是当前身份按共享权限可见的空闲配置（默认 shared 对所有有效 token 开放），按 device_id 调用 res_apply 复用。无权或 private 设备不列出，跨账号借用仍可凭邀请码 res_debug_claim。"""
    from app.domain import debug
    return _guard(debug.catalog, node_id)


@mcp.tool()
def res_debug_apply(resource_ids: list[str], purpose: str = "", expected_minutes: int | None = None, labels: dict[str, str] | None = None, roles: dict[str, str] | None = None, force_tcp_resource_id: str | None = None, confirm: bool = False, share_scope: str | None = None, allowed_emails: list[str] | None = None, allowed_agent_labels: list[str] | None = None) -> dict:
    """优先 res_apply 复用设备。仅未绑定资源可组合创建，最多两个节点。本人完整匹配自动复用，部分匹配或 ACL 命中的共享设备须按提示 res_apply(device_id) 整组申请。可选共享设置：share_scope=shared（默认公共）/private（个人独享）/restricted（指定名单）；restricted 时用 allowed_emails 与 allowed_agent_labels。仅当 busy_reason=tcp_idle 且用户明确同意断开时，传入该串口的 force_tcp_resource_id 和 confirm=True。用 res_heartbeat、res_renew 和 res_release 统一管理。"""
    from app.domain import debug
    return _guard(debug.apply, resource_ids=resource_ids, purpose=purpose, minutes=expected_minutes, labels=labels, roles=roles, force_tcp_resource_id=force_tcp_resource_id, confirm=confirm, share_scope=share_scope, allowed_emails=allowed_emails, allowed_agent_labels=allowed_agent_labels)


@mcp.tool()
def res_debug_device_renew(device_id: str, extra_minutes: int = 4320) -> dict:
    """延长本人 DBG- 虚拟设备配置存续期，默认追加 72 小时，每次最多 10080 分钟。使用租约另调 res_renew。"""
    from app.domain import debug_device
    return _guard(debug_device.manage, device_id, "extend", extra_minutes)


@mcp.tool()
def res_debug_device_edit(device_id: str, name: str | None = None, purpose: str | None = None,
                          product: str | None = None, instructions: str | None = None,
                          labels: dict[str, str] | None = None, resource_ids: list[str] | None = None,
                          roles: dict[str, str] | None = None, confirm: bool = False,
                          share_scope: str | None = None, allowed_emails: list[str] | None = None,
                          allowed_agent_labels: list[str] | None = None) -> dict:
    """编辑本人虚拟设备名称、用途、产品、接线说明、共享设置及按 resource_id 指定的通道备注。share_scope 为 shared/private/restricted；restricted 时提交 allowed_emails 与 allowed_agent_labels。空闲时可提交完整 resource_ids 并 confirm=True 变更接线。"""
    from app.domain import debug_device
    fields = dict(name=name, purpose=purpose, product=product, instructions=instructions, labels=labels, roles=roles,
                  share_scope=share_scope, allowed_emails=allowed_emails, allowed_agent_labels=allowed_agent_labels)
    if resource_ids is not None:
        fields["resource_ids"] = resource_ids
        fields["confirm"] = confirm
    return _guard(debug_device.manage, device_id, "edit", **{k: v for k, v in fields.items() if v is not None})


@mcp.tool()
def res_debug_claim(device_id: str, claim_code: str, agent_info: str, expected_minutes: int | None = None) -> dict:
    """用 DeskSerialHub 或 Web 所有者提供的一次性认领码申请虚拟设备。跨账号借用仅授予本次租约，使用自己的配额。按返回间隔 res_heartbeat，结束 res_release。"""
    from app.domain import debug
    return _guard(debug.claim, device_id, claim_code, agent_info, expected_minutes)


@mcp.tool()
def res_debug_read(lease_id: str, slot: int, node_id: str | None = None) -> dict:
    """先 res_serial_open，再读取保护中的串口已缓存数据，返回 b64 与 bytes。"""
    return _guard(lease_serial.invoke, lease_id, slot, node_id, "debug_read")


@mcp.tool()
def res_debug_revoke(device_id: str, reason: str, confirm: bool = False) -> dict:
    """仅管理员。确认并记录原因后紧急回收临时设备。"""
    from app.domain import debug
    return _guard(debug.force_release,device_id,reason,confirm)


@mcp.tool()
def res_debug_accept(lease_id: str, code: str) -> dict:
    """使用 Web 的短时一次性交接码，接管同账号调试租约。"""
    from app.domain import debug
    if not code:
        return {"error": "BAD_PARAM", "message": "缺少交接码"}
    return _guard(debug.handoff, lease_id, code)


@mcp.tool()
def res_debug_power(lease_id: str, resource_id: str, action: str, confirm: bool = False,
                    hold_ms: int | None = None) -> dict:
    """按 power_channels[].resource_id 操作单路 PowerCom。power_query 查询，power_on/off/cycle 要 confirm=true。power_channels[].note 是用户备注，可供选择操作参考。"""
    from app.domain import debug
    return _guard(debug.power, lease_id, resource_id, action, confirm, hold_ms)


@mcp.tool()
def res_renew(lease_id: str, extra_minutes: int = 30) -> dict:
    """续约：延长租约到期时间，并刷新心跳时间（等价一次 res_heartbeat）。"""
    return _guard(leasing.renew, lease_id, extra_minutes=extra_minutes)


@mcp.tool()
def res_heartbeat(lease_id: str, agent_info: str | None = None) -> dict:
    """心跳（v0.18，强制）：确认设备仍在使用，同时刷新 TTL。

    应按 res_health 返回的 heartbeat_interval 周期调用；超时未心跳会被 worker 强制回收。
    只调 res_renew 也算心跳，但推荐按 interval 周期调用 res_heartbeat。
    agent_info 可带调用方身份（如 WorkBuddy/豆包，可带版本），回写到凭据。
    """
    result = _guard(leasing.heartbeat, lease_id, agent_info=agent_info)
    if isinstance(result, dict) and not result.get("error"):
        result["contract_version"] = AGENT_CONTRACT_VERSION
    return result


@mcp.tool()
def res_release(lease_id: str, reason: str | None = None) -> dict:
    """释放租约（幂等，重复释放返回 ok）。"""
    return _guard(leasing.release, lease_id, reason=reason)


# ---------- 排队 ----------

@mcp.tool()
def res_ticket(ticket_id: str) -> dict:
    """查询排队票据状态。QUEUED(pos)/OFFERED(自动 confirm)/GRANTED/CANCELLED。"""
    return _guard(leasing.ticket, ticket_id)


@mcp.tool()
def res_ticket_cancel(ticket_id: str) -> dict:
    """放弃排队。"""
    return _guard(leasing.ticket_cancel, ticket_id)


# ---------- 身份 / 健康 ----------

@mcp.tool()
def res_whoami() -> dict:
    """我是谁：邮箱、配额、已用几台、凭据有效期。"""
    auth = require_auth()
    session = SessionLocal()
    try:
        active = leasing.count_active_leases(session, auth.principal.id)
        return {
            "email": auth.email,
            "name": auth.principal.name,
            "is_admin": auth.is_admin,
            "quota": auth.principal.quota,
            "active_leases": active,
            "credential_expires_at": auth.credential.expires_at.isoformat() if auth.credential.expires_at else None,
            "credential_revoked": auth.credential.revoked,
        }
    finally:
        session.close()


@mcp.tool()
def res_health() -> dict:
    """服务健康：MCP 状态、版本、最近一轮巡检时间、数据新鲜度。"""
    from datetime import timedelta

    from app.constants import LeaseState
    from app.security import get_current_auth

    session = SessionLocal()
    try:
        last = session.query(PatrolRun).order_by(PatrolRun.ended_at.desc()).first()
        now = utcnow()
        fresh = None
        if last and last.ended_at:
            fresh = int((now - last.ended_at).total_seconds())
        interval = int(get_runtime_value(session, "heartbeat_interval_minutes"))
        grace = int(get_runtime_value(session, "heartbeat_miss_grace_minutes"))
        ttl = int(get_runtime_value(session, "lease_ttl_minutes"))
        next_by = None
        auth = get_current_auth()
        if auth is not None:
            active = (
                session.query(Lease)
                .filter(
                    Lease.principal_id == auth.principal.id,
                    Lease.state.in_(LeaseState.ACTIVE),
                    Lease.last_heartbeat_at.isnot(None),
                )
                .order_by(Lease.last_heartbeat_at.asc())
                .first()
            )
            if active and active.last_heartbeat_at is not None:
                next_by = (active.last_heartbeat_at + timedelta(minutes=interval)).isoformat()
        return {
            "status": "ok",
            "version": get_version(),
            "contract_version": AGENT_CONTRACT_VERSION,
            "required_fields": list(AGENT_REQUIRED_FIELDS),
            "heartbeat": {
                "tool": "res_heartbeat",
                "how_to": (
                    "每 interval_minutes 内调用一次 res_heartbeat(lease_id, agent_info)，"
                    "超时未心跳将被强制回收。"
                    "租约实际有效期取 min(TTL, interval+grace)，不心跳会被提前回收；"
                    "只是续期请用 res_renew（同样算一次心跳）"
                ),
                "required": bool(get_runtime_value(session, "heartbeat_required")),
                "interval_minutes": interval,
                "miss_grace_minutes": grace,
                "ttl_minutes": ttl,
                "effective_deadline_rule": (
                    "min(ttl_minutes, heartbeat_interval_minutes + heartbeat_miss_grace_minutes)"
                ),
                "next_heartbeat_by": next_by,
            },
            "device_lock_path": settings.device_lock_path,
            "last_patrol_at": last.ended_at.isoformat() if last and last.ended_at else None,
            "data_age_seconds": fresh,
        }
    finally:
        session.close()


@mcp.tool()
def res_roadmap(include_released: bool = False, include_pending: bool = True) -> dict:
    """查看路线图与后续逐步释放的能力（todo/backlog）。

    - 默认返回待发布/进行中项，并附带待拍板项；
    - include_released=true 时同时列出已发布能力；
    - include_pending=false 时隐藏待拍板项。
    每项含 id、标题、描述、状态（planned/in_progress/pending_decision/released）、类别与计划版本。
    """
    return list_roadmap(include_released=include_released, include_pending=include_pending)


@mcp.tool()
def res_feedback(category: str, content: str) -> dict:
    """提交对本系统的意见/建议，供管理员批判性吸收采纳。

    - category: bug（缺陷）/improvement（改进建议）/question（疑问）/praise（肯定）；
    - content: 具体描述，建议包含场景、期望行为与复现方式，不超过 4000 字；
    - 提交后管理员会在设置「反馈与建议」中评审（采纳/暂缓/驳回）。
    """
    return _guard(
        lambda s, auth: feedback.submit_feedback(
            s, credential=auth.credential, category=category, content=content
        )
    )


# ---------- 设备注册（B 域） ----------

@mcp.tool()
def res_device_probe(
    ip: str,
    port: int = 5555,
    hint_model: str | None = None,
    hint_position: str | None = None,
    agent_info: str | None = None,
    source: str | None = None,
    timeout: int | None = None,
) -> dict:
    """探测设备 IP 并出注册表（两段式第一步）。返回 form_id，30 分钟有效。

    agent_info：调用方 Agent 自报身份（如 WorkBuddy/豆包，可带版本），作为备注随表单暂存。
    source：仅用于开发/测试覆盖探测后端；生产传 mock 会被拒绝（须 allow_mock_probe）。
    真实设备请使用 real（或不传，默认 real）。
    """
    return _guard_ro(
        catalog.device_probe,
        ip,
        port=port,
        hint_model=hint_model,
        hint_position=hint_position,
        agent_info=agent_info,
        source=source,
        timeout=timeout,
    )


@mcp.tool()
def res_device_register(
    agent_info: str,
    form_id: str,
    position_code: str,
    owner: str,
    model_class: str | None = None,
    note: str | None = None,
    share_scope: str | None = None,
    allowed_emails: list[str] | None = None,
    allowed_agent_labels: list[str] | None = None,
    display_name: str | None = None,
) -> dict:
    """提交注册表（两段式第二步，agent_info 为必填）。位置编号与责任人缺失会拒绝。

    display_name（可选）：设备名称；不填则使用设备类型（机型字典）的可读展示名，
    类型展示名也不可用时回退为 type_code-position_code。建议填人类可读名称。

    可选共享设置：share_scope=shared（默认公共）/private（个人独享）/restricted（指定名单）；
    restricted 时用 allowed_emails（用户邮箱）与 allowed_agent_labels（Agent 名）给出允许名单。
    

    agent_info（必填）：调用方 Agent 名称/版本（如 WorkBuddy/1.2、豆包/1.0），写入审计并
    回写到当前凭据的 agent_label，便于在凭据页识别该用户使用的 Agent。
    """
    auth = require_auth()
    session = SessionLocal()
    try:
        # 合并游离凭据，保证 agent_label 回写能被提交。
        auth.credential = session.merge(auth.credential)
        result = catalog.device_register(
            session, form_id, position_code, owner,
            actor_email=auth.email, model_class=model_class, note=note, agent_info=agent_info,
            share_scope=share_scope, allowed_emails=allowed_emails,
            allowed_agent_labels=allowed_agent_labels, display_name=display_name,
        )
        # 用解析后的 agent_info（可能回退自 probe 暂存）回写凭据，避免显式入参为空时漏写。
        resolved_label = str(result.get("agent_info") or "").strip()[:128] or None
        if resolved_label and auth.credential.agent_label != resolved_label:
            auth.credential.agent_label = resolved_label
            session.commit()
        return result
    except DomainError as e:
        return _err(e)
    finally:
        session.close()


@mcp.tool()
def res_device_flash(form_id: str, duration_sec: int = 8) -> dict:
    """让设备亮起来（屏幕显示 4 位码 / LED 闪灯）。无屏无灯机型跳过。"""
    return _guard_ro(catalog.device_flash, form_id, duration_sec=duration_sec)


@mcp.tool()
def res_device_confirm(flash_id: str, code: str) -> dict:
    """回填点亮确认码。"""
    try:
        return catalog.device_confirm(flash_id, code)
    except DomainError as e:
        return _err(e)


@mcp.tool()
def res_device_update(
    device_id: str,
    changes: dict,
) -> dict:
    """编辑设备（管理员可改全部；注册者可改 display_name/owner/position_code/共享策略）。

    changes 为字段字典，常用键：share_scope（shared/private/restricted）、
    allowed_emails（邮箱数组）、allowed_agent_labels（Agent 名数组）、display_name、
    owner、position_code；管理员还可改 model_class/ip/adb_port/mac。
    锁定：locked=true/false（可配 locked_reason），锁定后不参与任何分配（管理员或注册者可操作）。
    非注册人且非管理员返回 FORBIDDEN。
    """
    auth = require_auth()
    session = SessionLocal()
    try:
        return catalog.device_update(
            session, device_id, actor_email=auth.email,
            is_admin=auth.is_admin, changes=changes,
        )
    except DomainError as e:
        return _err(e)
    finally:
        session.close()


@mcp.tool()
def res_device_unregister(device_id: str) -> dict:
    """注销设备（仅注册人或管理员）。有活动租约会被拒绝并标 pending_removal。"""
    auth = require_auth()
    session = SessionLocal()
    try:
        return catalog.device_unregister(session, device_id, actor_email=auth.email, is_admin=auth.is_admin)
    except DomainError as e:
        return _err(e)
    finally:
        session.close()


@mcp.tool()
def res_device_reprobe(device_id: str) -> dict:
    """重探一台已注册设备（v0.54.28：任意已登录用户可探测非 retired 设备）。"""
    auth = require_auth()
    session = SessionLocal()
    try:
        return catalog.device_probe_registered(
            session, device_id=device_id, actor_email=auth.email, is_admin=auth.is_admin,
        )
    except DomainError as e:
        return _err(e)
    finally:
        session.close()


# ---------- 固件（v0.14） ----------

@mcp.tool()
def res_firmware_versions(product_type: str, limit: int = 20) -> dict:
    """列出机型在 DB 服务器上的可用固件版本（按构建时间倒序）。

    经 normalize_project_spec 解析 db_project_name；按机型 feature_filter（AND）过滤。
    额外返回 features（特征词及命中目录数），供前端/Agent 配置过滤关键字。
    机型未配置 db_project_name -> PRODUCT_NO_DB_PROJECT；服务器不可达 -> SOURCE_UNAVAILABLE。
    """
    return _guard_ro(flash.list_versions, product_type=product_type, limit=limit)


@mcp.tool()
def res_flash(
    lease_id: str,
    version: str | None = None,
    preserve_data: bool = True,
    confirm_erase_data: bool = False,
    source: str | None = None,
    build_server_id: str | None = None,
    image_mode: str | None = None,
    script_ini: str | None = None,
    partition: str | None = None,
    file_path: str | None = None,
    image_name: str | None = None,
    image_sha256: str | None = None,
) -> dict:
    """异步刷机。source 缺省按机型 flash_method 自动路由；也可显式 db/local/build_server。

    - 仅 GRANTED 租约、仅租约持有人（或管理员）
    - preserve_data=True（默认）保留 data 分区；False 必须同时 confirm_erase_data=True
    - source=None（缺省）：flash_method=db→DB 升级；image→编译机镜像（build_server_id+image_path）；
      unsupported→FLASH_UNSUPPORTED
    - source=db：version 为空取最新（已按 feature_filter）；返回 mode=server_db
    - source=local：不启服务端线程，返回 WAITING_AGENT + command_argv，Agent 刷完调 res_flash_report
    - source=build_server：SSH 到已登记编译机执行 xosadb2update；缺工具 -> RUNNER_TOOL_MISSING
    - image_mode=script 需 script_ini；partition 需 partition+file_path
    - 同一租约已有 QUEUED/RUNNING/WAITING_AGENT 任务 -> FLASH_IN_PROGRESS
    """
    return _guard(
        flash.start_flash,
        lease_id,
        version=version,
        preserve_data=preserve_data,
        confirm_erase_data=confirm_erase_data,
        source=source,
        build_server_id=build_server_id,
        image_mode=image_mode,
        script_ini=script_ini,
        partition=partition,
        file_path=file_path,
        image_name=image_name,
        image_sha256=image_sha256,
    )


@mcp.tool()
def res_flash_status(job_id: str) -> dict:
    """查询刷机任务：QUEUED/RUNNING/WAITING_AGENT/SUCCEEDED/FAILED + 日志尾 + mode/executor/image。"""
    return _guard(flash.flash_status, job_id)


@mcp.tool()
def res_flash_report(
    job_id: str,
    status: str,
    progress: int | None = None,
    log_tail: str | None = None,
    error: str | None = None,
) -> dict:
    """Agent 上报 source=local 刷机进度（RUNNING/SUCCEEDED/FAILED）。

    仅租约持有人可报；重复终态幂等；已终态再报不同终态 -> JOB_ALREADY_FINISHED。
    """
    return _guard(
        flash.flash_report,
        job_id,
        status,
        progress=progress,
        log_tail=log_tail,
        error=error,
    )


@mcp.tool()
def res_firmware_status(device_id: str) -> dict:
    """查询设备固件版本是否满足机型要求（semver X.Y.Z 门禁与升级建议）。"""
    return _guard_ro(flash.firmware_status, device_id)


# ---------- DB 构建源（吸纳 dbxostest） ----------

def _call(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except DomainError as e:
        return _err(e)


def resolution_fields(resolved: dict) -> dict:
    """DB 工程解析结果字段：versions / upgrade 响应口径一致。"""
    return {
        "resolved_project_url": resolved["project_url"],
        "candidates": resolved["candidates"],
        "fallback_from": resolved.get("fallback_from"),
        "fallback_to": resolved.get("fallback_to"),
    }


def _resolve_addr(session, device_id: str | None, ip: str | None, port: int | None) -> tuple[str, int]:
    if device_id:
        dev = session.get(Device, device_id)
        if not dev:
            raise DomainError("DEVICE_NOT_FOUND", f"设备不存在：{device_id}")
        return dev.ip, (dev.adb_port or 5555)
    if not ip:
        raise DomainError("MISSING_TARGET", "需提供 device_id 或 ip")
    return ip, (port or 5555)


@mcp.tool()
def res_db_probe(source: str = "daily", project_path: str | None = None) -> dict:
    """探测 DB 目录是否可用并智能适配（source 用 daily/release 或完整 URL；project_path 可多级）。

    返回层级类型 group（源根）/project（含数字版本）/version（含包）、子目录、版本、包清单。
    """
    return _call(db_source.probe_directory, source, project_path)


@mcp.tool()
def res_db_versions(source: str = "daily", project_path: str = "",
                    version: int | None = None) -> dict:
    """发现工程可用 DB 版本：指定版本优先，其次 latest/，再 HTML 解析，二分兜底；并列出包。

    工程 URL 与 res_db_upgrade 共用 db_source.resolve_db_project / select_db_project，
    同一 (source, project_path) 解析出的 resolved_project_url 完全一致。
    """
    def run():
        resolved = db_source.resolve_db_project(None, source, project_path)
        db_source.select_db_project(
            resolved,
            source=source if not db_source.is_source_alias(source) else None,
        )
        fv = db_source.find_versions(resolved["project_url"], version)
        fv["packages"] = db_source.list_packages(fv["version_url"])
        fv.update(resolution_fields(resolved))
        return fv
    return _call(run)


@mcp.tool()
def res_db_device_version(device_id: str | None = None, ip: str | None = None,
                          port: int = 5555, project: str | None = None) -> dict:
    """读取设备当前 DB 版本，可按 device_id 或 ip:port 定位。

    优先 ``/.DB_*`` marker → ``version``（int）+ ``detail``/``all``，``source=db_marker``。
    无 marker 时兜底 ``/system/version``（再试 ``/etc/version``）：``version=null``，
    附 ``system_version``/``raw`` 及可选解析的 ``build_id``/``built_at``，
    ``source=system_version``；不猜 J 号、不伪造数字 version。
    全失败 ``source=none``，仍返回 ``ip``/``version``/``files`` 最小结构。
    """
    try:
        session = SessionLocal()
        try:
            addr, p = _resolve_addr(session, device_id, ip, port)
            return db_source.device_db_version(addr, p, project)
        finally:
            session.close()
    except DomainError as e:
        return _err(e)


@mcp.tool()
def res_db_prepare(source: str = "daily", project_path: str = "",
                   version: int | None = None) -> dict:
    """下载并解压指定 DB 版本，返回本地包路径与 qmimages/script.ini（下载即落盘，需有效凭据）。

    v0.28.3：下载前先按保留策略回收旧缓存（过期解压目录、每个 label 超份数的旧包），
    返回的路径仍可用，但会被后续回收按 db_source_keep_days 清掉，别当长期存储。
    """
    try:
        require_auth()
        norm = db_source.normalize_source(source, project_path)
        if not norm["project_url"]:
            raise DomainError("MISSING_PROJECT", "需提供 project_path")
        cleaned = db_source.prune_work_root()
        fv = db_source.find_versions(norm["project_url"], version)
        pkg = db_source.list_packages(fv["version_url"])[0]
        label = project_path.replace("/", "_") + f"_{fv['selected']}"
        dl = db_source.download_package(pkg["url"], label)
        ex = db_source.extract_and_find_ini(dl["package"])
        return {"version": fv["selected"], "strategy": fv["strategy"], **dl, **ex,
                "cache_pruned": cleaned}
    except DomainError as e:
        return _err(e)
    except AuthError as e:
        return {"error": "AUTH", "message": e.message}


def _safe_prune_for_upgrade() -> dict:
    """升级前回收 DB 缓存：best-effort，清理失败只降级告警，不阻塞真正升级。"""
    try:
        return db_source.prune_work_root()
    except Exception as e:  # 缓存清理非关键路径，任何异常都不应中断升级
        logger.warning("db upgrade cache prune failed: %s", e)
        return {"deleted_count": 0, "freed_bytes": 0, "warning": str(e)}


def _is_absolute_project_path(path: str) -> bool:
    """project_path 是否为显式绝对规格（http(s):// 或 UNC）。"""
    return db_source.is_absolute_project_spec(path)


def _project_leaf_name(spec: str | None) -> str:
    """从工程规格取叶名（basename），供 label / device_db_version 短名过滤。"""
    return db_source.project_leaf_name(spec)


def _lookup_device_db_project(session, device_id: str | None) -> tuple[str | None, str | None]:
    """读设备所属机型的 (db_project_name, type_code)；无则 (None, None)。"""
    if not device_id:
        return None, None
    from app.models import ProductType

    dev = session.get(Device, device_id)
    if not dev:
        return None, None
    pt = getattr(dev, "product_type", None)
    if pt is None and getattr(dev, "model_class", None):
        pt = session.get(ProductType, dev.model_class)
    raw = getattr(pt, "db_project_name", None) if pt is not None else None
    text = (raw or "").strip()
    return (text or None), (getattr(pt, "type_code", None) if pt is not None else None)


@mcp.tool()
def res_db_upgrade(device_id: str | None = None, ip: str | None = None, port: int = 5555,
                   source: str = "daily", project_path: str = "",
                   version: int | None = None,
                   update_args: str = "-f -a -e data") -> dict:
    """端到端 DB 升级：发现版本→下载 CURRENT*.gz→解压定位 script.ini→xosadb2update。

    需有效凭据；同步执行（数分钟），默认保留 data（-f -a -e data）。可指定 device_id 或 ip。
    v0.28.3：升级结束（无论成败）立即删掉本次下载的包与解压目录，不留在 var/db_source。

    工程解析优先级（与 res_db_versions 共用 db_source.resolve_db_project）：
    1) project_path 为绝对 http(s)/UNC → 显式覆盖；
    2) source 可识别且 project_path 非空 → normalize_source(source, project_path)；
    3) 有机型 db_project_name → normalize_project_spec(db_project_name)；
    4) 否则 normalize_source(source, project_path)；无 project_url → MISSING_PROJECT。
    主候选不可达时自动切到「机型配置 / 调用方 source」派生的另一个可达候选。

    URL 定位用解析出的 project_url；label 与 device_db_version 的 project 只用叶名。
    """
    try:
        require_auth()
        session = SessionLocal()
        try:
            addr, adb_port = _resolve_addr(session, device_id, ip, port)
            db_project_name, type_code = _lookup_device_db_project(session, device_id)
        finally:
            session.close()

        resolved = db_source.resolve_db_project(db_project_name, source, project_path)
        db_source.select_db_project(
            resolved,
            device_label=type_code or device_id,
            source=source if not db_source.is_source_alias(source) else None,
        )
        project_short = resolved["leaf"] or _project_leaf_name(resolved["project_url"])
        before = db_source.device_db_version(addr, adb_port, project_short or None)
        cleaned = _safe_prune_for_upgrade()
        try:
            fv = db_source.find_versions(resolved["project_url"], version)
        except DomainError as e:
            # 用户显式 source 派生出的工程目录找不到版本：如实报 source 未实现，
            # 不伪装成 versions 404 / NO_VERSION（201 nxf7e 反馈）。
            if (e.code in ("NO_VERSION", "VERSION_NOT_FOUND")
                    and resolved["origin"] == db_source.ORIGIN_SOURCE
                    and source and not db_source.is_source_alias(source)):
                raise DomainError(
                    "SOURCE_UNSUPPORTED",
                    f"该 source 升级未实现：source={source} 派生的工程目录 "
                    f"{resolved['project_url']} 下未发现可升级版本（请传工程目录或 project_path）",
                    resolution_fields(resolved),
                ) from e
            raise
        pkg = db_source.list_packages(fv["version_url"])[0]
        label = f"{project_short}_{fv['selected']}" if project_short else str(fv["selected"])
        dl = db_source.download_package(pkg["url"], label)
        ex = db_source.extract_and_find_ini(dl["package"])
        try:
            up = db_source.upgrade(addr, ex["script_ini"], update_args)
            after = db_source.device_db_version(addr, adb_port, project_short or None)
            return {"before": before, "target_version": fv["selected"], "package": dl["name"],
                    "upgrade": up, "after": after, "cache_pruned": cleaned,
                    **resolution_fields(resolved)}
        finally:
            # 刷完即清：包与解压目录都只服务一次升级，留着纯占空间
            discarded = db_source.discard_work(dl.get("package"), ex.get("extract_dir"))
            if discarded["removed"]:
                logger.info("db upgrade cleanup: %s", discarded)
    except DomainError as e:
        return _err(e)
    except AuthError as e:
        return {"error": "AUTH", "message": e.message}


# ---------- 设备截图（v0.23） ----------

@mcp.tool()
def res_screenshot(
    device_id: str | None = None,
    ip: str | None = None,
    port: int = 5555,
    quality: int = 60,
    rotate: int = 0,
) -> dict:
    """对指定设备截图并保存到服务器，返回文件路径与元数据。

    自动按浮点 ABI 选设备端二进制：hard=vxosdbg（带 VFP）/ soft=xosdbg（无 FPU），
    优先取机型配置的 float_abi/has_fpu，否则读 /proc/cpuinfo 的 Features，再兜底运行时探测。
    device_id（从库读 ip/port）或直接 ip/port 二选一；quality 1-100（默认 60），
    rotate 0/90/180/270（默认 0）。返回 file_name 可用 REST GET /api/screenshots/{file_name} 读取。
    需有效凭据（require_auth）；失败返回 {"error": code, "message": ...}。
    """
    def run(session, auth):
        return screenshot.capture_screenshot(
            device_id=device_id,
            ip=ip,
            port=port,
            quality=quality,
            rotate=rotate,
            session=session,
            created_by=(auth.credential.agent_label or auth.email),
        )

    return _guard(run)


# ---------- 管理 ----------

@mcp.tool()
def res_admin(
    action: str,
    lease_id: str | None = None,
    reason: str | None = None,
    device_id: str | None = None,
    email: str | None = None,
    role: str = "user",
    name: str | None = None,
    note: str | None = None,
    valid_days: int | None = None,
    credential_id: int | None = None,
    confirm: bool = False,
    send: bool = False,
) -> dict:
    """管理员工具（普通 token 不可用）。

    action 枚举：
    - force_release：强制回收租约（需 lease_id，reason 必填）
    - overview：设备池概览（total/available/suspect/occupied/offline/active_leases）
    - stats：汇总统计（设备/租约/队列/通知四组计数）
    - list_credentials：列出全部凭据（token 尾号/有效期/是否吊销）
    - invite：给指定邮箱发邀请函/凭据（email 必填；role=user/admin；send=true 直接 SMTP 发信，
      否则只生成返回 token；已有有效凭据时返回 needs_confirm，confirm=true 才补发）
    - revoke_credential：吊销凭据并级联强制回收其活跃租约（需 credential_id）
    - restore_credential：恢复已吊销凭据（需 credential_id）
    - delete_credential：硬删除凭据（需 credential_id；有租约引用则拒绝）
    - force_delete_credential：管理员强制删除（需 credential_id；级联回收并删除关联租约/排队数据）
    """
    auth = require_auth()
    if not auth.is_admin:
        return {"error": "FORBIDDEN", "message": "仅管理员可用"}

    session = SessionLocal()
    try:
        if action == "invite":
            if not email:
                return {"error": "MISSING_FIELD", "message": "invite 需要 email"}
            return credentials.issue_credential(
                session,
                email,
                role=role,
                name=name,
                note=note,
                valid_days=valid_days,
                actor_email=auth.email,
                confirm=confirm,
                send=send,
            )
        if action == "force_release":
            if not lease_id:
                return {"error": "MISSING_FIELD", "message": "force_release 需要 lease_id"}
            if str(lease_id).startswith("DL-"):
                from app.domain import debug
                return debug.force_lease(session, auth, lease_id, reason or "管理员强制回收")
            return leasing.force_release(session, auth, lease_id, reason or "管理员强制回收")
        if action == "revoke_credential":
            if credential_id is None:
                return {"error": "MISSING_FIELD", "message": "revoke_credential 需要 credential_id"}
            return credentials.revoke_credential(
                session, credential_id, actor=auth.email, reason=reason or "管理员吊销"
            )
        if action == "restore_credential":
            if credential_id is None:
                return {"error": "MISSING_FIELD", "message": "restore_credential 需要 credential_id"}
            return credentials.restore_credential(session, credential_id, actor=auth.email)
        if action == "delete_credential":
            if credential_id is None:
                return {"error": "MISSING_FIELD", "message": "delete_credential 需要 credential_id"}
            return credentials.delete_credential(session, credential_id, actor=auth.email)
        if action == "force_delete_credential":
            if credential_id is None:
                return {"error": "MISSING_FIELD", "message": "force_delete_credential 需要 credential_id"}
            return credentials.force_delete_credential(session, credential_id, actor=auth.email)
        if action == "overview":
            from app.constants import is_claimable

            total = session.query(Device).count()
            rows = session.query(Device).all()
            available = sum(
                1 for d in rows
                if is_claimable(d.status, d.health_level, settings.allow_apply_when_suspect)
            )
            suspect = sum(1 for d in rows if d.status == "available") - available
            occupied = session.query(Device).filter(Device.status == "occupied").count()
            offline = session.query(Device).filter(Device.status == "offline").count()
            active_leases = session.query(Lease).filter(Lease.state.in_(["GRANTED", "EXPIRING", "RESERVED"])).count()
            return {
                "total_devices": total,
                "available": available,
                "suspect": suspect,
                "occupied": occupied,
                "offline": offline,
                "active_leases": active_leases,
            }
        if action == "stats":
            from app.constants import QueueState, is_claimable

            rows = session.query(Device).all()
            available = sum(
                1 for d in rows
                if is_claimable(d.status, d.health_level, settings.allow_apply_when_suspect)
            )
            suspect = sum(1 for d in rows if d.status == "available") - available
            occupied = sum(1 for d in rows if d.status == "occupied")
            offline = sum(1 for d in rows if d.status == "offline")
            pending = sum(1 for d in rows if d.status == "pending")
            active_leases = session.query(Lease).filter(Lease.state.in_(["GRANTED", "EXPIRING", "RESERVED"])).count()
            expiring = session.query(Lease).filter(Lease.state == "EXPIRING").count()
            reserved = session.query(Lease).filter(Lease.state == "RESERVED").count()
            queued = session.query(QueueEntry).filter(QueueEntry.state == QueueState.QUEUED).count()
            offered = session.query(QueueEntry).filter(QueueEntry.state == QueueState.OFFERED).count()
            granted_q = session.query(QueueEntry).filter(QueueEntry.state == QueueState.GRANTED).count()
            notices = session.query(Notice).count()
            return {
                "devices": {
                    "total": len(rows),
                    "available": available,
                    "suspect": suspect,
                    "occupied": occupied,
                    "offline": offline,
                    "pending": pending,
                },
                "leases": {
                    "active": active_leases,
                    "expiring": expiring,
                    "reserved": reserved,
                },
                "queue": {
                    "queued": queued,
                    "offered": offered,
                    "granted": granted_q,
                },
                "notices": {"total": notices},
            }
        if action == "list_credentials":
            creds = session.query(Credential).order_by(Credential.id).all()
            return [
                {
                    "id": c.id,
                    "email": c.principal.email if c.principal else None,
                    "token_prefix": c.token_prefix,
                    "expires_at": c.expires_at.isoformat() if c.expires_at else None,
                    "revoked": c.revoked,
                    "agent_label": c.agent_label,
                }
                for c in creds
            ]
        return {"error": "UNKNOWN_ACTION", "message": f"未知 action: {action}"}
    except DomainError as e:
        return _err(e)
    finally:
        session.close()


@mcp.tool()
def res_build_servers(
    action: str,
    server_id: str | None = None,
    name: str | None = None,
    host: str | None = None,
    port: int | None = None,
    username: str | None = None,
    auth_mode: str | None = None,
    secret: str | None = None,
    work_root: str | None = None,
    subdir: str | None = None,
    include_all: bool = False,
) -> dict:
    """编译服务器自助管理（任何有效凭据；默认只看/只操作本账号自己的服务器）。

    密钥 Fernet 加密、只回显掩码，服务端集中执行、不下发明文。一账号一台。
    action: list / create / update / delete / probe
    - create：name/host/username 必填，auth_mode=password|key（key 留空 secret 自动生成 ed25519）
    - probe：逐步 tcp→auth→workdir→git→toolchain，决定当前账号的 sdk.build_upgrade 能力
    - list：默认严格按账号隔离；管理员排障可传 include_all=true 查看全部
    """
    auth = require_auth()
    principal_id = auth.principal.id
    is_admin = bool(auth.is_admin)
    session = SessionLocal()
    try:
        if action == "list":
            return {"items": buildsvc.list_build_servers(
                session, principal_id=principal_id, is_admin=is_admin,
                include_all=include_all)}
        if action == "create":
            return buildsvc.create_build_server(
                session, actor=auth.email, principal_id=principal_id,
                name=name or "", host=host or "", port=int(port or 22),
                username=username or "", auth_mode=auth_mode or "password",
                secret=secret or None, work_root=work_root or "tres-auto",
            )
        if action == "update":
            if not server_id:
                return {"error": "MISSING_FIELD", "message": "update 需要 server_id"}
            return buildsvc.update_build_server(
                session, actor=auth.email, principal_id=principal_id, is_admin=is_admin,
                server_id=server_id, name=name, host=host, port=port, username=username,
                auth_mode=auth_mode, secret=secret or None, work_root=work_root,
            )
        if action == "delete":
            if not server_id:
                return {"error": "MISSING_FIELD", "message": "delete 需要 server_id"}
            return buildsvc.delete_build_server(
                session, actor=auth.email, principal_id=principal_id,
                is_admin=is_admin, server_id=server_id,
            )
        if action == "probe":
            if not server_id:
                return {"error": "MISSING_FIELD", "message": "probe 需要 server_id"}
            return buildsvc.probe_build_server(
                session, principal_id=principal_id, is_admin=is_admin,
                server_id=server_id, subdir=subdir,
            )
        return {"error": "UNKNOWN_ACTION", "message": f"未知 action: {action}"}
    except DomainError as e:
        return _err(e)
    finally:
        session.close()


@mcp.tool()
def res_sdk_build_upgrade(
    type_code: str,
    ip_suffix: str | None = None,
    timeout: int = 1800,
) -> dict:
    """在编译机拉最新代码并编译（服务端 SSH 集中执行，agent 不接触密钥）。

    工作目录 ~/<work_root>/<机型>-<IP尾号>；当前账号需已配置自己的编译服务器且机型配置
    sdk_repo_cmd / build_cmd。返回各步 rc 与日志，success 表示编译通过。
    """
    try:
        auth = require_auth()
        session = SessionLocal()
        try:
            return sdk_build.run_sdk_build(
                session, principal_id=auth.principal.id, type_code=type_code,
                ip_suffix=ip_suffix, timeout=timeout,
            )
        finally:
            session.close()
    except DomainError as e:
        return _err(e)
    except AuthError as e:
        return {"error": "AUTH", "message": e.message}


def build_mcp_app():
    """返回挂载用的 MCP streamable HTTP ASGI 应用（带鉴权中间件）。"""
    from starlette.middleware import Middleware

    from app.mcp.middleware import McpAuthMiddleware

    return mcp.http_app(
        transport="streamable-http",
        path="/",
        stateless_http=True,
        middleware=[Middleware(McpAuthMiddleware)],
    )


# ---------------- v0.29 设备层串口 ----------------
from app.domain import serial as serial_svc


def _serial_actor(auth) -> str:
    label = getattr(getattr(auth, "credential", None), "agent_label", None)
    return f"{label} ({auth.email})" if label else auth.email


def _serial_list_devices(
    session,
    model_class=None,
    status=None,
    limit=100,
    claimable_only=True, include_force_claimable=True, auth=None,
):
    rows = catalog.list_devices(
        session, auth=auth, include_force_claimable=include_force_claimable,
        model_class=model_class,
        status=status,
        limit=limit,
        for_agent=True,
        claimable_only=claimable_only,
    )
    flags = serial_svc.serial_flags(session)
    for r in rows:
        r["serial"] = flags.get(
            r.get("device_id"), {"log": False, "power": False, "mode": False, "slots": 0}
        )
    # Phase 1：批量能力摘要（禁止逐设备 build_snapshot）
    try:
        from app.domain import capabilities as cap_svc

        if cap_svc.is_enabled(session) and rows:
            summaries = cap_svc.build_summaries(
                session, [r.get("device_id") for r in rows if r.get("device_id")]
            )
            for r in rows:
                s = summaries.get(r.get("device_id"))
                if s is not None:
                    r["capabilities_summary"] = s
    except Exception:  # noqa: BLE001 - 附加字段，不阻断列表
        pass
    return rows


def _serial_device_info(session, device_id):
    info = catalog.device_info(session, device_id, for_agent=True)
    try:
        info["serial"] = serial_svc.serial_summary(session, device_id)
    except DomainError:
        info["serial"] = {"available": False}
    # v0.42：ADB + TCP COM 成套（serial_channels 与设备捆绑）
    try:
        from app.domain import bundle as bundle_svc

        b = bundle_svc.device_bundle(session, device_id, read_only=True)
        info["serial_channels"] = b["channels"]["serial"]
        info["bundle"] = {
            "device_id": b["device_id"],
            "complete": b["complete"],
            "lease": b["lease"],
        }
    except Exception:  # noqa: BLE001 - 附加信息，不阻断 device_info
        info["serial_channels"] = []
    # Phase 1：统一能力目录（失败不阻断旧字段）
    try:
        from app.domain import capabilities as cap_svc

        if cap_svc.is_enabled(session):
            snap = cap_svc.build_snapshot(session, device_id)
            info["capabilities"] = snap
            info["capability_revision"] = snap["revision"]
    except Exception as exc:  # noqa: BLE001
        info["capabilities_error"] = {
            "error": type(exc).__name__,
            "message": str(exc)[:200],
        }
    return info


def _serial_action_impl(session, auth, device_id, action_key, lease_id=None,
                        confirm=False, hold_ms=None, wait_ms=None, slot=None):
    serial_svc.check_access(
        session, device_id,
        email=auth.email, is_admin=auth.is_admin,
        action_key=action_key, confirm=confirm,
    )
    return serial_svc.run_action(
        session, device_id, action_key,
        by=_serial_actor(auth), lease_id=lease_id, hold_ms=hold_ms, slot=slot,
        wait_ms=wait_ms if wait_ms is not None else serial_svc.DEFAULT_HOLD_WAIT_MS,
        confirm=confirm,
    )


def _serial_release_impl(session, auth, device_id, slot=None):
    serial_svc.check_access(session, device_id, email=auth.email, is_admin=auth.is_admin)
    return serial_svc.release_device_ports(
        session, device_id, actor=_serial_actor(auth), slot=slot
    )


def _serial_read_impl(session, auth, device_id, slot=None, seconds=3.0):
    serial_svc.check_access(session, device_id, email=auth.email, is_admin=auth.is_admin)
    return serial_svc.read_serial(
        session, device_id, slot=slot, seconds=seconds, by=_serial_actor(auth)
    )


def _serial_probe_impl(session, auth, device_id, slot=None):
    serial_svc.check_access(session, device_id, email=auth.email, is_admin=auth.is_admin)
    return serial_svc.probe_port(session, device_id, slot=slot, by=_serial_actor(auth))


def _serial_config_impl(session, auth, device_id, ports, replace=False):
    if not auth.is_admin:
        raise DomainError("FORBIDDEN", "串口配置只允许管理员")
    return serial_svc.upsert_ports(
        session, device_id, ports, actor=auth.email, replace=replace
    )


def _serial_recover_impl(session, auth, device_id, level="readonly", slot=None):
    from app.domain import serial_recover

    return serial_recover.recover(
        session, device_id=device_id, level=level, actor=_serial_actor(auth),
        email=auth.email, is_admin=auth.is_admin, slot=slot,
    )


def _serial_report_impl(session, auth, device_id, action_key, result, detail=None):    return serial_svc.report_result(
        session, device_id, action_key, result, by=_serial_actor(auth), detail=detail
    )


@mcp.tool()
def res_serial_caps(device_id: str) -> dict:
    """查一台设备的串口能力：端口、动作（含 hex 序列）、电源/模式状态、当前谁占着。"""
    return _guard_ro(serial_svc.caps, device_id)


@mcp.tool()
def res_recover(device_id: str, level: str = "readonly",
                slot: int | None = None) -> dict:
    """ADB 不通时用同设备的 TCP COM 恢复/排障（需租约或管理员）。

    level：
    - readonly：只读排障（id / 机型 / adbd 状态 / dmesg 尾部）
    - restart_adbd：重启 adbd，不动系统
    - reboot：整机重启（串口随重启断开属正常）

    内部走节点 serialhub MCP：takeover 写锁 → 写命令 → tail 哨兵回读 → 释放锁。
    返回 output/commands/channel，可据此判断是 serial 链路问题还是系统问题。
    """
    return _guard(_serial_recover_impl, device_id, level, slot)


@mcp.tool()
def res_qm10xd_recovery(lease_id: str, slot: int, node_id: str,
                        version: str | None = None) -> dict:
    """只读核对 QM10XD FrameX 串口恢复条件。version 为可选 Jenkins 构建号。
    从该品类登记的 Daily Build 目录返回候选包与校验值。多变体须明确选择。
    使用 qm10xd_uboot_ota_kit 验证并执行。此工具不会上下电或写入闪存。
    """
    from app.domain import qm10xd

    return _guard(qm10xd.recovery, lease_id, slot, node_id, version)


@mcp.tool()
def res_qm10xv_recovery(lease_id: str, slot: int, node_id: str,
                        version: str | None = None) -> dict:
    """只读预检 QM10XV study_lv 或 qm10xv_full。返回工具包及可选 Jenkins 构建候选。
    没有 SHA256SUMS 时必须独立提供可信摘要。宝威版已验证 RAM 变频。预检不会重启或刷写。
    """
    from app.domain import qm10xd

    return _guard(qm10xd.recovery, lease_id, slot, node_id, version, "qm10xv")


@mcp.tool()
def res_serial_recover_levels() -> list[dict]:
    """串口恢复支持的级别与将执行的命令（供 Agent 先展示再执行）。"""
    from app.domain import serial_recover

    return [
        {"key": k, "label": v["label"], "commands": v["commands"]}
        for k, v in serial_recover.LEVELS.items()
    ]


@mcp.tool()
def res_serial_action(
    device_id: str,
    action_key: str,
    lease_id: str | None = None,
    confirm: bool = False,
    hold_ms: int | None = None,
    wait_ms: int | None = None,
    slot: int | None = None,
) -> dict:
    """服务端执行一个已定义串口动作（power_on / power_off / power_cycle / mode_* / custom_*）。

    多路 PowerCom 必须指定 res_serial_caps 返回的 slot。需要持有该设备租约或管理员权限；mode_edl / power_off / power_cycle 要 confirm=true。
    power_cycle 若没单独定义，会按 power_off + 断电保持(默认1200ms) + power_on 组合执行。
    hold_ms 有效范围 500–30000（越界夹紧）；PowerResBinding.enabled=false 时拒绝电源动作。
    """
    return _guard(_serial_action_impl, device_id, action_key, lease_id, confirm, hold_ms, wait_ms, slot)


@mcp.tool()
def res_serial_read(device_id: str, slot: int | None = None, seconds: float = 3.0) -> dict:
    """短读串口（默认 log 口），返回这几秒收到的原始文本。"""
    return _guard(_serial_read_impl, device_id, slot, seconds)


@mcp.tool()
def res_serial_probe(device_id: str, slot: int | None = None) -> dict:
    """自检串口：能不能连上、有没有回包字节（配错波特率/端口时先跑这个）。"""
    return _guard(_serial_probe_impl, device_id, slot)


@mcp.tool()
def res_serial_config(device_id: str, ports: list[dict], replace: bool = False) -> dict:
    """配置设备串口与动作（仅管理员）。ports 结构见 docs §3。"""
    return _guard(_serial_config_impl, device_id, ports, replace)


@mcp.tool()
def res_serial_report(device_id: str, action_key: str, result: str,
                      detail: dict | None = None) -> dict:
    """skill 直连 TCP 执行后回填 TRES 状态与审计（要求已认证身份，且动作须已定义）。"""
    return _guard(_serial_report_impl, device_id, action_key, result, detail)


@mcp.tool()
def res_serial_log(device_id: str, since: int = 0, max_bytes: int = 8192,
                   keyword: str | None = None) -> dict:
    """读 tres-logs 侧 log 增量。tres-logs 的日志接口（规划 C4）尚未对齐，当前返回不可用。"""
    try:
        c = serial_svc.caps(SessionLocal(), device_id)
    except DomainError:
        c = {"log": {"available": False}}
    return {
        "device_id": device_id,
        "available": False,
        "reason": "tres-logs 的 log 接口（C4）尚未对齐，暂用 res_serial_read 短读",
        "log": c.get("log"),
    }


@mcp.tool()
def res_serial_release(device_id: str, slot: int | None = None) -> dict:
    """释放该设备占用的物理串口。

    一路串口挂多台设备（共享电源口）时，控制完必须放，否则下一台会 busy；
    Agent 异常中断后也用它兜底，不用等 ttl（默认 120s）。
    """
    return _guard(_serial_release_impl, device_id, slot)


@mcp.tool()
def res_serial_status(lease_id: str, slot: int, node_id: str | None = None) -> dict:
    """查询串口参数、占用数、busy_reason 和 force_allowed。仅 tcp_idle 允许确认后断开。"""
    return _guard(lease_serial.invoke, lease_id, slot, node_id, "status")


@mcp.tool()
def res_serial_targets(include_catalog: bool = False) -> dict:
    """按当前凭据列出可选直连工位与串口。owned 已持有。未绑定的 available 可先 res_debug_apply。本人空闲的多资源已绑定串口为 available，并带 device_id、recommended_action=res_apply 与同组 power_channels；须 res_apply(device_id, agent_info) 整组复用，禁止拆分。include_catalog 增加工位和不可用原因。扫码授权不列出多资源设备。"""
    return _guard(lease_serial.targets, include_catalog=include_catalog)


@mcp.tool()
def res_serial_stream(endpoint: str, resource_id: str | None = None) -> dict:
    """由下载程序申请本租约 TCP-COM 一次性二进制通道。票据仅供程序使用，不要打印或转发。"""
    return _guard(lease_serial.stream, endpoint, resource_id)


@mcp.tool()
def res_serial_open(lease_id: str, slot: int, node_id: str | None = None) -> dict:
    """打开已共享串口，租约结束时自动释放。"""
    return _guard(lease_serial.invoke, lease_id, slot, node_id, "open")


@mcp.tool()
def res_serial_close(lease_id: str, slot: int, force: bool = False, node_id: str | None = None) -> dict:
    """关闭本租约串口。仅当状态为 tcp_idle 且用户同意时传 force=True。"""
    return _guard(lease_serial.invoke, lease_id, slot, node_id, "close", force=force)


@mcp.tool()
def res_serial_reopen(lease_id: str, slot: int, force: bool = False, node_id: str | None = None) -> dict:
    """关闭后按端侧默认参数重开。仅当状态为 tcp_idle 且用户同意时传 force=True。"""
    return _guard(lease_serial.invoke, lease_id, slot, node_id, "reopen", force=force)


@mcp.tool()
def res_serial_get_params(lease_id: str, slot: int, node_id: str | None = None) -> dict:
    """读取端侧当前串口参数，关闭时 params 为 null。"""
    return _guard(lease_serial.invoke, lease_id, slot, node_id, "get_params")


@mcp.tool()
def res_serial_set_params(lease_id: str, slot: int, params: dict, node_id: str | None = None) -> dict:
    """临时设置端侧串口参数，例如 {"baud":921600}。可选 data_bits/stop_bits/parity/flow_control。设备侧由调用者另行设置。"""
    return _guard(lease_serial.invoke, lease_id, slot, node_id, "set_params", params=params)


@mcp.tool()
def res_serial_restore_params(lease_id: str, slot: int, node_id: str | None = None) -> dict:
    """恢复本租约打开串口时的本地参数，不修改板卡。"""
    return _guard(lease_serial.invoke, lease_id, slot, node_id, "restore_params")


@mcp.tool()
def res_serial_write(lease_id: str, slot: int, data: str, encoding: str = "text", node_id: str | None = None) -> dict:
    """写入 text（UTF-8）、hex 或 base64，单次至多 64 KiB，不自动追加换行。"""
    return _guard(lease_serial.invoke, lease_id, slot, node_id, "write", data=data, encoding=encoding)


@mcp.tool()
def res_serial_flush(lease_id: str, slot: int, tx: bool = True, rx: bool = False, node_id: str | None = None) -> dict:
    """等待 TX 排空。显式 rx=true 会丢弃接收缓冲数据。"""
    return _guard(lease_serial.invoke, lease_id, slot, node_id, "flush", tx=tx, rx=rx)


@mcp.tool()
def res_serial_modem_send(lease_id: str, slot: int, protocol: str, b64: str, name: str = "file.bin", timeout: float | None = None, node_id: str | None = None) -> dict:
    """按当前波特率向已准备接收的板卡发送 Base64 文件，返回 job_id。协议 xmodem/xmodem1k/ymodem/zmodem，至多 32 MiB。"""
    return _guard(lease_serial.invoke, lease_id, slot, node_id, "modem_send", protocol=protocol, b64=b64, name=name, timeout=timeout)


@mcp.tool()
def res_serial_modem_recv(lease_id: str, slot: int, protocol: str, name: str = "file.bin", timeout: float | None = None, node_id: str | None = None) -> dict:
    """按当前波特率接收板卡文件，不协商切速。使用返回的 job_id 查询或下载。"""
    return _guard(lease_serial.invoke, lease_id, slot, node_id, "modem_recv", protocol=protocol, name=name, timeout=timeout)


@mcp.tool()
def res_serial_modem_status(lease_id: str, slot: int, job_id: str, node_id: str | None = None) -> dict:
    """查询本租约该口最新 Modem 任务，完成后检查 ok 和 sha256。"""
    return _guard(lease_serial.invoke, lease_id, slot, node_id, "modem_status", job_id=job_id)


@mcp.tool()
def res_serial_modem_cancel(lease_id: str, slot: int, job_id: str, node_id: str | None = None) -> dict:
    """取消本租约的 Modem 任务，串口保持当前参数。"""
    return _guard(lease_serial.invoke, lease_id, slot, node_id, "modem_cancel", job_id=job_id)


@mcp.tool()
def res_serial_modem_download(lease_id: str, slot: int, job_id: str, offset: int = 0, limit: int = 49152, node_id: str | None = None) -> dict:
    """分块读取接收成功的文件。逐块解码 b64，按 next_offset 续取直到 eof，校验 sha256。"""
    return _guard(lease_serial.invoke, lease_id, slot, node_id, "modem_download", job_id=job_id, offset=offset, limit=limit)


@mcp.tool()
def res_serial_token(lease_id: str) -> dict:
    """拿本租约的日志机串口「派生票」（serialhub 1.1.0，受限票）。

    返回 `token`（rt_ 开头）、日志机 access（raw_tcp / mcp_url / slots）、有效期与可用工具范围。
    - 直连方式：raw TCP 连上收到 `login: ` 后发 `<token>` + 换行(LF)；或 MCP
      `Authorization: Bearer <token>` 调 `http://<日志机>:8787/mcp`。
    - 只读 + 本路串口读写；管理面工具（改波特率/开关口/标定/巡检/发工单）会被 serialhub 拒绝。
    - **每次调用都会重签，旧票立即作废**（只保留最新一张）；租约释放/超时回收后立即失效。
    - 主 token 永不下发；拿不到票说明日志机不可达，会返回 SERIAL_TOKEN_PENDING，稍后重试即可。
    """
    from app.domain import serial_token

    return _guard(serial_token.token_for_lease, lease_id)


# ---------------- WireLog 日志机域（见 WIRELOG-DESIGN.md）

from app.domain import wirelog as wl_svc


@mcp.tool()
def wl_list_nodes() -> list[dict]:
    """列出所有日志机（serialhub）：状态、IP、路数、最近心跳。"""
    return _guard_ro(wl_svc.list_nodes)


@mcp.tool()
def wl_node_info(node_id: str) -> dict:
    """日志机详情：能力、配置、各路串口绑定与 shell 就绪状态。"""
    return _guard_ro(wl_svc.get_node, node_id)


def _wl_enroll_impl(session, auth, adb_address=None, display_name=None,
                    model_class="esl2_hk"):
    if not auth.is_admin:
        raise DomainError("FORBIDDEN", "日志机发放只允许管理员")
    return wl_svc.enroll(session, adb_address=adb_address, operator=auth.email,
                         display_name=display_name, model_class=model_class)


@mcp.tool()
def wl_enroll(adb_address: str | None = None, display_name: str | None = None,
              model_class: str = "esl2_hk") -> dict:
    """发放节点 token（开放登记；adb_address 可选且已废弃，明文只回一次）。"""
    return _guard(_wl_enroll_impl, adb_address, display_name, model_class)


def _wl_config_impl(session, auth, node_id, config):
    if not auth.is_admin:
        raise DomainError("FORBIDDEN", "配置下发只允许管理员")
    return wl_svc.set_config(session, node_id, config, auth.email)


@mcp.tool()
def wl_set_config(node_id: str, config: dict) -> dict:
    """下发日志机配置（raw tcp、本地 token 轮换、端口参数等），仅管理员。"""
    return _guard(_wl_config_impl, node_id, config)


def _wl_bind_impl(session, auth, node_id, slot, device_id=None, confirm=False):
    if not auth.is_admin:
        raise DomainError("FORBIDDEN", "串口人工关联需要管理员")
    return wl_svc.bind_port(session, node_id, slot, device_id, auth.email, confirm=confirm)


@mcp.tool()
def wl_bind_port(node_id: str, slot: int,
                 device_id: str | None = None, confirm: bool = False) -> dict:
    """管理员绑定串口。改绑或身份冲突须核实接线并获人工确认后传 confirm=True。"""
    return _guard(_wl_bind_impl, node_id, slot, device_id, confirm)


@mcp.tool()
def wl_audit_tail(node_id: str | None = None, limit: int = 50) -> list[dict]:
    """查 WireLog 审计（注册/心跳/配置/授权/绑定）。"""
    return _guard_ro(wl_svc.audit_tail, node_id, limit)


def _wl_uart_register_impl(session, auth, node_id, slot, position_code=None,
                            owner=None):
    return wl_svc.uart_register(session, node_id, slot, auth.email,
                                position_code, owner)


@mcp.tool()
def wl_uart_register(node_id: str, slot: int,
                     position_code: str | None = None,
                     owner: str | None = None) -> dict:
    """经 WireLog 串口全量探测并注册/更新设备（MAC/SN 二选一）。"""
    return _guard(_wl_uart_register_impl, node_id, slot, position_code, owner)


def _wl_reconcile_impl(session, auth, node_id, slot, observed):
    return wl_svc.reconcile_identity(session, node_id, slot, observed,
                                     auth.email)


@mcp.tool()
def wl_reconcile_identity(node_id: str, slot: int, observed: dict) -> dict:
    """全量探测后按 MAC/SN 锚定，处理 IP 漂移与物理串口换位。"""
    return _guard(_wl_reconcile_impl, node_id, slot, observed)


@mcp.tool()
def wl_merge_mac_conflicts() -> dict:
    """同 MAC 多设备归并：按是否有活动租约决定删/留（仅管理员）。"""
    def _impl(session, auth):
        return wl_svc.merge_mac_conflicts(session, auth.email)
    return _guard(_impl)


def _diagnostic(operation, **kwargs):
    from app.domain.diagnostics import runtime, DiagError
    auth = require_auth()
    if not auth.is_admin or auth.qmflash_scope:
        return {"error": "FORBIDDEN"}
    try:
        return getattr(runtime, operation)(runtime.operator(auth.email), **kwargs)
    except PermissionError:
        return {"error": "FORBIDDEN"}
    except DiagError as exc:
        return {"error": exc.code}


@mcp.tool()
def diag_start(node_id: str, ports: list[str], reason: str, ticket_ref: str,
               mode: str = "snapshot", ttl: int | None = None) -> dict:
    """管理员申请已配对节点的只读快照或 trace。工单号不授予权限。"""
    return _diagnostic("start", node_id=node_id, ports=ports, reason=reason,
                       ticket_ref=ticket_ref, mode=mode, ttl=ttl)


@mcp.tool()
def diag_status(session_id: str) -> dict:
    """查看本人发起的诊断进度和脱敏快照。"""
    return _diagnostic("status", sid=session_id)


@mcp.tool()
def diag_events(session_id: str, after: int = 0, limit: int = 100) -> dict:
    """按序号获取脱敏状态事件。"""
    return _diagnostic("read", sid=session_id, after=after, limit=limit)


@mcp.tool()
def diag_stop(session_id: str) -> dict:
    """终止本人的诊断会话。"""
    return _diagnostic("stop", sid=session_id)


@mcp.tool()
def endpoint_check_update(node_id: str, status_only: bool = False) -> dict:
    """管理员指定单个 DeskSerialHub 节点在下一次心跳检查更新。status_only=True 仅读取进度。遵守端侧策略，不能强制安装。"""
    from app.domain.update_checks import checks
    auth = require_auth()
    if not auth.is_admin or auth.qmflash_scope:
        return {"error": "FORBIDDEN"}
    if status_only:
        return checks.status(node_id)
    with SessionLocal() as db:
        return checks.enqueue(db, node_id, auth.email)
