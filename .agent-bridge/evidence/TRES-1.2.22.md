---
task_id: TRES-1.2.22
---

## a. 编译/构建

- 命令：`cd /home/scm/github_gitee/quamm-res && .venv/bin/python -m pytest tests -q`
- 退出码：`0`
- 关键结果：`844 passed, 146 warnings in 240.82s`（基线约 831 + 本轮新增用例）

焦点：

```text
.venv/bin/python -m pytest tests/test_powerres_device_absent.py tests/test_powerres_channel_health.py -q
# 18 passed
```

## b. 改动文件清单

- `VERSION` / `app/_version.py` → 1.2.22
- `CHANGELOG.md`
- `app/models.py` — PowerResInventory 增 device_state/error_code/error/probe_at
- `app/migrations.py` — 幂等 ALTER
- `app/domain/powerres.py` — 五态 channel_health、sync 落库、bind/动作闸门、change_log、探测细分码
- `app/domain/capabilities.py` — 能力卡透出新字段
- `tests/test_powerres_device_absent.py` — 新增
- `tests/test_powerres_channel_health.py` — stale 无回包断言改为 NO_REPLY
- `.AGENT_BRIDGE_EVIDENCE.md` / `.AGENT_BRIDGE_PROGRESS.md` / `.agent-bridge/evidence/TRES-1.2.22.md`

## c. 版本/提交证据

- `git log -1 --oneline`：`87196b3 feat(1.2.22): channel_health 增第五态 hub_absent，端口缺失不再表现为状态未知`
- `git status --short`：工作区仅遗留他任务 evidence / `backup/`（未纳入本提交）
- `git show --stat HEAD`：12 files，+1052/-68
- Gerrit：无/不适用

## d. 验证/自测

- 全量 pytest：844 passed（exit 0）
- 新用例覆盖：五态优先级（absent 压过 offline）、bind `POWERRES_BIND_DEVICE_ABSENT`、动作不 probe、`POWERRES_CHANNEL_DEVICE_ABSENT`、老 hub 兼容、非法 device_state 归一、迁移幂等、change_log lost/recover/conflict、stale bind 防回归、ENDPOINT_UNREACHABLE / NO_REPLY

### 与 hub 1.2.18 字段对照（可缺省）

| 字段 | 位置 | TRES 处理 | 缺省 |
|------|------|-----------|------|
| device_state | devices[] | 落库；非法→unknown（warning 一次） | 不覆盖原列；NULL=未知 |
| error / error_code | devices[] | 落库（error 供文案/读接口） | NULL |
| probed | devices[] | 仅解析三态 bool，不落库 | 忽略 |
| last_probe_at_ms | devices[] | → probe_at | NULL |
| sn | devices[] | 本轮不落库 | 忽略 |
| online | devices[] | 三态解析（不 bool()）；inventory.online 仍由 health 推导 | 与 1.2.21 一致 |
| present | channels[] | 仅解析，不落库 | 忽略 |
| last_query_error | channels[] | 可回落写入 error | 不强制 |

### 未做 / 风险

- 未改前端 Vue；未动 deskserialhub；未 push
- `probed` / `sn` / `present` 未落库（读接口亦不透出）
- inventory `online` 未改为存储 hub 三态值（absent/offline→False，其余同 1.2.21）
- 已知偶发 `test_lease_events_acquire_renew_release` 跨用例污染：本轮全量未挂
