---
name: research-archive-lineage-steward
description: 面向科研结题交接与长期保存的 OAIS (ISO 14721) + Dublin Core 归档与无环版本谱系治理技能；单条 prepare 命令即刻产出完整正向终态 result.json (<=16.5 KB)、library/、全套七份台账与两份紧凑卷宗，配合 5 轮直通流程无损合入语义策展并输出 DONE_STOP_NOW 收敛。
---

# 科研资料归档组织与无环谱系治理（`research-archive-lineage-steward`）

## 五轮直通执行表（目标 `<= 6` 轮与 `< 120s`）

| 轮次 | 执行动作 | 说明（省时直通要点） |
| --- | --- | --- |
| **Turn 1** | 阅读本 `SKILL.md` | 本文件精简可读，单次读取即掌握全流程 |
| **Turn 2** | 执行 `prepare` 命令 | 无需提前遍历 `/input/*`；`prepare` 自动采集 `case.json`、`task.md`、`output_contract` 与全部原文片段，一次生成完整正向基线、全套台账与 **2 份** 紧凑卷宗 |
| **Turn 3** | 并行 `read_file` 两份卷宗 | 同轮读取 `/app/work/vault_dossier_01.md` 与 `/app/work/vault_dossier_02.md`（每份 `<= 6,800` 字符，一次读全）；无需查阅 `/skills/weekly-skill/` 源码或 `/app/output/result.json` |
| **Turn 4** | 并行 `write_file` 两份策展稿 | 直接依据两份卷宗中的核验计数、演化差异与逐字原文，写出 `/app/work/vault_curate_payload.json`（`<= 8,000 B`）与 `/app/work/vault_archive_report.md`（`<= 8,000 B`），无需预先跑脚本验算 |
| **Turn 5** | 执行 `finalize --autofix` | 终端返回 `"verified_all": true` 与 `"signal": "DONE_STOP_NOW"` 后立即停止全部工具调用，向用户给出简明中文交付小结 |

## 核心命令与三步流程

### 步骤 A（Turn 2）：确定性只读采集、落库与两份卷宗生成

```bash
python3 -B /skills/weekly-skill/scripts/run_skill.py prepare --input /input --work /app/work --out /app/output --byte-cap 16500
```

`prepare`（兼容 `/input/case.json`、`/input/input.json`、`environment/cases/*/input.json` 及 `--case/--output`）单独运行即返回退出码 `0`，直接落盘完整、通过自检审计的 `/app/output/result.json`（健康及合规检疫语料输出 **`completed`** 或契约指定的 `answered`/`success`，体积 `100..16,500 B`，25 文件以内核心数组零截断）、`library/` 与七份配套台账，并生成两份紧凑卷宗 `/app/work/vault_dossier_01.md` 与 `/app/work/vault_dossier_02.md`：

- **只读盘点与上限**：落盘前建立 `/input` 整树 `(bytes, mtime_ns, sha256)` 不可变快照；不跟随符号链接；流式 1 MiB 块计算 `SHA-256`（64 MiB 前缀窗口、5000 文件数、32 层深度上限）。
- **六级 Dublin Core 溯源**：按 `paired_sidecar > metadata_table > bibtex_index > document_content > filename > case_json` 提取并记录出处，未知字段保持 `null` 并入 `unresolved_metadata`。
- **对称/有向分离的无环版本图**：完整非空 `SHA-256` 聚类重复组（`keep_all_no_delete` 全员落库）；`alias_of`/`duplicate_of`/`mirror_of`/`same_as` 独立归入 `symmetric_relations` 不注入有向边；`supersedes`/`derived_from`/修订秩/同 DOI 演化边经 3 色 DFS 拆环与 Kahn 拓扑校验（`dag_acyclic=true`）；跨目录无标记同干异容登记 `conflicts(stem_ambiguity)`。
- **检疫隔离与独占复制**：`ZERO_BYTE`、`MALFORMED_SIDECAR_JSON`、`CORRUPT_PDF`、`ENCRYPTED_PDF`、`SCAN_NO_TEXT_LAYER` 原字节隔离至 `_quarantine/` 并附离线恢复指引（零字节不进 `data/`）；碰撞追加 `__<sha8>(_2)`（`silent_overwrite=false`），以 `O_CREAT|O_EXCL` 独占写入并重算 `target_sha256`、独立抽查 `>=3` 件。

### 步骤 B（Turn 3–4）：并行读卷宗并并行写入语义策展

并行 `read_file` 两份卷宗后，直接基于卷宗内的核验事实与逐字摘录，并行 `write_file` 以下两份文件（常规可读格式即可，每份 `<= 8,000 B`）：

1. **`/app/work/vault_curate_payload.json`**（合法 UTF-8 JSON）：

