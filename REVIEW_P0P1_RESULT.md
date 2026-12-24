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
