# TRES-1.2.13 —— 回填播种 os_version — 停住等审

## 完成项

1. **播种** `scripts/backfill_firmware_identity.py`：`os_version` 空时按 `firmware_version` → Android fingerprint → 非 Android 只写 `fw_build_id`；seed evidence + confidence=60；`os_kind_source` 不动。
2. **展示**：空版本 `[family] 未采集`（灰）；直方图按版本字符串原样分组。
3. **验收**：201 副本 dry-run os_version 0→53 / 无版本证据 44；pytest 768 passed；`npm run build` 0；VERSION 1.2.13；本地 commit `4a4c0eb`（未 push / 未部署）。

## 停住等审