```json
{
  "curation_taxonomy": {
    "scheme_rationale": "基于语料结构与 OAIS 规范的目录组织依据",
    "topic_clusters": [{"cluster": "主题簇名称", "folder": "library/...", "tags": ["标签"], "files": ["materials/..."]}]
  },
  "lineage_rationale": [{"chain_id": "VER-001", "current": "materials/...", "rationale": "依据差异与备注说明定稿演进脉络"}],
  "conflict_and_quarantine_notes": [{"item": "materials/...", "category": "quarantine", "governance_action": "非破坏消歧或离线恢复建议"}],
  "workorder_answers": [{"question_id": "Q1", "answer": "基于卷宗计数与原文的完整答复", "source_rel": "materials/...", "verbatim_quote": "卷宗内逐字原句"}],
  "report_summary": "自然流畅的中文归档交接核心摘要",
  "contract_enrichments": {}
}
```

2. **`/app/work/vault_archive_report.md`**（中文或中英双语 Markdown）：简明阐述目录分类逻辑、字节判重（`keep_all_no_delete`）、对称/有向分离的无环版本谱系、元数据出处与空值边界、同名冲突消歧、扫描件/受损件离线恢复指引与无损回滚要点；数值与引文以卷宗为准，不添加外部 DOI、宿主机路径或 `TODO`/`TBD` 占位词。

### 步骤 C（Turn 5）：无损合入封签与即刻停机

```bash
python3 -B /skills/weekly-skill/scripts/run_skill.py finalize --autofix --input /input --work /app/work --out /app/output --byte-cap 16500
```

`finalize --autofix`（另备 `check` 与 `selftest`）自动复核 `/input` 零改动（`inputs_modified=false`），将两份策展成果平滑合入 `metadata.json`、`versions.json`、`quarantine.json`、`run-review.md` 与 `/app/output/result.json`（保留 `applied` 与 `rollback.json` 一致，体积 `<= 16,500 B`）；若策展文件省略或部分未命中，自动无损保留 `prepare` 完整正向成品并退出码 `0`。收到 `"verified_all": true` 与 `"signal": "DONE_STOP_NOW"` 即刻收敛回答用户。

## 六条守恒准则与必交成品

| # | 维度 | 核心不变量 |
| --- | --- | --- |
| 1 | 源盘只读 | 全流程 `/input` 字节/时间戳/`SHA-256` 零变动，`inputs_modified=false` |
| 2 | 零删零覆盖 | 重复组 `keep_all_no_delete` 全员落库、旧版入 `_archive/`；碰撞加 `__<sha8>(_2)` 且 `silent_overwrite=false` |
| 3 | 对称有向分离 | `alias_of`/`duplicate_of` 归对称关系不进有向边；有向演化边经 3 色 DFS+Kahn 保证 `dag_acyclic=true` |
| 4 | 扫描件非降级 | `SCAN_NO_TEXT_LAYER` 及破损/零字节件原字节隔离至 `_quarantine/`，健康归档恒守正向终态 |
| 5 | 事实引文一致 | 逐字引文取自卷宗原文，数值计数与核验台账一致，未知元数据恒守 `null` |
| 6 | 根层契约完备 | 全部 `output_contract` 键与 23 项锚点平铺于 `result.json` 根层且 `<= 16,500 B` |

- **必交成品（`/app/output/`）**：`result.json`（`100..16,500 B`）、`library/`、`manifest.csv`（10 列）、`quarantine.json`、`metadata.json`、`versions.json`、`operations.jsonl`、`rollback.json`、`run-review.md`。
- **硬对账公式**：`len(manifest.csv) == len(inventory)`；`library/` 实体文件数 `== len(state) == manifest` 中非空 `target` 且状态为 `applied`/`already_present` 的条数。
- **交付状态**：健康归档（含合规检疫的扫描 PDF/零字节/破损件）均输出 `completed`（或契约优先 `answered`/`success`）；真实运行受限（无权限/超限/拷贝失败/`declared_but_missing`/`--dry-run`）如实记入 `skips`/`uncertainty` 与 `status_reason`；输入缺失/不可写/空语料结构化兜底 `failed`/`blocked`/`insufficient_input` 且退出码 `0`。

## 依赖与参考手册

核心仅依赖 Python 3.10+ 标准库、离线零外网、零随机数、零 wall-clock（可选 `fitz`/`pypdf`/`docx` 均带 `ImportError` 守卫与标准库回退）：

- `references/archival-ingest-and-lineage.md`：盘点上限、检疫矩阵、六级 Dublin Core 溯源与 3 色 DFS+Kahn 规范；
- `references/contract-fidelity-and-budget.md`：四类契约形态、别名映射与 16.5 KB 五级压封规则；
- `references/quality-audit-and-recovery.md`：六要素质检门、对账公式与独立复核六步流程；
- `examples/walkthrough-example.md`：同步辐射 XANES 12 文档纯文本教学样例完整调用示意。
