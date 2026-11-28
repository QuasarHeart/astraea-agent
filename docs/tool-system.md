# 工具系统与 MCP

工具系统的设计原则是：**模型能看到什么、能调用什么，由运行时在每个阶段决定；工具能执行什么，由校验、策略和回执在代码里决定。**

## 1. 分层

```text
ToolDefinition（schema + mode + handler）
        │
ToolRegistry（注册表）
        │
ToolExecutor（校验、策略、并发、截断、回执）
        │
ToolContext（状态、预算、MCP、路径策略、工具预算、读缓存、幂等回执、并发/写锁）
```

- `ToolRegistry` 只存定义，不负责执行。
- `ToolExecutor` 是唯一执行入口，所有调用都经过它。
- 工具 handler 接收 `(arguments, ctx)`，返回 `(content, metadata)`。

## 2. 内置工具（当前 12 个）

| 工具 | mode | 用途 |
|---|---|---|
| `survey_repository` | read | 生成文件清单、类型分类、版本线索，写入 `state.repository` |
| `read_file` | read | 按后缀自动选择解析：容器原生提取（PDF/XLSX/XLSM/DOCX/PPTX/EML）、文本分页、失败回退到统一解析服务 |
| `view_image` | read | 把图像或 PDF 页渲染成多模态视口，支持 crop / grid / dpi |
| `write_file` | write | 在任务容器内写入或原子替换文件 |
| `edit_file` | write | 精确多块文本替换，不重写整文件 |
| `search_workspace` | read | 在工作区内搜索文本/代码，支持 PDF 和 Office 文档 |
| `run_command` | write | 在任务容器内跑 shell 命令 |
| `update_task_state` | state | 更新需求、标准、约束、证据、计算、计划、决策、lessons、交付清单的统一入口 |
| `task_skill_index` | read | 列出本任务已蒸馏出的技能索引 |
| `read_task_skill` | read | 按 ID 读取单个技能笔记 |
| `mcp_search` | state | 在 MCP 工具目录中搜索 |
| `mcp_describe` | state | 获取一个或多个 MCP 工具的完整 schema |

几个边界要特别说明：

- **没有 `inspect_workspace`**：目录粗图由 `BootstrapProbe` 零轮次给出，语义索引由 `survey_repository` 负责。
- **没有独立 lesson 工具**：`record_lesson` 已合并到 `update_task_state` 的 `lessons` 字段，schema 含 trigger/failure/root_cause/fix/validation/scope/confidence，`fix` 必填。
- `read_file` 的格式匹配是实现细节，模型只调用一个入口；DWG 和旧版 XLS 目前不支持。
- `read_file` 使用任务本地、有界 LRU 缓存；键包含规范化路径和完整分页/提取参数，相同读取直接返回缓存并标记 `cache_hit`。相同 key 的并发读取通过 `lock_for()` 合并，避免同时重复解析。写入、编辑、原子替换和任意 `run_command` 都会使相关缓存失效；写请求在可能修改文件之前失效，避免远端已写入但客户端超时时读到旧内容。
- 幂等重放只覆盖非 append 的 `write_file` 覆盖写。相同 tool name + canonical arguments 的连续重复调用返回 `idempotent_replay=true`，不再次产生远端写副作用；按 key 加锁避免并发重复。append、`run_command`、状态更新、MCP 写操作和任何穿插的 mutation 都会清掉旧回执，不能把通用命令误当作幂等操作。
- 工具参数先做 JSON 解析，再做 JSON Schema 和业务语义校验。Strict 工具调用会把可选字段变成 required + nullable；本地校验前会递归把这些可选 `null` 归一化为省略，必填 `null` 仍保留并拒绝。Schema 失败返回 `INVALID_TOOL_ARGUMENTS`，metadata 包含 `error_category`、`schema_path`、`expected`、`received` 和 `retryable`，模型可据此精确修正。
- `update_task_state` 使用 typed `update.operations` 数组，每个操作只包含该动作需要的字段：`set_goal`、`set_contract`、`upsert_requirement`、`set_requirement_status`、`upsert_plan`、`add_constraint`、`add_evidence`、`add_standard`、`add_calculation`、`add_decision`、`add_open_question`、`add_lesson`、`register_delivery`。模型不再看到 16 个可选顶层字段，也不会被迫生成无关 null。
- `set_contract.deliverables` 接受路径字符串或 `{path, description}`；运行时把描述与路径分离，契约只保存路径。`DeliveryItem.graded` 区分正式交付物与辅助脚本，确定性门禁只检查 graded artifacts 和契约路径。
- `set_requirement_status` 只更新验证状态和证据，不改变 requirement 的 active/superseded 生命周期；satisfied/inferred 必须关联真实存在的 evidence ID。
- 单次最多 8 个 operations；JSON 超过 `max_state_payload_chars=20000` 返回 `PAYLOAD_TOO_LARGE` 并要求拆分。工具 metadata 记录 `payload_chars`，审计记录 `task_state.updated`。
- Constraint Ledger 在 Package 阶段要求 hard requirements 有 satisfied/inferred 状态和有效 evidence；violated/unknown/无证据都会阻断。
- operations Schema 使用 `oneOf` 区分操作类型，Auto 会跳过该工具的 strict，保留本地 JSON Schema 校验；这比生成宽 null JSON 更可靠。内部归一化仍兼容直接调用方的旧 flat shape。
- `view_image` 返回的 base64 不进入普通文本日志，归档里只放投影和 `tool_metadata` 摘要。

