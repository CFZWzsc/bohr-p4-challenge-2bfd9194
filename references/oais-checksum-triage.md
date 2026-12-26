# OAIS 盘点校验、异常检疫与五级元数据溯源规范

本规范定义科研提交信息包（SIP）进入只读盘点与检疫分流阶段时的确定性处理规则，所有结论均须在 `manifest.csv`、`metadata.json` 与 `quarantine.json` 中逐条可回溯。

## 1. 只读盘点顺序与上限护栏

- **遍历顺序**：以输入根下的 `materials`（或 `case.json` 显式声明的 `materials`/`input_dir`/`data_dir`/`library_dir`/`inbox`）为起点，缺省回退 `/input`；目录内按文件名升序执行深度优先扫描，跳过 `case.json`、`task.md` 及 `.git`/`__pycache__`/`.venv`/`node_modules` 等技术目录。
- **不追踪符号链接**：遇到软链接只记入 `skipped(reason="symlink")`，绝不读取链接目标，防止越界或循环挂载。
- **前后不可变基线**：在写入 `/app/output` 任何字节前记录每个文件的 `(size_bytes, mtime_ns, sha256, hash_truncated)`；落库结束后重新比对，保证 `inputs_modified=false`、`source_mutation="none"`。
- **硬上限与显式上报**：默认文件数上限 `5000`（触发记 `file_cap_reached`）、目录深度上限 `32`（触发记 `depth_cap`）；空目录记 `skipped(empty_directory)`；`case.json.declared_files` 中缺失磁盘文件记 `skipped(declared_but_missing)`。

## 2. 流式 SHA-256 与大文件截断规则

1. 统一采用 `1 MiB` 分块流式计算 `SHA-256`，禁止一次性将超大仪器文件读入内存。
2. 单文件默认哈希上限 `64 MiB`：超出上限时只计算前 64 MiB 前缀摘要并置 `hash_truncated=true`，同时写入 `uncertainty`。**截断指纹不可作为整文件同一性凭据，严禁参与精确判重或版本聚类。**
3. **零字节隔离**：空文件（`bytes == 0`，标准空摘要 `e3b0c442...`）单独归入检疫，绝不与其他空文件合并成重复组。
4. **不可读文件**：权限不足或被占用时仍保留在 `inventory`（`readable=false`、`sha256=null`），并登记 `skipped(unreadable)` 与 `quarantine(unreadable)`。

## 3. 检疫分流矩阵（Quarantine Triage）

| 检疫类别 | 触发特征 | 归档落点与元数据纪律 |
| --- | --- | --- |
| `zero_byte` | 文件大小 `0 B` | 独占复制到 `_quarantine/`，元数据保持 `null`，不进重复组 |
| `corrupt_pdf` | 缺少 `%PDF-` 魔数或无有效页对象/尾部截断 | 独占复制到 `_quarantine/`，记录字节与摘要，绝不猜测标题或作者 |
| `encrypted_pdf` | PDF 包含 `/Encrypt` 加密字典 | 独占复制到 `_quarantine/`，标记加密受限，不暴力破解也不编造正文 |
| `scanned_no_text_layer` | 合法 PDF 含图像页但无可抽取文本层 | 按原类型归档并写入 `uncertainty`，不擅自跑 OCR 猜文本（除非题面明确要求） |
| `invalid_sidecar_json` | `*.meta.json` 语法损坏或根节点非 JSON 对象 | 归入 `_quarantine/` 并记 `skipped`，不影响其他正常文件入库 |
| `corrupt_office` / `corrupt_json` | 损坏的 `.docx`/`.xlsx` 容器或非法 `.json` | 归入 `_quarantine/`，按字节保留原始证据 |

所有可选解析器（`fitz`、`pypdf`、`docx`、`openpyxl`）均受 `try ... except ImportError` 保护；缺失时自动切换纯标准库 PDF 流嗅探与 `zipfile` OOXML 文本提取，绝不因缺包崩溃。

## 4. 五级元数据出处优先级

针对 `title`、`authors`、`year`、`journal`、`doi`、`project`、`instrument` 七类字段，按以下高到低优先级先到先得：

1. `sidecar`（`confidence="high"`）：同名 `<file>.meta.json` 或 `<stem>.meta.json` 合法 JSON 对象；
2. `metadata_table`（`confidence="high"`）：根目录 `metadata.json` 或 `metadata.csv` 伴随台账；
3. `content`（`confidence="medium"`）：文本首段（`<=16 KiB`）、BibTeX `.bib` 字段、PDF/DOCX 提取正文（检疫损坏件禁止猜测）；
4. `filename`（`confidence="low"`）：文件名中的四位年份、DOI 或保守标题干，并同步在 `uncertainty` 标注“仅源自文件名”；
5. `case_json`（`confidence="high"`）：默认仅继承 `project` 与 `instrument`；仅当 `metadata.apply_to_all=true` 时才向下继承其他字段。

未从五级来源命中时一律填 `{"value": null, "source": null, "confidence": 0}`，属于 `required_metadata` 的缺口逐条登记至 `unresolved_metadata`。
