# TRES + DeskSerialHub Review P0/P1 实施记录

任务：t1863。只做本地提交，未 push、未开 PR、未 merge、未改子模块指针、未部署、未连生产或真实串口。

## 工作副本

| 仓库 | 分支 | worktree | 基线 | 新提交 |
|---|---|---|---|---|
| TRES | `fix/review-p0p1-tres-20261224` | `/home/scm/github_gitee/quamm-res-worktrees/review-p0p1` | `037ecec0c7a8e689d1a2c90cb4f4395bb656c568` | `fcf2c0e`, `5aab082`, `a76ff19` |
| DeskSerialHub | `fix/review-p0p1-dsh-20261224` | `/home/scm/github_gitee/quamm-res/vendor/deskserialhub-worktrees/review-p0p1` | `24c89c37e1f1ec0e23ab40bda1473eff278cd1fb` | `068551c`, `47bdb18`, `8fcaf22` |

父仓原检出仍为 `main` @ `037ecec`，子模块指针记录仍为 `95040a0`，当前父仓子模块工作区仍为 `24c89c37`。未执行 `git submodule update` 于父仓。

## 各项结论

### P0-1 心跳默认值 60 vs 3600 — 完成

核实：运行时 `settings.comres_heartbeat_interval_s` 已是 60；`comres.HEARTBEAT_INTERVAL_S=3600` 会在 settings 缺属性时把 resolve 回退拉到小时级。`comres_prune` 的 getattr 默认也是 3600。`AUTO_ALLOCATED_TTL_S` 原先绑在 2×3600=7200，`tests/smoke_comres.py` 把 auto 占用 TTL≥7200 当作契约。

决定：心跳缺省与 stale/prune 回退对齐 60；**不**把 auto 占用窗口改成 120s，继续保留 7200，避免缩短仍按 3600 心跳的旧节点占用。已写入 `config_json.heartbeat_interval_s=3600` 的节点行为不变。

提交：TRES `fcf2c0e`

### P0-2 L-/DL- 释放确认与重试 — 完成

核实：Review 描述属实。DL- 的 debug 释放另有 `RELEASING` 重试；L- 走 `leasing._reclaim` + `lifecycle`，失败只 warning。

改动：L- 与 DL- 的 `release` 都要求 `released: true`。lifecycle 目标改为 audit ∪ `serial_touched_nodes` ∪ `serial_link.links` ∪ debug resources。失败写入 `lease.serial_lifecycle_pending`，worker 15s 重试，上限默认 8 次并退避，不阻塞回收。新增列可空，迁移默认兼容。

提交：TRES `fcf2c0e`

### P0-3 register 未带 caps 保留 serial_control — 完成

核实：旧逻辑在 `caps is None` 时删除 `serial_control`。文档原语义是“带 caps 的新注册替换清单”。API 层 payload 为 dict，可区分缺失与显式 null。

行为：缺失/`caps: null` 保留并 warning；`caps.serial_control: null` 清除；带 caps 且不含该键则按替换清单清除。已更新 `docs/lease-serial.md`。

提交：TRES `fcf2c0e`

### P1-1 错误码对称 + 按 op 超时 — 完成

端侧已知码映射为稳定 `DomainError.code`，附 `retryable`/`force_allowed`；未知但有 code 的保留原码。超时：status 8s、默认 12s、open 类 20s、modem 90s、release/extend 12s，可用 settings 覆盖。`SERIAL_UNREACHABLE` 附 `exc_class`。

提交：TRES `fcf2c0e`，DSH `068551c`（错误码清单）

### P1-2 派生票与释放失败可观测 — 完成

申请响应增加 `serial_token_state`：`ok|pending|failed|not_applicable`。签发异常不再只返回空，而标 `failed` 且申请仍成功。`my_leases` / MCP 投影带状态，不含票明文。`/api/health` 暴露 release 计数。revoke 失败改为 error 日志。`retry_pending` 同时重试 `failed`。

提交：TRES `fcf2c0e`

### P1-3 hub stream 与 lifecycle 失败指标 — 完成

