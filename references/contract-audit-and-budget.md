# 动态契约绑定、逐字引文审计与 22 KB 体积压紧指南

本规范说明 Stage-3 `finalize --autofix` 如何确保 `result.json` 与 `run-review.md` 满足运行时契约、证据守恒及预算约束。

## 1. 运行时 `output_contract` 形态与根层保真

- 支持四种声明格式：扁平键值字典（`{key: desc}`）、JSON Schema（`{properties, required}`）、包装字典（`{fields: [...]}`）以及字符串/对象数组（`[{name/key/field}]`）。
- **根层镜像与自动提升**：所有契约键必须位于 `/app/output/result.json` 根层；若 Agent 误将其写入 `deliverables`/`results`/`data` 等子容器，`finalize --autofix` 会自动提升至根层并记入 `hoisted_keys`。
- **路径型产物**：若契约声明 `{"type": "path", "value": "..."}`，终检会核实 `/app/output/<value>` 真实存在。
- **诚实空数组**：当批次确实不存在冲突（`conflicts`）、跳过（`skips`/`skipped`）或重复（`duplicates`）时，输出 `[]` 是真实结论，严禁编造假条目填充。

## 2. 状态枚举校准表

`finalize` 首先解析 `output_contract.status` 中的合法枚举值，再结合阶段一真实核验结果定级：

| 场景判定 | 推荐 `status` | 关键原则 |
| --- | --- | --- |
| 全部可读文件 SHA-256 复核通过且无硬性跳过/截断 | 契约正向枚举：`complete` / `success` / `answered` | 绝不因已妥善检疫归档的扫描 PDF 或空占位文件误判降级为 `partial` |
| 存在 `unreadable`、`declared_but_missing`、复制失败、`hash_truncated` 或上限触发 | `partial` | 必须在 `status_reason` 逐条列明受限项，绝不宣称全部完成 |
| `case.json` 缺失或语法损坏 | `failed` | 仍完成可用资料盘点并写出可解析 `result.json`，退出码 `0` |
| 资料目录不存在或无可盘点文件 | `insufficient_input` | 同步在 `uncertainty` 说明输入为空 |
| `/app/output` 不可写 | `blocked` | 自动回退写入 `/app/work/result.json`，退出码 `0` |

## 3. 磁盘对账与逐字引文审计

1. **1:1 实盘对账**：独立遍历 `/app/output/library/` 并重算每个落库文件的 `SHA-256`，核验 `disk_count == manifest(applied/already_present/keep_existing) == len(state)` 且 `target_sha256 == source_sha256`。
2. **引文逐字性与数字守恒**：扫描 `workorder_answers`、`answers`、`claims`、`evidence_map` 中的 `verbatim_quote`/`quote` 字段，验证其为 `/input` 原始文本的真实逐字子串（仅对相似度 `>= 0.90` 的轻微空白漂移执行自动对齐，不编造新句），并核查回答中的数据数字可回溯至原文或阶段一核验计数。

## 4. `result.json <= 22,528 B` 分层无损压紧

为防止长响应在 `16,384` token 上下文或评测解析中被截断，`finalize` 按五级渐进策略保障 `result.json` 严格不超过 `22,528` 字节（`22 KiB`）：
- **Tier 0**：标准 `indent=2` 格式已 `<= 22,528 B` 则直接输出；
- **Tier 1**：切换紧凑分隔符 `(",", ":")`，100% 保留全部键值与明细；
- **Tier 2**：将已完整落盘的非契约冗余镜像字段（如 `plan_actions`/`applied_records`）替换为 `{count, artifact_ref}` 磁盘引用；
- **Tier 3–5**：瘦身清单冗余辅列或截断超长叙述并指向 `run-review.md`，**任何层级均绝不删除任何一个 `output_contract` 根键或 `case_id`/`status`**。
