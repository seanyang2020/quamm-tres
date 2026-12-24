"""应用配置：全部参数集中在此，便于整体迁移到别的局域网 Ubuntu。

生产环境通过环境变量 / deploy/.env 覆盖；本地开发直接使用默认值。
"""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="RES_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # 数据库
    database_url: str = "sqlite:///./quamm_res.db"
    # 1.2.4：写事务超过该秒数打 WARNING（含 endpoint/调用栈）；仅观测
    db_write_warn_s: float = 5.0

    # 租约
    lease_ttl_minutes: int = 90          # 默认 TTL
    lease_grace_minutes: int = 10        # 宽限期
    lease_max_minutes: int = 1440        # 单次续约累计上限（24h）
    offer_window_seconds: int = 60       # 队首 offer 确认窗口
    holder_concurrency_limit: int = 2    # 单人并发占用上限
    lease_scan_seconds: int = 10         # 租约到期扫描周期
    # Web admin 自动短租 TTL（串口 shell / 串口动作 / ADB / 抓屏）
    web_admin_auto_lease_ttl_minutes: int = 30
    # 0.54.42：PowerRes 通道业务租约 TTL（秒）
    powerres_lease_ttl_sec: int = 300
    # 0.54.42b：PowerRes hub 上报心跳周期（秒）；超过 2×周期未 sync 视为通道离线
    powerres_sync_heartbeat_s: int = 30

    # 心跳（v0.18）：Agent 必须周期性确认仍在使用，超时未心跳由 worker 强制回收
    heartbeat_required: bool = True
    heartbeat_interval_minutes: int = 75     # 期望心跳间隔（兼容不支持小时内定时器的 Agent）
    heartbeat_miss_grace_minutes: int = 10   # 超过间隔后的宽限，仍未心跳即回收
    # 设备侧 RAMFS 文件锁路径（tmpfs，重启清空）；锁由 Agent 用主机时间生成并维护
    device_lock_path: str = "/tmp/quamm_tres.lock"

    # 凭据
    credential_valid_days: int = 90
    token_prefix: str = "rr_"

    # 巡检
    patrol_interval_minutes: int = 30
    # v0.28：pending（待检）设备专项探测间隔。用户口径：待检设备每 10 分钟探一次，
    # 尽快转正，别等到 30 分钟全量巡检；可在设置页在线调整。
    pending_patrol_interval_minutes: int = 10
    patrol_fail_threshold: int = 2       # 连续 N 轮失败判 offline
    probe_timeout_seconds: int = 5
    # 串口派生票（serialhub 1.1.0）下发/撤销时调日志机 MCP 的超时（秒）
    serial_token_mcp_timeout: int = 6
    # lease-serial 中心→端侧超时（秒）：status 短、open 中、modem 长、release 可重试
    lease_serial_timeout_status_s: int = 8
    lease_serial_timeout_default_s: int = 12
    lease_serial_timeout_open_s: int = 20
    lease_serial_timeout_modem_s: int = 90
    lease_serial_timeout_release_s: int = 12
    lease_serial_retry_max: int = 8
    # 探测后端：real=真实 Quamm XOS 设备（生产默认），adb connect + shell 读文件（无 getprop）；
    # mock=模拟设备 HTTP /probe，仅开发/测试；须同时 allow_mock_probe=True 才可经 device_probe 使用。
    # 决定"按 IP 探测"的全局默认；巡检则按每台 device.source 分流（见 probe.get_prober_for）。
    probe_backend: str = "real"          # real | mock
    # 生产必须为 False：禁止新探测/注册静默走 mock；开发测试显式置 True。
    allow_mock_probe: bool = False

    # 可用池口径：suspect（单轮失败、降级未掉线）默认不可被申请，
    # 避免 Agent 拿到一台连不上的设备；需要"降级仍可用"时置 True。
    allow_apply_when_suspect: bool = False

    # 设备网络（worker 网段发现用，一期预留）
    device_network: str = ""

    # 截图保留策略（v0.24，可在「设置-截图存储」在线修改，运行时 KV 覆盖此处默认）
    screenshot_max_per_device: int = 10       # 每台设备最多保留的最新截图条数
    screenshot_retention_days: int = 14       # 全局保留天数（超过即删）
    screenshot_total_max: int = 500           # 全局最多保留的截图总条数
    screenshot_cleanup_on_release: bool = True  # 换用户/释放时清空该设备截图
    # pending / 探测阶段端口敲门自动恢复（等价 adbscan -k -e <eventcode>）
    pending_auto_recover_enabled: bool = True   # knock 总开关（巡检/探测挂钩）
    pending_knock_eventcode: str = "2223"       # 默认端口敲门事件码（3–6 位数字）
    pending_knock_timeout: int = 10             # 单轮等待 adbd 起来的秒数（5–30，受总预算 45s 约束）
    knock_projects: list = []                   # knock 名单（type/project/any，settings KV JSON）

    # 固件下载 / 刷机（v0.14，复用现成工具，不重新实现）
    # 1.2.5 第三批：地址不再写在代码里。旧变量 RES_XOS_BASE_URL 继续支持，但无默认地址。
    xos_base_url: str = ""
    # DB 源配置（地址只能来自 RES_DB_SOURCES / RES_DB_SOURCES_FILE / RES_XOS_BASE_URL）
    db_sources: str = ""                              # RES_DB_SOURCES: alias=<地址>;alias=<地址>
    db_sources_file: str = "/etc/quamm-tres/db_sources.toml"
    db_resolve_cache_ttl_s: int = 60                  # 源配置缓存 TTL；环境变量变更须重启进程
    db_max_candidates: int = 5                        # 版本/包候选上限（非地址）
    db_http_timeout_s: float = 8.0                    # DB 目录 HTTP 超时（非地址）
    db_package_pattern: str = r"CURRENT.*\.(tar\.gz|tgz)$"  # 兼容 .tgz（非地址）
    # v0.28.3：默认取当前用户 ~/bin/dbxostest.py，换机器部署不用改代码（env 可覆盖）
    dbxostest_path: str = str(Path.home() / "bin" / "dbxostest.py")  # 下载 + 刷写编排器
    python_bin: str = "python3"
    flash_work_dir: str = "./var/flash"                  # 刷机根目录；单 job cwd 为 jobs/<job_id>/
    flash_log_dir: str = "./var/flash/logs"              # 每个 job 一份日志（不随 job 目录删除）
    flash_http_timeout: int = 8                          # 版本目录列表 HTTP 超时
    flash_timeout_seconds: int = 1800                    # 单次刷机子进程上限（5-15 分钟）
    # source=local：Agent 须在此时间内 res_flash_report，否则 job 标 FAILED
    flash_agent_timeout_seconds: int = 1800

    # 缓存回收（v0.28.3）：DB 源包/解压缓存与刷机缓存都必须回收，否则无限膨胀
    db_source_keep_days: int = 1          # var/db_source 下超过 N 天未改动即删
    db_source_keep_per_label: int = 1     # 每个 label 目录只保留最新 N 个包
    flash_cache_keep_days: int = 1        # var/flash/downloads 超过 N 天即删（遗留全局目录）
    flash_log_keep_days: int = 30         # var/flash/logs 与 test_report 保留天数
    # 兼容保留：v0.53.2 起刷机改为 per-job 工作目录，job 结束整目录删除，本开关不再参与刷机清理
    flash_cache_prune_after_job: bool = True
    # 异常退出残留的 jobs/<id>/：按 mtime 清理。6h >> flash_timeout_seconds(默认 1800s)，
    # 正常 job 会在 finally 删掉自己的目录；超期清理只兜底崩溃残留，不会误伤仍在跑的刷机。
    flash_job_keep_hours: int = 6
    # dbxostest 异常退出可能在 /tmp 留下 dbxos_* 目录；同样 6h 兜底（仅目录、仅有权限的）
    tmp_dbxos_keep_hours: int = 6
    cache_prune_interval_hours: int = 6   # worker 定时清理周期

    # 通知（一期只落库，不真正发信）
    smtp_host: str = ""
    smtp_port: int = 25
    smtp_user: str = ""
    smtp_password: str = ""
    mail_from: str = ""

    # 服务
    app_domain: str = "res.corp.com"
    web_port: int = 9100
    mcp_port: int = 8765

    # 管理员凭据（用于 res_admin 与 Web 管理；一期固定环境变量，未配则默认）
    admin_token: str = ""

    # 是否自动建表 / 是否加载 seed
    auto_create_tables: bool = True

    # Web 会话 cookie（HttpOnly，8 小时）签名密钥。
    # 1.2.7：代码内不再保留默认密钥（旧默认串等于公开密钥，可离线伪造 admin 会话）。
    # 解析顺序：env/配置文件 > <data_dir>/session_secret.key（首次启动自动生成，0600）
    session_secret: str = Field(
        default="",
        validation_alias=AliasChoices(
            "RES_SESSION_SECRET", "WEB_SESSION_SECRET", "SESSION_SECRET", "session_secret",
        ),
    )
    # 可显式指定密钥文件路径（多实例共享时用 env 统一更简单）
    session_secret_file: str = Field(
        default="",
        validation_alias=AliasChoices("RES_SESSION_SECRET_FILE", "session_secret_file"),
    )
    web_session_hours: int = 8
    # 发凭据邮件里 MCP 配置对外暴露的地址（无默认地址，由 RES_MCP_PUBLIC_URL 提供）
    mcp_public_url: str = ""

    # COMRes 无效资源清理（t942）：worker 定时 prune；默认 60s（60s 心跳节点约 3min 落 offline）
    comres_prune_enabled: bool = True
    comres_prune_interval_s: int = 60
    # online 心跳超时 → offline+stale：max(3*node_interval, floor)；无上报时 interval 兜底 60
    comres_heartbeat_interval_s: int = 60
    comres_stale_floor_s: int = 180
    # offline 连续超过此时长 → 端口移出池、节点 dormant
    comres_offline_dormant_s: int = 24 * 3600
    # enrolled 从未心跳超过此时长 → retired
    comres_enrolled_retire_s: int = 2 * 3600
    # t969 / 1.2.3：TRES→endpoint TCP 可达性探测（默认定时 60s；可关）
    comres_reach_enabled: bool = True
    comres_reach_interval_s: int = 60
    # t1203：连续探测失败（open_failed/no_response）达到该次数 → 自动解绑
    comres_probe_fail_unbind_streak: int = 3
    # 1.0.1：comres 自动占位陈旧回收 TTL（天）；env: COMRES_PLACEHOLDER_TTL_DAYS
    comres_placeholder_ttl_days: int = 7

    # 1.2.5：comres 写端点 anyio 线程池并发上限（与读隔离）
    comres_write_concurrency: int = Field(
        default=8,
        validation_alias=AliasChoices(
            "COMRES_WRITE_CONCURRENCY", "comres_write_concurrency",
        ),
    )
    # 1.2.5：apply 准入共享密钥（空=不校验）；裸名 COMRES_ENROLL_TOKEN 亦可
    comres_enroll_token: str = Field(
        default="",
        validation_alias=AliasChoices(
            "COMRES_ENROLL_TOKEN", "comres_enroll_token",
        ),
    )
    # 1.2.5：apply 默认不自动签发；显式 true 才即时签发（库内 Setting 优先）
    comres_apply_auto_approve: bool = Field(
        default=False,
        validation_alias=AliasChoices(
            "COMRES_APPLY_AUTO_APPROVE", "comres_apply_auto_approve",
        ),
    )
    # 1.2.5：每 peer IP 每日签发 token 上限
    comres_apply_daily_issue_limit: int = Field(
        default=20,
        validation_alias=AliasChoices(
            "COMRES_APPLY_DAILY_ISSUE_LIMIT", "comres_apply_daily_issue_limit",
        ),
    )
    # 1.2.5：可信反向代理 CIDR（逗号分隔）；空=不信任 X-Forwarded-For
    tres_trusted_proxies: str = Field(
        default="",
        validation_alias=AliasChoices(
            "TRES_TRUSTED_PROXIES", "tres_trusted_proxies",
        ),
    )

    # 客户端安装包分发（t976）：standalone / ELSB zip|exe|msi
    data_dir: str = "./var"                       # packages/ 子目录落此
    package_max_bytes: int = 200 * 1024 * 1024    # 单包上限，默认 200MB

    # v1.2.15：固件基线（XOS Daily 自动刷新）
    # 空则回退 db_source daily 根；地址只来自配置/环境，不写死。
    baseline_xos_daily_url: str = ""
    # RES_BASELINE_AUTO_REFRESH=0 关闭 worker 每日 04:10 刷新
    baseline_auto_refresh: bool = True


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
