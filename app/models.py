"""SQLAlchemy 2.0 ORM 模型（第一阶段 10 张表）。

关键约定（见 docs/04 G1）：
- device 用内部 device_id 做主键，MAC/SN/asset_tag 建唯一索引，position_code 仅建普通索引；
  同一物理位置允许放多台设备，不用 MAC 做主键。
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    event,
    inspect,
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    JSON,
    String,
    Text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.constants import (
    DeviceStatus,
    HealthLevel,
    LeaseState,
    NoticeStatus,
    NoticeType,
    ProbeSource,
    QueueState,
    RegisterChannel,
)
from app.db import Base


class ProductType(Base):
    """机型字典：预置、有限。"""

    __tablename__ = "product_type"

    type_code: Mapped[str] = mapped_column(String(64), primary_key=True)
    display_name: Mapped[str] = mapped_column(String(128), nullable=False)
    has_screen: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    has_led: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    serial_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    adb_port: Mapped[int] = mapped_column(Integer, default=5555, nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    model_pattern: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # v0.12：工程/编译元数据（可为空，四列齐全才算「完整」）。
    defconfig: Mapped[str | None] = mapped_column(String(255), nullable=True)
    sdk_repo_cmd: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    build_cmd: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    image_path: Mapped[str | None] = mapped_column(String(512), nullable=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 升级方式：db=DB 目录（xosadb2update）；image=编译机镜像；unsupported=不支持远程升级
    flash_method: Mapped[str] = mapped_column(
        String(16), default="db", server_default="db", nullable=False
    )
    # DB 版本特征关键字 JSON 数组（AND）：如 ["4M","release"]，过滤版本目录/包名
    feature_filter: Mapped[str | None] = mapped_column(Text, nullable=True)
    # v0.14：固件策略。db_project_name 可填工程名 / 相对路径 / 完整 URL / 局域网地址
    # （保存前经 db_source.normalize_project_spec 归一化）；
    # required_* 为最低可分配版本（0 = 不强制），对应 semver X.Y.Z。
    db_project_name: Mapped[str | None] = mapped_column(String(512), nullable=True)
    required_major: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    required_minor: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    required_patch: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    # v0.23：芯片/浮点能力（设备截图据此选 xosdbg=soft / vxosdbg=hard）。
    # 取值 hard/soft/auto；auto 表示由 /proc/cpuinfo 或运行时兜底推断。
    chip_model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    float_abi: Mapped[str | None] = mapped_column(
        String(16), default="auto", server_default="auto", nullable=True
    )
    has_fpu: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="0", nullable=False
    )
    # v0.25：编译服务器引用（SSH 凭据集中存在 build_server，机型只引用）
    build_server_id: Mapped[str | None] = mapped_column(
        String(32), ForeignKey("build_server.server_id"), nullable=True
    )
    # v1.2.10：固件类型识别（机型级默认）
    # os_kind: linux_xos | android | nuttx | rtthread | linux | unknown
    os_kind: Mapped[str] = mapped_column(
        String(16), default="unknown", server_default="unknown", nullable=False
    )
    # 该 family 的版本正则（抽取数字段做可比版本）；空则用内置默认
    version_pattern: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # JSON：按 family 的探测命令序列（可空，P1 串口分流再用）
    probe_profile: Mapped[str | None] = mapped_column(Text, nullable=True)
    # v1.2.11：固件品类（机型级默认 / 展示）
    fw_family_key: Mapped[str | None] = mapped_column(String(40), nullable=True)
    fw_family_label: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # JSON：编译侧配置摘要（defconfig_short / sha 等）
    build_config: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime())


class Device(Base):
    __tablename__ = "device"

    device_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    display_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    model_class: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("product_type.type_code"), nullable=True
    )
    # 身份锚点（唯一索引，可退役声明二期再做 identity_claim）
    mac: Mapped[str | None] = mapped_column(String(32), nullable=True)
    sn: Mapped[str | None] = mapped_column(String(128), nullable=True)
    asset_tag: Mapped[str | None] = mapped_column(String(128), nullable=True)
    position_code: Mapped[str | None] = mapped_column(String(64), nullable=True)

    owner: Mapped[str] = mapped_column(String(128), nullable=False)  # 维护责任人
    status: Mapped[str] = mapped_column(String(32), default=DeviceStatus.PENDING, nullable=False)
    health_level: Mapped[str] = mapped_column(String(8), default=HealthLevel.L0, nullable=False)
    registered_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    register_channel: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # v0.19：注册该设备的 Agent 名称（agent_info），设备页直接可见
    register_agent: Mapped[str | None] = mapped_column(String(128), nullable=True)

    # v0.26 设备共享范围与允许名单（名单为 JSON 字符串数组）
    share_scope: Mapped[str] = mapped_column(
        String(16), default="shared", server_default="shared", nullable=False
    )
    allowed_emails: Mapped[str | None] = mapped_column(Text, nullable=True)
    allowed_agent_labels: Mapped[str | None] = mapped_column(Text, nullable=True)

    # v0.27 手动锁定：锁定后不参与任何分配（人工闸门，与 health/status 无关）
    locked: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="0", nullable=False
    )
    locked_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    locked_reason: Mapped[str | None] = mapped_column(String(128), nullable=True)

    ip: Mapped[str | None] = mapped_column(String(64), nullable=True)
    adb_port: Mapped[int] = mapped_column(Integer, default=5555, nullable=False)
    android_version: Mapped[str | None] = mapped_column(String(32), nullable=True)
    build_fingerprint: Mapped[str | None] = mapped_column(String(256), nullable=True)
    # v0.14 / v1.2.10：归一化版本（由 version_pattern 从 os_version 抽取），不再当原始串用
    firmware_version: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # v1.2.10：固件类型识别（设备级实测；优先于机型默认）
    os_kind: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # probe | product_type | manual
    os_kind_source: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # 原始版本串（不加工，保真）；1.2.11 放宽长度以容纳长 DB_/display.id
    os_version: Mapped[str | None] = mapped_column(String(256), nullable=True)
    # Android API level（ro.build.version.sdk）
    os_sdk: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # v1.2.11：运行时 product / board 身份
    product_brand: Mapped[str | None] = mapped_column(String(64), nullable=True)
    product_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    product_device: Mapped[str | None] = mapped_column(String(128), nullable=True)
    product_model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    board_platform: Mapped[str | None] = mapped_column(String(64), nullable=True)
    board_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # JSON：编译侧配置摘要或 android build.type 等
    build_config: Mapped[str | None] = mapped_column(Text, nullable=True)
    fw_family_key: Mapped[str | None] = mapped_column(String(40), nullable=True)
    fw_family_label: Mapped[str | None] = mapped_column(String(128), nullable=True)
    fw_build_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    fw_build_key: Mapped[str | None] = mapped_column(String(40), nullable=True)
    fw_built_at: Mapped[str | None] = mapped_column(String(32), nullable=True)
    probe_confidence: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    # JSON 数组：每条判定依据 {rule, cmd, snippet, hit}
    probe_evidence: Mapped[str | None] = mapped_column(Text, nullable=True)

    # 真实 XOS 设备指纹 / 工程配置名 / 数据来源（mock=模拟 HTTP，real=真实 adb）
    project_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    board_dt: Mapped[str | None] = mapped_column(String(256), nullable=True)
    storage_type: Mapped[str | None] = mapped_column(String(16), nullable=True)
    has_wifi: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    # v0.31：工程配置高精度指纹（JSON 文本）：build-info + config.gz 关键项
    eng_config: Mapped[str | None] = mapped_column(Text, nullable=True)
    source: Mapped[str] = mapped_column(
        String(16), default=ProbeSource.REAL, server_default=ProbeSource.REAL, nullable=False
    )

    consecutive_failures: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(), nullable=True)
    last_probe_at: Mapped[datetime | None] = mapped_column(DateTime(), nullable=True)
    # v0.54.28：最近一次探测失败原因（成功清空）；供 Web/API 展示 unauthorized 等
    last_probe_error: Mapped[str | None] = mapped_column(String(512), nullable=True)
    retired_at: Mapped[datetime | None] = mapped_column(DateTime(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime())

    product_type: Mapped["ProductType | None"] = relationship()

    @property
    def adb_address(self) -> str | None:
        if not self.ip:
            return None
        return f"{self.ip}:{self.adb_port}"

    @property
    def simulated(self) -> bool:
        """只读派生：source=mock 的演示/测试设备；不落库。"""
        return self.source == ProbeSource.MOCK

    __table_args__ = (
        Index("uq_device_mac", "mac", unique=True),
        Index("uq_device_sn", "sn", unique=True),
        Index("uq_device_asset_tag", "asset_tag", unique=True),
        # 位置可重复：同一物理位置允许放置多台设备，仅作查询索引，不做唯一约束。
        Index("ix_device_position_code", "position_code"),
    )


class Principal(Base):
    """名单（roster）：人 / 服务账号。配额挂在人这一层。"""

    __tablename__ = "principal"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    email: Mapped[str] = mapped_column(String(256), unique=True, nullable=False)
    name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    employee_no: Mapped[str | None] = mapped_column(String(64), nullable=True)
    quota: Mapped[int] = mapped_column(Integer, default=2, nullable=False)
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="active", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime())

    credentials: Mapped[list["Credential"]] = relationship(back_populates="principal")


class Credential(Base):
    """凭据：rr_ 前缀 token，只存 SHA-256 哈希，90 天有效期。"""

    __tablename__ = "credential"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    principal_id: Mapped[int] = mapped_column(ForeignKey("principal.id"), nullable=False)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    token_prefix: Mapped[str] = mapped_column(String(16), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(), nullable=True)
    first_seen_at: Mapped[datetime | None] = mapped_column(DateTime(), nullable=True)
    agent_label: Mapped[str | None] = mapped_column(String(128), nullable=True)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(), nullable=True)
    # v0.11：凭据自带权限档位（admin/user）与备注，签发时确定，一人可有多条。
    role: Mapped[str] = mapped_column(String(16), default="user", server_default="user", nullable=False)
    note: Mapped[str | None] = mapped_column(String(256), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime())

    principal: Mapped["Principal"] = relationship(back_populates="credentials")

    @property
    def revoked(self) -> bool:
        return self.revoked_at is not None

    @property
    def active(self) -> bool:
        from app.utils import utcnow

        return not self.revoked and (self.expires_at is None or self.expires_at > utcnow())


class Lease(Base):
    __tablename__ = "lease"
    force_offline = mapped_column(Boolean, nullable=True)

    lease_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    device_id: Mapped[str] = mapped_column(ForeignKey("device.device_id"), nullable=False)
    principal_id: Mapped[int] = mapped_column(ForeignKey("principal.id"), nullable=False)
    credential_id: Mapped[int | None] = mapped_column(ForeignKey("credential.id"), nullable=True)
    purpose: Mapped[str | None] = mapped_column(String(256), nullable=True)
    ttl_minutes: Mapped[int] = mapped_column(Integer, nullable=False)
    state: Mapped[str] = mapped_column(String(16), default=LeaseState.GRANTED, nullable=False)
    granted_at: Mapped[datetime | None] = mapped_column(DateTime(), nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(), nullable=True)
    released_at: Mapped[datetime | None] = mapped_column(DateTime(), nullable=True)
    end_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    adb_address: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime())
    # v0.18：最近一次心跳时间，worker 据此判定 Agent 是否仍在使用
    last_heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(), nullable=True)
    # v0.30：租约级串口派生票（serialhub 1.1.0 方案④）。票值明文不落库，只存 label；
    # 释放/回收按 label 即时撤销，重取会重签覆盖旧摘要。
    serial_grant: Mapped[str | None] = mapped_column(String(16), nullable=True)  # none|pending|granted|failed
    serial_token_label: Mapped[str | None] = mapped_column(String(64), nullable=True)
    serial_grant_detail: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    serial_grant_at: Mapped[datetime | None] = mapped_column(DateTime(), nullable=True)
    # review P0-2：本租约触达过的串口控制节点；lifecycle 不再只靠 audit 反查
    serial_touched_nodes: Mapped[list | None] = mapped_column(JSON, nullable=True)
    # review P0-2：release/extend 未确认时的待重试状态（不含票明文）
    serial_lifecycle_pending: Mapped[dict | None] = mapped_column(JSON(none_as_null=True), nullable=True)
    # v1.1.0：租约来源（agent / web / web_admin）；旧行迁移默认 agent
    origin: Mapped[str] = mapped_column(
        String(16), default="agent", server_default="agent", nullable=False
    )

    device: Mapped["Device"] = relationship()
    principal: Mapped["Principal"] = relationship()
    credential: Mapped["Credential"] = relationship(foreign_keys=[credential_id])

    # 活跃租约每台设备至多一条（数据库层防并发超发）
    __table_args__ = (
        Index(
            "uq_lease_active_device",
            "device_id",
            unique=True,
            sqlite_where=state.in_(["GRANTED", "EXPIRING", "RESERVED"]),
            postgresql_where=state.in_(["GRANTED", "EXPIRING", "RESERVED"]),
        ),
    )


class QueueEntry(Base):
    __tablename__ = "queue_entry"

    entry_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    target_type: Mapped[str] = mapped_column(String(16), nullable=False)  # product / device
    target_code: Mapped[str] = mapped_column(String(64), nullable=False)
    principal_id: Mapped[int] = mapped_column(ForeignKey("principal.id"), nullable=False)
    credential_id: Mapped[int | None] = mapped_column(ForeignKey("credential.id"), nullable=True)
    purpose: Mapped[str | None] = mapped_column(String(256), nullable=True)
    priority: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    state: Mapped[str] = mapped_column(String(16), default=QueueState.QUEUED, nullable=False)
    joined_at: Mapped[datetime] = mapped_column(DateTime())
    offered_at: Mapped[datetime | None] = mapped_column(DateTime(), nullable=True)
    offer_expires_at: Mapped[datetime | None] = mapped_column(DateTime(), nullable=True)
    lease_id: Mapped[str | None] = mapped_column(String(32), nullable=True)  # offer 或 grant 关联的租约
    created_at: Mapped[datetime] = mapped_column(DateTime())

    principal: Mapped["Principal"] = relationship()

    __table_args__ = (
        Index("ix_queue_target", "target_type", "target_code", "state"),
    )


class AuditEvent(Base):
    __tablename__ = "audit_event"

    event_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    actor: Mapped[str] = mapped_column(String(256), nullable=False)  # email 或 'system'
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    device_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    lease_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    detail: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime())

    __table_args__ = (Index("ix_audit_device", "device_id"), Index("ix_audit_actor", "actor"))


class Notice(Base):
    __tablename__ = "notice"

    notice_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    device_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    title: Mapped[str] = mapped_column(String(256), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    severity: Mapped[str] = mapped_column(String(16), default="info", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime())

    receipts: Mapped[list["NoticeReceipt"]] = relationship(back_populates="notice")


class NoticeReceipt(Base):
    __tablename__ = "notice_receipt"

    receipt_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    notice_id: Mapped[str] = mapped_column(ForeignKey("notice.notice_id"), nullable=False)
    recipient: Mapped[str] = mapped_column(String(256), nullable=False)  # email
    channel: Mapped[str] = mapped_column(String(32), default="web", nullable=False)
    status: Mapped[str] = mapped_column(String(16), default=NoticeStatus.PENDING, nullable=False)
    error: Mapped[str | None] = mapped_column(String(256), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime())
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(), nullable=True)

    notice: Mapped["Notice"] = relationship(back_populates="receipts")


class PatrolRun(Base):
    __tablename__ = "patrol_run"

    run_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    started_at: Mapped[datetime] = mapped_column(DateTime())
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(), nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    scanned_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    l3_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    suspect_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    offline_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    failures: Mapped[list | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime())
    mode: Mapped[str] = mapped_column(String(16), default="full", nullable=False)


class Contact(Base):
    """人员通讯录（v0.11）：email 主键，name / note 供凭据与租约展示。"""

    __tablename__ = "contacts"

    email: Mapped[str] = mapped_column(String(256), primary_key=True)
    name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    note: Mapped[str | None] = mapped_column(String(256), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime())


class FlashJob(Base):
    """固件刷机任务（v0.14 / v0.54）：异步执行，状态落库，进程重启可查历史。

    status: QUEUED / RUNNING / WAITING_AGENT / SUCCEEDED / FAILED
    executor: server（201+dbxostest）/ agent（本地）/ build_server（编译机 SSH）
    """

    __tablename__ = "flash_job"

    job_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    lease_id: Mapped[str] = mapped_column(String(32), nullable=False)
    device_id: Mapped[str] = mapped_column(String(32), nullable=False)
    product_type: Mapped[str | None] = mapped_column(String(64), nullable=True)
    version: Mapped[str | None] = mapped_column(String(32), nullable=True)
    preserve_data: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="QUEUED", nullable=False)
    log_path: Mapped[str | None] = mapped_column(String(512), nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime())
    started_at: Mapped[datetime | None] = mapped_column(DateTime(), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(), nullable=True)
    # v0.54：镜像来源 / Agent 上报
    executor: Mapped[str] = mapped_column(
        String(16), default="server", server_default="server", nullable=False
    )
    image_meta: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    runner_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    progress: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    reported_at: Mapped[datetime | None] = mapped_column(DateTime(), nullable=True)

    __table_args__ = (
        Index("ix_flash_job_lease", "lease_id", "status"),
        Index("ix_flash_job_device", "device_id"),
    )


class Setting(Base):
    """系统配置 KV 表（v0.11）：SMTP 等可在线修改的配置。"""

    __tablename__ = "settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime())


class AgentFeedback(Base):
    """汇总 MCP、DeskSerialHub 和网页反馈，沿用管理员评审流程。"""

    __tablename__ = "agent_feedback"

    feedback_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    credential_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("credential.id"), nullable=True, index=True
    )
    agent_label: Mapped[str | None] = mapped_column(String(128), nullable=True)
    category: Mapped[str] = mapped_column(String(32), nullable=False)  # bug/improvement/question/praise
    content: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="pending", nullable=False, index=True)
    admin_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime())
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(), nullable=True)


class FeedbackEvidence(Base):
    """反馈材料仅在管理员查看详情时读取。"""
    __tablename__ = "feedback_evidence"

    feedback_id: Mapped[str] = mapped_column(ForeignKey("agent_feedback.feedback_id", ondelete="CASCADE"), primary_key=True)
    logs: Mapped[str] = mapped_column(Text)
    images: Mapped[str] = mapped_column(Text)


class LoginAssist(Base):
    """登录请求兑换后，保留至临时会话过期以便手机撤销。"""
    __tablename__ = "login_assist"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    browser_hash: Mapped[str] = mapped_column(String(64), unique=True)
    scan_hash: Mapped[str] = mapped_column(String(64), unique=True)
    code: Mapped[str | None] = mapped_column(String(6), unique=True)
    check_number: Mapped[str] = mapped_column(String(3))
    client: Mapped[str] = mapped_column(String(64))
    address: Mapped[str] = mapped_column(String(64))
    state: Mapped[str] = mapped_column(String(16), default="waiting")
    credential_id: Mapped[int | None] = mapped_column(Integer, index=True)
    hours: Mapped[int] = mapped_column(Integer, default=1)
    expires_at: Mapped[datetime] = mapped_column(DateTime(), index=True)


class FeedbackTicket(Base):
    """仅允许提交一次反馈的短期凭证。"""
    __tablename__ = "feedback_ticket"

    digest: Mapped[str] = mapped_column(String(64), primary_key=True)
    node_id: Mapped[str] = mapped_column(String(32))
    expires_at: Mapped[datetime] = mapped_column(DateTime(), index=True)


class ScreenshotRecord(Base):
    """设备截图元数据（v0.24）：一行对应 app/var/screenshots 下的一个 jpg。

    全新表，由 init_db() 的 create_all 自动建；migrations._ensure_screenshot_table
    用 inspect 判表做幂等兜底（新表无需 ALTER，不涉及加列）。
    """

    __tablename__ = "screenshot_record"

    shot_id: Mapped[str] = mapped_column(String(32), primary_key=True)  # shot_+hex
    device_id: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    file_name: Mapped[str] = mapped_column(String(128), unique=True, nullable=False)
    bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    quality: Mapped[int] = mapped_column(Integer, nullable=False)
    rotate: Mapped[int] = mapped_column(Integer, nullable=False)
    float_abi: Mapped[str] = mapped_column(String(8), nullable=False)
    bin: Mapped[str] = mapped_column(String(16), nullable=False)
    created_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    captured_at: Mapped[datetime] = mapped_column(DateTime(), nullable=False, index=True)

class BuildServer(Base):
    """编译服务器（v0.25）：SSH 主机 + 加密凭据，供 SDK 拉代码/编译/升级。

    密钥（密码或私钥）经 app.secret_crypto  Fernet 加密后存 secret_encrypted，
    主密钥不在本库；接口只回显掩码，服务端经 remote_ssh 集中使用、不下发 agent。
    """

    __tablename__ = "build_server"

    server_id: Mapped[str] = mapped_column(String(32), primary_key=True)  # bs_+hex
    # v0.25：账号级归属（一账号一台，unique）；name 仅作展示标签，不再全局唯一
    principal_id: Mapped[int | None] = mapped_column(
        ForeignKey("principal.id"), unique=True, nullable=True
    )
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    host: Mapped[str] = mapped_column(String(128), nullable=False)
    port: Mapped[int] = mapped_column(Integer, default=22, server_default="22", nullable=False)
    username: Mapped[str] = mapped_column(String(64), nullable=False)
    auth_mode: Mapped[str] = mapped_column(
        String(8), default="password", server_default="password", nullable=False
    )  # password / key
    secret_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
    public_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    work_root: Mapped[str] = mapped_column(
        String(128), default="tres-auto", server_default="tres-auto", nullable=False
    )
    status: Mapped[str] = mapped_column(
        String(16), default="unknown", server_default="unknown", nullable=False
    )  # unknown / available / unavailable
    probe_detail: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    last_probe_at: Mapped[datetime | None] = mapped_column(DateTime(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime())
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(), nullable=True)


# ---------------- v0.29 设备层串口能力 ----------------
# 物理串口由 tres-logs 日志机器以 raw TCP 暴露；TRES 只存"设备↔端口↔动作"的定义与状态。
# 表结构见 docs：D:\work\aitools\private\Quamm-TRES-设备串口能力规划.md §3


class DeviceSerialPort(Base):
    """一台设备的一路串口（设备级配置，同机型不同接线各自配）。"""

    __tablename__ = "device_serial_port"
    wirelog_binding_id = mapped_column(Integer, nullable=True)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    device_id: Mapped[str] = mapped_column(
        String(32), ForeignKey("device.device_id"), nullable=False
    )
    slot: Mapped[int] = mapped_column(Integer, nullable=False)  # 第几路 1..N
    role: Mapped[str] = mapped_column(
        String(16), default="spare", server_default="spare", nullable=False
    )  # log | power | mode | spare
    label: Mapped[str | None] = mapped_column(String(64), nullable=True)
    transport: Mapped[str] = mapped_column(
        String(8), default="tcp", server_default="tcp", nullable=False
    )  # tcp（tres-logs）| local（COM/tty）
    endpoint: Mapped[str | None] = mapped_column(String(128), nullable=True)  # tcp://host:port
    port_name: Mapped[str | None] = mapped_column(String(64), nullable=True)  # COM11 / /dev/ttyUSB0
    channel: Mapped[str | None] = mapped_column(String(32), nullable=True)  # tres-logs 侧通道名
    baudrate: Mapped[int] = mapped_column(
        Integer, default=115200, server_default="115200", nullable=False
    )
    databits: Mapped[int] = mapped_column(Integer, default=8, server_default="8", nullable=False)
    stopbits: Mapped[int] = mapped_column(Integer, default=1, server_default="1", nullable=False)
    parity: Mapped[str] = mapped_column(String(1), default="N", server_default="N", nullable=False)
    encoding_default: Mapped[str] = mapped_column(
        String(8), default="hex", server_default="hex", nullable=False
    )
    # 健康度：配置会在现场失效（端口拔了 / tres-logs 重启 / endpoint 变了），
    # 记下来让 caps 能直接告诉 AI「有配置但当前不通」，而不是反复硬试。
    health_state: Mapped[str] = mapped_column(
        String(16), default="unknown", server_default="unknown", nullable=False
    )  # unknown | ok | fail | suspect
    health_fail_count: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    health_checked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    health_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    enabled: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default="1", nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(DateTime())

    __table_args__ = (
        Index("uq_serial_port_slot", "device_id", "slot", unique=True),
    )


class SerialAction(Base):
    """一个语义动作 = 有序多条命令（steps 为 JSON 数组）。"""

    __tablename__ = "serial_action"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    port_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("device_serial_port.id"), nullable=False
    )
    action_key: Mapped[str] = mapped_column(String(32), nullable=False)
    display_name: Mapped[str | None] = mapped_column(String(64), nullable=True)
    kind: Mapped[str] = mapped_column(
        String(16), default="custom", server_default="custom", nullable=False
    )  # power | mode | custom
    steps: Mapped[list | None] = mapped_column(JSON, nullable=True)
    inter_step_ms: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    enabled: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default="1", nullable=False
    )
    sort: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)

    __table_args__ = (
        Index("uq_serial_action_key", "port_id", "action_key", unique=True),
    )


class SerialState(Base):
    """设备串口最后状态（供能力声明与排障，不做乐观推断）。"""

    __tablename__ = "serial_state"

    device_id: Mapped[str] = mapped_column(
        String(32), ForeignKey("device.device_id"), primary_key=True
    )
    power_state: Mapped[str] = mapped_column(
        String(16), default="unknown", server_default="unknown", nullable=False
    )  # on | off | unknown
    mode_state: Mapped[str] = mapped_column(
        String(16), default="unknown", server_default="unknown", nullable=False
    )
    last_action: Mapped[str | None] = mapped_column(String(32), nullable=True)
    last_result: Mapped[str | None] = mapped_column(String(16), nullable=True)  # ok|fail|timeout|busy
    last_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    last_at: Mapped[datetime | None] = mapped_column(DateTime(), nullable=True)


class SerialLogCursor(Base):
    """log 通道读游标（同一 log 串口只能 tres-logs 独占采集，TRES 只记读到哪）。"""

    __tablename__ = "serial_log_cursor"

    device_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    port_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    last_offset: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    last_read_at: Mapped[datetime | None] = mapped_column(DateTime(), nullable=True)


# ============================================================
# WireLog 日志机域（见 WIRELOG-DESIGN.md，R-1..R-3）
# ============================================================

class WireLogNode(Base):
    """日志机（serialhub 载体），与被测 device 不同的一类资源。"""

    __tablename__ = "wl_node"

    node_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    display_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    model_class: Mapped[str | None] = mapped_column(String(32), nullable=True)
    node_token_hash: Mapped[str] = mapped_column(String(128), nullable=False)
    token_prefix: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # Fernet 密文：管理面节点详情可复制 node_token；与 wl_client_apply.token_cipher 同源
    token_cipher: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 反向验证 HMAC 对称密钥（ADR-6），经 adb 写入 uboot-env wl_hmac_key
    hmac_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    status: Mapped[str] = mapped_column(
        String(16), default="enrolled", server_default="enrolled", nullable=False
    )  # enrolled | online | stale | offline | dormant | retired
    ip: Mapped[str | None] = mapped_column(String(64), nullable=True)
    sw_version: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # P1（0.54.31）：客户端应用版本上报（deskserialhub），供版本策略判定。
    # app_channel=prod|beta；version_too_old 由 resolve_version_policy 落库（列表可筛选）。
    client_app_version: Mapped[str | None] = mapped_column(String(32), nullable=True)
    client_app_channel: Mapped[str | None] = mapped_column(String(16), nullable=True)
    client_app_build: Mapped[str | None] = mapped_column(String(64), nullable=True)
    version_too_old: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    caps_json: Mapped[list | None] = mapped_column(JSON, nullable=True)
    config_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    last_heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(), nullable=True)
    provisioned_at: Mapped[datetime | None] = mapped_column(DateTime(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime())


class WireLogEnrollment(Base):
    """一次 ADB 发放 token（写 uboot-env）的审计记录。"""

    __tablename__ = "wl_enrollment"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    node_id: Mapped[str] = mapped_column(
        String(32), ForeignKey("wl_node.node_id"), nullable=False
    )
    adb_address: Mapped[str | None] = mapped_column(String(64), nullable=True)
    operator: Mapped[str | None] = mapped_column(String(128), nullable=True)
    uboot_var: Mapped[str | None] = mapped_column(String(64), nullable=True)
    result: Mapped[str] = mapped_column(String(16), default="ok", nullable=False)
    detail: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime())


class WireLogClientApply(Base):
    """COMRes 客户端自助申请（deskserialhub）：默认自动批准，可人工审批/撤销。

    token_cipher 为 Fernet 密文，支持离线后幂等重取同一明文 token；库内不存明文。
    """

    __tablename__ = "wl_client_apply"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    client_id: Mapped[str] = mapped_column(String(64), nullable=False)
    display_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    model_class: Mapped[str | None] = mapped_column(String(32), nullable=True)
    client_version: Mapped[str | None] = mapped_column(String(64), nullable=True)
    source_ip: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # pending | approved | rejected | revoked
    status: Mapped[str] = mapped_column(
        String(16), default="pending", server_default="pending", nullable=False
    )
    request_count: Mapped[int] = mapped_column(
        Integer, default=1, server_default="1", nullable=False
    )
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(), nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(), nullable=False)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(), nullable=True)
    approved_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    rejected_at: Mapped[datetime | None] = mapped_column(DateTime(), nullable=True)
    reject_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    issued_node_id: Mapped[str | None] = mapped_column(
        String(32), ForeignKey("wl_node.node_id"), nullable=True
    )
    token_cipher: Mapped[str | None] = mapped_column(Text, nullable=True)
    token_prefix: Mapped[str | None] = mapped_column(String(16), nullable=True)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    # apply=客户端自助；enroll=管理端预置 token；空视为 apply
    source: Mapped[str | None] = mapped_column(String(16), nullable=True)

    __table_args__ = (
        Index("uq_wl_client_apply_client_id", "client_id", unique=True),
        Index("ix_wl_client_apply_status", "status"),
    )


class WireLogPortBinding(Base):
    """日志机某路串口与被测设备的绑定（含 shell 实测 MAC/IP 与就绪态）。"""

    __tablename__ = "wl_port_binding"
    manual_state = mapped_column(String(24), nullable=True)
    ownership_version = mapped_column(Integer, nullable=True)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    node_id: Mapped[str] = mapped_column(
        String(32), ForeignKey("wl_node.node_id"), nullable=False
    )
    slot: Mapped[int] = mapped_column(Integer, nullable=False)  # 第几路
    bound_device_id: Mapped[str | None] = mapped_column(
        String(32), ForeignKey("device.device_id"), nullable=True
    )
    # 自动绑定来源独立于占用 TTL；必须与当前资产 ID 一致才可迁移。
    auto_device_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    link_rejected_at: Mapped[datetime | None] = mapped_column(DateTime(), nullable=True)
    link_rejected_until: Mapped[datetime | None] = mapped_column(DateTime(), nullable=True)
    link_checked_at: Mapped[datetime | None] = mapped_column(DateTime(), nullable=True)
    shell_mac: Mapped[str | None] = mapped_column(String(32), nullable=True)
    shell_ip: Mapped[str | None] = mapped_column(String(64), nullable=True)
    shell_reachable: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="0", nullable=False
    )
    tty_name: Mapped[str | None] = mapped_column(String(64), nullable=True)
    baud: Mapped[int] = mapped_column(Integer, default=115200, nullable=False)
    health_state: Mapped[str] = mapped_column(
        String(16), default="unknown", server_default="unknown", nullable=False
    )
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime(), nullable=True)

    # v0.32：串口以 TCP COM 资源形式接入（PC 端 standalone 串口宿主 / WireLog）。
    # 客户端直连 endpoint，不经 MCP；这里只描述「资源在哪、叫什么、自检到什么」。
    endpoint: Mapped[str | None] = mapped_column(String(128), nullable=True)   # tcp://ip:port
    com_name: Mapped[str | None] = mapped_column(String(64), nullable=True)    # COM11 / ttyUSB0
    probe_json: Mapped[str | None] = mapped_column(Text, nullable=True)        # 宿主自检快照

    # COMRes（§2.7）：资源唯一键 node_id + ip + tcp_port；com_key = "{ip}:{tcp_port}"。
    # allocated_* 描述占用方续约；超时释放回资源池。旧 wirelog 行这些列可为 NULL。
    tcp_port: Mapped[int | None] = mapped_column(Integer, nullable=True)
    com_key: Mapped[str | None] = mapped_column(String(96), nullable=True)  # "{ip}:{tcp_port}"
    allocated_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    allocated_at: Mapped[datetime | None] = mapped_column(DateTime(), nullable=True)
    allocated_expire: Mapped[datetime | None] = mapped_column(DateTime(), nullable=True)

    # t969：TRES→endpoint TCP 可达性（与节点自报 health_state / shell_reachable 分口径）
    reach_ok: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    reach_error: Mapped[str | None] = mapped_column(String(64), nullable=True)
    reach_checked_at: Mapped[datetime | None] = mapped_column(DateTime(), nullable=True)

    # t1661：hub 可选上报链路态（ok/up/online）；缺省时判活退回 reach_ok/shell_reachable
    link_state: Mapped[str | None] = mapped_column(String(16), nullable=True)

    # t981：standalone 设备指纹（fp.v1 JSON；无上报时保留旧值）
    fingerprint_json: Mapped[str | None] = mapped_column(Text, nullable=True)

    # t1203：连续探测失败计数（open_failed/no_response 累计，probed 归零）；
    # 达到阈值且非真实租用 → 自动解绑（唯一串口例外保留）
    probe_fail_streak: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )

    # 1.2.0：节点本地 detach（资源级）；重启不丢；访问返回 resource_detached
    detached_by_node: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="0", nullable=False
    )
    detached_at: Mapped[datetime | None] = mapped_column(DateTime(), nullable=True)
    detached_reason: Mapped[str | None] = mapped_column(String(256), nullable=True)

    __table_args__ = (
        Index("uq_wl_port", "node_id", "slot", unique=True),
        # COMRes Q5：同 node 下 ip:tcp_port 唯一；不同 node 可共存。SQLite 允许多 NULL。
        Index("uq_wl_comres_key", "node_id", "com_key", unique=True),
        # t942：同 node 同串口名唯一（register 按 com upsert）。SQLite 允许多 NULL。
        Index("uq_wl_port_node_com", "node_id", "com_name", unique=True),
    )


class WireLogAudit(Base):
    """WireLog 操作审计。"""

    __tablename__ = "wl_audit"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    node_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    action: Mapped[str] = mapped_column(String(48), nullable=False)
    actor: Mapped[str | None] = mapped_column(String(128), nullable=True)
    result: Mapped[str | None] = mapped_column(String(16), nullable=True)
    detail: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime())


class WlPackage(Base):
    """Standalone（deskserialhub / ELSB）客户端安装包元数据。

    实体文件落在 ``<data_dir>/packages/<id>-<filename>``；删除为硬删（行+文件）。
    """

    __tablename__ = "wl_package"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    version: Mapped[str] = mapped_column(String(64), nullable=False)
    platform: Mapped[str] = mapped_column(String(32), nullable=False)  # Windows | Linux
    filename: Mapped[str] = mapped_column(String(256), nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    channel: Mapped[str] = mapped_column(
        String(16), default="prod", server_default="prod", nullable=False
    )  # prod | beta
    uploaded_by: Mapped[str] = mapped_column(String(256), nullable=False)
    uploaded_at: Mapped[datetime] = mapped_column(DateTime(), nullable=False)
    download_count: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )

    __table_args__ = (
        Index("uq_wl_package_name_ver_plat", "name", "version", "platform", unique=True),
        Index("ix_wl_package_channel_uploaded", "channel", "uploaded_at"),
    )


# ============================================================
# PowerRes 电源资源域（独立于 WireLogPortBinding / COMRes）
# ============================================================

class PowerResBinding(Base):
    """节点某电源设备某通道 → 被测设备 power 串口的绑定。

    唯一键 (node_id, power_dev, channel)。slot 对应 DeviceSerialPort.slot。
    device_id 指向被测设备（挂 power 角色端口的目标）。
    """

    __tablename__ = "power_res_binding"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    node_id: Mapped[str] = mapped_column(
        String(32), ForeignKey("wl_node.node_id"), nullable=False
    )
    device_id: Mapped[str] = mapped_column(
        String(32), ForeignKey("device.device_id"), nullable=False
    )
    slot: Mapped[int] = mapped_column(Integer, nullable=False)  # DeviceSerialPort.slot 1..16
    power_dev: Mapped[str] = mapped_column(String(64), nullable=False)
    channel: Mapped[int] = mapped_column(Integer, nullable=False)
    endpoint: Mapped[str] = mapped_column(String(128), nullable=False)  # tcp://host:port
    com: Mapped[str | None] = mapped_column(String(64), nullable=True)
    label: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # 1.2.73：管理员自由文本备注（空串存 NULL）；透出给申请到该资源的 Agent
    note: Mapped[str | None] = mapped_column(String(255), nullable=True)
    enabled: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default="1", nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(), nullable=False)

    __table_args__ = (
        Index("uq_power_res_binding", "node_id", "power_dev", "channel", unique=True),
        Index("ix_power_res_binding_device", "device_id"),
    )


class PowerResInventory(Base):
    """节点侧上报的可用电源资源缓存（未绑定也可见）。"""

    __tablename__ = "power_res_inventory"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    node_id: Mapped[str] = mapped_column(
        String(32), ForeignKey("wl_node.node_id"), nullable=False
    )
    power_dev: Mapped[str] = mapped_column(String(64), nullable=False)
    name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    com: Mapped[str | None] = mapped_column(String(64), nullable=True)
    channel: Mapped[int] = mapped_column(Integer, nullable=False)
    endpoint: Mapped[str | None] = mapped_column(String(128), nullable=True)
    state: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # PT5a：设备级补充信息（hub 上报或手工登记）
    location: Mapped[str | None] = mapped_column(String(64), nullable=True)
    driver: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # PT8-tres：hub 注册的重启间隔；NULL = 手工通道（非注册）
    restart_hold_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # 0.54.42：通道注册状态（hub 上报 register=false → False；老行视为注册）
    registered: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default="1", nullable=False
    )
    # 0.54.44：状态来源与状态时间（hub 上报；state_at 为 hub epoch 秒，前端换算相对时间）
    state_src: Mapped[str | None] = mapped_column(String(16), nullable=True)
    state_at: Mapped[int | None] = mapped_column(Integer, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(), nullable=False)

    # 1.2.22：hub 设备探测态（USB 掉线 → absent）；老 hub / 历史行 NULL=未知
    device_state: Mapped[str | None] = mapped_column(String(16), nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error: Mapped[str | None] = mapped_column(String(256), nullable=True)
    probe_at: Mapped[int | None] = mapped_column(Integer, nullable=True)  # hub epoch ms

    # 1.2.0：节点本地 detach（通道级）；重启不丢
    detached_by_node: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="0", nullable=False
    )
    detached_at: Mapped[datetime | None] = mapped_column(DateTime(), nullable=True)
    detached_reason: Mapped[str | None] = mapped_column(String(256), nullable=True)

    __table_args__ = (
        Index("uq_power_res_inventory", "node_id", "power_dev", "channel", unique=True),
    )


class PowerResLease(Base):
    """0.54.42：PowerRes 通道业务租约（分钟级，人/任务粒度；与帧互斥 hold_key 无关）。

    同一 (node_id, power_dev, channel) 同时只允许一条 state=active 行（应用层先查后插兜底）。
    """

    __tablename__ = "power_res_lease"

    lease_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    node_id: Mapped[str] = mapped_column(
        String(32), ForeignKey("wl_node.node_id"), nullable=False
    )
    power_dev: Mapped[str] = mapped_column(String(64), nullable=False)
    channel: Mapped[int] = mapped_column(Integer, nullable=False)
    holder: Mapped[str] = mapped_column(String(128), nullable=False)
    ttl_sec: Mapped[int] = mapped_column(Integer, nullable=False)
    expire_at: Mapped[datetime] = mapped_column(DateTime(), nullable=False)
    # active / released / expired；历史留痕
    state: Mapped[str] = mapped_column(
        String(16), default="active", server_default="active", nullable=False
    )
    created_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    reason: Mapped[str | None] = mapped_column(String(256), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(), nullable=False)

    __table_args__ = (
        Index("ix_power_res_lease_channel", "node_id", "power_dev", "channel", "state"),
        Index("ix_power_res_lease_expire", "expire_at"),
    )


class PowerResChangeLog(Base):
    """0.54.44：PowerRes 变更流水（增量游标 / rev 单一真源）。

    ``id`` 即全局单调 rev（SQLite AUTOINCREMENT 保证，禁止应用层 max+1）。
    full/delta sync 在同一事务内为每个「实际变更通道 / 删除」插入一行；
    ``/changes?since=<id>`` 即 ``WHERE id > since AND node_id=?``。
    """

    __tablename__ = "power_res_change_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    node_id: Mapped[str] = mapped_column(
        String(32), ForeignKey("wl_node.node_id"), nullable=False
    )
    power_dev: Mapped[str] = mapped_column(String(64), nullable=False)
    channel: Mapped[int] = mapped_column(Integer, nullable=False)
    op: Mapped[str] = mapped_column(String(16), nullable=False)  # upsert / remove
    payload_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(), nullable=False)

    __table_args__ = (
        Index("ix_power_res_change_log_node_id", "node_id", "id"),
    )


class PowerResNodeCap(Base):
    """0.54.44：节点（hub）增量能力声明记录。

    hub 0.4.68+ 首次 full sync 时带能力位（payload ``incremental`` / ``mode``），
    TRES 落库记录，供能力探测与灰度判断；老 hub 不写、保持缺省 False。

    1.2.21：可选落库 hub power 段上报的 sync 节拍（sync_mode /
    full_reconcile_sec / sync_heartbeat_s），供 channel_health 软硬阈值使用。
    """

    __tablename__ = "power_res_node_cap"

    node_id: Mapped[str] = mapped_column(
        String(32), ForeignKey("wl_node.node_id"), primary_key=True
    )
    incremental_declared: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="0", nullable=False
    )
    # 客户端上报顺序，独立于 TRES change_log.id。
    sync_epoch: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    sync_revision: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    sync_mode: Mapped[str | None] = mapped_column(String(16), nullable=True)
    full_reconcile_sec: Mapped[int | None] = mapped_column(Integer, nullable=True)
    sync_heartbeat_s: Mapped[int | None] = mapped_column(Integer, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(), nullable=False)


class ComresDeviceTombstone(Base):
    """v0.54.36：COMRes 自动占位设备「忽略名单」（tombstone）。

    用户在设备中心手动移除 comres- 前缀的自动占位设备时写入；
    心跳自动建档/复活在命中 tombstone 时直接跳过，避免"移除→复活"死循环。
    match_key 唯一：``mac:<归一化mac>`` / ``sn:<sn>``（kind=device）或
    ``port:<node_id>:<usb_serial 或 com_name>``（kind=port，0.54.40）；
    重复移除只更新 updated_at。
    """

    __tablename__ = "comres_device_tombstone"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    match_key: Mapped[str] = mapped_column(String(256), nullable=False)
    kind: Mapped[str] = mapped_column(
        String(16), default="device", server_default="device", nullable=False
    )
    device_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    display_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    node_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    com_name: Mapped[str | None] = mapped_column(String(64), nullable=True)
    usb_serial: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(), nullable=False)

    __table_args__ = (
        Index("uq_comres_tombstone_key", "match_key", unique=True),
    )


class FirmwareBaseline(Base):
    """v1.2.15：固件基线（XOS Daily 自动 / Android·NUTTX 人工标注）。

    scope=xos_project → scope_key 为 Daily 项目名；
    scope=product_type → scope_key 为 ProductType.type_code。
    """

    __tablename__ = "firmware_baseline"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    scope: Mapped[str] = mapped_column(String(32), nullable=False)
    scope_key: Mapped[str] = mapped_column(String(128), nullable=False)
    baseline_tag: Mapped[str] = mapped_column(String(128), nullable=False)
    baseline_seq: Mapped[int | None] = mapped_column(Integer, nullable=True)
    baseline_built_at: Mapped[str | None] = mapped_column(String(64), nullable=True)
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    source_url: Mapped[str | None] = mapped_column(String(512), nullable=True)
    enabled: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default="1", nullable=False
    )
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(), nullable=False)
    updated_by: Mapped[str | None] = mapped_column(String(128), nullable=True)

    __table_args__ = (
        Index("uq_firmware_baseline_scope_key", "scope", "scope_key", unique=True),
    )


class EndpointUpdateWindow(Base):
    """短时维护窗口。过期自行失效，不改变租约或节点授权。"""

    __tablename__ = "endpoint_update_window"
    node_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(), nullable=False)


class DeviceMacAlias(Base):
    """已确认的辅助网卡。主地址仍为 Device.mac。"""
    __tablename__ = "device_mac_alias"

    mac_key: Mapped[str] = mapped_column(String(12), primary_key=True)
    device_id: Mapped[str] = mapped_column(
        ForeignKey("device.device_id", ondelete="CASCADE"), nullable=False, index=True)
    iface: Mapped[str] = mapped_column(String(64), nullable=False)
    source: Mapped[str] = mapped_column(String(24), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(), nullable=False)


class PortIdentity(Base):
    """节点内的接线观测、人工确认和有期限的探测互斥。"""
    __tablename__ = "port_identity"
    node_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    com: Mapped[str] = mapped_column(String(128), primary_key=True)
    usb: Mapped[str | None] = mapped_column(String(256))
    observed: Mapped[str | None] = mapped_column(Text)
    correction: Mapped[str | None] = mapped_column(Text)
    device_id: Mapped[str | None] = mapped_column(String(64))
    reason: Mapped[str | None] = mapped_column(String(64))
    ticket: Mapped[str | None] = mapped_column(String(64))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime())


class DebugLease(Base):
    """A snapshot of the granted set, independent of future edits to a publication."""
    __tablename__ = "debug_lease"

    lease_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    device_id: Mapped[str] = mapped_column(String(32))
    principal_id: Mapped[int] = mapped_column(Integer, index=True)
    credential_id: Mapped[int] = mapped_column(Integer)
    origin: Mapped[str] = mapped_column(String(16))
    purpose: Mapped[str] = mapped_column(String(256))
    resources: Mapped[list] = mapped_column(JSON)
    state: Mapped[str] = mapped_column(String(16), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime())
    expires_at: Mapped[datetime] = mapped_column(DateTime())
    last_heartbeat_at: Mapped[datetime] = mapped_column(DateTime())
    handoff_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    handoff_until: Mapped[datetime | None] = mapped_column(DateTime(), nullable=True)


class DebugInvite(Base):
    """Private endpoint-created invitation. Removed with its temporary device."""
    __tablename__ = "debug_invite"

    device_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    lease_id: Mapped[str] = mapped_column(String(32), unique=True)
    node_id: Mapped[str] = mapped_column(String(32), index=True)
    name: Mapped[str] = mapped_column(String(80))
    recipient: Mapped[str | None] = mapped_column(String(256), nullable=True)
    extended: Mapped[bool] = mapped_column(Boolean, default=False)


class DebugDevice(Base):
    """A user's reusable configuration, independent of resource ownership."""
    __tablename__ = "debug_device"
    device_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    principal_id: Mapped[int] = mapped_column(Integer, index=True)
    lease_id: Mapped[str] = mapped_column(String(32), unique=True)
    node_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(), index=True)
    purpose: Mapped[str] = mapped_column(String(256))
    resources: Mapped[list] = mapped_column(JSON)
    # 1.2.76：与普通设备同一套共享范围与允许名单
    share_scope: Mapped[str] = mapped_column(
        String(16), default="shared", server_default="shared", nullable=False
    )
    allowed_emails: Mapped[str | None] = mapped_column(Text, nullable=True)
    allowed_agent_labels: Mapped[str | None] = mapped_column(Text, nullable=True)


