---
name: research-archive-lineage-steward
description: 面向科研项目数据移交、散乱文件归位、元数据溯源、内容指纹判重与有向无环版本治理；基于 OAIS (ISO 14721) 与 Dublin Core 体系只读采集并独占落盘至 /app/output/library/，同步交付 <=19.5 KB 契约齐备 /app/output/result.json 及全套实盘核验台账（manifest.csv、quarantine.json、metadata.json、versions.json、operations.jsonl、rollback.json、run-review.md），严守输入只读与永不覆写删源。
---

# 科研资料归档与版本谱系治理引擎（`research-archive-lineage-steward`）

## 适用场景、触发边界与禁区

本技能解决科研结题移交、仪器数据归整与多版本文稿交接中的断链问题：对混杂原始数据、修订稿、改名镜像、中文/符号笔记、侧车 JSON、书目库及空/损文件的目录，以**字节 `SHA-256` 为唯一内容判据**完成只读盘点、异常检疫、无环定序与可回滚落库。

- **标准触发**：要求盘点文件/目录/权限、按规则归位、抽取带出处元数据、按内容判重与梳理版本替代链、完成原文检索问答，并记录跳过、冲突、检疫与恢复步骤。
- **边界处置**：仅需诊断建议或缺乏正文仅剩文件名时，给逐条可核盘点（不臆造元数据）；输出不可写或 `--dry-run` 时如实标 `mode=dry_run` 或 `blocked`/`partial`，严禁把计划写成已落库。
- **严格不适用**：禁止联网查作者/期刊/DOI；禁止对扫描件猜 OCR 文字（仅题面显式指令调用 `ocr-tool` 时方可用）；禁止删源、删重复件或删旧版；禁止覆写目标、写数据库/对象存储或改版权授权。

## 两步标准执行闭环（零目录试探，脚本直通落库）

执行阶段请勿用 `ls`/`find`/`cat` 手工遍历目录或手改 `/app/output/result.json`，直接调用 `scripts/run_skill_safe.py` 闭环交付：

### 步骤一：首轮单次完成只读采集、检疫落库与契约初封

```bash
python3 -B /skills/weekly-skill/scripts/run_skill_safe.py ingest --input /input --work /app/work --out /app/output --byte-cap 19500
```

