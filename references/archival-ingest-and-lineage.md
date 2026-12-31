# 归档采集、异常检疫、六级溯源与无环版本谱系规范

本文档定义 `archival_steward` 引擎在盘点、指纹计算、元数据提取、判重、版本链定序与落库写入阶段的领域阈值与操作规则，所有结论均可在产物台账中逐条回溯。

## 1. 盘点顺序、根路径别名与五项运行上限

- **根路径解析优先级**：依次读取 `case.json` 中的 `materials`、`input_dir`、`data_dir`、`files`、`materials_dir`、`corpus_dir`（兼容字符串、路径列表与对象列表）；均未指定时优先选用 `/input/materials`，否则退回 `/input`。
- **只读遍历纪律**：执行落盘前先全树抓取 `(source_rel, bytes, mtime_ns, sha256)` 不可变快照 `pre_snapshot`。遍历按深度优先、同层字典序升序进行；严格设置 `follow_symlinks=False`（遇符号链接记 `skips(symlink)` 绝不追踪）；自动排除根目录 `case.json`/`task.md` 以及 `.git`、`__pycache__`、`node_modules`、`.venv`、`.cache`、`.svn`、`.hg` 与 `policy.exclude_dirs`；空目录登记 `skips(empty_directory)`。
- **五项硬性上限**：

| 上限项目 | 默认阈值 | 超限处置与台账标记 |
| --- | --- | --- |
| 文件总数 | `5000` | 停止继续采集，记 `skips(file_cap_reached)` 与 `uncertainty`，状态标 `partial` |
| 目录深度 | `32` | 截断更深子树，记 `skips(depth_cap)` 与 `uncertainty`，状态标 `partial` |
| 单文件摘要窗口 | `64 MiB` | 流式 1 MiB 块只算前 64 MiB 前缀，标 `hash_truncated=true`，不参与判重/版本 |
| 文件名主干长度 | `120` 字符 | 仅截断目标主干并记 `renamed(length_capped)` 与 `uncertainty`，源文件不改名 |
| 目标绝对路径 | `240` 字符 | 截断目标主干并附加 `__<sha8>` 唯一尾缀，记 `renamed(path_length_capped)` |

## 2. 异常分类与检疫隔离矩阵

| 异常代码 (`DefectCode`) | 触发判定 | 落库路径 | 元数据、判重与恢复策略 |
| --- | --- | --- | --- |
| `ZERO_BYTE` | 文件大小为 `0` 字节 | `{project}/_quarantine/` | 绝不进入 `data/`；排除出重复组；全字段守 `null`；指引重新导出完整文件 |
| `MALFORMED_SIDECAR_JSON` | `.meta.json` 语法破损或根节点非对象 | `{project}/_quarantine/` | 记 `skips(invalid_sidecar_json)`；原字节留存供离线修复，不猜缺损字段 |
| `CORRUPT_PDF` | 缺少 `%PDF-` 魔数或缺少 `endobj`/`%%EOF` 结构 | `{project}/_quarantine/` | 原字节隔离，元数据守 `null`，提示重新获取合法 PDF |
| `ENCRYPTED_PDF` | 检测到 `/Encrypt` 字典或解析器报告加密 | `{project}/_quarantine/` | 不猜测口令或正文，提示离线授权解密后再建索引 |
| `SCAN_NO_TEXT_LAYER` | 合法 PDF 但可抽取字母/汉字少于 15 字符 | `{project}/_quarantine/` | 禁止臆测扫描内容，原字节隔离并附离线授权 OCR 指引；合规检疫不误将健康归档降为 `partial` |
| `UNREADABLE_FILE` | 操作系统读权限异常或文件被锁定 | 不落库 (`skipped_unreadable`) | 仍入 `inventory`（`sha256=null`, `readable=false`）并记 `skips(unreadable)`，降 `partial` |
| `HASH_TRUNCATED` | 体积超 64 MiB 仅计算前缀摘要 | 按正常类别归档 | 标 `hash_truncated=true`，源与目标按同一 64 MiB 前缀复核，不参与判重/版本，降 `partial` |

额外两类非检疫异常：`orphan_sidecar`（合法 `.meta.json` 未匹配到任何主文件，归档至 `_metadata/` 并记 `skips(orphan_sidecar)`）与 `content_extraction_unavailable`（如 `.docx` 解包失败，仍按字节校验归档，记入 `uncertainty` 并留空字段）。

## 3. 六级 Dublin Core 元数据溯源体系

字段集合：`title` (`dc:title`)、`authors` (`dc:creator`)、`year` (`dc:date`)、`doi` (`dc:identifier`)、`journal` (`dc:publisher`)、`project` (`dc:relation`)、`instrument` (`dc:source`)。

