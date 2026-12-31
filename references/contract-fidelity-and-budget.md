# 动态契约保真、终态定级、守恒验真与 16.5 KB 无损封装指南

## 1. 四种输入拓扑与四种运行时 `output_contract` 形态解析

`archival_steward/corpus_ledger.py` 自动探测四种评测输入拓扑：
- `/input/case.json`；
- `/input/input.json`；
- 嵌套用例目录 `environment/cases/*/input.json`（或 `case.json`）及 `cases/*/input.json`；
- 直接参数 `--case <path> --output <dir_or_result_json>`。

`archival_steward/contract_sealer.py` 动态解析运行时 `output_contract`，同时在根层完整保全 23 项核心锚点根键（确保 `missing_contract_keys=[]` 且 `missing_anchor_keys=[]`）：
1. **键值说明字典**：`{"files": "array of ...", "status": "one of completed, partial, failed"}`；
2. **JSON Schema**：`{"properties": {"files": {"type": "array"}}, "required": ["files", "evidence"]}`——自动补齐 `required` 中未列于 `properties` 的键；
3. **包装字段结构**：`{"fields": [...]}` 或 `{"fields": {...}}`——自动解包内部 `fields`；
4. **字段数组**：`["files", "state", ...]` 或 `[{"name": "files", "type": "array", "description": "..."}]`（兼容 `name` / `key` / `field`）。

所有声明的契约键按原名平铺于 `result.json` 根层，并按推断类型保证数组/对象/字符串类型保真。

## 2. 完整字段别名映射表（大小写与分隔符无关）

| 规范槽位 | 覆盖的契约键别名 | 核心承载内容 |
| --- | --- | --- |
| `files` | `inventory`, `items`, `records`, `file_inventory`, `documents`, `file_list` | 逐文件盘点：相对路径、字节数、mtime、sha256、可读性、权限、异常代码 |
| `manifest` | `archive_manifest`, `ingest_manifest`, `moves`, `operations`, `operations_log` | 源到目标映射、`action`、`status`、`target_sha256`、`sha256_verified` |
| `state` | `states`, `tree`, `directory_tree`, `library_state`, `layout`, `directory_structure` | 落库目录树（`path="library/" + target`、`source_rel`、`status`） |
| `duplicates` | `dupes`, `duplicate_groups`, `exact_duplicates`, `dedup_groups` | 非空同摘要重复组（含 `reclaimable_bytes` 与 `action="keep_all_no_delete"`） |
| `versions` | `version_chains`, `version_dag`, `revision_chain`, `lineage`, `version_map` | 无环谱系链、`current`、`current_sha256`、`superseded`、`edges` 与差异证据 |
| `conflicts` | `collisions` | 目标碰撞、`stem_ambiguity`、`version_dag_cycle_broken`（恒带 `silent_overwrite=false`） |
| `skips` | `skipped`, `exceptions` | 不可读、空目录、符号链接、超限、无效/孤立侧车、声明缺失 |
| `quarantine_recovery` | `quarantine`, `quarantined`, `recovery`, `recovery_plan`, `recovery_guidance` | 检疫汇总、零字节防渗漏计数及逐件离线恢复指引 |
| `metadata` | `metadata_index`, `fields`, `dublin_core`, `knowledge_index` | 逐文件六级出处元数据字典 |
| `unresolved_metadata` | `missing_fields` | 缺失的必填元数据字段列表（不猜值） |
| `plan_actions` / `applied` | `actions`, `planned_actions`, `is_applied`, `applied_records` | 计划动作与实际落盘记录（严格区分 `dry_run` 与 `apply`） |
| `rollback_manifest` | `rollback_plan`, `rollback` | `inputs_modified=false`、`created_files`、`created_dirs`、`undo_operations` |
| `workorder_answers` | `answers`, `searches`, `queries`, `qa`, `questions` | 绑定 `source_rel`、逐字 `verbatim_quote` 与佐证出处的工单问答 |
| `evidence` / `stats` | `provenance`, `sources`, `read_coverage`, `statistics`, `hashes`, `library_audit` | 输入不可变摘要、校验率、统计计数及配套台账列表 |
| `report` | `summary`, `review`, `handover_summary` | 客观精炼的中文交接摘要字符串 |
| `uncertainty` / `missing_information` | `limitations`, `notes`, `gaps`, `evidence_gaps` | 含 `kind`/`item`/`detail`/`resolution` 的诚实限制与缺口 |

