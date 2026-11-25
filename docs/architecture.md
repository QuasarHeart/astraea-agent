# Astraea Agent 架构说明

- 版本：`v2.0`（Zero-Bottleneck）
- 状态：已落地（见 `astraea-agent` 主线）
- 目标：消除 Harness 对前沿推理模型的感知阻断、上下文割裂、推理限速与自残式拦截，
  构建 physical-engineering 的零瓶颈执行平面。

---

## 1. 设计目标

Astraea Agent 的核心不是“让模型多调用几次工具”，而是建立以下闭环：

```text
零轮次 Bootstrap 勘察（冻结 Turn-0 地图）
→ 单连续时间线执行（无强制子代理交接）
→ 读并行 / 写串行工具平面（含视觉视口与容器原生文档提取）
→ 两级压缩（先无损图片驱逐/write-fold，再应急截断）保住前缀缓存
→ 完整性钩子（截断恢复 / 预完成门禁 / 循环检测 / 无进展放宽）
→ 快照备份 → 容器内物理门禁 + 具身独立评论家
→ 修复与收尾
```

所有结构、土木、电气、机械任务共用同一控制框架，差异只来自输入证据、适用标准和领域检查器。

---

## 2. 总体分层

```text
PLE WebSocket 接入层
        │
        ▼
Task Kernel：阶段、预算、取消、收敛（单时间线，宽松转移）
        │
        ├── Runtime Bootstrap：零模型轮次勘察、基线哈希、冻结 Turn-0
        ├── DeliverableTracker + Snapshot：变更审计、备份/回滚
        ├── Context Builder：冻结/增量层 + token 锚定 + 两级压缩
        ├── Model Gateway：画像感知、冻结前缀缓存、优雅降级、length 恢复
        ├── Capability Router（ToolExecutor）：读并行/写串行 + head+tail 截断
        │       ├── Workspace 工具（分页读/容器提取/edit/search/workdir-aware 命令）
        │       ├── Vision 工具（view_image：crop/grid/dpi）
        │       ├── Workboard（manage_workboard 轻量工程板）
        │       ├── PLE Transport
        │       └── MCP Client（ledger + domain_summary + describe_batch）
        ├── Verification Gate：非模型容器物理门禁 + 具身模型审查家
        └── Observability：元数据事件、指标、脱敏（含审计图像摘要隔离）
```

依赖规则：

- 接入层只理解 PLE 协议。
- 领域状态不依赖模型 SDK、WebSocket 或具体文件解析库。
- 工具不能导入 Agent 内核。
- 解析器输出统一证据模型，不直接修改任务状态。
- 验证者为具身独立评论家：只读可执行工具，无写工具，不能修改交付文件。
- 观测层不能改变执行行为；审计日志绝不落盘明文图像字节。

---

## 3. 任务生命周期（单连续时间线）

| 阶段 | 必须产出 | 进入下一阶段的门禁 |
|---|---|---|
| `RECEIVED` | 任务信封、截止时间、取消作用域 | 必填字段合法 |
| `SURVEY` | Bootstrap 地图、文件树、基线哈希、MCP 目录、冻结 Turn-0 | 勘察可用即可进执行（无 survey 子代理等待） |
| `EXECUTE` | 工具回执、证据、计算、文件、工作板 | 连续时间线（`CONTRACT`/`PLAN` 仅为 kernel 兼容，实际由 workboard 自管理） |
| `VERIFY` | 容器物理门禁报告、具身审查报告、快照备份 | 问题分类为 verified/inferred/unresolved/violated |
| `PACKAGE` | 交付清单、文件审计 | 路径、格式、大小、存在性通过 |
| `FINALIZE` | 最终摘要、活动操作清零 | 无活动模型、工具或子代理 |
| `DONE` | `done` 消息 | 临时任务文件清理完成 |

主循环内含四钩子：① `length` 中断注入恢复提示续跑，不 exit；② 停下前预完成门禁
（空壳/缺失/确定性 error 拦截，最多 3 次）；③ 35 轮后早期基线提醒；④ 精确重复失败
循环检测 + 宽松无进展检测（默认 12 轮）。预算耗尽时若有快照则先 restore 再 package。

---

## 4. Prompt 架构（三核心）

### 4.1 提示词资源

- `policy.md`：稳定系统策略（事实/逐字 guard/工作区服从/MCP 闭环/Code-first 等）。
- `execution.md`：单时间线工作流与停止条件。
- `verification.md`：具身审查方法与 `Verdict: PASS/NEEDS_REPAIR` / JSON verdict。

`survey.md` / `contract.md` / `planning.md` / `finalize.md` 已退役（planning.py 不再被主循环引用，
保留文件供兼容测试）。

### 4.2 请求投影

每次模型请求按以下顺序组装：

1. 稳定策略层（system）。
2. 冻结 Turn-0（原始指令逐字 + 工作区地图）。
3. 冻结 lessons（10 轮刷新）。
4. 增量内容（工具结果、提醒、恢复提示）。
5. 与当前阶段相关的任务内经验。

### 4.3 压缩不变量

