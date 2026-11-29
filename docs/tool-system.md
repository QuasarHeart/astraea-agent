# 工具系统与 MCP

工具系统的设计原则是：**模型能看到什么、能调用什么，由运行时在每个阶段决定；工具能执行什么，由校验、策略和回执在代码里决定。**

## 1. 分层

```text
ToolDefinition（schema + mode + handler）
        │
ToolRegistry（注册表）
        │
ToolExecutor（校验、策略、并发、完整回执）
        │
ToolContext（状态、预算、MCP、路径策略、工具预算、读缓存、幂等回执、并发/写锁）
```

- `ToolRegistry` 只存定义，不负责执行。
- `ToolExecutor` 是唯一执行入口，所有调用都经过它。
- 工具 handler 接收 `(arguments, ctx)`，返回 `(content, metadata)`。

## 2. 内置工具（当前 14 个）

| 工具 | mode | 用途 |
|---|---|---|
| `survey_repository` | read | 生成文件清单、类型分类、版本线索，写入 `state.repository` |
| `read_file` | read | 按后缀自动选择解析：容器原生提取（PDF/XLSX/XLSM/DOCX/PPTX/EML）、文本分页、失败回退到统一解析服务；默认 10 MB，`excerpt_complete` 按实际覆盖行数判断 |
| `view_image` | read | 把图像或 PDF 页渲染成多模态视口，支持 crop / grid / dpi |
| `write_file` | write | 在任务容器内写入或原子替换文件 |
| `edit_file` | write | 精确多块文本替换，不重写整文件 |
| `search_workspace` | read | 在工作区内搜索文本/代码，支持 PDF 和 Office 文档 |
| `run_command` | write | 在任务容器内跑 shell 命令 |
| `run_python` | write | 在任务容器内写临时 Python 脚本并执行，返回紧凑 JSON；完整脚本与原始输出进审计 |
| `solve_constraints` | write | 将变量、硬约束和目标编译为任务容器内的 OR-Tools/SciPy 求解脚本，候选追加到 TaskState |
| `update_task_state` | state | 通过扁平 `operations` 数组更新需求、标准、约束、证据、计算、计划、决策、lessons、交付清单 |
| `task_skill_index` | read | 列出本任务已蒸馏出的技能索引 |
| `read_task_skill` | read | 按 ID 读取单个技能笔记 |
| `mcp_search` | state | 在 MCP 工具目录中搜索 |
| `mcp_describe` | state | 获取一个或多个 MCP 工具的完整 schema |

几个边界要特别说明：

