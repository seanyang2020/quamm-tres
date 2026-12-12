# TRES-1.2.14.1 —— 占位 build_config 不再误判为已采集指纹 — 停住等审

## 完成项

1. **`check_device` android**：`fingerprinted` 需 `build_type` 非空且 `platform` 或 `build_id` 非空；占位 → `unknown` / `config_source=none` / `defconfig_short=None`（前端「未采集」）。
2. **`apply_probe_to_device`**：写 `build_config` 补 `"source": "getprop"`。
3. **backfill**：占位不落库；`--clean-placeholder-build-config` dry-run 清理 **8** 台，保留 `dev_696ab62627`。
4. **验收**：新用例 + 全量 **787 passed**；`npm run build` 0；VERSION 1.2.14.1；本地提交 `d5eccf9`，未 push / 未动 10.25/201。

## 停住等审
