---
name: oais-research-vault-archiver
description: 面向科研项目数据移交、档案编目与版本治理任务，按 ISO 14721 (OAIS) 信息包框架与 Dublin Core 著录体系实施只读采集、内容摘要聚类、有向无环谱系重建、异常检疫隔离及契约压缩封装，交付 /app/output/result.json（<=19.5 KB）与完整磁盘验真台账。
---

# 科研档案库入库与谱系治理引擎（`oais-research-vault-archiver`）

## 执行指令（两步闭环，严禁目录试探与手改结果 JSON）

请勿执行 `ls`、`find`、`cat` 遍历或另起脚本扫描目录，亦勿查阅 `oais_vault_kit/` 源码或手工编辑 `/app/output/result.json`。全程直接通过标准入口 `scripts/run_skill_safe.py` 闭环完成：

### 第一步：首轮立即执行确定性归档入库
```bash
python3 -B /skills/weekly-skill/scripts/run_skill_safe.py ingest --input /input --work /app/work --out /app/output --byte-cap 19500
```
命令单次完成：输入目录只读快照（预存全部文件长度、修改时间戳与摘要）、逐字节分块计算 `SHA-256`（超 64 MiB 切换前缀指纹并标记 `hash_truncated`）、异常检疫分流、五级 Dublin Core 著录提取、精确/近重复与同 DOI 聚类、三色深度优先判环加 Kahn 堆拓扑排序、`O_CREAT|O_EXCL` 独占写入 `/app/output/library/`、实盘二次摘要验真，以及生成紧凑简报 `/app/work/vault_brief.md` 与首批 `/app/output/result.json`（总长严格 `<= 19,500 B`，标准输出 `<= 1.5 KB`）。

### 第二步：查阅简报并按需写入补丁（可选）
仅需以 `read_file` 打开 `/app/work/vault_brief.md` 与 `/input/task.md`。若全部契约字段与工单检索问答已准确齐备，直接进入第三步；仅当需要润色摘要、优化某条问答措辞或填充自定义未映射契约键时，向 `/app/work/agent_patch.json` 写入：
```json
{"report": "精炼中文交付总结", "answers": {"Q1": "仅基于原文引文数值的清晰答复"}, "custom_fields": {}}
```
系统会在合入阶段强制校验数值守恒与原文逐字子串归属；任何偏离原文数字或篡改底层哈希台账的内容均会被自动拒收。

### 第三步：终检验真、压缩封装并立即结束
```bash
python3 -B /skills/weekly-skill/scripts/run_skill_safe.py verify --input /input --work /app/work --out /app/output --byte-cap 19500
```
完成第一步（或写入可选 `agent_patch.json`）后应立即执行此 `verify` 命令：自动重扫 `/input` 验证前后摘要零变更（`inputs_modified=false`）、合入经校验补丁、逐件重算磁盘目标摘要、校验 `output_contract` 根层全键覆盖与类型一致、按契约合法集合定态、执行无损分级压紧确保 `result.json <= 19,500 B` 并刷新中文 `run-review.md`。当终端 JSON 返回 `"ok":true` 且 `"within_budget":true` 时，即刻停止工具调用并输出简明中文交付小结；零冲突保持诚实空数组 `conflicts=[]`，切勿因空数组反复循环重跑。

## 交付产物与契约映射（`/app/output/`）

- `result.json`：紧凑 UTF-8 编码（`<= 19,500 B`），根层直接放置 `case_id`、`status`、`status_reason` 及 `/input/case.json` 中 `output_contract` 声明的全部顶层键，外加 `verification`、`uncertainty`、`missing_information`、`change_log`。
- `library/`：独占拷贝生成的实体档案树；当前有效版按 `{project}/{category}/{filename}` 落盘，历史被替代版归入 `_archive/`，有效侧车入 `_metadata/`，检疫异常件隔离于 `_quarantine/`（严禁 0 字节或损坏件渗入 `data/`）。
- 配套台账：`manifest.csv`（全量 10 列源至目标验真表，完整保留 `materials/` 等相对前缀）、`quarantine.json`（检疫清单与恢复指引）、`metadata.json`（Dublin Core 五级出处索引与书目键表）、`versions.json`（重复组、同 DOI 组与无环谱系链）、`operations.jsonl`（无系统时钟递增序日志）、`rollback.json`（只登记本次新建文件的撤销操作）、`run-review.md`（无占位符中文复核报告）。

