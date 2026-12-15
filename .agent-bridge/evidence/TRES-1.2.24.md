---
task_id: TRES-1.2.24
---

## a. 编译/构建

- 命令：`cd /home/scm/github_gitee/quamm-res/web && npm run build`
- 退出码：`0`
- 关键结果：`✓ built in 5.26s`；产物在 `web/dist/`（未提交）

## b. 改动文件清单

- `VERSION` / `app/_version.py` → 1.2.24
- `web/src/App.vue` — 占用租约表密度优化

## c. 版本/提交证据

- `c50b473 feat(1.2.24): 占用租约表密度优化——合并申请人列、压行高与列宽`
- 3 files：VERSION、app/_version.py、web/src/App.vue（+129/-19）
- Gerrit：不适用

## d. 验证/自测

- `npm run build` exit 0
- 排队/异常 tab 未改；后端未改；未 push / 未部署
