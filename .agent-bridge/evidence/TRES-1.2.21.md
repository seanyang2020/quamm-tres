---
task_id: TRES-1.2.21
---

# TRES-1.2.21 验收证据 —— 电源通道停更 ≠ 离线

## a. 编译/构建

- 命令：`.venv/bin/python -m pytest -q --tb=line`
  - 退出码：`0`
  - 关键结果：**831 passed**, 146 warnings（241.85s）
- 焦点：`.venv/bin/python -m pytest tests/test_powerres_channel_health.py tests/test_powerres_lease.py tests/test_powerres_stale.py -q --tb=short`
  - 退出码：`0`
  - 关键结果：**19 passed**

## b. 改动文件清单

- `app/domain/powerres.py`（channel_health / 软硬阈值 / bind / 动作探测）
- `app/domain/capabilities.py`（能力卡透出 channel_health / state_age_s）
- `app/api/powerres_router.py`（sync 落库 hub cadence）
- `app/models.py` / `app/migrations.py`（PowerResNodeCap 节拍列）
- `tests/test_powerres_channel_health.py`（新增）
- `tests/test_powerres_lease.py`（T11/T13 对齐新语义）
- `VERSION` / `app/_version.py` / `CHANGELOG.md`
- `.AGENT_BRIDGE_EVIDENCE.md` / `.AGENT_BRIDGE_PROGRESS.md`

## c. 版本/提交证据

- `git log -1 --oneline`：（提交后填写）
- `git status --short`：（提交后填写）
- `git diff --stat`：（本提交摘要）
- VERSION / `app/_version.py`：**1.2.21**
- Gerrit：无/不适用

## d. 验证/自测

- 停更未超硬阈值 → bind 放行且 `state_stale=true`
- `state=offline` → 仍 `POWERRES_BIND_CHANNEL_OFFLINE`（文案「hub 报离线」）
- 停更 + status 有回包 → 动作放行并刷新 `updated_at`
- 停更 + 无回包 → `POWERRES_CHANNEL_UNREACHABLE`
- 现场场景（停更 5 分钟、端点可回包）：bind 放行（`state_stale`）；动作先探测再执行
