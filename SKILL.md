---
name: ziliao-archive-steward
description: 面向科研结题与跨课题组移交场景，对混杂原始数据、论文草稿、终稿副本、书目库、行政版本备注及损坏/空文件的资料批次执行只读盘点、流式 SHA-256 判重、无环版本谱系重建、独占复制归档与可回滚交付，产出严格符合契约且体积受控的 /app/output/result.json 及全套可独立复核的归档台账。
---

# 科研资料归档与版本谱系管家（`ziliao-archive-steward`）

## 核心工作流（严禁探路命令、临时探测脚本或读取工具源码）

全程禁止执行 `ls`、`find`、`head`、`cat`、`python3 -c` 探测目录或编写临时遍历脚本，也禁止阅读 `bin/*.py`、`scripts/*.py` 或 `ziliao_archiver/*.py` 源码。按以下三阶段在 4–6 轮内闭环交付：

### 阶段一：确定性摄取、定版与独占落库（第 1 轮必须立即执行）
```bash
python3 -B /skills/weekly-skill/bin/ziliao_cli.py intake --input /input --work /app/work --out /app/output
```
- 全程只读扫描 `/input`，预先记录全部输入文件的 `(bytes, mtime_ns, sha256)` 不可变基线；符号链接仅记 `skipped(symlink)` 绝不追踪；空目录、缺失声明文件、深度上限（32）与文件数上限（5000）均显式入账。
- 按 1 MiB 分块计算 `SHA-256`，超 64 MiB 切换前缀指纹并标 `hash_truncated=true`（不参与判重与版本聚类）；0 字节、损坏/加密/无文本扫描 PDF 及畸形 sidecar 单独检疫分流，不编造正文或元数据。
- 以 `O_CREAT|O_EXCL` 二进制独占模式复制到 `/app/output/library/` 并逐件重算目标 `SHA-256`，落盘 `manifest.csv`、`metadata.json`、`versions.json`、`quarantine.json`、`operations.jsonl`、`rollback.json` 及紧凑简报 `/app/work/archive_dossier.md`。**本阶段刻意不预先写出空壳 `result.json`。**

### 阶段二：紧凑简报精读与语义精修（第 2–4 轮）
1. 仅用 `read_file` 读取 `/app/work/archive_dossier.md` 与 `/input/task.md`，并按工单检索问答需要定向读取对应 `/input/...` 原始文档；**不要手工抄录或导出 `manifest.csv`/`rollback.json`/`versions.json`**，所有法证台账已由阶段一自动锁定在 `/app/work/intake_facts.json`。
2. 用 `write_file` 将语义精修载荷写入 `/app/work/curation_draft.json`（仅填工单问答 `workorder_answers`、中文摘要 `report` 及其他自定义语义契约键）：
   - 每条工单问答须包含可回查的 `source_rel` 定位与原文逐字引文（`verbatim_quote`），绝不编造原文不存在的数值；
   - 零冲突或零跳过时保持诚实空数组 `[]`，不捏造凑数条目；如需补充专项复核说明，可同步写入中文 `/app/output/run-review.md`。

### 阶段三：非破坏性终检、自动合并修复与体积压紧（最后必跑）
```bash
python3 -B /skills/weekly-skill/bin/ziliao_cli.py finalize --input /input --work /app/work --out /app/output --autofix
```
- 始终返回退出码 `0`：自动将 `/app/work/curation_draft.json` 与阶段一锁定法证台账合并至 `/app/output/result.json` 根层（覆盖 100% `output_contract` 键并提升嵌套键）、按运行时契约校准 `status` 枚举、对磁盘 `library/` 实盘重算 `SHA-256` 并核验输入零篡改、核验版本 DAG 无环性与逐字引文、执行分层无损压缩确保 `result.json <= 22,528 B`，并生成/核验无占位符的中文 `run-review.md`。
- 看到返回 JSON 中 `"ok": true` 且 `"within_22kb_budget": true` 后，**立即终止一切工具调用**，用简洁中文汇报核心交付指标与限制说明。

## 不可逾越的安全与归档不变量

| 管控维度 | 强制执行规则 |
| --- | --- |
| 输入只读守恒 | 严禁写入、改名、移动或删除 `/input` 任何文件；即便策略请求移动也只执行复制，并在 `uncertainty` 说明；运行前后核验 `inputs_modified=false` |
| 哈希唯一判重 | 仅以完整非空 `SHA-256`（`size > 0` 且 `hash_truncated=false`）做并查集聚类；策略恒为 `keep_all_no_delete`，全员保留落库绝不删源 |
| 无环版本谱系 | 同哈希镜像先折合为等价类再构建有向演进图；结合标题干、修订秩与行政备注运行 Kahn 拓扑排序，遇循环指针确定性破环并记 `version_dag_cycle_broken`，旧版归入 `_archive/` |
| 防覆写与冲突 | 大小写不敏感查重目标路径；已存在同哈希走 `keep_existing/already_present`，异内容或同名碰撞一律追加 `__<sha8>` 并标 `silent_overwrite=false` |
| 元数据五级溯源 | 严格按 `sidecar > metadata_table > content > filename > case_json` 提取字段并记录出处与置信度；无法确认的字段恒写 `null` 并入 `unresolved_metadata` |
| 检疫与回滚台账 | 损坏/加密/空字节/扫描件独立归档检疫且不臆测内容；`rollback.json` 仅登记本次新建且通过校验的 `applied` 文件，支持按清单做减法撤销 |

## 状态枚举与边界判定

- **健康完结**：全部可读文件落库并通过 `SHA-256` 复核、无不可读/声明缺失/截断哈希/复制失败时，严格选用运行时契约允许的正向枚举值（如 `complete`、`success` 或 `answered`）；已妥善检疫归档的扫描件或空占位件不应误判降级为 `partial`。
- **受限完结（`partial`）**：存在不可读文件、缺失 `declared_files`、复制失败、超 64 MiB 截断哈希或上限触发时，必须如实标为 `partial` 并在 `status_reason` 逐项写清原因。
- **失败或输入为空**：`case.json` 缺失或损坏标 `failed`；资料目录为空标 `insufficient_input`；输出目录不可写时回退 `/app/work/result.json` 并标 `blocked`。
- **不适用边界**：不联网检索补全作者/DOI、不对扫描 PDF 猜测 OCR 正文、不物理删除重复或旧版文件、不写外部数据库。

## 渐进参考与离线自检

- 检疫分流、哈希截断与五级元数据规范：`references/oais-checksum-triage.md`
- 并查集判重、Kahn 无环版本图与回滚细则：`references/version-dag-and-rollback.md`
- 动态契约绑定、逐字引文审计与 22 KB 压缩策略：`references/contract-audit-and-budget.md`
- 容器与工具清单：`environment/resources.yaml`；离线六场景自检：`python3 -B /skills/weekly-skill/bin/ziliao_cli.py --selftest`。
