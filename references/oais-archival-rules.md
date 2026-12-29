# OAIS 归档、检疫分类与版本 DAG 规范细则

## 1. 输入只读与不可变性核验

- 扫描器（`oais_vault_kit/sip_scanner.py`）在创建任何输出文件前对输入目录执行深度优先遍历，构建 `(source_rel, bytes, mtime_ns, sha256)` 不可变快照与整树摘要 `pre_input_digest`。
- 遍历过程中始终设置 `follow_symlinks=False`，符号链接记入 `skips(symlink)` 绝不穿透；空目录记入 `skips(empty_directory)`；默认深度上限 `32`、文件数上限 `5000`。
- 落盘结束后再次抓取 `post_input_digest` 并逐项比对，确保 `rollback.json` 与 `result.json` 中 `inputs_modified = false`。

## 2. 异常分类矩阵与检疫隔离（`oais_vault_kit/quarantine_gate.py`）

| 异常代码 | 判定条件 | 落盘去向 | 元数据与判重策略 |
| --- | --- | --- | --- |
| `ZERO_BYTE` | 文件大小为 `0` 字节 | `{project}/_quarantine/` | 绝不落入 `data/`；不进重复组；字段恒为 `null` |
| `MALFORMED_SIDECAR_JSON` | `.meta.json` 解析失败或根节点非对象 | `{project}/_quarantine/` | 完整入账并记 `skips(invalid_sidecar_json)`；不猜字段 |
| `CORRUPT_PDF` | 非空 `.pdf` 缺少 `%PDF-` 魔数或有效对象结构 | `{project}/_quarantine/` | 保留原始字节供离线核查；字段恒为 `null` |
| `ENCRYPTED_PDF` | 含 `/Encrypt` 字典或解析器报告加密 | `{project}/_quarantine/` | 保留原始字节；不猜测口令或正文 |
| `SCAN_NO_TEXT_LAYER` | 合法 PDF 容器但可抽取字母/汉字少于 15 字符 | `{project}/_quarantine/` | 标注需离线 OCR；绝不编造正文文本 |
| `UNREADABLE_FILE` | 操作系统读权限错误 | 不落盘（`skipped_unreadable`） | `sha256 = null`，记入 `skips(unreadable)` |
| `HASH_TRUNCATED` | 体积超过 64 MiB，仅计算前 64 MiB 摘要 | 按常规类别归档 | 标 `hash_truncated = true`；不参与判重与版本聚类 |

## 3. 五级 Dublin Core 元数据溯源

对非检疫可读文件，按以下优先级逐字段填写 `{value, source, confidence}` 并映射到 Dublin Core（`dc:title`, `dc:creator`, `dc:date`, `dc:identifier`, `dc:publisher`, `dc:relation`, `dc:source`）：

1. `paired_sidecar`（`high`）：匹配 `<file>.meta.json` 或 `<stem>.meta.json`；
2. `metadata_table`（`high`）：根目录或 `materials/` 下的 `metadata.json` / `metadata.csv`；
3. `bibtex_index`（`medium`）：由 `.bib` 解析出的书目键表，按 DOI 或标题干词项匹配；
4. `document_content`（`medium`）：Markdown/文本标题行、键值对、DOI 正则、OOXML `core.xml` 或 PDF Info 字典；
5. `filename` / `case_json`（`low`）：仅从规范化 `YYYY_Author_Topic` 命名或 `case.json` 显式项目/仪器元数据提取，禁止对无结构文件名臆测作者或标题。

## 4. 三色 DFS 判环与 Kahn 拓扑版本图（`oais_vault_kit/version_dag.py`）

- 先按完整非空 `SHA-256` 聚类精确重复组（策略 `keep_all_no_delete`），将镜像副本折叠到字典序首件 `canonical` 节点后再建边。
- 演进边优先级：`3`（行政备注 `supersedes`/`替代` 及侧车 `supersedes`） > `2`（同标题干修订秩：`draft(10) < vN(20) < revN(40) < rcN(60) < vN_final(90) < final(95)`） > `1`（同 DOI 修订秩）。
- 同标题干、跨目录、异哈希且无修订标记与行政备注的文件不强行连边，记入 `conflicts(stem_ambiguity)`。
- 构图后执行 3 色 DFS（`WHITE/GRAY/BLACK`）检测回边，若发现循环则按最低优先级确定性移出一条回边并记入 `conflicts(version_dag_cycle_broken)`，最终由 Kahn 最小堆拓扑排序确认 `dag_acyclic = true`。
