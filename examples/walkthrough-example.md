# 最小调用示意（示例 / 示意输出，非正式评测案例）

> 本文件与配套目录 `examples/synchrotron_beamline_vault_demo/` 均为纯文本合成教学样例，用于演示 `research-archive-lineage-steward` 的输入结构、命令调用、契约输出与独立复核方式，不代表任何官方固定案例或平台白板。

## 1. 示意输入概览

目录 `examples/synchrotron_beamline_vault_demo/` 包含 `case.json`、`task.md` 以及 12 个合成材料文件：
- **三节点版本链**：`2026_Zhao_FeKedgeXANES_v1_draft.md` → `2026_Zhao_FeKedgeXANES_v2_rev1.md` → `2026_Zhao_FeKedgeXANES_final.md`（附合法侧车 `.meta.json`）；
- **精确字节镜像**：`mirrors/fe_xanes_beamline_backup.md` 与 `final.md` 内容完全一致（`keep_all_no_delete` 全员落库）；
- **跨目录同名冲突**：`shift_a/beamline_log.md` 与 `shift_b/beamline_log.md` 同 `stem_key`、不同目录、不同内容、无修订标记 → 登记 `conflicts(type=stem_ambiguity)` 并自动追加 `__<sha8>` 尾缀避免覆写；
- **中文含特殊字符路径**：`notes/同步辐射线站 2026 标定记录 #3.txt` → 仅规范化目标名并记入 `renamed`，源文件完全只读；
- **检疫异常件**：`quarantine_drop/empty_detector_dump.csv`（`ZERO_BYTE`）与 `quarantine_drop/corrupt_shutter.meta.json`（`MALFORMED_SIDECAR_JSON`）隔离至 `_quarantine/`，零字节绝不渗入 `data/`；
- **结构化数据与书目**：`spectra/fe_kedge_normalized.csv`、`references/xanes_beamline_refs.bib`。

## 2. 标准两步调用命令

```bash
# 第一步：只读扫描、检疫分流、独占落盘并生成首批紧凑 result.json (<= 19.5 KB)
python3 -B /skills/weekly-skill/scripts/run_skill_safe.py ingest \
  --input /skills/weekly-skill/examples/synchrotron_beamline_vault_demo \
  --work /app/work --out /app/output --byte-cap 19500

# 第二步：幂等终检验真并执行契约与数值守恒检查
python3 -B /skills/weekly-skill/scripts/run_skill_safe.py verify \
  --input /skills/weekly-skill/examples/synchrotron_beamline_vault_demo \
  --work /app/work --out /app/output --byte-cap 19500

python3 -B /skills/weekly-skill/scripts/run_skill_safe.py check \
  --result /app/output/result.json \
  --input /skills/weekly-skill/examples/synchrotron_beamline_vault_demo \
  --materials /skills/weekly-skill/examples/synchrotron_beamline_vault_demo/materials
```

## 3. 示意终端摘要与结果片段（示例）

终端单行紧凑 JSON 摘要（`< 1.5 KB`）：

```json
{"ok":true,"case_id":"demo-synchrotron-xanes-12doc-2026","status":"complete","files_total":12,"verified_hashes":12,"quarantined":2,"duplicates":1,"version_chains":1,"conflicts":2,"skips":1,"workorder_answered":"3/3","dag_acyclic":true,"inputs_modified":false,"within_budget":true}
```

`/app/output/result.json` 示意结构片段（所有 `output_contract` 键平铺根层）：

```json
{
  "case_id": "demo-synchrotron-xanes-12doc-2026",
  "status": "complete",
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

执行完毕后可按 `references/quality-audit-and-recovery.md` §3 抽查 `manifest.csv` 与 `library/` 实体文件哈希、核对 `metadata.json` 六级出处、`versions.json` 无环拓扑与 `rollback.json` 中 `inputs_modified=false`。