单次调用顺序执行全部九个确定性治理阶段：
1. **契约与根路径解析**：读取 `/input/case.json`（兼容字典、JSON Schema `properties+required`、`{fields:...}` 及数组四种 `output_contract` 形态，识别 `materials`/`input_dir`/`data_dir`/`files`/`materials_dir`/`corpus_dir` 别名；`case.json` 缺损仍扫描语料并标 `failed`）。
2. **源盘不可变快照**：落盘前抓取输入全树 `(bytes, mtime_ns, sha256)` 摘要基线；深度优先、字典序升序遍历，不跟随符号链接（记 `skips(symlink)`），排除根部 `case.json`/`task.md` 及 `.git`/`__pycache__`/`node_modules`/`.venv`/`.cache`。
3. **流式指纹与上限守卫**：1 MiB 分块算 `SHA-256`，超 64 MiB 切前缀指纹标 `hash_truncated=true`（不进判重/版本，写 `uncertainty`）；0 字节单独计数并进检疫、不进重复组；不可读文件仍进清单（`sha256=null`, `readable=false`, `skips(unreadable)`）。
4. **六级 Dublin Core 溯源**：依 `paired_sidecar(high) > metadata_table(high，兼容 {"files":{...}} 与 CSV) > bibtex_index(medium) > document_content(medium，含 PDF/DOCX) > filename(low) > case_json(high，默认仅继承 project/instrument，仅 apply_to_all=true 时继承其余字段)` 填报；取不到守 `null` + `source=null` + `confidence=0` 并进 `unresolved_metadata`。
5. **判重与无环谱系**：仅以可读非空完整 `SHA-256` 聚类重复组（`reclaimable_bytes` + `action=keep_all_no_delete`）；折叠镜像后融合行政备注、侧车 `supersedes`、五条件标题干修订秩（含同目录大小写/NFC 例外）及同 DOI 文稿构图，经 3 色 DFS 确定性破环与 Kahn 最小堆拓扑确认 `dag_acyclic=true`；跨目录同干无标记异内容记 `conflicts(stem_ambiguity)`。
6. **规范命名与防覆写**：对目标实施 Unicode NFC、替换 `<>:"/\|?*#%` 与控制符、折叠空白、小写扩展名、避让 Windows 保留名（`CON`/`PRN`/`AUX`/`NUL`/`COM1-9`/`LPT1-9`）、主干限 120 字符（`length_capped`）、路径限 240 字符，**永不改源文件名**；碰撞或遇异哈希/目录循环追加 `__<sha8>`、`_2`、`_3` 并标 `silent_overwrite=false`。
7. **检疫分流与独占拷贝**：当前版入 `{project}/{category}/`，旧版入 `{project}/_archive/{category}/`，有效侧车入 `{project}/_metadata/`，异常件（`ZERO_BYTE`/`MALFORMED_SIDECAR_JSON`/`CORRUPT_PDF`/`ENCRYPTED_PDF`/`SCAN_NO_TEXT_LAYER`）原字节入 `{project}/_quarantine/`（严禁入 `data/`）；强制只复制（`allow_move` 打开也不删源并记 `uncertainty`），`O_CREAT|O_EXCL` 独占写入并保留时间戳，写后重算 `target_sha256`（不符即删新建目标记 `failed`）。
8. **实盘复核与抽查**：重算全部落库文件哈希、抽取 >=3 件（必含中文/空格/特殊名）独立复核、重扫 `/input` 验证 `inputs_modified=false`，写出配套台账与 `/app/work/vault_brief.md`。
9. **紧凑契约封装与自检**：内置核查契约键与原文引文数值守恒，五级深拷贝无损压缩锁定 `/app/output/result.json <= 19,500 B`（stdout `<= 1.5 KB`）。

### 步骤二：复阅简报并按需微调补丁（可选）

用 `read_file` 打开 `/app/work/vault_brief.md` 与 `/input/task.md`。若契约字段、版本链、检疫与问答均准确完整，直接进入步骤三；仅当需润色摘要、优化问答或填未映射契约键时写 `/app/work/agent_patch.json`：

```json
{"report": "精炼中文交接摘要", "answers": {"Q1": "严格基于原文引文数值的答复"}, "custom_fields": {}}
```

合入补丁时会强校验全部数字源自原文或核验统计量，偏离数字自动拒收。

### 步骤三：终检验真、自检并立即结束

```bash
python3 -B /skills/weekly-skill/scripts/run_skill_safe.py verify --input /input --work /app/work --out /app/output --byte-cap 19500
python3 -B /skills/weekly-skill/scripts/run_skill_safe.py check --result /app/output/result.json --input /input --materials /input/materials
```

`verify` 幂等复核（同摘要既有目标标 `already_present` 不膨胀输出）、合入补丁、重验输入零改动并刷新 `run-review.md`；`check` 复核契约根键、状态枚举、验证一致性与逐字引文。终端返回 `"ok":true` 与 `"within_budget":true` 后**立即停止调用**并输出中文小结；零冲突保持诚实空数组 `[]`，切勿反复重跑。

## 六条守恒回读铁律与契约保真准则

