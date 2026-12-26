# 科研资料归档与版本谱系管家（`ziliao-archive-steward`）

## 好任务

课题阶段收尾或跨团队数据移交时，科研目录中往往交织着原始观测表、不同修订阶段的文稿、改名后的镜像备份、伴随元数据侧车、书目检索库、含中文和特殊字符的实验手记，以及损坏、加密或零字节的异常导出件。人工整理耗时且易漏项，而普通通用 Agent 在此场景中容易出现四类断链：仅输出文字建议却不落地目录、批量操作时静默覆盖同名文件导致版本链丢失、靠文件名臆断重复与作者年份，或忽略异常件却在报告里宣称全部完成。

本项目直面科研资料长期保存中的核心痛点——“盘点可信、判重看内容、定版有证据、异常不隐瞒、操作可撤销”。通过将零散提交文件转化为结构规范、哈希可复核、版本图无环且全程只读不改源文件的归档结果，确保协作者在数月后仍能依据清晰台账定位权威版本并独立复跑验证。

## 好作品

本作品采用纯洁净室模块化 Python 架构（`ziliao_archiver/` 四大核心模块 + `bin/ziliao_cli.py` + `scripts/run_skill_safe.py`），遵循“确定性底层归档 -> 紧凑简报语义精修 -> 非破坏性自动审计”的三阶段工作流：

1. **只读扫描与检疫分流（`ziliao_archiver/scanner_codec.py`）**：
   - 采用字典序深度优先遍历，严禁跟随符号链接，显式登记空目录、缺失声明文件与深度/数量上限；
   - 流式 1 MiB 计算 `SHA-256`，超 64 MiB 自动记录前缀截断 `hash_truncated=true`；对零字节、损坏 PDF、加密 PDF、无文本层扫描 PDF 及畸形 JSON 侧车进行检疫分类，所有可选解析库（`fitz`/`pypdf`/`docx`/`openpyxl`）均包裹于 `try/except ImportError` 并配备纯标准库回退解析器；
   - 运行前后对比全部输入文件的大小、时间戳与摘要，确保 `inputs_modified=false`。
2. **并查集判重、五级溯源与 Kahn 无环谱系（`ziliao_archiver/lineage_resolver.py`）**：
   - 仅以完整非空 `SHA-256` 构建并查集重复组（`keep_all_no_delete`），彻底杜绝按文件名误判；
   - 按 `sidecar > metadata_table > content > filename > case_json` 五级优先级抽取元数据并标注出处，缺省项严格写 `null` 并入 `unresolved_metadata`；
   - 先折合内容相同副本再融合标题干修订秩与行政备注指令运行 Kahn 拓扑排序，遇到循环版本指针确定性破环，旧版本归入 `_archive/` 并保留行级文本差异证据。
3. **独占防覆写落库与非破坏性终检（`archive_materializer.py` & `contract_finalizer.py`）**：
   - 以 `os.open(..., O_CREAT | O_EXCL)` 二进制独占复制落盘 `library/` 并二次校验目标 `SHA-256`，路径冲突一律追加 `__<sha8>` 且记录 `silent_overwrite=false`，同步输出 `manifest.csv`、`metadata.json`、`versions.json`、`quarantine.json`、`operations.jsonl` 与 `rollback.json`；
   - 阶段一不预写空壳 `result.json`，而生成 `<= 5 KB` 简报供 Agent 精修语义问答；阶段三 `finalize --autofix` 始终以退出码 `0` 完结，自动完成根层契约键提升、运行时状态枚举校准、逐字引文核查、实盘哈希对账与分层无损压缩（`result.json <= 22,528 B`）。
4. **适用条件与复现方式**：
   - 仅需 Python 3.10+ 标准库、零外网请求、纯 UTF-8 文本包；支持通过 `bin/ziliao_cli.py intake` 与 `finalize --autofix` 执行完整三阶段流程，并内置 `--selftest` 覆盖六类正常与对抗场景，附带独立的系外行星凌星光谱 9 文件合成验证集（`samples/stellar_spectroscopy_vault/`）。

## 好效果

在离线验证、三态容错测试与本地 16,384-token 端到端沙盒复放对照中，本架构相对无确定性引擎的基础提示词方案及单阶段脚本方案体现了明确优势：

- **零死循环与零静默覆写**：面对双向别名标注与显式循环版本指针，并查集与 Kahn 破环算法在毫秒级稳定收敛；独占文件创建加 `__<sha8>` 消歧机制在所有冲突用例下均保持 `silent_overwrite=false` 且输入目录 `inputs_modified=false`。
- **三态稳定与契约严密**：在正常 9 文档批次、输入目录缺失与空 `{}` 契约三态测试中全部返回退出码 `0` 并输出合法可解析结果；自动根层提升、诚实空数组保留与 22 KB 预算压紧有效避免响应截断与枚举失配。
- **高效低轮次交接**：通过首轮确定性落库 + 紧凑简报驱动，沙盒复放中 Agent 无需反复试探目录或手写临时脚本，以极少交互轮次即可完成全部 9 文件哈希复核、三项工单逐字引文问答与完整中文复核报告交付。
