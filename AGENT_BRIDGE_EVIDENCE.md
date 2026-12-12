---
task_id: TRES-1.2.13
---

# TRES-1.2.13 验收证据 —— 回填播种 os_version

## a. 编译/构建

- 命令：`cd /home/scm/github_gitee/quamm-res/web && npm run build`
- 退出码：**0**
- 关键结果：`✓ 1596 modules transformed`，`✓ built in 6.21s`；产物存在：
  - `web/dist/index.html`（0.67 kB）
  - `web/dist/assets/index-BPaJc2zs.css`（379.66 kB）
  - `web/dist/assets/index-B5rGx-6w.js`（1,370.59 kB）
  - 仅有 chunk > 500 kB 警告（非错误）。
- Python：`cd /home/scm/github_gitee/quamm-res && .venv/bin/python -m pytest -q --tb=line`
  - 退出码：**0**；`768 passed, 138 warnings in 220.45s`

## b. 改动文件清单

- `scripts/backfill_firmware_identity.py` —— os_version 播种（firmware_version → Android fingerprint → 非 Android 只写 fw_build_id）；seed evidence / confidence=60；dry-run 统计与每族版本样例。
- `app/domain/firmware_family.py` —— `format_firmware_display` 空版本 → `[label] 未采集`；`group_families` 直方图空版本归「未采集」桶。
- `web/src/App.vue` —— 固件列 `未采集` + 无版本时灰色 tag。
- `tests/test_backfill_os_kind.py` —— 新增 4 例播种断言。
- `tests/test_fw_identity.py` —— `未采集` 展示断言。
- `VERSION` / `app/_version.py` —— 1.2.13。
- `CHANGELOG.md` —— 新增 1.2.13 段。

## c. 版本/提交证据

- `git log -1 --oneline`：`4a4c0eb feat(fw-identity): 1.2.13 回填播种 os_version（legacy 版本证据）`
- `git status --short`（功能提交后、本证据落盘前）：
  ```
   M .agent-bridge/evidence/TRES-1.2.11-bmglass.md
   M .agent-bridge/evidence/TRES-1.2.11.md
  ?? .agent-bridge/evidence/TRES-1.2.10.md
  ?? backup/
  ```
  说明：他任务遗留 evidence / backup **未纳入本任务提交**。
- `git diff --stat HEAD~1..HEAD`：`8 files changed, 435 insertions(+), 37 deletions(-)`
- VERSION = `1.2.13`，`app/_version.py` = `1.2.13`
- Gerrit：不适用（仅本地 commit，**未 push / 未部署 10.25/201**）。

## d. 验证/自测

### d1. 201 现网库副本 dry-run（核心验收）

- 命令：`cp -a /tmp/tres201_fw.db /tmp/tres201_fw_1213.db && .venv/bin/python scripts/backfill_firmware_identity.py --db /tmp/tres201_fw_1213.db`
- 退出码：**0**；完整输出 `/tmp/tres1213_dryrun.txt`
- 结果：
  - device total **97**
  - os_version 播种前非空 **0** → 播种后非空 **53**（≥51 ✓）
  - 本轮播种 53；仅写 fw_build_id 4；无版本证据 **44**（= 97 − 53；其中两字段皆空 40）✓
  - family 18 类；有版本证据的族带 1–2 个样例（见下表）

| family | 台 | 版本样例 |
|---|---:|---|
| XOS·framex | 23 | V1.00.00.951 / V1.00.00.941 |
| XOS·liteIPC | 9 | （无） |
| XOS·study_lv | 7 | V1.00.01 / V1.00.01.183 |
| Android·安卓平板_Q312(待探测) | 6 | （无） |
| XOS·esl2 | 6 | 2.0.3.117 / 2.0.3 |
| XOS·qm10xd_full | 6 | 1.0.0.198 / 1.0.0.261 |
| XOS·esl2_hk | 5 | 2.0.3.117 / 2.0.3 |
| XOS·esl2_skw | 4 | （无） |
| Android·Android-phone(待探测) | 3 | （无） |
| XOS·moto_lh | 3 | V1.00.01.181 / V1.00.01.202 |
| XOS·nxf7e | 3 | V1.00.01 / V1.00.01.1353 |
| XOS·moto_ld | 2 | 1.0.0 |
| XOS·qm10xh_full | 2 | V1.00.01.288 / V1.00.01.196 |
| XOS·qm10xv_full | 2 | V1.00.01.125 / V1.00.01.196 |
| XOS·北觅 IPC | 2 | V1.00.01 |
| Linux·QMA1开发板 | 1 | （无） |
| XOS·framex_106D | 1 | （无） |
| XOS·liteIPC-nor4m | 1 | （无） |

说明：同 family 内 `V1.00.01.125` 与 `1.0.0.198` 等不同命名并列，未做跨命名合并。

### d2. 单测

- `pytest tests/test_backfill_os_kind.py tests/test_fw_identity.py` → 相关用例通过（含 4 例播种断言）
- 全量 `pytest -q` → **768 passed**（退出码 0）

### d3. 前端构建

- `cd web && npm run build` → 退出码 **0**（见 a）