按先到先得优先级依次提取并记录 `{value, source, confidence}`：
1. `paired_sidecar` (`high`)：同名 `<file>.meta.json` 或 `<stem>.meta.json`；
2. `metadata_table` (`high`)：根目录或 `materials/` 下的 `metadata.json`（兼容 `{"files":{...}}`、`{"files":[...]}`、直接映射及数组）或 `metadata.csv`；
3. `bibtex_index` (`medium`)：由语料 `.bib` 解析生成的书目索引，优先按 DOI 精确匹配，其次按标题干与作者词项匹配；
4. `document_content` (`medium`)：文本前 16 KiB 标题行/键值行/DOI 正则、DOCX `core.xml` 与 `word/document.xml`、PDF Info 字典与文本层；
5. `filename` (`low`)：从规范化 `YYYY_Author_Topic` 文件名或文件名内嵌年份/DOI 抽取（在 `metadata.json` 标记 `low_confidence_fields`）；
6. `case_json` (`high`)：默认**仅继承** `project` 与 `instrument`；仅当 `case.json` 显式声明 `metadata.apply_to_all=true` 或顶层 `apply_to_all=true` 时才继承 `title`、`authors`、`year`、`journal`、`doi`。

不可确认的字段恒写 `value=null, source=null, confidence=0`，必填字段（`required_metadata`，默认 `title`/`authors`/`year`）缺口记入 `unresolved_metadata`，绝不用 `"Unknown"` 或空串伪造。

## 4. 内容指纹判重与五条件无环版本链

- **精确判重**：仅针对 `readable=true`、`bytes>0`、`hash_truncated=false` 的完整 `SHA-256` 分组；`canonical` 取路径字典序第一项，计算 `reclaimable_bytes = bytes * (count - 1)`，策略恒为 `action=keep_all_no_delete`，重复成员全部各自落库。
- **标题干 (`stem_key`) 与完整修订秩**：先对文件名去后缀并做 Unicode NFC，识别括号副本 `(N)`，保留四位年份（如 `2026`）不作删减，剥离修订标记后按小写空格拼接。修订秩由低到高排列：`draft/初稿/草稿 (-100)` < `old/旧版/backup/备份 (-50)` < `无标记 (0)` < `copyN/(N)/副本N (10,N)` < `vN/verN/versionN/版本N (20,N,M)` < `revN/revisionN/rN/修订N (40,N)` < `rcN (60,N)` < `new/新版 (500)` < `vN_final (900,N,M)` < `final/accepted/定稿/终稿/最终 (1000)`。
- **五条件版本链判定与例外**：折叠同摘要镜像至 `canonical` 后，自动基于标题干成链须同时满足：① 同 `stem_key`；② 同扩展名；③ >=2 成员；④ >=2 个不同 `SHA-256`；⑤ 至少 1 个成员含显式修订标记（例外：所有成员位于同一目录且仅大小写或 NFC 形式不同，可归入版本链）。若同 `stem_key`、跨目录、异哈希且无修订标记与行政备注，严禁强行连边，须记入 `conflicts(type=stem_ambiguity, silent_overwrite=false)`。
- **对称关系与有向边严格分离（3 色 DFS + Kahn）**：精确重复组以及侧车、`case.json` 或手记中声明的 `alias_of`/`duplicate_of`/`mirror_of`/`same_as`/`identical_to` 全部独立归入 `symmetric_relations`（标记 `symmetric=true, excluded_from_directed_dag=true`），**绝不注入有向版本图**，彻底避免重复副本与双向别名制造伪环。有向边仅采纳 `supersedes`/`derived_from`/`replaces`/修订秩/同 DOI 演化边（权重优先级 `3` 显式备注与侧车 > `2` 标题干修订秩 > `1` 同 DOI 修订秩），经 3 色 DFS 按最低权重与逆修订秩确定性拆环（记 `conflicts(version_dag_cycle_broken)`），再以 Kahn 最小堆拓扑排序确认 `dag_acyclic=true`，末位汇点为 `current`，其余归入 `{project}/_archive/{category}/`。

## 5. 目标模板、独占写入与多级防碰撞

- 默认模板：当前版 `{project}/{category}/{filename}`，旧版本 `{project}/_archive/{category}/{filename}`，有效侧车 `{project}/_metadata/{filename}`，检疫件 `{project}/_quarantine/{filename}`；`policy` 模板中的未知占位符通过 `_SafeTemplateMap` 自动退回 `unspecified`，不会抛 `KeyError`。
- 规范化规则：Unicode NFC、替换 `<>:"/\|?*#%` 与控制字符为 `_`、折叠空白、扩展名小写（保留 `.meta.json`）、Windows 保留设备名前加 `_`、应用 120/240 长度上限，全部改名记入 `renamed`。
- 防覆写与多碰撞迭代：目标查重大小写不敏感；若目标已存在且哈希一致记 `already_present` (`keep_existing`) 不重写；若同批碰撞、既有目标异哈希 (`existing_target_differs`) 或目标位置为目录 (`existing_target_not_file`)，循环附加 `__<sha8>`、`__<sha8>_2`、`__<sha8>_3` 直至唯一。
- 独占拷贝与验真：`O_WRONLY | O_CREAT | O_EXCL` 独占建档并保留时间戳，写后即刻按同一哈希上限重算 `target_sha256`；校验失败立即删除本次新建目标并记 `failed`，源盘不受丝毫影响；`policy.allow_move` 或 `mode=move` 一律强制改走只复制模式并在 `uncertainty` 说明。