## 档案治理七项铁律

1. **输入绝对只读**：前后两次全目录摘要比对保证 `inputs_modified=false`；绝不跟随符号链接（登记 `skipped(symlink)`），绝不改写或移动源数据。
2. **全量入账与检疫隔离**：每个输入文件（含损坏 `.meta.json` 侧车与空占位件）均完整记入台账；精确区分 `ZERO_BYTE`、`MALFORMED_SIDECAR_JSON`、`CORRUPT_PDF`、`ENCRYPTED_PDF` 与 `SCAN_NO_TEXT_LAYER`，原始字节保真存入 `_quarantine/` 且元字段严守 `null`。
3. **内容摘要唯一判重**：仅对可读、非空且未截断的完整 `SHA-256` 聚类，遵循 `keep_all_no_delete` 全员落库不删源；0 字节文件绝不编入重复组。
4. **无环版本谱系（3-Color DFS + Kahn）**：先将同摘要镜像折合为等价节点，再融合行政备注、侧车 `supersedes` 与标题干修订秩构图；遇到循环指向时确定性破环并记入 `conflicts(version_dag_cycle_broken)`，同干跨目录无标识异内容记 `stem_ambiguity`。
5. **独占防覆写与编码规范**：采用 NFC 规范化并安全替换非法字符（保留中文）；路径碰撞一律追加 `__<sha8>` 后缀并标 `silent_overwrite=false`，复制后立即重读磁盘验算 `target_sha256`。
6. **五级元数据溯源与原文问答**：按 `paired_sidecar > metadata_table > bibtex_index > document_content > filename > case_json` 提取 Dublin Core 著录；问答须绑定真实 `source_rel` 与逐字 `verbatim_quote`，无据可查则标 `insufficient_evidence`。
7. **三态诚实定级**：全部可读文件落盘验真、无声明缺失/不可读/拷贝失败/截断哈希且问答有据时，优先采用契约正向完成态（`answered`/`complete`/`success`），绝不对可解案例误降 `partial`；存在真实缺损时标 `partial`；`case.json` 损坏标 `failed`；语料为空标 `insufficient_input`。

## 三态决策与异常分流速查表

| 场景或异常类型 | 处置策略与落盘路径 | `status` 判定影响 |
| --- | --- | --- |
| 全部可读件验真通过、异常件已合规检疫且问答有据 | 正常落盘 `library/` 与 `_quarantine/`，全量台账齐备 | 匹配契约正向值（`answered` / `complete` / `success`） |
| `ZERO_BYTE` / `MALFORMED_SIDECAR_JSON` / `CORRUPT_PDF` | 保留原始字节入 `{project}/_quarantine/` 与 `quarantine.json`，严禁进 `data/`，元数据为 `null` | 合规检疫不降级；完整计入清单 |
| `ENCRYPTED_PDF` / `SCAN_NO_TEXT_LAYER` | 隔离至 `_quarantine/` 并记录离线解码或 OCR 建议，不猜正文 | 合规检疫不降级；写明 `uncertainty` |
| 存在真实缺失 `declared_files`、不可读文件、拷贝失配或超 64 MiB 截断 | 显式入账 `skips` / `missing_information` 与 `status_reason` | 标为 `partial`（绝不宣称全部完成） |
| `case.json` 缺失或损坏 / 语料目录为空 | 仍输出结构合法的 `result.json`，进程退出码保持 `0` | 分别标为 `failed` / `insufficient_input` |

## 适用边界与参考文档

- 严禁联网拉取作者或 DOI、严禁臆测扫描 PDF 文字、严禁删源或写入外部数据库；可选解析库（`fitz`/`pypdf`/`docx`）全部带 `ImportError` 保护及纯标准库回退。
- 详细规则查阅：`references/oais-archival-rules.md`（OAIS/检疫/DAG 细则）、`references/contract-schema-guide.md`（契约形态与 19.5 KB 压缩层级）、`environment/resources.yaml`（运行声明）。
- 离线自检与兼容模式：`python3 -B /skills/weekly-skill/scripts/run_skill_safe.py selftest`；单文件契约模式支持 `--case /input/case.json --output /app/output/result.json`。