- **没有 `inspect_workspace`**：目录粗图由 `BootstrapProbe` 零轮次给出，语义索引由 `survey_repository` 负责。
- **没有独立 `record_lesson` / `add_lesson` / `add_evidence` 工具**：它们都是 `update_task_state` 的 operation。
- `read_file` 使用任务本地、有界 LRU 缓存；键包含规范化路径和完整分页/提取参数，相同读取直接返回缓存并标记 `cache_hit`。相同 key 的并发读取通过 `lock_for()` 合并，避免同时重复解析。写入、编辑、原子替换和任意 `run_command` / `run_python` / `solve_constraints` 都会使相关缓存失效；写请求在可能修改文件之前失效，避免远端已写入但客户端超时时读到旧内容。
- `read_file` 默认使用 PLE 协议允许的最大 10 MB；Harness 不再用 12k/50k/200k 等内部阈值截断已读取的文本、工具结果或 `source_notes`。只有任务声明的 `max_bytes` / `max_lines` 或 evaluator 的协议上限能形成分页边界。
- **没有 provider-hosted code execution**：`run_python` 和 `solve_constraints` 都通过 PLE `write_file` + `exec` 在任务容器执行，不使用模型供应商的托管代码工具。
- `run_python` 的临时脚本固定在 `/tmp/astraea_compute/`；该目录本身不算 Baseline 工件，脚本必须额外产生非空真实文件变化才能打开 Baseline。
- `run_python` 返回最后一个单行 JSON 作为 `result`，原始输出保留在 `compute.execution` 审计事件；模型上下文只接收紧凑回执。
- `solve_constraints` 不伪造分数：任务容器缺少求解器时返回 `status=unavailable` 和所需模块；候选、证据与 Pareto ID 只追加，不删除历史候选。
- 幂等重放只覆盖非 append 的 `write_file` 覆盖写。相同 tool name + canonical arguments 的连续重复调用返回 `idempotent_replay=true`，不再次产生远端写副作用；append、`run_command`、`run_python`、`solve_constraints`、状态更新、MCP 写操作和任何穿插的 mutation 都会清掉旧回执，不能把通用命令误当作幂等操作。
- 工具参数先做 JSON 解析，再做 JSON Schema 和业务语义校验。Strict 工具调用会把可选字段变成 required + nullable；本地校验前会递归把这些可选 `null` 归一化为省略，必填 `null` 仍保留并拒绝。Schema 失败返回 `INVALID_TOOL_ARGUMENTS`，metadata 包含 `error_category`、`schema_path`、`expected`、`received` 和 `retryable`，模型可据此精确修正。
- `set_contract.deliverables` 接受路径字符串或 `{path, description}`；运行时把描述与路径分离，契约只保存路径。`DeliveryItem.graded` 区分正式交付物与辅助脚本，确定性门禁只检查 graded artifacts 和契约路径。
- `set_requirement_status` 只更新验证状态和证据，不改变 requirement 的 active/superseded 生命周期；satisfied/inferred 必须关联真实存在的 evidence ID。
- 单次最多 8 个 operations；JSON 超过 `max_state_payload_chars=20000` 返回 `PAYLOAD_TOO_LARGE` 并要求拆分。工具 metadata 记录 `payload_chars`，审计记录 `task_state.updated`。
- Constraint Ledger 在 Package 阶段要求 hard requirements 有 satisfied/inferred 状态和有效 evidence；violated/unknown/无证据都会阻断。
- `view_image` 返回的 base64 不进入普通文本日志，归档里只放投影和 `tool_metadata` 摘要。

### 2.1 `update_task_state` 扁平 Schema

模型可见参数只有一层 `operations` 数组，不再有 `update` 包装，也没有 operation 级大型 `oneOf`：

```json
{
  "operations": [
    {"op": "set_goal", "goal": "Produce a verified engineering report"}
  ]
}
```

每个 operation 都是扁平对象：`op` 必填，其它字段按操作类型选用。JSON Schema 校验公共字段、类型、枚举和数组长度；handler 再按 `op` 校验必填字段。

`deliverables` 为兼容路径字符串和 `{path, description}` 对象，保留一个小型 `oneOf`；因此 Auto 仍会跳过 `update_task_state` 的 provider strict，改由扁平 Schema 与语义校验共同保证正确性。旧 `update.operations` 包装只在内部兼容层保留，不再发送给模型。

| `op` | 必填字段 | 可选字段 |
|---|---|---|
| `set_goal` | `goal` | — |
| `set_contract` | 无 | `deliverables`、`hard_constraints`、`soft_objectives`、`assumptions`、`acceptance_criteria` |
| `upsert_requirement` | `statement` | `id`、`source`、`acceptance`、`hard` |
| `set_requirement_status` | `id`、`status` | `evidence_ids`、`note` |
| `upsert_plan` | `title` | `id`、`verification`、`status` |
| `add_constraint` | `text` | — |
| `add_evidence` | `source`、`summary` | — |
| `add_standard` | `code` | `source`、`clause` |
| `add_calculation` | `formula`、`value`、`unit`、`dimension` | `title` |
| `add_decision` | `text` | — |
| `add_open_question` | `text` | — |
| `add_lesson` | `fix` | `trigger`、`validation` |
| `register_delivery` | `path` | `note` |

### 2.2 完整调用示例

契约与需求：

