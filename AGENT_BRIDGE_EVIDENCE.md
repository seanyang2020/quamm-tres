---
task_id: TRES-1.2.12
---

# TRES-1.2.12 验收证据 —— family 标签归一化（201 实库校准）

## a. 编译/构建

- 命令：`cd /home/scm/github_gitee/quamm-res/web && npm run build`
- 退出码：**0**
- 关键结果：`✓ 1596 modules transformed`，`✓ built in 5.22s`；产物存在：
  - `web/dist/index.html`（0.67 kB）
  - `web/dist/assets/index-BPaJc2zs.css`（379.66 kB）
  - `web/dist/assets/index-DfOovf5g.js`（1,370.47 kB）
  - 仅有 chunk > 500 kB 警告（非错误）。
- Python 侧无编译产物；以 pytest 实际导入执行替代（见 d）。

## b. 改动文件清单

- `app/domain/firmware_family.py` —— `normalize_family_token()` / `normalize_family_label()` / 带注释 `FAMILY_ALIAS` / `SDK_PACKAGE_PROJECTS` / `is_sdk_package()`；`android_family_label()` 与 `identity_from_android_props()` 增加 `from_fallback` 参数。
- `scripts/backfill_firmware_identity.py` —— 接入标签归一化；qmipcsdk 整条 project 链过滤回退 model_class；Android legacy 标签去 `android-` 前缀 + `(待探测)`；跳过设备明细打印；回退族 `probe_confidence` 封顶 50。
- `tests/test_fw_identity.py` —— 新增 5 例（liteipc/liteIPC、esl2_hk 别名、qmipcsdk 回退、Android legacy 标签、confidence 封顶）。
- `VERSION` / `app/_version.py` —— 1.2.12。
- `CHANGELOG.md` —— 新增 1.2.12 段。
- `.AGENT_BRIDGE_EVIDENCE.md` / `AGENT_BRIDGE_EVIDENCE.md` / `.agent-bridge/evidence/TRES-1.2.12.md` —— 本证据（按 task_id 隔离）。
- `.AGENT_BRIDGE_PROGRESS.md` / `AGENT_BRIDGE_PROGRESS.md` —— 进度。

## c. 版本/提交证据

- `git log -1 --oneline`（功能提交，证据落盘时）：`a95b368 feat(fw-identity): 1.2.12 family 标签归一化（201 实库校准）`
- `git status --short`（功能提交后、证据落盘前）：
  ```
   M .AGENT_BRIDGE_EVIDENCE.md
   M .agent-bridge/evidence/TRES-1.2.11-bmglass.md
   M .agent-bridge/evidence/TRES-1.2.11.md
   M AGENT_BRIDGE_EVIDENCE.md
  ?? .agent-bridge/evidence/TRES-1.2.10.md
  ```
  说明：上轮遗留的 4 项 evidence 变更按 task_id 隔离，**未纳入本任务提交**；本任务证据另起 `TRES-1.2.12`。
- `git diff --stat HEAD~1..HEAD`：`6 files changed, 306 insertions(+), 23 deletions(-)`（CHANGELOG.md / VERSION / app/_version.py / app/domain/firmware_family.py / scripts/backfill_firmware_identity.py / tests/test_fw_identity.py）。
- VERSION = `1.2.12`，`app/_version.py` = `1.2.12`（契约测试通过）。
- Gerrit：不适用（按要求仅本地 commit，**未 push / 未部署**）。

## d. 验证/自测

### d1. 201 现网库副本 dry-run（核心验收）

- 命令：`cd /home/scm/github_gitee/quamm-res && .venv/bin/python scripts/backfill_firmware_identity.py --db /tmp/tres201_fw.db`
- 退出码：**0**；完整输出 `/tmp/tres1212_dryrun.txt`。
- 结果：`device 可写 86 台（跳过无法推断=11）`；family 由 **22 类收敛为 18 类**。
  - `esl2*`：**3 类**（esl2=6 / esl2_hk=5 / esl2_skw=4，要求 2–3 ✓）
  - `study_lv*`：**1 类**（XOS·study_lv=7，要求 1 ✓）
  - 无 `liteipc` 小写项（现为 `XOS·liteIPC` 9 + `XOS·liteIPC-nor4m` 1）✓
  - 无 `Android·android-`（现为 `Android·安卓平板_Q312(待探测)` 6 + `Android·Android-phone(待探测)` 3）✓
  - 11 台跳过逐台打印 `device_id / display_name / 原因` ✓