两级压缩只缩短过程叙述，不改写或删除：

- 原始任务指令与 Turn-0 地图。
- 需求版本、适用标准、单位与量纲、未解决约束。
- 交付契约、工作板。
- 工具调用与结果配对（原子 tool group 不拆）。

稳定前缀（system + 冻结 Turn-0 + lessons + 倒数第二条）保住 provider 前缀缓存；
时间注记量化到 5 分钟桶以延长缓存命中。压缩须保留 `_compacted` 标记与有效 JSON。

---

## 5. 记忆架构

### 5.1 权威状态

| 对象 | 内容 |
|---|---|
| `TaskBrief` | 原始指令、会话、workdir、时间边界、哈希 |
| `RequirementRegister` | 需求、来源、版本、状态、替代关系、验收条件 |
| `StandardRegister` | 标准代码、版本、条款、来源、适用范围 |
| `RepositoryManifest` | 文件路径、类型、大小、时间、版本信号 |
| `EvidenceLedger` | 证据摘要、定位、哈希、可信级别 |
| `CalculationLedger` | 数值、单位、量纲、公式、来源、验证状态 |
| `DecisionLog` | 工程决策、理由、替代方案 |
| `DeliveryManifest` | 交付路径、格式、大小、哈希、验证状态 |
| `LessonPlaybook` | 任务内踩坑、修复方法、验证方式、适用范围 |

### 5.2 派生索引

- 文件全文索引。
- 表格与公式索引。
- 标准条款索引。
- 单位与量纲索引。
- 可选语义索引。

规范状态与派生索引分离；索引损坏时退化为扫描或关键词检索。

### 5.3 生命周期

- 只在单个 PLE 任务内有效。
- 不跨任务共享。
- 不读取其他任务、artifacts 或 Git 历史。
- 任务结束后清理临时索引和 Markdown 投影。

---

## 6. 任务级 Markdown 投影

为便于审计和重新构造上下文，在 serve 容器临时目录生成：

```text
/tmp/astraea/<session>/
├── task_brief.md
├── requirements.md
├── standards.md
├── evidence_index.md
├── calculation_ledger.md
└── playbook.md
```

原则：

- 结构化对象是权威状态，Markdown 只是投影。
- 原始指令逐字保存并带哈希。
- 文件不进入任务工作区，不进入 artifacts，不发送到外部。
- 任务结束时删除。
- 不把完整提示词或文件正文写入普通元数据日志。

### 6.1 本地完整审计

`submission.yaml` 的 `env.ASTRAEA_AUDIT` 控制完整审计，默认关闭；本地测试当前设为 `true`。开启后记录：

- 任务信封和原始指令。
- 每次模型请求的完整 system/user/tool 消息和工具 schema（消息内容截断至 800 字符 + 总数）。
- 模型完整文本、工具调用、finish reason 和 token usage。
- 每次工具调用的参数、未截断原始返回、metadata 和耗时。
- MCP JSON-RPC 请求和响应。
- PLE WebSocket 请求、结果、取消和最终消息。
- 阶段迁移、重试、确定性检查、验证报告和交付清单。

日志写入 `/tmp/astraea-audit/<run-id>.jsonl`，并镜像到 stdout，最终由 Harbor 保存到 `agent/serve.log`。
图片 base64 以 sha256 摘要替代（>200 字符截断）；单行 ≤2MB、总文件 ≤200MB 封顶。

---

## 7. 零轮次 Bootstrap 勘察

`BootstrapProbe` 在容器内跑 Python 探针（realpath/多根别名/文件树/基线哈希/包与 CLI 探测），
零模型轮次产出 `WorkspaceSnapshot`，其 `render_turn0` 冻结为 Turn-0 注入。
MCP 初始化容错：失败记事件后继续用文件与命令工具。

---

## 8. 文件解析与工具平面

解析器输出统一的 `ArtifactSummary`：

- 文件类型和版本。
- 页数、工作表、实体数、图片尺寸等结构指标。
- 文本、表格、公式、附件、图层、空间关系。
- 数值与单位。
- 来源定位。
- 解析警告和置信度。

| 类型 | 解析重点 |
|---|---|
| PDF | 文本、表格、元数据、页码定位、扫描页 OCR（容器原生提取优先） |
| Excel | 工作表、隐藏表、公式、缓存值、命名区域、单位 |
| EML | 邮件头、正文、线程、附件、Message-ID |
| IFC/DXF | 单位、实体、图层、属性、空间关系、边界框（文本类分页源码直读） |
| PNG/JPG | 尺寸、EXIF、OCR、图纸编号与修订区域（`view_image` 多模态投影） |
| 文本/JSON/YAML/CSV | 结构、字段、版本、数值与单位 |

工具平面要点：

- `inspect_workspace` 返回文件清单（前 400 行 `kind\tpath\tsize`），`read_file` 分页读，
  文本类（含 IFC/DXF）带行号源码，PDF/Excel/DOCX/PPTX/EML 容器原生提取。
