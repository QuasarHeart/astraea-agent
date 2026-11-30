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
| `read_file` | read | 统一解析 PDF/XLSX/DOCX/EML/HTML/archives/FCStd/CAD/图片，PPTX 使用容器原生探针；支持文本分页、PDF 页码和 Excel sheet 过滤；默认 10 MB，`excerpt_complete` 按实际覆盖判断 |
| `view_image` | read | 把图像或 PDF 页渲染成多模态视口，支持 crop / grid / dpi |
| `write_file` | write | 在任务容器内写入或原子替换文件 |
| `edit_file` | write | 精确多块文本替换，不重写整文件 |
| `search_workspace` | read | 在工作区内搜索文本/代码，支持 PDF 和 Office 文档 |
| `run_command` | write | 在任务容器内跑 shell 命令；非零退出、超时或 transport failure 返回 `ok=false`，保留输出与 `exit_code`/`timed_out` |
| `run_python` | write | 在任务容器内写临时 Python 脚本并执行，返回紧凑 JSON；执行失败同样返回 `ok=false`，完整脚本与原始输出进审计 |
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
- `read_file` 默认使用 PLE 协议允许的最大 10 MB；本地 transport 与 Agent 使用同一上限，不再用 4 MB、12k/50k/200k、400k 归档文本或 500 个归档条目等内部阈值截断。只有任务声明的 `max_bytes` / `max_lines` 或 evaluator 的协议上限能形成分页边界。
- **没有 provider-hosted code execution**：`run_python` 和 `solve_constraints` 都通过 PLE `write_file` + `exec` 在任务容器执行，不使用模型供应商的托管代码工具。
- `run_python` 的临时脚本固定在 `/tmp/astraea_compute/`；该目录本身不算 Baseline 工件，脚本必须额外产生至少一个非空契约交付物变化才能打开 Baseline。probe 文件、辅助脚本和临时输出不能替代正式交付物。
- `run_command` / `run_python` 的 Baseline 差分由真实 workspace effect 探针完成：扫描 workdir 与额外可写根目录，记录 `size:mtime_ns:sha256`，只接受非空且命中显式契约路径的变化。探针脚本有真实子进程回归测试；执行失败会记录 `workspace_effect.probe_failed`，不会把探针故障伪装成“确实没有文件变化”。命令 Baseline 被接受后，运行时重新读取并登记交付物 metadata，确保 `TaskState.deliveries` 与磁盘一致。
- `run_command` / `run_python` 的非零退出、超时或 transport failure 统一映射为 `ToolResult.ok=false`；输出、JSON 回执、`exit_code` 和 `timed_out` 仍完整保留，Baseline 门禁、循环检测和 UI 不再把失败命令当作成功。
- `run_python` 返回最后一个单行 JSON 作为 `result`，原始输出保留在 `compute.execution` 审计事件；模型上下文只接收紧凑回执。
- `solve_constraints` 不伪造分数：任务容器缺少求解器时返回 `status=unavailable` 和所需模块；候选、证据与 Pareto ID 只追加，不删除历史候选。
- 幂等重放只覆盖非 append 的 `write_file` 覆盖写。相同 tool name + canonical arguments 的连续重复调用返回 `idempotent_replay=true`，不再次产生远端写副作用；append、`run_command`、`run_python`、`solve_constraints`、状态更新、MCP 写操作和任何穿插的 mutation 都会清掉旧回执，不能把通用命令误当作幂等操作。
- 工具参数先做 JSON 解析，再做 JSON Schema 和业务语义校验。Strict 工具调用会把可选字段变成 required + nullable；本地校验前会递归把这些可选 `null` 归一化为省略，必填 `null` 仍保留并拒绝。Schema 失败返回 `INVALID_TOOL_ARGUMENTS`，metadata 包含 `error_category`、`schema_path`、`expected`、`received` 和 `retryable`，模型可据此精确修正。
- `set_contract.deliverables` 接受路径字符串或 `{path, description}`；运行时把描述与路径分离，契约只保存路径。`DeliveryItem.graded` 区分正式交付物与辅助脚本，确定性门禁只检查 graded artifacts 和契约路径。Baseline 使用更严格的显式契约路径匹配，空 contract 不放宽为任意文件，并支持 Bootstrap 挂载别名。
- `set_requirement_status` 只更新验证状态和证据，不改变 requirement 的 active/superseded 生命周期；satisfied/inferred 必须关联真实存在且未标记 `stale_after_write` 的 evidence ID。模型创建的无哈希文件证据会在首次权威复核时绑定当前 SHA-256；后续哈希变化才会标记陈旧，避免“复核一次就立即失效”的死循环。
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

