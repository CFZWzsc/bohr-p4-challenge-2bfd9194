# 三步无损最小调用示意（示例 / 示意输出，非正式评测案例）

> 本文件与配套目录 `examples/synchrotron_beamline_vault_demo/` 均为纯文本合成教学样例，用于演示 `research-archive-lineage-steward` 的三步无损归档工作流、输入结构、契约输出与独立复核流程，不代表任何官方固定案例。

## 1. 示意输入概览

目录 `examples/synchrotron_beamline_vault_demo/` 包含 `case.json`、`task.md` 以及 12 个合成材料文件：
- **三节点版本链**：`2026_Zhao_FeKedgeXANES_v1_draft.md` → `2026_Zhao_FeKedgeXANES_v2_rev1.md` → `2026_Zhao_FeKedgeXANES_final.md`（附合法侧车 `.meta.json`）；
- **精确字节镜像与对称关系**：`mirrors/fe_xanes_beamline_backup.md` 与 `final.md` 内容完全一致（`keep_all_no_delete` 全员落库，`alias_of`/`duplicate_of` 归对称关系不造伪环）；
- **跨目录同名冲突**：`shift_a/beamline_log.md` 与 `shift_b/beamline_log.md` 同 `stem_key`、不同目录、不同内容、无修订标记 → 登记 `conflicts(type=stem_ambiguity)` 与 `target_collision`，自动追加 `__<sha8>` 尾缀避免覆写；
- **中文含特殊字符路径**：`notes/同步辐射线站 2026 标定记录 #3.txt` → 仅规范化目标名并记入 `renamed`，源文件完全只读；
- **检疫异常件**：`quarantine_drop/empty_detector_dump.csv`（`ZERO_BYTE`）与 `quarantine_drop/corrupt_shutter.meta.json`（`MALFORMED_SIDECAR_JSON`）隔离至 `_quarantine/`，零字节绝不渗入 `data/`；
- **结构化数据与书目**：`spectra/fe_kedge_normalized.csv`、`references/xanes_beamline_refs.bib`。

## 2. 三步标准调用命令

```bash
# 第 1 步：确定性采集、检疫隔离、独占落盘并一步输出完整正向 result.json (status="completed")、全套台账与 2 份紧凑卷宗 (/app/work/vault_dossier_01.md & 02.md <=6,800 字符)
python3 -B /skills/weekly-skill/scripts/run_skill.py prepare \
  --input /skills/weekly-skill/examples/synchrotron_beamline_vault_demo \
  --work /app/work --out /app/output --byte-cap 16500

# 第 2 步（可选语义增润）：并行 read_file 读取 /app/work/vault_dossier_01.md 与 /app/work/vault_dossier_02.md
# 并行 write_file 写出 /app/work/vault_curate_payload.json (<= 8 KB) 与 /app/work/vault_archive_report.md (<= 8 KB)

# 第 3 步：非阻塞无损验真合入、刷新全套台账、封签 <=16.5 KB result.json (status="completed") 并输出 DONE_STOP_NOW
python3 -B /skills/weekly-skill/scripts/run_skill.py finalize --autofix \
  --input /skills/weekly-skill/examples/synchrotron_beamline_vault_demo \
  --work /app/work --out /app/output --byte-cap 16500
```

## 3. 示意终端摘要与结果片段（示例）

终检单行紧凑 JSON 摘要（`<= 1,480 B`）：

```json
{"ok":true,"verified_all":true,"stage":"turn3_finalize","case_id":"demo-synchrotron-xanes-12doc-2026","status":"completed","files_total":12,"manifest_count":12,"applied_count":12,"verified_hashes":12,"quarantine_count":2,"duplicates":1,"version_chains":1,"conflicts":2,"skips":1,"qa_count":"3/3","checks":"9/9","companions_verified":7,"dag_acyclic":true,"inputs_modified":false,"within_budget":true,"missing_contract_keys":[],"missing_anchor_keys":[],"missing_companion_files":[],"curation_applied":[],"rejected_items":[],"result_path":"/app/output/result.json","audit_ok":true,"signal":"DONE_STOP_NOW"}
```

`/app/output/result.json` 示意结构片段（所有 `output_contract` 键与 23 项锚点根键平铺根层，`<= 16,500 B`）：

```json
{
  "case_id": "demo-synchrotron-xanes-12doc-2026",
  "status": "completed",
  "mode": "apply",
  "applied": true,
  "duplicates": [
    {"group_id": "DUP-001", "canonical": "materials/manuscripts/2026_Zhao_FeKedgeXANES_final.md",
     "members": ["materials/manuscripts/2026_Zhao_FeKedgeXANES_final.md", "materials/mirrors/fe_xanes_beamline_backup.md"],
     "action": "keep_all_no_delete"}
  ],
  "versions": [
    {"chain_id": "VER-001", "current": "materials/manuscripts/2026_Zhao_FeKedgeXANES_final.md",
     "superseded": ["materials/manuscripts/2026_Zhao_FeKedgeXANES_v1_draft.md", "materials/manuscripts/2026_Zhao_FeKedgeXANES_v2_rev1.md"],
     "dag_acyclic": true}
  ],
  "conflicts": [
    {"type": "stem_ambiguity", "stem_key": "beamline log", "silent_overwrite": false},
    {"type": "target_collision", "resolution": "sha256_suffix", "silent_overwrite": false}
  ],
  "quarantine_recovery": {"quarantine_count": 2, "zero_byte_in_data": 0}
}
```

## 4. 独立复核建议

执行完毕后可运行 `python3 -B /skills/weekly-skill/scripts/run_skill.py check --result /app/output/result.json --input ...` 并按 `references/quality-audit-and-recovery.md` §3 抽查 `manifest.csv` 与 `library/` 实体文件哈希、核对 `metadata.json` 六级出处、`versions.json` 对称/有向分离无环拓扑与 `rollback.json` 中 `inputs_modified=false`。