`outbound` 失败写结构化 warning 和计数，字段 op/error_class/machine/com，不记 payload/ticket/secret。未接入 registrar 诊断会话：该子系统是 Windows 可选配对、且禁止 payload 类字段，hub 数据面是独立进程路径。中心 lifecycle 失败计入 health 计数并写 pending。

提交：DSH `068551c`，TRES `fcf2c0e`

## 修改文件

TRES:
- `app/api/router.py`
- `app/config.py`
- `app/domain/comres.py`
- `app/domain/comres_prune.py`
- `app/domain/debug.py`
- `app/domain/lease_serial.py`
- `app/domain/leasing.py`
- `app/domain/serial_token.py`
- `app/mcp/device_queries.py`
- `app/migrations.py`
- `app/models.py`
- `app/workers/main.py`
- `docs/lease-serial.md`
- `tests/test_comres_heartbeat.py`
- `tests/test_debug_resources.py`
- `tests/test_review_p0p1.py`

DeskSerialHub:
- `elsb/hub/stream.py`
- `elsb/core/lease_serial_codes.py`
- `tests/test_review_p0p1_dsh.py`

## 测试

基线（改前）：
- TRES `tests/test_comres_heartbeat.py tests/test_comres_prune.py tests/test_debug_resources.py tests/test_endpoint_contract.py`：78 passed
- DSH `tests/test_lease_serial.py tests/test_hub_stream.py`：33 passed

改后：
- TRES 全量 `tests/`，`DESKSERIALHUB_ROOT` 指向本任务 DSH worktree：1101 passed, 1 failed, 3 skipped。失败项 `tests/test_deploy_201.py::test_missing_wheel_installed_only_in_release` 在原 main 检出同样失败，与本次改动无关。
- TRES 默认路径（worktree 子模块锁定 `95040a0`）`test_endpoint_contract.py + test_comres_*.py + test_wirelog_*.py`：218 passed, 2 failed。失败为 `test_android_local_mac_rotation_per_wire`、`test_reshare_requires_registration_and_probe_ignores_disabled_links`，因锁定子模块缺少 24c89c37 的 registrar API。改用 `DESKSERIALHUB_ROOT` 后 220 passed。
- DSH 全量 `tests/`：1876 passed, 1 skipped
- DSH `tests/test_1236_register_*.py tests/test_registrar_collect_online.py tests/test_review_p0p1_dsh.py`：13 passed

未覆盖：真机串口、生产节点、Windows 打包。

## 有意偏离

- auto 占用 TTL 保持 7200，不随心跳缺省改为 120。
- hub stream 未接入 registrar diagnostics 会话。
- 未改父仓子模块指针，故默认路径契约测试需 `DESKSERIALHUB_ROOT` 才能对齐 Review 基线。

## 确认

未 push，未开 PR，未 merge 回 main，未改子模块指针提交，未部署或重启线上服务，未改 Redmine。未丢弃、还原、stash 或覆盖父仓/子模块中无关本地改动（含 `.AGENT_BRIDGE_*.md`、`vendor/deskserialhub-worktrees/` 其他目录）。

## Follow-up Review Verification & Fixes

任务：t1864。先独立核实只读 Review 的 High/Medium/Low 发现，再只修复 Confirmed 项。工作区仍为 t1863 的两个 worktree。

基线核对（与任务给定一致）：
- TRES：分支 `fix/review-p0p1-tres-20261224`，HEAD `18b2b14`，工作区干净
- DSH：分支 `fix/review-p0p1-dsh-20261224`，HEAD `8fcaf22`，仅有未暂存 `.AGENT_BRIDGE_EVIDENCE.md`（未提交）
- 主仓仍 `main` @ `037ecec`，子模块检出仍 `24c89c3`

### 1. [High] P0-2 耗尽记录导致重试饥饿 — Confirmed

核实：`retry_pending_lifecycle()` 在 `app/domain/lease_serial.py` 原 458-475 行查询 `Lease.serial_lifecycle_pending.isnot(None)` 且 `.limit(limit * 4)`（默认 80），无 `order_by`，耗尽判断只在 Python `if pending.get("exhausted"): continue`。耗尽后 pending 保持 `{"exhausted": True}`，不会清空。

