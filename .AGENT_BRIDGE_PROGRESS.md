# tres-1.2.0 —— 合入 node-res + knock-devicetype — 停住等审

> task_id: `tres-1.2.0`
> 范围：`feat/node-res-120` + `feat/knock-devicetype-120` → main；全量 pytest + web build；不 push / 不部署

## 完成项

1. `git merge --no-ff --no-edit feat/node-res-120`（merge commit 保留）。
2. `git merge --no-ff --no-edit feat/knock-devicetype-120`（仅 bridge 证据文件冲突，代码无冲突）。
3. `VERSION=1.2.0`；`CHANGELOG.md` 合并为一条完整 1.2.0（节点资源/detach/409/MCP + knock 按设备类型匹配与前端）。
4. 全量 pytest `670 passed`；`cd web && npm run build` 绿。
5. 收尾 commit：`chore(1.2.0): 版本与 CHANGELOG 合并`。

## 等审

- 请审证据四要素；勿自动部署 / push。
