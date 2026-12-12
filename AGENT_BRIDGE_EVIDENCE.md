---
task_id: TRES-1.2.14.1
---

# TRES-1.2.14.1 验收证据 —— 占位 build_config 不再误判为已采集指纹

（续跑复验 2026-12-12；功能已在 `d5eccf9`，证据提交 `1a53608`）

## a. 编译/构建

- 命令：`cd web && npm run build`
- 退出码：`0`
- 关键结果：`dist/index.html` + `dist/assets/index-DOFhUuNw.js` + `dist/assets/index-BPaJc2zs.css` 生成；vite built in 6.77s

- 命令：`.venv/bin/python -m pytest tests/ -q`
- 退出码：`0`
- 关键结果：**787 passed**, 138 warnings in 242.14s

## b. 改动文件清单

（功能提交 `d5eccf9`，7 files, +330/-17）

- `app/domain/consistency.py` —— android `fingerprinted` 需 `build_type` + (`platform`|`build_id`)；占位 → `unknown`/`config_source=none`
- `app/domain/os_probe.py` —— `apply_probe_to_device` 写 `build_config` 时补 `"source": "getprop"`
- `scripts/backfill_firmware_identity.py` —— 占位不落库；新增 `--clean-placeholder-build-config`
- `tests/test_config_state.py` —— 占位/实测/eng_build/backfill/getprop source 用例
- `VERSION` / `app/_version.py` —— 1.2.14.1
- `CHANGELOG.md` —— 1.2.14.1 段

## c. 版本/提交证据

- `git log -1 --oneline`：`cbce967 docs(evidence): 1.2.14.1 续跑复验验收证据刷新`
- 功能提交：`d5eccf9 fix(config): 1.2.14.1 占位 build_config 不再误判为已采集指纹`
- `VERSION`：`1.2.14.1`
- `git status --short`：仅无关残留（`backup/`、旧 TRES-1.2.10/11 evidence 镜像）未入本任务提交
- `git diff --stat`（功能 `d5eccf9`）：7 files, +330/-17
- Gerrit change：无/不适用
- 未 push；未重启/未改 10.25 与 201 服务与库

## d. 验证/自测

- 定向三新+相关：
  ```
  .venv/bin/python -m pytest \
    tests/test_config_state.py::test_android_placeholder_build_config_unknown_uncaptured \
    tests/test_config_state.py::test_android_probed_build_config_fingerprinted_vendor_release \
    tests/test_config_state.py::test_android_probed_userdebug_test_keys_eng_build \
    tests/test_config_state.py::test_backfill_does_not_persist_placeholder_build_config \
    tests/test_config_state.py::test_apply_probe_to_device_marks_build_config_source_getprop -q
  ```
  → **5 passed**，退出码 0
- 全量：`pytest tests/ -q` → **787 passed**，退出码 0
- `cd web && npm run build` → 退出码 0；产物 `web/dist/index.html` / `index-DOFhUuNw.js` / `index-BPaJc2zs.css`
- --resume 抽检：三新用例 **3 passed** exit 0；dry-run 仍 **将清理 8 台** exit 0
- 三新用例口径：
  - 占位 brand/device → `state=unknown` / `config_source=none` / `defconfig_short=None`
  - 实测 platform+build_type=user → `fingerprinted` / `vendor_release`
  - 实测 userdebug+test-keys → `eng_build`
- dry-run 清理（副本 `/tmp/tres201_fw_1.2.14.1_clean.db`，未改生产库）：
  ```
  .venv/bin/python scripts/backfill_firmware_identity.py \
    --db /tmp/tres201_fw_1.2.14.1_clean.db --clean-placeholder-build-config
  ```
  - 退出码：`0`
  - 结果：`[DRY-RUN] 将清理 8 台占位 build_config`
  - 明细：`dev_32027e1ab8` / `dev_dc3196e571` / `dev_556080b9da` / `dev_2f942f3fcd` / `dev_e0b79a4c15` / `dev_8da660604a` / `dev_a006a6f786` / `dev_2eba86a804`
  - 保留：`dev_696ab62627`（有 platform/build_id/build_type，未出现在清理列表）
