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
ToolContext（状态、预算、MCP、路径策略、工具预算）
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
- `view_image` 返回的 base64 不进入普通文本日志，归档里只放投影和 `tool_metadata` 摘要。

## 3. 阶段可见性

工具可见性不是写死在 prompt 里的，而是由各阶段自己的 registry 决定：

| 阶段 | 工具集 | 说明 |
|---|---|---|
| Requirements / Plan | `survey_repository`、`read_file`、`search_workspace`、`view_image`、`update_task_state`、`mcp_search`、`mcp_describe` | 只读 + 状态更新；不能写文件、不能跑命令 |
| Execute / Repair | 全部 12 个内置工具 + 本轮动态暴露的 MCP 工具 | 完整执行面 |
| Verify | `read_file`、`search_workspace`、`view_image`、`run_command`、`mcp_search`、`mcp_describe` | 无 `write_file` / `edit_file` / 状态写工具；运行在独立状态副本上 |
| 技能审查 | 无工具 | 结构化 JSON 输出，拒绝任何 tool call |

这里有个值得注意的边界：Verify 仍暴露了 `run_command`，用于独立复算和检查；它的“只读性”靠 prompt 约束和确定性检查共同保证，代码层面明确禁止的是远端 MCP 执行，不是所有 shell 副作用。

## 4. 执行管线

每次调用按固定顺序走：

1. 记审计事件 `tool.call`；
2. 若当前是只读验证上下文且调用的是 `mcp__*` 或 `mcp_call`，直接拒绝；
3. 查注册表，未知工具返回失败回执；
4. 消耗 `ToolBudget`（总量上限 `max_tool_calls`，默认 1200）；
5. 用 JSON Schema 校验参数；
6. 按 mode 执行：
   - `read`：`read_semaphore` 并发（默认 4）；
   - `write`：`write_lock` 串行；
   - `state`：直接执行；
7. 输出超过 `max_tool_output_chars`（默认 131072）时做 head+tail 截断，并标记 `truncated=true`；
8. 统一以 `ToolResult` 返回，审计记 `tool.result`。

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
- 每个 assistant 轮次最多执行 20 个工具调用；被跳过的用失败回执补齐，保证不会出现“有 call 没 result”的断裂历史。