```json
{
  "operations": [
    {
      "op": "set_contract",
      "deliverables": [{"path": "submission/report.md", "description": "Final report"}],
      "acceptance_criteria": ["Report exists and parses"]
    },
    {
      "op": "upsert_requirement",
      "id": "R1",
      "statement": "Submit the engineering report",
      "source": "task instruction",
      "acceptance": "Report exists and parses",
      "hard": true
    },
    {"op": "add_open_question", "text": "Which source revision governs?"}
  ]
}
```

证据、约束状态与 lesson：

```json
{
  "operations": [
    {"op": "add_evidence", "source": "output/report.md", "summary": "File exists and parses"},
    {"op": "set_requirement_status", "id": "R1", "status": "satisfied", "evidence_ids": ["e1"]},
    {"op": "add_lesson", "trigger": "A parser rejected the draft", "fix": "Validate the schema before writing", "validation": "Parser exits zero"}
  ]
}
```

计划、计算与交付登记：

```json
{
  "operations": [
    {"op": "upsert_plan", "id": "P1", "title": "Produce deliverable", "verification": "Acceptance checks pass", "status": "running"},
    {"op": "add_calculation", "title": "Objective", "formula": "cable + 0.3 * road", "value": 0, "unit": "m", "dimension": [1, 0, 0, 0, 0, 0, 0]},
    {"op": "register_delivery", "path": "submission/report.md", "note": "Final deliverable"}
  ]
}
```

错误示例（不要这样调用）：

```json
{"name": "add_evidence", "arguments": {"source": "file.md", "summary": "receipt"}}
```

`add_evidence` 不是工具名。未知 operation 名被当作工具调用时，执行器会返回明确提示，要求改用 `update_task_state`。

### 2.3 代码执行与约束求解

`run_python` 只接收脚本和可选超时：

```json
{
  "script": "import json\nfrom pathlib import Path\nPath('/app/output/result.json').write_text(json.dumps({'value': 42}))\nprint(json.dumps({'value': 42, 'checks': ['write', 'json']}))",
  "timeout_sec": 120
}
```

脚本应把决定性结果打印为最后一个单行 JSON。工具返回 `ok`、`exit_code`、`timed_out`、`result` 和紧凑 `output_tail`；完整原始输出写入审计。

`solve_constraints` 使用扁平数组描述变量、约束和目标：

```json
{
  "variables": [
    {"name": "x", "kind": "continuous", "lower_bound": 0, "upper_bound": 10},
    {"name": "y", "kind": "integer", "lower_bound": 0, "upper_bound": 10}
  ],
  "constraints": [
    {"id": "c1", "expression": "x + y <= 10", "hard": true}
  ],
  "objective": {"expression": "x + 2*y", "sense": "minimize"},
  "solver": "auto",
  "max_candidates": 5
}
```

支持 `linprog`、`milp`、`cp_sat`、`scipy` 和 `auto`。`auto` 优先为整数线性问题选择 CP-SAT，其次 MILP，最后连续非线性问题使用 SciPy；模块缺失时返回 `unavailable`。候选保存 `variables`、`constraint_status`、`objective_value`、`violation_count` 和 `feasible`，并返回 `candidate_ids`、`pareto_candidate_ids`、`evidence_id`。线性问题不可行时返回删除式冲突检测得到的 `conflict_constraint_ids`；其它求解器返回 `conflict_candidates`，并生成 infeasible evidence。


## 3. 阶段可见性

工具可见性不是写死在 prompt 里的，而是由各阶段自己的 registry 决定：