class DebugResourceBinding(Base):
    """One physical channel per row. Only legacy overlaps can have contenders."""
    __tablename__ = "debug_resource_binding"
    resource_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    device_id: Mapped[str] = mapped_column(String(32), index=True)
    node_id: Mapped[str] = mapped_column(String(64), index=True)
    resource_kind: Mapped[str] = mapped_column(String(24))
    resource_identity: Mapped[dict] = mapped_column(JSON)
    conflicts: Mapped[list] = mapped_column(JSON, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime())
    updated_at: Mapped[datetime] = mapped_column(DateTime())


class RemovedPowerDevice(Base):
    """管理员清理失效插线板后，忽略旧配置的重复缺失上报。"""
    __tablename__ = "removed_power_device"
    node_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    power_dev: Mapped[str] = mapped_column(String(64), primary_key=True)
    removed_at: Mapped[datetime] = mapped_column(DateTime())


@event.listens_for(WireLogPortBinding, "before_update")
def _wiring_version(mapper, connection, binding):
    from app.serial_tcp import canonical_endpoint

    state = inspect(binding)
    endpoint = state.attrs.endpoint.history
    moved = endpoint.has_changes() and (
        not endpoint.deleted or canonical_endpoint(endpoint.deleted[0]) != canonical_endpoint(binding.endpoint)
    )
    if moved or any(state.attrs[k].history.has_changes() for k in (
            "bound_device_id", "manual_state", "detached_by_node", "com_name", "slot")):
        binding.ownership_version = (binding.ownership_version or 0) + 1