## 3. 阶段可见性

工具可见性不是写死在 prompt 里的，而是由各阶段自己的 registry 决定：

| 阶段 | 工具集 | 说明 |
|---|---|---|
| Requirements / Plan | `survey_repository`、`read_file`、`search_workspace`、`view_image`、`update_task_state`；仅在 MCP 初始化成功且有工具时额外暴露 `mcp_search`、`mcp_describe` | 只读 + 状态更新；不能写文件、不能跑命令 |
| Execute / Repair | 非 MCP 内置工具 + 本轮动态暴露的 MCP 工具；无 MCP 时不暴露 `mcp_*` | 完整执行面 |
| Verify | `read_file`、`search_workspace`、`view_image`、`run_verifier_command`；仅在 MCP 初始化成功且有工具时额外暴露 `mcp_search`、`mcp_describe` | 无 `write_file` / `edit_file` / `run_command` / 状态写工具；运行在独立状态副本上 |
| 技能审查 | 无工具 | 结构化 JSON 输出，拒绝任何 tool call |

Verify 不暴露通用 `run_command`；只读性由 registry、`run_verifier_command` 的Mutation/redirection denylist、远端 MCP 执行禁用共同保证。

## 4. 执行管线

每次调用按固定顺序走：

1. 记审计事件 `tool.call`；
2. 若当前是只读验证上下文且调用的是 `mcp__*` 或 `mcp_call`，直接拒绝；
3. 查注册表，未知工具返回失败回执；
4. 对可幂等的非 append `write_file` 检查回执；命中则标记 `tool.idempotent_replay` 并直接返回，不消耗工具预算；
5. 未命中时消耗 `ToolBudget`（总量上限 `max_tool_calls`，默认 1200）；任意 mutation 使旧幂等回执失效；
6. 将可选字段的显式 `null` 归一化为省略，再用原始 JSON Schema 校验参数；
7. 按 mode 执行：
   - `read`：`read_semaphore` 并发（默认 6，由 `max_read_concurrency` 配置）；
   - `write`：`write_lock` 串行；
   - `state`：直接执行；
8. 输出超过 `max_tool_output_chars`（默认 131072）时做 head+tail 截断，并标记 `truncated=true`；
9. 统一以 `ToolResult` 返回，审计记 `tool.result`；成功的可幂等覆盖写保存回执供下一次连续重放。

捕获规则：

- `TaskCancelled` 和 `BudgetExceeded` 直接向上抛，不转成普通工具错误；
- schema 校验失败、未知工具、handler 异常都转成失败回执给模型；
- 截断后代码会把结果保存下来，后续 rounds 可以用分页参数重新读取，不要一次读全文件。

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
- 每个 assistant 轮次最多执行 20 个工具调用；被跳过的用失败回执补齐，保证不会出现“有 call 没 result”的断裂历史。请求默认允许并行工具调用，读操作最多 6 路同时执行；流式生成超过 20 个不同 tool-call index 时提前返回 `tool_call_limit`，避免 provider 继续生成无法执行的大批次。