每个 operation 都是扁平对象：`op` 必填，其它字段按操作类型选用。JSON Schema 通过 `allOf` + `if/then` 表达每个 op 的必填字段，并在 description 中列出；handler 保留同一份必填规则作为语义校验兜底。`add_calculation` 明确要求 `formula`、`value`、`unit`、`dimension`。

`deliverables` 为兼容路径字符串和 `{path, description}` 对象，保留一个小型 `oneOf`；加上条件必填约束，Auto 仍会跳过 `update_task_state` 的 provider strict，改由扁平 Schema 与语义校验共同保证正确性。旧 `update.operations` 包装只在内部兼容层保留，不再发送给模型。Plan Prompt 明确本阶段不调用 `add_calculation`，公式写入 milestone verification 或 requirement acceptance，数值计算记录在 Execute 产生数值后再写入。

| `op` | 必填字段 | 可选字段 |
|---|---|---|
| `set_goal` | `goal` | — |
| `set_contract` | 无 | `deliverables`、`hard_constraints`、`soft_objectives`、`assumptions`、`acceptance_criteria` |
| `upsert_requirement` | `statement` | `id`、`title`、`source`、`revision`、`supersedes`、`acceptance`、`acceptance_test`、`hard`、`hard_constraint`、`confidence`、`status` |
| `set_requirement_status` | `id`、`status` | `evidence_ids`、`note` |
| `upsert_plan` | `title` | `id`、`verification`、`status`、`note` |
| `add_constraint` | `text` | `source`、`status`、`note` |
| `add_evidence` | `source`、`summary` | `kind` |
| `add_standard` | `code` | `id`、`title`、`edition`、`clause`、`source`、`applicability`、`status` |
| `add_calculation` | `formula`、`value`、`unit`、`dimension` | `id`、`title`、`source_refs`、`symbol`、`status` |
| `add_decision` | `text` | — |
| `add_open_question` | `text` | — |
| `add_lesson` | `fix` | `trigger`、`failure`、`root_cause`、`validation`、`scope`、`confidence` |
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


### 2.4 论文文件类型覆盖

PLE 论文 Figure 6/7 的 16 个具体后缀与 `archives` 类别对应当前能力如下。这里区分“能读到内容”与“具备完整语义解析”；输出验证复用同一读取/解析链，不再维护第二套输出格式解析器。

