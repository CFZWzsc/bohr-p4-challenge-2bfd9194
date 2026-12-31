# 质量质检门、对账等式、16 项失败模式与独立复核手册

## 1. 六类要素全覆盖与核心对账等式

交付前须在 `result.json.verification.checks` 与 `run-review.md` 中完整核验以下六类要素及四条对账等式：

- **六类要素**：① 文件类型（类别分布）；② 元数据字段（6 级出处 + `unresolved_metadata`）；③ 目录层级（`library/` 树、深度、空目录与上限）；④ 重复文件（`sha256` 判重、`reclaimable_bytes`、`keep_all_no_delete`）；⑤ 版本差异（无环谱系链、`current`/`_archive/`、字节与行级变更）；⑥ 权限与来源（`permissions.mode`/`writable`、可读性、只读基线与 `coverage`）。
- **四条对账等式**：
  1. `len(manifest.csv) == len(inventory)`，可读件均具备 64 位十六进制 `sha256`；
  2. `manifest` 中所有非空 `target` 大小写不敏感严格互不重复；
  3. `library/` 实体文件数 `== len(state) == manifest` 中 `target` 非空且 `status ∈ {applied, keep_existing, already_present}` 的条数（`skipped_*` / `failed` 不落库、不计入）；
  4. `rollback.json.created_files` 仅含本次（含幂等续跑承接）实际新建且 `status=applied` 的目标文件，且 `inputs_modified=false`。

## 2. 十六项高频失败模式与标准退路

| # | 典型失败症状 | 正确工程处置 |
| --- | --- | --- |
| 1 | 仅给分类建议不落库 | 必须实盘生成 `library/` 与 `manifest.csv`；不可写时回退 `/app/work/vault_fallback_result.json` 并标 `blocked` |
| 2 | 按文件名判断重复或版本 | 重复唯一判据是完整非空 `sha256`；版本链须满足五条件或显式备注，否则记 `stem_ambiguity` |
| 3 | 同名目标直接覆盖旧稿 | 既有同哈希标 `already_present`；异哈希或遇目录追加 `__<sha8>(_2)` 并标 `silent_overwrite=false` |
| 4 | 删除重复件或清理旧版本 | 绝不删除；重复组 `keep_all_no_delete` 全员落库，旧版本归入 `{project}/_archive/{category}/` |
| 5 | 凭文件名臆造作者/期刊/仪器 | 严格按六级出处填报，取不到写 `null` + `source=null` + `confidence=0` 并进 `unresolved_metadata` |
| 6 | 静默忽略难处理文件 | 不可读、超大、超深、空目录、符号链接、非 ASCII 路径全部入账，不得静默跳过 |
| 7 | 直接改名输入目录源文件 | 规范化仅作用于 `library/` 目标路径并记 `renamed`，输入文件 `size`/`mtime`/`sha256` 零变动 |
| 8 | 复制完成即宣称成功不验真 | 每条 `applied` 写入后立即重读磁盘算 `target_sha256`，不符即删新建目标并记 `failed` |
| 9 | 虚报覆盖度或用截断哈希判重 | `coverage.files_read` 仅列真读文件；`hash_truncated=true` 文件绝不参与判重/版本 |
| 10 | 契约键留 `null`/`TODO`/`pending` | 动态解析契约并经 `check` 终检；确实无条目用诚实 `[]`，无法映射写入 `contract_unmapped` |
| 11 | 缺少实体台账或 `run-review.md` 留白 | 保证全部 7 份台账真实存在可打开，`run-review.md` 完整填写命令、计数、PASS/FAIL 表与抽查 |
| 12 | 把 `dry_run` 计划汇报为已完成 | `mode=dry_run` 时 `applied=false` 且状态降为 `partial`，绝不混淆计划与落盘 |
| 13 | 提交包夹带缓存、二进制或私密路径 | 仅保留 UTF-8 纯文本资源（`<=50` 文件、`<=2 MB`、无 `__pycache__`/NUL 字节/令牌/宿主机路径） |
| 14 | 存在真实运行缺损或自检失败却写 `completed` | 有不可读/超限/拷贝失败/缺文件等真实缺损时如实标 `partial` 并交代 `status_reason`（合规检疫的扫描件不误降级） |
| 15 | 临近预算上限仍无结构化交付 | 第 1 步 `prepare` 一步落盘完整正向基线与 `vault_*.md` 卷宗，第 3 步 `finalize --autofix` 无损合入并输出 `DONE_STOP_NOW` 收敛 |
| 16 | 异常路径抛未捕获错误崩溃 | 单文件故障隔离跳过，全局异常兜底写出可解析 `result.json` 并返回退出码 `0` |

## 3. 独立复核者六步核验流程

1. 任选 `manifest.csv` 中至少 **3 条记录（必含至少 1 条中文/含空格/特殊符号文件名）**，打开输入原件重算 `sha256` 核对一致；
2. 打开 `library/` 下对应 `target` 重算 `sha256`，确认与 `target_sha256` 完全一致（超 64 MiB 件按同一前缀窗口比对）；
3. 查阅 `metadata.json`，按非 `null` 字段的 `source` 回到 sidecar、伴随表、书目库、原文或文件名验证真实性；
4. 查阅 `versions.json`，验证重复组字节全同且均落库、版本链成员确具不同 `sha256` 且 `dag_acyclic=true`；
5. 查阅 `quarantine.json`，确认零字节与破损件均隔离于 `_quarantine/`、`data/` 零渗漏且未编造元数据；
6. 查阅 `rollback.json` 与 `operations.jsonl`，确认 `inputs_modified=false`、`created_files` 与新建落库集合一致，且输入目录前后未发生任何改动。
