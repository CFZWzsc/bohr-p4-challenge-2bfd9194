# 科研档案库入库与谱系治理引擎（`oais-research-vault-archiver`）作品说明

## 好任务

科研团队在结题归档、仪器换代或跨单位移交数据时，往往面临数百个结构混杂的本地文件：多轮修订的论文稿件、改名留存的本地镜像、伴随实验数据的 `.meta.json` 侧车、包含中文与特殊符号的观测笔记、书目索引库，以及传输中断残留的空表格或截断损坏文档。常规手工操作或无工具约束的通用对话模型在此场景下经常出现系统性失真：仅停留在口头整理建议而未生成实体目录树，批量归位时覆盖同名旧稿导致版本脉络中断，凭文件名草率推断重复与作者年份，或忽略异常侧车与空文件却在总结中宣称无误完成。

本方案聚焦科研资料移交中最关键的可信闭环——“源盘只读验真、异常精确检疫、内容指纹判重、无环版本定序、契约紧凑封装”，力求使接手者在数月乃至数年后仍能对照台账追溯任一原件、复算字节一致性并确认当前权威版本。

## 好作品

本提交包采用从零编写的四模块面向对象 Python 引擎（`oais_vault_kit/`）配合统一命令行入口 `scripts/run_skill_safe.py`，不依赖外网，纯标准库即可运行（可选文档解析库均做 `ImportError` 降级保护）：

1. **只读采集与不可变审计（`oais_vault_kit/sip_scanner.py`）**：
   - 在触碰任何输出路径前，先对输入目录建立完整的 `(bytes, mtime_ns, sha256)` 不可变基线摘要；
   - 流式 1 MiB 块计算 `SHA-256`（超过 64 MiB 自动切为前缀指纹并记 `hash_truncated`），不追踪符号链接，显式登记空目录及扫描上限；
   - 对文本、CSV、BibTeX、OOXML（`.docx`）及 PDF 执行分层内容抽取，精准区分零字节文件、畸形 JSON 侧车、破损容器 PDF、加密 PDF 与无文本层扫描件，并按五级出处优先级生成 Dublin Core 著录字段（无法确认项严格保持 `null`）。
2. **指纹判重与三色判环版本图（`oais_vault_kit/version_dag.py`）**：
   - 仅依据非空完整 `SHA-256` 汇总精确重复组（策略恒为 `keep_all_no_delete`），同时提供同 DOI 组与三元组近重复分析，并结合 `aliases` 声明消除误报缺失；
   - 将精确镜像折合为等价类后，融合行政版本备注、侧车 `supersedes` 声明与标题干修订秩构建有向演进图；先以三色深度优先搜索检测并确定性拆解潜在循环指向，再经 Kahn 最小堆拓扑排序输出无环谱系链及行级/数值变更摘要。
3. **检疫分流与独占防覆写落盘（`oais_vault_kit/quarantine_gate.py`）**：
   - 依据模板将当前有效版、历史旧版（`_archive/`）、有效侧车（`_metadata/`）及检疫异常件（`_quarantine/`）分别经由 `O_CREAT | O_EXCL` 独占写入 `library/`，确保零字节或损坏文件绝不进入 `data/` 目录；
   - 对中文及非法字符做 NFC 安全规范化，遇大小写不敏感路径碰撞自动追加 `__<sha8>` 后缀并标 `silent_overwrite=false`，每份输出写入完毕后重新打开磁盘文件二次验算 `target_sha256`，并于收尾阶段复核输入目录零变动，输出全套 `manifest.csv`、`quarantine.json`、`metadata.json`、`versions.json`、`operations.jsonl` 与 `rollback.json`。
4. **工单检索问答与 19.5 KB 契约封装（`oais_vault_kit/aip_manifest_builder.py`）**：
   - 内置保护小数点与文件名的 BM25 段落检索引擎，自动为工单问题匹配真实 `source_rel` 与原文逐字子串 `verbatim_quote`；
   - 动态解析字典、JSON Schema 与数组三种 `output_contract` 形态及状态合法集合，支持安全合入经数值守恒检验的 `/app/work/agent_patch.json`，通过四级无损压缩将 `result.json` 严格锁定在 `<= 19,500 B` 内并生成实质性中文 `run-review.md`。

执行方式：首轮运行 `python3 -B /skills/weekly-skill/scripts/run_skill_safe.py ingest --input /input --work /app/work --out /app/output --byte-cap 19500`，按需查阅 `/app/work/vault_brief.md` 后以 `verify` 命令完成终检验真；亦支持 `--case <case.json> --output <result.json>` 与 `selftest` 离线自检。

## 好效果

以下验证结论全部来自本地离线自测与真实多场景沙盒对照执行（不包含任何预测或虚构的在线评测分数）：

- **离线对抗自检全通过**：内置 `selftest` 覆盖含精确重复件、显式循环版本指向、畸形侧车、零字节 CSV、破损 PDF、中文含 `#` 字符笔记的综合场景以及缺失目录、空 `{}` 契约场景，三态均以退出码 `0` 完结，`dag_acyclic = true` 且 `inputs_modified = false`。
- **实盘验真与零渗漏保障**：在多文档真实催化与光谱移交测试集上，实现全量文件 100% 实盘 `SHA-256` 二次复核、损坏侧车与空占位件完整入账并隔离至 `_quarantine/`（`data/` 零空文件渗漏），以及 `materials/` 相对路径前缀完整保留。
- **紧凑体积与低交互成本**：通过首轮确定性落盘与无损压缩，`result.json` 体积稳定控制在 4 KB–19.5 KB 区间，标准输出小于 1.5 KB，显著减少多轮探索消耗并避免契约漏键、状态误判或输出超限问题。