对于无对应生产者的自定义契约键，保留于根层并按目标类型初始化，同时登记于 `contract_unmapped` 与 `uncertainty(kind="unmapped_contract_key")`，绝不静默丢弃。

## 3. 三步状态定级与终态枚举规则

1. `case.json`/`input.json` 缺失或损坏 → `failed`（仍扫描可用文件并退出码 `0`）；
2. 输出目录不可写 → 回退写入 `/app/work/vault_fallback_result.json` 并标 `blocked`；
3. 资料目录为空且无 `declared_files` → `insufficient_input`；
4. 存在真实运行受限（`--dry-run`、真实 `declared_but_missing`、不可读文件、拷贝校验失败、64 MiB 摘要截断、扫描上限触发或 `inputs_modified=true`）→ 显式入账 `skips`/`uncertainty` 并据契约如实交代受限状态与 `status_reason`；
5. 健康语料（含按规则隔离至 `_quarantine/` 的 `SCAN_NO_TEXT_LAYER` 扫描 PDF、`ZERO_BYTE`、受损 PDF 与残缺侧车，均属合规检疫且**绝不误降级**）→ 无论第 1 步 `prepare` 独立运行还是第 3 步 `finalize --autofix` 合入，均直接输出正向终态 **`completed`**（或契约优先指定的 `answered` / `success`，绝不使用缺少 `d` 的 `complete`）。

## 4. 五级深拷贝无损与有界字节压封（`100..16,500 B`）

序列化固定采用 UTF-8 无多余空格格式（`ensure_ascii=False, separators=(",", ":")`），仅在 `copy.deepcopy(payload)` 副本上执行，**严禁删除任何契约根键、23 项锚点根键、`files[i].permissions` 或 `verification.checks`**：
- **Tier 1**：仅移出既非契约键又非 23 项锚点根键的多余键；
- **Tier 2a/2b**：零信息损失去除跨块重复子字段（精简 `files` 内嵌 `metadata`、`state` 重复哈希、`rollback_manifest` 内嵌操作数组、`manifest` 冗余列；仅在仍超限时将 `files[i].permissions` 字典收敛为八进制串如 `"0644"`，保留键名）；
- **Tier 3/3b**：收敛 `verification.checks` 为紧凑 `{check, pass}`（保持 `passed` 严格一致），精简 `quarantine_recovery` 冗余说明与超长辅助列表；
- **Tier 4**：有界截短超长自由文本答复/报告（保持引文仍为原文连续子串）；
- **Tier 5（63–300+ 文件超大规模兜底）**：按优先级有界裁剪大列表（全量优先保留异常件、检疫件、失败件与版本链成员，末尾追加 `{"_truncated":true,"shown":...,"total":...,"full_ledger":"manifest.csv"}` 指针），确保任意规模批次均满足 `100..16,500 B` 且全锚点完备。

## 5. 第 2 步可选策展守恒验真与第 3 步无损合入（`finalize --autofix` / `check`）

- 第 2 步按需并行写入 `/app/work/vault_curate_payload.json`（`<= 8,000 B`）与/或 `/app/work/vault_archive_report.md`（`<= 8,000 B`）。
- 第 3 步 `finalize --autofix` 逐项验证：外键真实性（文件名、`chain_id`、`question_id`）、逐字引文精确子串匹配、数字/单位/有效数字/不等式/否定词守恒、零外部 DOI/私密路径/AI 免责声明/占位残留；违规单字段精准回滚或净化且不阻断合入，所有合规内容自动写入 `metadata.json`、`versions.json`、`quarantine.json`、`run-review.md` 与 `result.json`；若第 2 步文件缺失、为空或畸形，则无损保留第 1 步完整正向成品并退出码 `0`。
- `python3 -B /skills/weekly-skill/scripts/run_skill.py check` 独立校验 JSON 可解析性、契约根键覆盖率、合法终态、`verification.passed` 与 `checks` 一致性以及逐字引文与数字守恒。