| # | 治理维度 | 硬性不变量 |
| --- | --- | --- |
| 1 | 源目录只读 | 运行前后 `/input` 全部文件 `bytes`/`mtime`/`sha256` 严格一致，`inputs_modified=false` |
| 2 | 不删不覆写 | 严禁删除任何源文件、重复件或旧版；碰撞仅加 `__<sha8>(_2)` 且 `silent_overwrite=false` |
| 3 | 判定可回查 | 每条重复、版本、冲突与改名均能按 `sha256`、`stem_key`+秩或原文 `source` 回溯原件 |
| 4 | 未知守 `null` | 取不到的字段写 `null` + `source=null` + `confidence=0` 并进 `unresolved_metadata` |
| 5 | 引文数字守恒 | 问答引文须为材料逐字子串；统计/测量数字须可回溯至清单或原文，杜绝臆造 |
| 6 | 重复旧版留存 | 重复组 `action=keep_all_no_delete` 全员落库；被替代版本入 `_archive/`，非清理动作 |

- **契约保真三条**：
  1. **枚举与类型保真**：严格匹配 `output_contract` 声明的类型与合法 `status` 集合；
  2. **根层直接镜像**：声明的契约键按原名平铺于 `result.json` 根层，不藏匿于嵌套节点；
  3. **终检重读守卫**：经 `check` 确认无 `null`/`TODO`/`pending`/`未产出` 占位，且 `files[i].permissions` 与 `verification.checks` 永不丢失。

## 输入输出与唯一对账口径（`/app/output/`）

- **输入**：`/input/case.json`（`case_id`/`id`、`output_contract`、资料根别名、`required_metadata`、`declared_files`、`aliases`、`administrative_notes`、`policy`）、`/input/task.md`、`/input/materials/**`（文本/CSV/BibTeX/DOCX/PDF、sidecar 与全局元数据表）。工作目录 `/app/work`。
- **交付产物**：
  - `result.json`（`<= 19,500 B`）：根层镜像全部契约键 + `case_id` + `status` + `verification`/`uncertainty`/`missing_information`/`change_log`。
  - `library/` 及七份台账：`manifest.csv`（10 列：`source_rel,bytes,mtime,sha256,category,target,action,status,target_sha256,hash_truncated`）、`quarantine.json`、`metadata.json`（含 Dublin Core 与 `coverage`）、`versions.json`、`operations.jsonl`（递增 `seq`，无时钟）、`rollback.json`（`created_files` 仅含 `status=applied`）及 `run-review.md`（含命令、模式、状态、计数、PASS/FAIL 表、>=3 件独立抽查、限制与回滚步骤）。
- **唯一对账等式**：`len(manifest.csv) == len(inventory)`；`library/ 文件数 == len(state) == manifest 中 target 非空且 status ∈ {applied, keep_existing, already_present} 的条数`。

## 交付前七项自检门禁（写入 `verification.checks`）

1. **契约根键完整**：所有 `output_contract` 键在根层存在且无占位；无缺口时 `conflicts`/`skips` 写 `[]` 属实质结论。
2. **结构合法与安全**：`case_id` 与输入一致，`result.json` 可解析且 `<= 19,500 B`，无令牌或私密路径泄露。
3. **清单与目标唯一**：`manifest.csv` 行数等于 `inventory`；可读件均有 64 位 `sha256`；`target` 大小写不敏感唯一。
4. **实盘与只读对账**：`library/` 文件数、`state` 与落库清单三方吻合；全部目标哈希复算一致；输入零改动。
5. **独立抽查覆盖**：抽查 >=3 件落库文件（含中文/空格/特殊名）重算 `sha256`；重复与版本成员可回查。
6. **六要素与出处回溯**：文件类型、元数据、目录层级、重复、版本差异、权限与来源齐备；非 `null` 字段可回查出处。
7. **状态定级诚实**：零真实缺损且问答有据才用正向完成态；有不可读/缺失/截断/超限/失败/`dry_run` 必标 `partial`；**有任何真实缺损严禁宣称全部完成**。

## 异常分级、上限触发与三态退路表

