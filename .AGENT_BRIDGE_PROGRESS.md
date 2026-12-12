# TRES-1.2.12 —— 201 实库跑通后修 family 标签归一化 — 停住等审

## 完成项

1. **归一化层** `app/domain/firmware_family.py`：`normalize_family_token()`（小写折叠 / `_`→`-` / 去空格）+ 带注释 `FAMILY_ALIAS`；`normalize_family_label()` 只对命中别名表的 token 重写，专名（QMA1开发板 / 北觅 IPC）不改写。
   - liteipc / liteIPC → liteIPC（nor4m 仍独立 family）；esl2-hk→esl2_hk、esl2-skw→esl2_skw、esl2 保持；study_lv 的 debug 后缀作子标签不另立 family；framex-106d→framex_106D。
2. **qmipcsdk**：`SDK_PACKAGE_PROJECTS`，回填整条 project 链过滤该 SDK 包名 → 回退 model_class（原 3 台归入 qm10xh_full / study_lv / 北觅 IPC）。
3. **Android 标签**：legacy 为 `Android·<model_class>(待探测)`，无 `android-` 前缀；已 probe 的仍 `Android·<brand>-<device>`；回退族 `probe_confidence` 封顶 50。
4. **跳过可观测**：dry-run 末尾逐台打印 11 台 `device_id / display_name / 原因`。
5. **201 实库 dry-run**（`--db /tmp/tres201_fw.db`，97 台）：86 可写 / 11 跳过；family **22→18 类**；esl2*=3、study_lv*=1、无 liteipc 小写、无 Android·android-。
6. **单测**：`test_fw_identity.py` +5 例（15 passed）；version contract 5 passed；backfill_os_kind + os_probe 14 passed；全量 split **764 passed / 0 failed**。
7. **web build**：`npm run build` exit 0，dist 产物齐全。
8. **版本**：VERSION / `app/_version.py` = **1.2.12**；CHANGELOG 新增 1.2.12 段。

## 待审

- 本地功能 commit：`a95b368 feat(fw-identity): 1.2.12 family 标签归一化（201 实库校准）`；**未 push / 未部署**。
- 证据落盘：`.AGENT_BRIDGE_EVIDENCE.md`（task_id=TRES-1.2.12）、`AGENT_BRIDGE_EVIDENCE.md`、`.agent-bridge/evidence/TRES-1.2.12.md`；四要素齐全。
- 上轮遗留的 4 项 evidence 变更按 task_id 隔离，未纳入本任务提交。
