---
task_id: TRES-1.2.11
---

## a. 编译/构建

1. `cd web && npm run build` → **exit 0**；产物 `web/dist/index.html` + `dist/assets/index-*.js/css` 存在（vite built in 7.61s）。
2. 全量拆分单测：
   ```
   OUT=/mnt/d/work/tres-tcpcom/tmp/p_split_1212_fwid2.txt
   # 等价 run_split_tests.sh，PY=repo .venv
   ```
   → **rc_all=0**；各组通过合计 **758 passed**（9 groups，均 rc=0）。
3. 焦点：`.venv/bin/python -m pytest tests/test_fw_identity.py tests/test_os_probe.py tests/test_backfill_os_kind.py tests/test_version_contract.py -q` → **28 passed**。

## b. 改动文件清单

- `VERSION` / `CHANGELOG.md` / `app/_version.py`
- `app/models.py` / `app/migrations.py`
- `app/domain/os_probe.py`（重写校准）
- `app/domain/firmware_family.py`（新）
- `app/domain/catalog.py` / `app/api/router.py`
- `app/db_source.py`（版本行过滤 `---`）
- `scripts/backfill_firmware_identity.py`（新）
- `tests/test_fw_identity.py`（新）
- `tests/test_os_probe.py` / `tests/test_backfill_os_kind.py`
- `web/src/App.vue`
- `.AGENT_BRIDGE_EVIDENCE.md` / `.AGENT_BRIDGE_PROGRESS.md`

## c. 版本/提交证据

（commit 后由收尾命令回填；见下方若已提交）

- 目标版本：**1.2.11**
- 基线 HEAD 前：`231d15f feat(os-probe): 1.2.10 …`
- Gerrit：不适用

## d. 验证/自测

1. 实测 dump → 8 台唯一 family_key；Q312×2 不同；QM10XD/nxf7e `flag_shared_version` 命中；liteIPC 无 uname 有版本；framex 无 system/version → build_info；QMA1=`linux` / `Linux·Ubuntu`。
2. `flag_shared_version` 命中对：
   - **QM10XD ↔ nxf7e**（`DB_V1.0.0-default_4959b4e-unknown_unknown` 前缀相同，family 不同）
3. backfill dry-run（本地 `quamm_res.db`，38 台；**201 生产库不可达，未编数**）：
   ```
   [DRY-RUN] device 可写 24 台 (跳过无法推断=14，保护 probe/manual=0)
   [DRY-RUN] family 台数表：
       9  XOS·framex
       4  XOS·esl2_hk
       2  XOS·esl2
       2  XOS·qm10xv_full
       1  XOS·liteipc-nor4m
       1  XOS·moto_ld
       1  XOS·moto_lh
       1  XOS·nxf7e
       1  XOS·qm10xh_full
       1  XOS·qmipcsdk
       1  XOS·study_lv-study_baowei_debug
   ```
