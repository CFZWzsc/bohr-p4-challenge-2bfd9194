# 科研资料归档与版本谱系治理引擎（`research-archive-lineage-steward`）提交说明

## 好任务

课题结题验收、实验平台迁移或跨实验室共享原始数据时，交付目录往往汇聚了多轮分析稿、重命名备份、仪器表格、中文含符号观测手记、书目索引与伴随 `.meta.json` 侧车，同时夹杂传输中断遗留的零字节占位表、语法残缺侧车或受损 PDF。未经工程约束的整理流程极易在四个环节断链：仅输出口头目录建议而不生成可校验实体目录；误按文件名判重或直接覆写同名稿件导致历史谱系丢失；凭文件名猜测作者、年份、仪器号却把猜测写成既成事实；静默跳过无权限、超大或畸形文件却在交付报告中宣称全部完成。

本作品围绕“输入零改动、字节指纹唯一判重、异常精细检疫、无环谱系重建、契约高保真封装”五项工程刚需，将散乱科研目录转化为可复跑、可独立抽查、可一键无损回滚的标准交接归档包，让后来接手者在半年后仍能逐件核验真伪与当前定稿。

## 好作品

本包由纯文本规范文档、四层独立模块库 `archival_steward/`、统一命令行入口 `scripts/run_skill_safe.py`、三份领域操作手册及一套同步辐射 XANES 纯文本教学演示用例构成，核心零外网依赖、纯 Python 标准库可独立运行（可选 `fitz`/`pypdf`/`docx` 全部具备 `ImportError` 保护与标准库回退）：

1. **只读采集与六级 Dublin Core 溯源（`archival_steward/corpus_ledger.py`）**：
   - 落盘前先建立 `/input` 全树 `(bytes, mtime_ns, sha256)` 不可变基线，深度优先字典序遍历，不跟随符号链接，自动屏蔽 `.git`/`__pycache__` 等系统缓存目录并兼容 `materials`/`input_dir`/`data_dir`/`files` 等多别名根键；
   - 流式 1 MiB 分块计算 `SHA-256`，超 64 MiB 自动切为前缀指纹并标 `hash_truncated=true`，显式执行 5000 文件/32 层深度上限；精准区分零字节、畸形侧车、孤立侧车、破损/加密/无文本层 PDF 与不可读文件；
   - 按 `paired_sidecar > metadata_table（支持 {"files":{...}} 与 CSV） > bibtex_index > document_content > filename > case_json（遵循 apply_to_all 控制）` 提取 Dublin Core 著录，缺失项严格留 `null` 并记 `unresolved_metadata`。
2. **指纹判重与三色 DFS + Kahn 无环版本求解（`archival_steward/lineage_engine.py`）**：
   - 仅依据可读非空完整 `SHA-256` 聚类重复组，产出 `reclaimable_bytes` 并坚守 `keep_all_no_delete` 全员落库不删源；同步识别同 DOI 组、三元组近重复与 `aliases`/`declared_files` 映射；
   - 折叠精确镜像后综合行政版本说明、侧车 `supersedes`、完整修订秩表（含 `draft`/`old`/`backup`/`copy(N)`/`vN`/`revN`/`rcN`/`new`/`final` 及同目录大小写/NFC 例外）构建演化图，以 3 色 DFS 确定性拆解环路并由 Kahn 最小堆确认 `dag_acyclic=true`，跨目录无标记同干异内容归入 `conflicts(stem_ambiguity)`。
3. **检疫隔离、独占防覆写落盘与独立抽查（`archival_steward/vault_writer.py`）**：
   - 对目标名实施 NFC、非法字符替换、小写扩展名、Windows 保留名转义、120 字符主干截断（`length_capped`）与 240 字符路径上限，永不改写源文件名；冲突自动迭代 `__<sha8>`、`_2`、`_3` 并标记 `silent_overwrite=false`；
   - 通过 `O_CREAT | O_EXCL` 独占写入 `library/`（当前版、`_archive/`、`_metadata/`、`_quarantine/` 严密分流，确保零字节及破损件绝不渗入 `data/`），支持 `--dry-run` 预演；写后立即重算 `target_sha256` 并抽取至少 3 件（含中文/特殊字符）独立复核，输出 `manifest.csv`、`quarantine.json`、`metadata.json`、`versions.json`、`operations.jsonl` 与 `rollback.json`。
4. **动态契约编译、数值守恒自检与 19.5 KB 无损压封（`archival_steward/contract_sealer.py`）**：
   - 兼容字典、JSON Schema（`properties`+`required`）、`{fields:...}` 及列表四种 `output_contract` 描述与完整字段别名表；内置保护小数点与文件名的跨语种 BM25 检索问答和逐字引文校验；
   - 提供 `check` 独立自检（含数据数字守恒检查，排除 `§`/`¶` 节号与编号段）及五级深拷贝无损压缩，保证在 60–300+ 文件批量下仍稳定满足 `result.json <= 19,500 B` 且完整保留 `files[i].permissions`，并生成无占位符中文 `run-review.md`。

调用方式：`python3 -B /skills/weekly-skill/scripts/run_skill_safe.py ingest --input /input --work /app/work --out /app/output --byte-cap 19500`，按需复核 `/app/work/vault_brief.md` 后运行 `verify` 与 `check` 完成终检交付；另支持 `selftest` 离线验证与 `--case ... --output ...` 冒烟接口。

## 好效果

以下核验均基于本地隔离沙盒实测（不含任何虚构或预测的在线平台分数）：

- **四合一离线对抗自测全通过**：`selftest` 覆盖 12 文件综合对抗批次（精确镜像、显式循环版本备注、跨目录 `stem_ambiguity`、零字节表、畸形侧车、孤立侧车、破损 PDF、中文含 `#` 笔记与嵌套 `metadata.json`）、缺失目录、空 `{}` 契约以及 72 文件高密度压力批次；全部场景均以退出码 `0` 完结，`inputs_modified=false`、`dag_acyclic=true`、权限字段零丢失、`result.json` 稳定 `<= 19,500 B`。
- **多领域完整交接实测验证**：在包内新增的 12 文档同步辐射 XANES 线站交接样例与 9 文档光谱交接测试集上，均实现全量文件实盘 `SHA-256` 100% 二次验真、异常件零渗漏隔离至 `_quarantine/`、工单问答逐字引文与数字守恒 `check` 全部通过，且在 200 文件大批量压力测试下仍严守 `<= 19,500 B` 字节预算。
- **确定性与工程复用价值**：两步闭环显著压缩多余目录探查轮次，配套三份规范手册与纯文本演示样例可直接迁移至常规课题组结题归档与复核流程。