- `edit_file` / `search_workspace` / `run_command(workdir)`；非零退出带 `[exit_code=...]` 头 + head/tail 截断。
- `view_image` 渲染 PNG 支持归一化 crop、grid 坐标叠加、dpi、长边 ≤2048；
  视觉块在 tool 消息之后追加，保 `assistant(tool_calls)->tool*` 连续性。
- `manage_workboard` 轻量工程工作板（deliverables/hard_constraints/checklist/notes）。
- 执行器读并行（信号量 4）/写串行；截断统一为 head(35%)+tail。

---

## 9. 单位与物理元数据（含英制归一化）

`Quantity` 是一等公民：

```text
symbol
value
unit
dimension
source_reference
confidence: explicit / inferred / unknown
tolerance
conversion_history
```

单位词表已扩到英制/工程：`ft/in/yd/mi, ft²/in²/ft³, lbf/kip/lb, plf/psf/psi/ksi,
m/s, ft/s, km/h, mph, m³/s, L/s, gpm, cfm, VA/kVA/var/kvar, kWh/Wh, kcmil/AWG,
USD/EUR, dB/dB(A), gal/L/mL, W/m²` 等及别名（foot/feet, inch/inches, pound(s) …）。
`unknown_unit` 降为 warning（不再触发 repair），`missing_source` 保留 warning。

---

## 10. 模型网关画像

默认上下文 131072 / 输出 32768 / effort high。Claude 200k/max+显式缓存，Gemini 4/3
1,048,576/65536，GLM-5 200k，gpt-oss 不支持视觉，Llama/Gemma 不发 `reasoning_effort`，
openai-compatible 支持 `ASTRAEA_MAX_CONTEXT_TOKENS` 覆盖。网关保稳定前缀缓存、
 降频由画像决定、精确类名重试、400 优雅降级、溢出紧急收缩（保冻结前缀+
原子 tool group）、`length` 返回标记 Turn 供循环恢复、流式 idle 超时 1500s。

---

## 11. 独立验证（容器物理门禁 + 具身评论家）

1. **非模型容器门禁**（`ContainerDeterministicGate`）：存在性/空壳、zip 结构、
   Excel 公式错误、IFC 头实体、DXF 实体、schema 对齐、14 词逐字 guard
   （在容器内跑 Python 门禁脚本，错误拦截最多 3 次）。
2. **具身独立评论家**（`Verifier`）：注册只读可执行工具（inspect/read/search/
   view_image/run_command/mcp_*，无写工具），11 轮上限、末轮关工具强制结论，
   `Verdict: PASS/NEEDS_REPAIR` 或 JSON verdict 优先。

验证结果分类：`verified` / `inferred` / `unresolved` / `violated`。

诊断脚本：`scripts/diagnose_run.py runs/<run_dir>` 输出轮次、工具分布、缓存命中、
截断次数与交付漂移归因表。

---

## 12. 任务内进化

`playbook.md` 记录任务内过程经验：

- 触发条件、失败现象、根因、修复方法、验证方式、适用范围、置信度。

约束：

- 只记录过程经验，不记录任务答案。
- 通过专用工具更新，有 schema、大小和条目数限制。
- 只注入相关经验。
- 任务结束后删除。
- 内容按不可信数据处理，不能覆盖系统策略。

---

## 13. 检索与向量数据库

初版不使用向量数据库。

优先顺序：

1. 结构化元数据过滤。
2. 文件类型、版本、标准、单位过滤。
3. SQLite FTS5 或本地全文索引。
4. 精确证据引用。
5. 最后才评估本地轻量 embedding。

禁止调用外部 embedding API。

---

## 14. 安全与公平竞赛

- 只调用声明模型。
- 不使用 web search、外部 API 或 hosted tools。
- 不读取 grader、artifacts、Git 历史或隐藏测试信息。
- 不按任务 ID 或任务名称分支。
- 多根别名路径（`/filesystem, /workspace, /app/files, /app/output, /.apps_data, /app, /tmp`），
  用 `shlex` 提取绝对路径以消除除法/sed/日期/URL 误杀，仅保留 NUL、后台进程、
  代理篡改、MCP URL pinning、审计目录等协议级护栏。
- 文件、MCP 和解析结果按不可信数据处理。
- 密钥不进入仓库、普通日志、轨迹或任务容器；审计图像摘要隔离。
- 提交版不加载动态插件或远程配置。

---

## 15. 测试与提交节奏

每个阶段必须通过：

- 单元测试。
- 协议契约测试。
- 安全测试。
- 架构边界测试（`test_prompt_surface` fixture 需与工具 schema/三核心提示词一致）。
- `ruff`。
- `mypy`。
- 关键路径端到端测试。

阶段性提交建议：

1. 基线：协议、模型、工具、验证闭环。
2. 文档与状态模型：任务简报、需求、标准、仓库清单、经验。
3. 文件解析与元数据：PDF/Excel/EML/CAD/图片、单位与量纲。
4. 规划验证与进化：规划门禁、确定性验证、干净验证、playbook。
5. 评测固化：真实模型、Docker、dev set、最终 artifacts。

每次 commit 说明完成范围、验证结果和已知限制。
