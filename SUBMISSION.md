# 科研资料归档组织与无环谱系治理引擎（`research-archive-lineage-steward`）提交说明

## 一、面向科研交接断链痛点的真实任务

科研项目结题移交、线站谱学数据归集或多作者手稿迭代阶段，原始资料目录往往混杂仪器原始表、多轮修订稿、改名镜像副本、含中文与特殊符号的实验记录、伴随 `.meta.json` 侧车与 BibTeX 书目，并夹带传输中断造成的零字节空表、残缺 JSON 侧车或无文本层的历史扫描 PDF。传统纯文本整理建议或粗糙移动脚本普遍存在四类致命隐患：只输出分类口头方案而未真实落库核验；仅凭文件名判重或覆盖同名异容日志；脱离原文臆填作者/年份/DOI；或对扫描件、无权限及超限文件静默跳过却报告虚假完成态。

本作品采用**第 1 步即完备正向基线 + 三步无损增润协同架构**，把确定性字节采集、哈希判重、无环图求解与独占落库交给纯 Python 标准库引擎（第 1 步单命令即可交付通过全部门禁的完整正向 `result.json` 与七份实体台账），同时产出紧凑分块卷宗供模型在第 2 步按需补充主题分类组织、版本演进研判与治理报告，最后在第 3 步经确定性守恒验真器无损合并封签（缺失/畸形增润文件自动无损保底），交付可独立复跑、可逐字节核对且可无损回滚的 OAIS 归档成品。

## 二、核心三步协同设计与模块化实现

作品由精炼执行规范 `SKILL.md`、四模块治理内核 `archival_steward/`、统一入口 `scripts/run_skill.py`、三份工程参考手册及 12 文档同步辐射教学样例组成（核心零第三方依赖、不联网，可选 `fitz`/`pypdf`/`docx` 全部具备 `ImportError` 守卫与纯标准库回退）：

1. **只读盘点、扫描件识别与六级 Dublin Core 溯源（`archival_steward/corpus_ledger.py`）**：
   - 自动适配 `/input/case.json`、`/input/input.json`、嵌套 `environment/cases/*/input.json`（及 `cases/*/input.json`）与 `--case/--output` 四种目录布局；落盘前建立整树 `(bytes, mtime_ns, sha256)` 不可变快照，深度优先字典序扫描且绝不跟随符号链接；
   - 流式 1 MiB 块计算 `SHA-256`，落实 64 MiB 前缀截断、5000 文件与 32 层深度硬上限；精细识别 `ZERO_BYTE`、`MALFORMED_SIDECAR_JSON`、`CORRUPT_PDF`、`ENCRYPTED_PDF`、`SCAN_NO_TEXT_LAYER` 及不可读文件，并将侧车 `alias_of`/`duplicate_of` 与有向 `supersedes`/`derived_from` 严格分流；
   - 依 `paired_sidecar > metadata_table > bibtex_index > document_content > filename > case_json` 抽取元数据并记录字段出处与置信度，未知字段恒守 `null` 并入 `unresolved_metadata`。
2. **字节判重与对称/有向分离的 3 色 DFS + Kahn 谱系求解（`archival_steward/lineage_engine.py`）**：
   - 仅以完整非空 `SHA-256` 聚类精确重复组（`keep_all_no_delete` 全员保留落库）；
   - 将精确重复及声明的 `alias_of`/`duplicate_of`/`mirror_of`/`same_as` 独立归入 `symmetric_relations` 而不注入有向边，根除重复副本导致伪环的隐患；对 `supersedes`/`derived_from`、五条件标题干修订秩及同 DOI 演化边运行 3 色 DFS 确定性拆环与 Kahn 最小堆校验（`dag_acyclic=true`），跨目录无标记同干异容归入 `conflicts(stem_ambiguity)`。