| 场景 / 异常症状 | 确定性处置与落盘路径 | 对 `status` 影响 |
| --- | --- | --- |
| 全部可读件验真通过、异常件合规检疫且问答有据 | 正常落库 `library/` 与 `_quarantine/`，全量台账对账一致 | 匹配契约正向态（`answered`/`complete`/`success`） |
| `ZERO_BYTE` / `MALFORMED_SIDECAR_JSON` / `CORRUPT_PDF` | 原字节入 `{project}/_quarantine/` 与 `quarantine.json`，严禁入 `data/`，字段守 `null` | 合规检疫不降级；完整入账并写恢复指引 |
| `ENCRYPTED_PDF` / `SCAN_NO_TEXT_LAYER` | 隔离至 `_quarantine/`，标注离线解密或授权 OCR 建议，不猜正文 | 合规检疫不降级；同步写明 `uncertainty` |
| `orphan_sidecar` / 正文抽取不可用 | 保留字节归档，显式记 `skips`/`uncertainty`，缺失字段守 `null` | 如实记录于 `uncertainty`，不臆造补齐 |
| 无权限 / 被占用文件 | 进 `inventory`（`sha256=null`, `readable=false`）并记 `skips(unreadable)` | 标 `partial`，退出码 `0` |
| 超 64 MiB 大文件 | 只算前 64 MiB 前缀，标 `hash_truncated=true`（不进判重/版本） | 标 `partial` 并写 `uncertainty` |
| 深度(>32) / 文件超限(>5000) / 空目录 / 符号链接 / `declared_but_missing` | 分别记 `depth_cap`/`file_cap_reached`/`empty_directory`/`symlink`/`declared_but_missing` | 触限或真实缺失标 `partial`，不静默忽略 |
| 中文 / 空格 / 特殊字符 / Windows 保留名 / 主干>120 或路径>240 | 仅规范目标路径并记 `renamed`（含 `length_capped`），源文件不动 | 正常归档并记入 `renamed` |
| 目标碰撞 / 既有异哈希 / 目标为目录 / 同干跨目录歧义 | 循环加 `__<sha8>(_2)` 或记 `stem_ambiguity`，恒标 `silent_overwrite=false` | 显式入账 `conflicts`，绝不静默覆写 |
| 复制后哈希不符 | 删除本次新建目标并记 `failed`，源文件不动 | 标 `partial` 并列明失败项 |
| `case.json` 缺损 / 输出不可写 / 语料空 / 预算告急 / 异常 | 不可写改落 `/app/work/result.json`；结构化兜底，退出码恒 `0` | 分别标 `failed` / `blocked` / `insufficient_input` / `partial` |

## 预算控制、确定性与运行时依赖

- **执行预算**：遵循 64 请求 / 900 秒 / 单次 16384 tokens 上限，近 58 请求或 800 秒时立刻收敛并保存诚实 `partial` 产物；哈希与清单优先于叙述。
- **确定性与幂等**：零 wall-clock/随机数/无序集合迭代；输出按路径/摘要/标题干排序；同输入重跑已有同摘要目标记 `already_present` 不增长。
- **依赖与兼容模式**：核心仅用 Python 3.10+ 标准库、不联网；可选库（`fitz`/`pypdf`/`docx`）带 `ImportError` 守卫与标准库回退（平台运行时 `pdf-text-tool`/`office-renderer` 以环境声明为准）。支持 `selftest`、`--dry-run` 及 `--case ... --output ...`。

## 参考手册与最小演示索引

| 文件路径 | 查阅时机与覆盖内容 |
| --- | --- |
| `references/archival-ingest-and-lineage.md` | 五项上限、检疫矩阵、六级 Dublin Core 溯源、修订秩、3 色 DFS+Kahn 及 `O_EXCL` 规则 |
| `references/contract-fidelity-and-budget.md` | 四种 `output_contract` 形态、完整别名表、三态枚举、五级 19.5 KB 压封与数值守恒 `check` |
| `references/quality-audit-and-recovery.md` | 六要素质检门、四条对账等式、十六项失败模式退路与复核者六步核验流程 |
| `examples/walkthrough-example.md` | 同步辐射 XANES 12 文档纯文本教学样例（`examples/synchrotron_beamline_vault_demo/`）完整调用与示意输出 |
