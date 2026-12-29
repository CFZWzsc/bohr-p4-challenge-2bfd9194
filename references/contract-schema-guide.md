# 动态输出契约、三态定级与 19.5 KB 压缩说明

## 1. 支持的 `output_contract` 描述形态

`oais_vault_kit/aip_manifest_builder.py` 自动识别 `/input/case.json` 中三种常见契约结构：
- 键值说明字典：`{"files": "array of ...", "status": "one of answered, partial, failed, insufficient_input"}`
- JSON Schema：`{"properties": {"files": {"type": "array"}, "status": {"enum": [...]}}}`
- 字段列表：`[{"name": "files", "type": "array", "description": "..."}]` 或字符串数组。

引擎通过首词类型推断确保数组键始终输出 JSON 数组（含诚实空数组 `[]`）、对象键始终输出对象、字符串键输出字符串，绝不留存 `"unknown"` 占位符；全部契约键直接置于 `result.json` 根层。

## 2. 状态枚举精确匹配规则

解析 `output_contract.status` 允许集合后按以下决策树定态：
1. `case.json` 缺失或非合法 JSON 对象 → `failed`（仍扫描可用文件并退出码 `0`）；
2. 输出目录不可写 → 回退写入 `/app/work/result.json` 并标 `blocked`；
3. 资料目录为空且无 `declared_files` → `insufficient_input`；
4. 存在未解别名后的真实 `declared_but_missing`、不可读文件、拷贝校验失败、64 MiB 哈希截断、扫描上限触发、`inputs_modified = true` 或必答工单无原文证据 → `partial`（并在 `status_reason` 列出明细）；
5. 上述硬性缺损均为零（已按规则检疫至 `_quarantine/` 的异常件属于合规处置，不降级）→ 优先匹配契约正向完成态 `answered` / `complete` / `success`。

## 3. 五级无损与有界字节预算封装（`<= 19,500 B`）

序列化 `result.json` 固定使用 `ensure_ascii=False, separators=(",", ":")`。所有压缩仅在深拷贝副本上执行，绝不原地改动内存检疫台账，且绝不删除 `files[i].permissions` 字段或任何已声明契约根键：
- **层级 1**：移出未在 `output_contract` 声明的非必需冗余镜像键；
- **层级 2**：优先回收跨块重复字段（精简 `rollback_manifest` 冗余撤销数组、`state` 重复哈希与 `files` 内嵌 `metadata`，完整副本留存 `rollback.json`/`manifest.csv`/`metadata.json`；`files[i].permissions` 永不删除，至多收敛为紧凑八进制权限串）；
- **层级 3**：适度截短过长自由文本说明与引文（保持原文连续子串性质）；
- **层级 4**：收敛非契约辅助日志、将 `rollback_manifest` 收敛为计数加 `rollback.json` 指针；
- **层级 5（超大规模 60–300+ 文件兜底）**：精简单条记录字段并对超长数组执行优先级有界裁剪（全量保留异常/检疫/版本链条目并附 `manifest.csv` 全量指针），保证任意规模批次均满足 `<= 19,500 B` 且 `ok = true`。

## 4. 安全补丁与本地调用示意

若需润色报告或问答表述，可在 `/app/work/agent_patch.json` 写入 `report`、`answers` 或 `custom_fields`，再运行 `python3 -B /skills/weekly-skill/scripts/run_skill_safe.py verify --input /input --work /app/work --out /app/output --byte-cap 19500`。引擎会检查所有数字均源自语料或已核验统计量，防止臆造数值。