| 阶段 | 工具集 | 说明 |
|---|---|---|
| Requirements / Plan | `survey_repository`、`read_file`、`search_workspace`、`view_image`、`update_task_state`；仅在 MCP 初始化成功且有工具时额外暴露 `mcp_search`、`mcp_describe` | 只读 + 状态更新；不能写文件、不能跑命令 |
| Execute / Repair | 非 MCP 内置工具 + 本轮动态暴露的 MCP 工具；无 MCP 时不暴露 `mcp_*` | 完整执行面；Baseline 只接受 `write_file`、`run_command`、`run_python` |
| Verify | `read_file`、`search_workspace`、`view_image`、`run_verifier_command`；仅在 MCP 初始化成功且有工具时额外暴露 `mcp_search`、`mcp_describe` | 无 `write_file` / `edit_file` / `run_command` / `run_python` / `solve_constraints` / 状态写工具；运行在独立状态副本上 |
| 技能审查 | 无工具 | 结构化 JSON 输出，拒绝任何 tool call |

Verify 不暴露通用 `run_command`；只读性由 registry、`run_verifier_command` 的Mutation/redirection denylist、远端 MCP 执行禁用共同保证。

## 4. 执行管线

每次调用按固定顺序走：

1. 记审计事件 `tool.call`；
2. 若当前是只读验证上下文且调用的是 `mcp__*`，直接拒绝；
3. 查注册表，未知工具返回失败回执；
4. 对可幂等的非 append `write_file` 检查回执；命中则标记 `tool.idempotent_replay` 并直接返回，不消耗工具预算；
5. 未命中时消耗 `ToolBudget`（总量上限 `max_tool_calls`，默认 1200）；任意 mutation 使旧幂等回执失效；
6. 将可选字段的显式 `null` 归一化为省略，再用原始 JSON Schema 校验参数；
7. 按 mode 执行：
   - `read`：`read_semaphore` 并发（默认 6，由 `max_read_concurrency` 配置）；
   - `write`：`write_lock` 串行；
   - `state`：直接执行；
8. 工具结果完整进入 `ToolResult` 与 `state.archive`，不再做 head+tail 截断；`run_python` 仍返回紧凑 JSON，完整原始输出另记 `compute.execution` 审计；
9. 统一以 `ToolResult` 返回，审计记 `tool.result`；成功的可幂等覆盖写保存回执供下一次连续重放。

捕获规则：

- `TaskCancelled` 和 `BudgetExceeded` 直接向上抛，不转成普通工具错误；
- schema 校验失败、未知工具、handler 异常都转成失败回执给模型；
- evaluator 协议返回 `truncated=true` 时，metadata 明确标记协议截断；Harness 不再追加自己的字符阈值。

## 5. MCP 按需暴露

MCP 工具不一次全注册。流程是：

```text
mcp_search → mcp_describe → 暂存 pending → 下一轮注册为 mcp__...
```

细节：

- 每次主执行轮次开始前，先清掉旧的 `mcp__*` 工具，再把 pending 工具注册进来；
- 远端 schema 在注册前先本地校验；坏 schema 直接跳过，不会广告给模型；
- 远端工具统一按 `write` mode 执行，不信任服务端的 `readOnlyHint`；
- 暴露的 schema 有 token 预算(`max_tool_schema_tokens`)兜底，避免远程目录把上下文撑爆；
- 每次远端调用都记录 receipt，校验失败或远端失败统一抛 `MCPToolCallError` 并把 receipt 带回。

验证阶段的 MCP 策略：`mcp_read_only_only=true` 时，`mcp_search` / `mcp_describe` 可以继续发现，但远端执行入口被执行器拒绝。

## 6. 工具结果与视觉

- 工具结果统一带 `[tool failed]` 前缀（失败时）和 `[tool_metadata]` 段（成功时）。
- 视觉块（`view_image`）先从 tool 消息里抽出来，等整批工具消息写完再以独立 user 消息追加。这样 `assistant(tool_calls) -> tool*` 的配对保持连续，严格 provider 不会抱怨。
- 每个 assistant 轮次最多执行 20 个工具调用；被跳过的用失败回执补齐，保证不会出现“有 call 没 result”的断裂历史。请求默认允许并行工具调用，读操作最多 6 路同时执行；流式生成超过 20 个不同 tool-call index 时提前停止接收，但保留前 20 个完整调用执行，避免 provider 继续生成无法执行的大批次。