归一化前后 family 台数对比（86 台）：

| 归一化前 | 台 | 归一化后 | 台 |
|---|---:|---|---:|
| XOS·framex | 23 | XOS·framex | 23 |
| XOS·liteIPC | 9 | XOS·liteIPC | 9 |
| XOS·liteipc-nor4m | 1 | XOS·liteIPC-nor4m | 1 |
| XOS·esl2 | 6 | XOS·esl2 | 6 |
| XOS·esl2_hk + XOS·esl2-hk | 3+2 | XOS·esl2_hk | 5 |
| XOS·esl2_skw | 4 | XOS·esl2_skw | 4 |
| XOS·study_lv-debug + XOS·study_lv + XOS·study_lv-study_baowei_debug | 4+1+1 | XOS·study_lv | 6 |
| XOS·qmipcsdk | 3 | 回退 model_class → qm10xh_full +1 / study_lv +1 / 北觅 IPC +1 | — |
| XOS·qm10xd_full | 6 | XOS·qm10xd_full | 6 |
| XOS·qm10xh_full | 1 | XOS·qm10xh_full | 2 |
| XOS·qm10xv_full | 2 | XOS·qm10xv_full | 2 |
| XOS·moto_lh / XOS·moto_ld / XOS·nxf7e | 3/2/3 | 同前 | 3/2/3 |
| XOS·framex-106d | 1 | XOS·framex_106D | 1 |
| XOS·北觅 IPC | 1 | XOS·北觅 IPC | 2 |
| Android·android-安卓平板_Q312 | 6 | Android·安卓平板_Q312(待探测) | 6 |
| Android·android-Android-phone | 3 | Android·Android-phone(待探测) | 3 |
| Linux·QMA1开发板 | 1 | Linux·QMA1开发板 | 1 |
| **合计 22 类** | **86** | **合计 18 类** | **86** |

11 台跳过明细：

| device_id | display_name | 原因 |
|---|---|---|
| dev_e23756fb26 | pending@172.16.10.20 | os_kind=unknown，无 project_name 且无 model_class |
| dev_9e8fffc519 | pending@172.16.60.104 | 同上 |
| dev_09861f9471 | pending@172.16.60.16 | 同上 |
| dev_c7ca8199f0 | pending@172.16.60.85 | 同上 |
| dev_b3f4e9a7b2 | unknown_model-测试部1 | 同上 |
| dev_21f920faee | comres-dc:0d:30:08:28:91 | 同上 |
| dev_4e71aad46d | comres-80:61:6c:26:f3:d2 | 同上 |
| dev_797dfb17c2 | QMF1_EVB_16GB | os_kind=unknown，机型 QMF1开发板 无 os_kind 映射且无 build-info/指纹配置 |
| dev_2ebdb47344 | 红米手机Redmi 14R 5G | os_kind=unknown，无 project_name 且无 model_class |
| dev_c8c1975316 | comres-88:00:33:77:c4:ef | 同上 |
| dev_d16f59e543 | comres-84:1d:e8:c9:40:8f | 同上 |

### d2. 定向 / 邻接单测

- `.venv/bin/python -m pytest tests/test_fw_identity.py -q` → exit **0**，`15 passed`（原 10，+5）
- `.venv/bin/python -m pytest tests/test_version_contract.py -q` → exit **0**，`5 passed`
- `.venv/bin/python -m pytest tests/test_backfill_os_kind.py tests/test_os_probe.py -q` → exit **0**，`14 passed`

### d3. 全量 split 单测

- 原命令：`bash /mnt/d/work/tres-tcpcom/tmp/run_split_tests.sh /home/scm/github_gitee/quamm-res /tmp/tres1212_split_tests.txt` → runner exit 0，但各组 `rc=4`：脚本硬编码 `PY=/mnt/d/work/tres-tcpcom/deskserialhub/.venv/bin/python`（指向 `/bin/python3`，无 sqlalchemy），属环境问题非代码失败。
- 等价重跑（同分组 GROUP=12，仅改 `PY=.venv/bin/python`）：9 组全部 `rc=0`，合计 **764 passed / 0 failed**；明细 `/tmp/tres1212_split_tests.txt`。
  分组通过数：79 / 94 / 91 / 99 / 76 / 125 / 54 / 103 / 43。
