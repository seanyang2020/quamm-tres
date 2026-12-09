---
task_id: tres-1.2.0
---

## a. 编译/构建

- 命令：`.venv/bin/python -m pytest -q`
  - 退出码：`0`
  - 关键结果：`670 passed`（约 283s；首轮偶发 `test_queue.py::test_apply_by_product_type_queues_in_model_queue` position 断言失败，单测复跑与全量复跑均绿，非合入功能回归）
- 命令：`cd web && npm run build`
  - 退出码：`0`
  - 关键结果：`✓ built in 6.17s`；产物 `web/dist/index.html`、`web/dist/assets/index-BhTkj9E3.js`、`web/dist/assets/index-GiS3fng8.css`（gitignore，未提交）

## b. 改动文件清单

### merge feat/node-res-120（`--no-ff`）
- `app/api/node_res_router.py`（新增）
- `app/domain/node_res.py`（新增）
- `tests/test_node_res.py`（新增）
- `app/main.py`（挂载 node_res_router）
- `app/mcp/server.py`（resource_detached 透传）
- `app/api/comres_router.py` / `app/api/powerres_router.py` / `app/api/router.py`
- `app/domain/comres.py` / `powerres.py` / `powerres_lease.py` / `serial.py`
- `app/migrations.py` / `app/models.py`
- `VERSION` → `1.2.0`；`CHANGELOG.md`（1.2.0 节点资源条目）

### merge feat/knock-devicetype-120（`--no-ff`）
- `app/config.py`
- `app/runtime_config.py`（knock_projects match=type/project/any 校验）
- `app/domain/device_recovery.py`（匹配优先级 type>project>any）
- `app/domain/probe.py` / `patrol.py` / `catalog.py` / `leasing.py`（透传 device_type）
- `web/src/App.vue`（名单匹配方式 UI）
- `tests/test_knock_match.py`（新增）
- `tests/test_knock_probe_v2.py`

### chore 收尾
- `CHANGELOG.md`（合并两条 1.2.0 中文条目为一条完整条目）
- `.AGENT_BRIDGE_EVIDENCE.md` / `.AGENT_BRIDGE_PROGRESS.md`
- （兼容别名）`AGENT_BRIDGE_EVIDENCE.md` / `AGENT_BRIDGE_PROGRESS.md` 若存在则随 merge 带入

未提交：`web/dist/**`、`var/backup/**`、`logs/**`；未动 `deploy-current`；未执行 `release-to-201.sh`；未 push。

## c. 版本/提交证据

- `VERSION`：`1.2.0`
- merge commits：
  - `Merge branch 'feat/node-res-120'`
  - `Merge branch 'feat/knock-devicetype-120'`
- 收尾：`chore(1.2.0): 版本与 CHANGELOG 合并`（以 `git log -1 --oneline` 为准）
- `git status --short`：见提交后空工作树（dist 未跟踪）
- `git diff --stat`：空（提交后）
- Gerrit：无/不适用
- 未 push / 未部署

### 冲突与解决策略
- 代码冲突：无（ort 自动合并成功）
- 仅冲突：`.AGENT_BRIDGE_EVIDENCE.md` / `.AGENT_BRIDGE_PROGRESS.md` → merge 时取 ours（node-res），本 chore 按 `tres-1.2.0` 重写
- 两侧功能核对：
  - node-res：`main.py` 挂载 `/api/node-res`；`resource_detached` 409 + MCP `code` 透传；detach/审计符号在 `node_res.py`/`comres`/`powerres`/`serial`
  - knock：`knock_entry_match` / `_validate_knock_projects`；优先级 type>project>any；probe/patrol/leasing 透传 `device_type`；前端 match UI 保留

## d. 验证/自测

```
.venv/bin/python -m pytest -q
→ 670 passed, exit 0（约 283s）

cd web && npm run build
→ exit 0；✓ built in 6.17s；dist 已生成（未提交）
```
