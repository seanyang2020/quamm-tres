---
task_id: t1573
---

# TRES 1.2.8 — 侧栏账号/版本 + 机型 chips 折叠排序

## a. 编译/构建

- 命令：`cd /home/scm/github_gitee/quamm-res/web && npm run build`
- 退出码：`0`
- 关键结果：`✓ 1596 modules transformed`、`✓ built in 6.05s`；产物存在（gitignore，本地）：
  - `web/dist/index.html`（0.67 kB）
  - `web/dist/assets/index-BPaJc2zs.css`（379.66 kB）
  - `web/dist/assets/index-CQfJcuSW.js`（1,362.15 kB）

## b. 改动文件清单

- `web/src/App.vue` — 侧栏账号/版本重试、chips 折叠接入、横向滚动 CSS
- `web/src/productChips.js` — 新增：排序/折叠/点击计数纯函数
- `web/tests/chips.test.mjs` — 新增：`node --test` 用例
- `web/index.html` — `#app`/`body` overflow-x 收口
- `VERSION` — 1.2.7 → 1.2.8
- `app/_version.py` — `__version__ = "1.2.8"`
- `CHANGELOG.md` — 追加 1.2.8 段（四条 + 测试）

无 pyproject.toml（仓库无此文件）；后端接口未改。

## c. 版本/提交证据

- `git log -1 --oneline`：`de0a44a fix(console): 1.2.8 侧栏账号/版本显示 + 机型 chips 频度折叠`
- `git status --short`：（干净，无未提交改动）
- `git diff --stat HEAD~1..HEAD`：
  ```
   CHANGELOG.md             |  10 +++
   VERSION                  |   2 +-
   app/_version.py          |   2 +-
   web/index.html           |   6 +-
   web/src/App.vue          | 198 +++++++++++++++++++++++++++++++++++++++--------
   web/src/productChips.js  | 107 +++++++++++++++++++++++++
   web/tests/chips.test.mjs | 103 ++++++++++++++++++++++++
   7 files changed, 389 insertions(+), 39 deletions(-)
  ```
- Gerrit change：不适用（本地 commit，未 push）

## d. 验证/自测

- 命令：`cd web && node --test tests/chips.test.mjs`
- 退出码：`0`
- 结果：`tests 6` / `pass 6` / `fail 0`（排序分数、折叠=5、选中上提、点击累加）
- 命令：`cd web && npm run build` → 退出码 `0`（见 a）
