# 并查集判重、Kahn 无环版本谱系与独占回滚规则

本规范规定科研文件去重、版本演进建模、路径冲突消歧以及可撤销落库（`rollback.json`）的严格数学与工程不变量。

## 1. 精确内容重复（Union-Find）与版本演进解耦

- **唯一判重凭据**：仅当多个可读非 sidecar 文件满足 `size > 0`、`hash_truncated == false` 且 64 位十六进制 `SHA-256` 完全一致时，才通过路径压缩并查集（`DisjointCluster`）归入同一重复组。
- **永不删源原则**：每组取相对路径字典序最小者作为 `canonical`，给出全部 `members` 与客观 `reclaimable_bytes` 统计，动作恒定为 `keep_all_no_delete`；所有成员各自独立落库。
- **防死循环铁律**：对称等价关系（`alias_of`、`duplicate_of`、`mirror_of`）与同哈希镜像**只能**落入等价类，严禁作为有向边输入版本拓扑图；若行政备注声称两文件互为镜像但实测 `SHA-256` 不同，则记入 `conflicts(alias_hash_mismatch)` 而不盲信标签。

## 2. 版本链五项判定与 Kahn 拓扑无环保证

### 2.1 标题干提取与修订秩表
将文件名规范为 Unicode `NFC`，保留四位年份（如 `2025`），剥离显式修订标记后拼为小写 `stem_key`。修订秩定义如下：
- `-100`：`draft` / `preprint` / `初稿` / `草稿`
- `-50`：`old` / `backup` / `bak` / `archive` / `旧版` / `备份`
- `0`：无显式标记
- `+N`：`vN` / `verN` / `versionN` / `revN` / `rN` / `版本N`
- `10 + N`：`copyN` / `(N)` / `副本N` / `mirrorN`
- `+500`：`new` / `updated` / `revised` / `新版` / `修订`
- `+1000`：`final` / `formal` / `published` / `accepted` / `定稿` / `终稿` / `正式版`

### 2.2 五项同时满足条件与冲突边界
1. 同一 `stem_key`；2. 同一小写扩展名；3. 至少 2 个成员；4. 至少 2 个不同的 `SHA-256`；5. 至少 1 个成员含显式修订标记（或全部成员位于同一父目录仅大小写/NFC 不同，或被行政备注显式关联）。
- 同 `stem_key`、跨目录、无修订标记且内容不同 -> 记 `conflicts(stem_ambiguity)`，不强行串联版本链。
- 同 `stem_key` 且字节完全一致 -> 仅归入 `duplicates`，不建版本链。

### 2.3 Kahn 拓扑排序与确定性破环
先将字节相同的副本折合为单一代表节点，再合并显式行政替代指令（`supersedes` / `superseded_by` / `替代`）与修订秩边，按 `(revision_rank, mtime_ns, source_rel)` 优先队列执行 Kahn 拓扑排序。若检测到环路，确定性移除最弱回边并记录 `conflicts(version_dag_cycle_broken)`，确保输出图恒满足 `dag_acyclic=true`。拓扑尾节点为 `current`，其余历史版归档至 `{project}/_archive/{category}/`，纯文本相邻版本附带统一 diff 行数增删摘要。

## 3. 命名规范、独占复制与回滚清单

- **规范化**：Unicode `NFC` -> 替换 `<>:"/\|?*#%` 与控制字符为 `_` -> 折叠空白为 `_` -> Windows 保留名（`CON`/`NUL`/`COM1` 等）加 `_` 前缀 -> 扩展名小写 -> 主干限 120 字符、目标相对路径限 240 字符；所有改动记录至 `renamed` 且**原输入文件名不动**。
- **默认目录模板**：现行版 `{project}/{category}/{filename}`；旧版 `{project}/_archive/{category}/{filename}`；匹配 sidecar `{project}/_metadata/{filename}`；检疫件 `{project}/_quarantine/{filename}`。
- **冲突消歧**：大小写不敏感查重。若目标已存在且 `SHA-256` 一致 -> `keep_existing/already_present`（幂等重跑不膨胀）；内容不同或同名冲突 -> 自动追加 `__<sha8>`（递增 `_2`），记录 `silent_overwrite=false`。
- **独占复制与二次校验**：以 `os.open(..., O_WRONLY|O_CREAT|O_EXCL|O_BINARY)` 创建目标并复制，随后独立重算目标 `SHA-256`；若摘要不符，仅删除本次新建目标并记 `failed`，源文件毫发无损。
- **回滚契约（`rollback.json`）**：`inputs_modified=false`；`created_files` 与 `manifest` 中 `status=="applied"` 集合严格相等；`undo_operations` 先删本次新建文件、再逆序删除新建空目录。
