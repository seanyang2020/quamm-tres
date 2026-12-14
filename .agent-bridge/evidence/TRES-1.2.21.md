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

- `app/domain/powerres.py`
- `app/domain/capabilities.py`
- `app/api/powerres_router.py`
- `app/models.py`
- `app/migrations.py`
- `tests/test_powerres_channel_health.py`（新增）
- `tests/test_powerres_lease.py`
- `VERSION` / `app/_version.py` / `CHANGELOG.md`
- `.AGENT_BRIDGE_EVIDENCE.md` / `.AGENT_BRIDGE_PROGRESS.md`

## c. 版本/提交证据

- `git log -1 --oneline`：`73d8494 fix(powerres): 拆分 channel_health，停更不再判离线`
- `git status --short`：`main` 干净于本改动；残留无关 `?? backup/` 与旧 evidence 未纳入
- `git diff --stat HEAD~1..HEAD`（代码提交）：11 files, +669/-76
- VERSION / `app/_version.py`：**1.2.21**
- Gerrit：无/不适用

## d. 验证/自测

- 停更未超硬阈值 → bind 放行且 `state_stale=true`
- `state=offline` → 仍 `POWERRES_BIND_CHANNEL_OFFLINE`（「hub 报离线」）
- 停更 + status 有回包 → 动作放行并刷新 `updated_at`
- 停更 + 无回包 → `POWERRES_CHANNEL_UNREACHABLE`
- 现场 CH4（停更 5 分钟、端点可回包）：bind 放行；动作先探测再执行
