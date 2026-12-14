---
task_id: tres-status-ui
---

## a. 编译/构建

- 命令：`cd /home/scm/worktree/tres-status-ui && /home/scm/github_gitee/quamm-res/.venv/bin/python -m pytest tests -q --tb=no`
  - 退出码：`0`
  - 关键结果：`844 passed, 146 warnings in 248.98s`
  - 说明：首次与 `npm build` 并行时 `test_subpath_proxy_smoke` 因 `web/dist` 未就绪失败 3 条；dist 产出后重试全绿（允许偶发重试一次）
- 命令：`cd /home/scm/worktree/tres-status-ui/web && npm ci && npm run build`
  - `npm ci` 退出码：`0`
  - `npm run build` 退出码：`0`
  - 产物：`web/dist/index.html`（741 B）、`web/dist/assets/index-skFQp_mp.js`、`web/dist/assets/index-BPaJc2zs.css`
  - 构建日志：`✓ built in 5.82s`；无 error（仅 chunk size warning）

## b. 改动文件清单

- `app/domain/powerres.py`
- `web/src/powerresDevices.js`
- `web/src/App.vue`

（未提交；未改 migrations / 测试阈值 / 其它页面 / hub）

## c. 版本/提交证据

基线：`fix/tres-status-ui` @ `08c65f8`（worktree `/home/scm/worktree/tres-status-ui`；未 commit / 未 push）

| 路径 | sha256 | mtime (UTC) |
|------|--------|-------------|
| `app/domain/powerres.py` | `f89e31a3a984d02fd043ccee9ac936cf6845adb1c2eb6fbebb46f53ae96c843d` | `2026-12-14T11:00:28Z` |
| `web/src/App.vue` | `e4205c1d44131e50db581beae1f582e2f60a20049b0475760de6156dc3f267f0` | `2026-12-14T11:02:24Z` |
| `web/src/powerresDevices.js` | `bfe44a64def7cc22c57e70d41c215eee779121d87dfa2c556813b6dc1c8fa766` | `2026-12-14T11:00:47Z` |

## d. 验证/自测

1. UTC Z 序列化（pytest 风格 in-memory + node Date.parse）
   - `updated_at=2026-12-14T11:02:20.060177Z`（endswith Z）
   - `stale_since` 同带 Z；`channel_health=hub_absent`；`disabled_reason=device_absent`；`online=False`
   - node：`age_min=5`（不再虚高 +480）；退出码 `0`
2. 前端聚合：`node --input-type=module` 对 4 通道 absent → `{status:'absent', online_n:0, absent_n:4}`；退出码 `0`
3. 焦点用例：`pytest tests/test_subpath_proxy_smoke.py tests/test_powerres_stale.py tests/test_powerres_device_absent.py -q` → `18 passed`；退出码 `0`
4. `git diff --stat`（代码）：仅上述 3 文件