复现：先写入 80 条 exhausted 记录，再写入 1 条到期未耗尽 release。`retry_pending_lifecycle(limit=20)` 返回 `done=0`，`_post` 未被调用，新记录 pending 仍在。SQLite 无 ORDER BY 时按插入顺序取到前 80 条 exhausted。

补充：同一查询还会把 `_clear_pending()` 写成的 JSON `'null'` 算进 `isnot(None)`（SQLAlchemy JSON `none_as_null=False`）。80 条已清空记录同样能饿死后续重试。修复时一并处理。

修复：SQL 层只取 JSON object 且未 exhausted 的行，按 `lease_id` 排序；`serial_lifecycle_pending` 改为 `JSON(none_as_null=True)`；迁移把存量 JSON null 收成 SQL NULL。Python 仍跳过 exhausted。

文件：`app/domain/lease_serial.py`、`app/models.py`、`app/migrations.py`、`docs/lease-serial.md`

测试：`tests/test_review_p0p1_followup.py::test_retry_not_starved_by_exhausted_pending`、`test_retry_not_starved_by_cleared_json_null_pending`（修复前失败，修复后通过）

### 2. [Medium] P0-2 attempts 跨 op 累加，且非 ACTIVE 仍重试 extend — Confirmed

核实：`_record_pending()` 原 391-401 行无条件 `attempts = prev.attempts + 1`，不比较 `prev.op`。复现：pending `op=extend, attempts=7` 后第一次 `release` 失败，得到 `attempts=8, exhausted=True`。

`retry_pending_lifecycle()` 原循环不读 `lease.state`。复现：`state=RELEASED` 且 pending `op=extend` 时，worker 向端侧发送 `extend`，`ttl_s≈1800`，成功后清空 pending。正常 `_reclaim` 在 release 成功时会清 pending，但 `lifecycle(release)` 在无目标节点时直接 return，extend pending 会留下来。因此后半段成立。

修复：`op` 变化时 `attempts=1`；租约不在 `LeaseState.ACTIVE` 时清除挂起 extend，不再向端侧发送。

文件：`app/domain/lease_serial.py`、`docs/lease-serial.md`

测试：`test_record_pending_resets_attempts_when_op_changes`、`test_lifecycle_release_does_not_inherit_extend_attempts`、`test_retry_clears_extend_when_lease_not_active`

### 3. [Medium] P1-1 httpx DNS/TLS 被归为 connect — Confirmed

核实：`_exc_class()` 原 170-183 行先判断 `isinstance(exc, httpx.ConnectError)`。本机 httpx 0.28.1 实测：
- DNS `no-such-host-review-p0p1.invalid` → `ConnectError`，`[Errno -2] Name or service not known`，分类 `connect`
- TLS `expired.badssl.com` / self-signed / wrong.host → `ConnectError`，`CERTIFICATE_VERIFY_FAILED`，分类 `connect`
- 连接拒绝仍应为 `connect`；timeout 仍为 `timeout`

消息里已有 `name or service not known` / `ssl` / `certificate`，但 ConnectError 分支先返回，DNS/TLS 分支对 httpx 异常不可达。

修复：TLS/SSL/certificate 与 DNS/name resolution 判断放到 `ConnectError` 之前。

文件：`app/domain/lease_serial.py`

测试：`test_exc_class_dns_and_tls_before_connect`

### 4. [Medium] P1-2 apply 嵌套 serial_token_state 不一致 — Confirmed

核实：`leasing.apply()` 原 956 行在 `_provision_serial_token()` 之前构造 `lease_dict = _lease_dict(...)`。此时 `lease.serial_grant` 尚未写入，`_lease_dict` 得到 `not_applicable`。随后顶层 `result["serial_token_state"]` 用 provision 结果计算。原测试只断言顶层 `failed`，未看 `result["lease"]["serial_token_state"]`。补断言后失败：嵌套为 `not_applicable`，顶层为 `failed`。响应不含 `rt_` 明文。