3. **检疫隔离、独占落库与台账联动（`archival_steward/vault_writer.py`）**：
   - 仅规范化归档目标名（Unicode NFC、非法字符替换、小写后缀、Windows 保留名避让与 120/240 长度截断，源文件零改动）；碰撞自动迭代 `__<sha8>`、`_2` 且 `silent_overwrite=false`；
   - 通过 `O_CREAT|O_EXCL` 独占写入 `library/`（当前定稿、`_archive/`、`_metadata/`、`_quarantine/` 严密分流，杜绝零字节渗入 `data/`），写后全量重算 `target_sha256` 并抽取 `>=3` 件（优先中文/特殊字符名）独立复核；同时支持 `apply_verified_curation_to_ledgers` 无损附加已验真的分类与谱系研判。
4. **分块卷宗、非阻塞守恒验真与 `<= 16.5 KB` 封签（`archival_steward/contract_sealer.py` & `scripts/run_skill.py`）**：
   - 第 1 步 `prepare` 单命令直接产出完整正向基线 `result.json`（健康及合规检疫语料直接输出 `completed`/`answered`，`<= 16,500 B`，25 文件以内核心数组零截断）、全套七份核验台账、`library/` 与两份 `<= 6,800` 字符的紧凑卷宗 `/app/work/vault_dossier_01.md`、`/app/work/vault_dossier_02.md`；
   - 第 2 步由模型并行通读两份卷宗，按需并行写出 `<= 8,000 B` 的 `/app/work/vault_curate_payload.json` 与 `/app/work/vault_archive_report.md`；
   - 第 3 步 `finalize --autofix` 跨轮复核 `/input` 不可变哈希，逐项核验逐字引文、外键、数字/单位/有效数字/不等式/否定词守恒及零外部 DOI/私密路径/免责声明/占位残留，非阻塞无损合入全套台账（若第 2 步文件缺失、为空或畸形则 100% 保留第 1 步完整正向成品），保留 `applied` 与 `rollback.json` 一致并经五级深拷贝压封严守 `/app/output/result.json <= 16,500 B` 后输出 `DONE_STOP_NOW`（顶层 `try/except` 恒保退出码 `0`）。

## 三、离线沙盒复测核验

全部验证均在本地隔离临时目录离线复跑，不涉及任何外部评测或猜测数据：

- **内置十项全场景自测（`/skills/weekly-skill/scripts/run_skill.py --selftest`）全部通过（10/10 PASS）**：
  1. 12 文件综合对抗语料第 1 步 `prepare` 独立运行即产出完整正向 `completed` 基线、`12/12` 全量核心数组与 2 份 `<= 6,800` 字符紧凑卷宗；
  2. 第 2 步含编造能量数值/虚假 DOI/残留词与免责声明段落的精准按项回滚净化，及第 3 步 `finalize --autofix` 无损合入与 `DONE_STOP_NOW` 信号；
  3. 缺失、空文件与畸形污染第 2 步工件下的 `finalize --autofix` 无损兜底验证（完整保留第 1 步 `completed` 成品与 `applied` 状态，退出码 `0`）；
  4. 无文本层扫描 PDF 隔离检疫（`SCAN_NO_TEXT_LAYER`、`metadata_fabricated=false`），第 1 步与第 3 步均保持正向 `completed` 终态；
  5. 双向对称 `alias_of`/`duplicate_of` 与有向 `supersedes`/`derived_from` 混合图 3 色 DFS 零伪环（`cycles_broken=0`, `dag_acyclic=true`）；
  6. 14 文件回归集全覆盖验证（`14/14` 核心数组零截断、长答复保全、`applied` 匹配 `rollback.json`、带符号 `+4/-3` 差异接受、零双重 `_truncated`）；
  7. 25 文件中等规模语料第 1 步独立运行即得 `25/25` 零截断核心数组与 `<= 16,500 B` 正向 `completed` 结果；
  8. 四种输入目录拓扑第 1 步独立自动发现；
  9. 缺失输入目录降级 `failed`、空 `{}` 契约降级 `insufficient_input`（均退出码 `0`）；
  10. 63 文件与 200 文件双规模高密度压测（第 1 步与第 3 步 `result.json` 均稳定处于 `100..16,500 B`、23 项锚点根键与 `files[i].permissions` 零丢失、两份卷宗全部 `<= 6,800` 字符、`inputs_modified=false`）。
