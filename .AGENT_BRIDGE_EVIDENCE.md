---
task_id: tres-1.2.2
---

## a. 编译/构建

- 命令：`.venv/bin/python -m pytest -q tests/test_node_res.py`
  - 退出码：`0`
  - 关键结果：`17 passed`（约 6s；含新增 3 条）
- 命令：`.venv/bin/python -m pytest -q`
  - 退出码：`0`
  - 关键结果：`677 passed`（约 198s；基线 674 + 新增 3）
- 前端构建：无/不适用（本任务只改 node-res 读视图，未动 `web/`）

## b. 改动文件清单

- `app/domain/node_res.py` — `_tcp_com_item` / `_powercom_*` 暴露 bound 设备与 owner；批量 PowerResBinding + Device
- `tests/test_node_res.py` — 新增 3 条单测
- `VERSION` → `1.2.2`
- `CHANGELOG.md` — `## 1.2.2 — node-res 暴露绑定设备与 owner`
- `docs/node-res-resource-status.md`（新增）— 字段表
- `.AGENT_BRIDGE_EVIDENCE.md` / `.AGENT_BRIDGE_PROGRESS.md`（及兼容名）

未改：鉴权、`comres.*`、`powerres_lease`、`web/dist`、数据库；未部署 / 未重启 / 未 push。

## c. 版本/提交证据

- `VERSION`：`1.2.2`
- 提交：`feat(node-res): 暴露绑定设备与 owner 信息 + 1.2.2`（以 `git log -1 --oneline` 为准）
- `git status --short`：提交后空工作树
- `git diff --stat`：空（提交后）
- Gerrit：无/不适用
- 未 push / 未部署

### 接口字段前后对比（`resources[]` 单条）

| 场景 | 旧 | 新（1.2.2） |
|---|---|---|
| tcp-com 未占用 | `device_id`/`display_name`=null；无 bound/owner | 旧字段仍 null；新增 `bound_device_id`/`bound_display_name`/`device_owner`/`device_register_agent`/`device_share_scope`/`device_allowed_agent_labels` |
| tcp-com 占用 | `device_id`/`display_name`/holder/purpose/expires/lease_id | 旧字段保持；并新增同上 bound/owner 字段 |
| powercom | 仅占用态 + holder/expires；无绑定设备 | 补 `bound_device_id`/`bound_display_name`/`device_owner`（有 PowerResBinding 时） |

## d. 验证/自测

```
.venv/bin/python -m pytest -q tests/test_node_res.py
→ 17 passed, exit 0

.venv/bin/python -m pytest -q tests/test_node_res.py tests/test_comres*.py tests/test_powerres*.py
→ 215 passed, exit 0

.venv/bin/python -m pytest -q
→ 677 passed, exit 0（约 198s）
```