修复：派生票处理后再构造 `lease_dict`，并把同一 `token_state` 回填到 `lease_dict["serial_token_state"]`。

文件：`app/domain/leasing.py`、`tests/test_review_p0p1.py`

测试：`test_apply_lease_serial_token_state_matches_top_level`；原 `test_apply_serial_token_failed_still_granted` 增加嵌套断言

### 5. Low

- **P1-3 `hub_stream_fail_relay` — Confirmed。** `note_stream_fail("relay", ...)` 会计入 `STREAM_METRICS["hub_stream_fail_relay"]`，但 `stream_fail_counts()` 只导出 total/connect/open。已补导出。未接入状态接口：当前没有现成 status 字段消费该函数，接入会改接口，只记录建议。DSH 提交 `e9cdfcd`。
- **P0-2 重试失败/耗尽无 warning/指标 — Confirmed。** 原 `retry_pending_lifecycle()` 失败只再次 `_record_pending`，不打日志、不加 retry_fail/exhausted 计数。已补 warning（lease/op/code/attempts，不含 payload/token）和 `lease_serial_lifecycle_retry_fail` / `lease_serial_lifecycle_exhausted`。随 TRES `7b612c4`。
- **P1-2 `router.py` `__import__` — Confirmed 为风格问题，非功能缺陷。** 已在 `health()` 内改为 `from app.domain import lease_serial`。
- **P1-1 跨仓错误码一致性测试 — 现状未发现不一致，缺测试成立。** DSH 29 个端侧码是 TRES `LEASE_SERIAL_CODES` 的子集；TRES 多出的是中心侧 `RELEASE_UNCONFIRMED` / `SERIAL_*`。已补 `test_dsh_lease_serial_codes_are_subset_of_tres`（需 `DESKSERIALHUB_ROOT` 或本地存在该文件）。

### 提交

- TRES：`7b612c4` fix: stop lease-serial retry starvation and align apply token state
- TRES 记录：`21071cc` docs: record follow-up review verification and fixes
- DSH：`e9cdfcd` fix: include hub stream relay failures in fail counts
- DSH 记录：`b7c96ce` docs: record follow-up review verification and fixes

### 测试命令与结果

修复前定向（预期失败）：
- TRES `tests/test_review_p0p1_followup.py` + 嵌套断言：8 failed, 1 skipped
- DSH `test_stream_fail_counts_include_relay`：1 failed（`KeyError: hub_stream_fail_relay`）

修复后：
- TRES 定向 `DESKSERIALHUB_ROOT=.../review-p0p1 pytest tests/test_review_p0p1_followup.py tests/test_review_p0p1.py tests/test_comres_heartbeat.py tests/test_debug_resources.py`：81 passed
- TRES 全量 `tests/`：1109 passed, 1 failed, 3 skipped。失败项 `tests/test_deploy_201.py::test_missing_wheel_installed_only_in_release`：pip `--report -` 输出带 ANSI 颜色导致 JSON 解析失败；主仓 `main` 用同一 `.venv` 同样失败。与本次改动无关。
- DSH 定向 `/usr/bin/python3 -m pytest tests/test_review_p0p1_dsh.py tests/test_hub_stream.py tests/test_lease_serial.py`：37 passed
- DSH 全量按任务指定 `/usr/bin/python3 -m pytest tests/`：6 failed, 1 error, 1870 passed, 1 skipped。原因是系统 Python 缺少 `pytest-asyncio`，且无 `unused_tcp_port` fixture。改用 t1863 的 `/tmp/review-p0p1-dsh-venv/bin/python -m pytest tests/`：1877 passed, 1 skipped

未覆盖：真机串口、生产节点、Windows 打包、PostgreSQL 实库 JSON 查询（代码按 sqlite/postgresql 分支编写，本机测试库为 SQLite）。

### 确认

未 push、未开 PR、未 merge、未改主仓/子模块指针/无关本地改动。未提交 DSH `.AGENT_BRIDGE_EVIDENCE.md`。未部署、未连生产或真实串口。