| 后缀/类别 | 当前覆盖 | 已知边界 |
|---|---|---|
| `.pdf` | pypdf 提取全部页面文本、注释和元数据；无文本层时用 PyMuPDF 渲染并 OCR | OCR 依赖本机 Tesseract；加密 PDF 明确失败 |
| `.xlsx` | openpyxl 读取全部 sheet、单元格、公式和缓存值；保留全部 defined names | 图表、宏和嵌入对象的语义不展开；`.xlsm` 同样支持 |
| `.csv`、`.json` | charset-normalizer 检测编码后完整解析；JSON 额外校验结构并保留全部顶层 key | 极短非 UTF-8 文本的编码判断可能不唯一 |
| `.docx` | python-docx 提取正文、表格、页眉、页脚；XML 补文本框、批注、脚注、尾注和嵌入文件 | 嵌入对象仅在其格式受支持时递归展开 |
| `.eml` | 关键头信息、plain/HTML 正文和全部附件；受支持附件递归解析内容 | 未知二进制附件只保留元数据并标记 partial |
| `.md` | 编码检测后完整文本 | 无额外语义解析 |
| `.dxf` | 原始文本完整返回；ezdxf 汇总 modelspace、paper space、块、尺寸、图层、单位和范围 | 不重建完整几何拓扑 |
| `.dwg` | 自动探测 `ODAFileConverter` 或 `dwg2dxf`，转换后复用 DXF 解析器 | 未安装转换器时明确 unsupported，不静默返回空内容 |
| `.ifc` | 原始文本完整返回；ifcopenshell 汇总 schema、单位、实体、关系、空间结构和几何类型 | 详细几何/关系校验仍由 `run_python` 或专用 verifier 执行 |
| `.FCStd` | ZIP 全条目与 UTF-8 成员；Document.xml 对象元数据；FreeCAD 可用时追加对象树、Shape 有效性和包围盒 | 无 FreeCAD 时保留 XML/容器语义并标记 partial |
| `.png`、`.gif` | Pillow 元数据、完整 OCR 文本；`view_image` 提供视觉查看 | OCR 失败/空文本会标记 partial；视觉理解仍走多模态工具 |
| `.html` | BeautifulSoup 静态正文、标题、链接、表单和表格；检测到脚本时尝试 Playwright 或系统 Chromium 动态渲染 | 动态渲染不可用时保留完整源码并标记 partial；渲染器离线运行 |
| `.py`、`.cc` | 编码检测后完整源码 | 无额外语义解析 |
| `archives` | ZIP/TAR/TGZ/GZ/7z/RAR 全条目列表；UTF-8 成员直接提取，受支持成员递归解析 | RAR 需要 `unrar`、`7z/7zz` 或 `bsdtar` 后端；未知二进制成员只列条目并标记 partial |

输出端：`.md`、`.csv`、`.json`、`.html`、`.py`、`.ifc`、`.dxf` 等文本格式可由 `write_file` 直接生成；`.pdf`、`.xlsx`、`.docx`、`.png`、`.gif`、`.FCStd` 等二进制/容器格式通过 `run_python` 调用任务镜像中的库生成。运行时没有按论文输出类别重复实现专用生成器，Package 与官方 grader 只消费真实文件。

冗余与误导项：旧 `.xls` 曾注册到 ExcelParser，但 handler 实际不支持；现已在 dispatch 层明确返回 unsupported。除 PPTX 外，PDF、Office、EML、archives、FCStd 和 HTML 都使用统一解析服务，不再保留第二套容器提取实现。

可选外部能力：动态 HTML 可安装 `.[web]` 后执行 `playwright install chromium`，或提供系统 Chromium；DWG 需要 `ODAFileConverter`/`dwg2dxf`；RAR 需要 `unrar`、`7z/7zz` 或 `bsdtar`；FCStd 的完整 Shape 语义需要 FreeCAD Python 模块。缺少这些依赖时返回明确 warning/unsupported，不伪造完整解析。

解析器在 harness serve 进程的独立 worker 中运行，默认超时 120 秒；因此解析依赖应装在 harness 镜像。`run_python` / `solve_constraints` 则通过 PLE 协议在 task 容器执行，使用任务镜像的 Python 和依赖，两者环境不能混为一谈。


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
- 每个 assistant 轮次最多执行 10 个工具调用；被跳过的用失败回执补齐，保证不会出现“有 call 没 result”的断裂历史。请求默认允许并行工具调用，读操作最多 6 路同时执行；流式生成超过 10 个不同 tool-call index 时提前停止接收，但保留前 10 个完整调用执行，避免 provider 继续生成无法执行的大批次。
