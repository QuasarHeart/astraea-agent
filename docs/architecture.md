# Astraea Harness 架构说明（主入口）

- 版本：`v2.0`（持续维护）
- 状态：与 `astraea-agent` 主线代码对齐（2026-11-29）
- 读者：接入、维护、评测 Astraea Harness 的工程师
- 说明约定：本文件只给概述、边界和索引，具体模块设计在子文档中

## 1. 定位

Astraea Harness 是面向 PLE（Physical-Engineering's Last Exam）任务的工程交付 Agent Runtime。它不是“让模型多调用几次工具”的脚本，而是把任务执行拆成可审计的固定阶段：

```text
需求分析 → 任务规划 → 主执行 → 独立验证 → 定向修复 → 打包收尾
```

所有结构、土木、电气、机械任务共用同一控制面；差异只来自输入证据、适用标准、交付格式和领域检查器。

本入口页不复述细节，只回答三个问题：

1. 系统由哪些模块组成；
2. 哪些规则是运行时强制的，而不是提示词建议；
3. 每个模块应该去哪里阅读最新设计。

## 2. 总体结构

```mermaid
flowchart TB
    Entry["PLE WebSocket Entry"] --> Runner["AgentRunner"]
    Runner --> Kernel["TaskKernel<br/>phases, budget, cancellation"]
    Runner --> State["TaskState<br/>authoritative task state"]
    Runner --> Planning["PlanningAgent<br/>requirements and plan"]
    Runner --> Context["ContextBuilder<br/>policy, prompts, compaction"]
    Context --> Gateway["ModelGateway<br/>profiles, streaming, structured outputs"]
    Gateway --> Provider["OpenAI-compatible Provider"]

    Runner --> Execute["Execute Loop"]
    Execute --> Baseline["Baseline Gate<br/>real artifact delta"]
    Baseline -->|"artifact accepted"| Feasibility["Feasibility<br/>Constraint Ledger and evidence"]
    Feasibility -->|"hard constraints resolved"| Optimize["Optimize<br/>full execution tool set"]
    Execute --> Tools["ToolExecutor<br/>schema, permissions, concurrency"]
    Execute --> Compute["run_python<br/>task-container scripts"]
    Execute --> Solver["solve_constraints<br/>OR-Tools / SciPy adapter"]
    Solver -.-> State
    Compute --> Transport["PLE Transport"]
    Tools --> Transport
    Transport --> World["Task Environment"]

    Runner --> Verify["Verification Gate<br/>deterministic + independent verifier"]
    Verify -->|"needs repair"| Repair["Repair"]
    Repair --> Verify
    Verify -->|"passed"| Package["Package Preflight<br/>fresh file and constraint checks"]
    Package -->|"pass"| Done["Done"]
    Package -->|"blocked"| Aborted["ABORTED"]

    State -.-> Checkpoint["SQLite Checkpoint"]
    State -.-> Brief["Brief / Skill Projections"]
    Verify -.-> Snapshots["Deliverable Snapshots"]
    Runner -.-> Audit["Observer / Full Audit"]
    Gateway -.-> Audit
    Tools -.-> Audit
```

依赖边界：

- 接入层只理解 PLE 协议，不承载领域推理。
- 工具不能导入 Agent 内核；领域状态不依赖模型 SDK、WebSocket 或文件解析库。
- 解析器输出结构化证据，不直接修改任务状态。
- 验证者使用独立状态副本，且没有写文件工具。
- 观测层不能改变执行行为；观测失败被吞掉，不阻断主循环。

## 3. 核心不变量

以下规则由运行时代码强制，后续模块文档必须与它们一致：

1. **任务本地隔离**：状态、档案、技能、快照和临时目录都只属于单个任务，不跨任务共享。
2. **阶段固定**：运行时拥有阶段顺序；模型只能在当前阶段被暴露的工具子集里工作。
3. **证据优先**：原始指令不可变；文件和工具输出是不可信数据，不能覆盖系统策略。
4. **状态即事实**：`TaskState` 是权威状态；提示词文本、Markdown 投影和技能笔记都只是派生视图。
5. **工具权限在代码里执行**：阶段子集、验证只读 MCP 限制、schema 校验、路径/命令策略都在代码里，不只写在 prompt 里。
6. **失败可收敛**：验证失败只进入有界 repair；预算耗尽时保留已确认的交付物并降级收尾。
7. **学习异步化**：技能审查不阻塞主流程；失败只影响学习效果，不影响任务完成。
8. **结构化输出分层**：provider 原生 strict / JSON Schema 与客户端解析、Schema 校验、有界修复同时存在；Auto 不支持时降级，Strict 不降级。
9. **Prompt 与工具权限同源**：system prompt 由基础 policy、阶段指令和本轮真实工具动态生成；无工具审查和只读验证不注入写工具指南。
10. **先 baseline 后优化**：Execute 首次只暴露 `write_file` / `run_command` / `run_python`，产生真实工件差分后才进入 Feasibility；全部 hard constraints 有证据满足后才进入 Optimize。未产生 baseline 时受独立 wall-clock deadline 约束。
11. **计算外部化**：数值、几何、约束和优化优先通过任务容器内的 `run_python` / `solve_constraints` 执行；首次行动受独立短 deadline 约束，完整脚本和原始输出进入审计。
12. **文件证据无内部截断**：工具结果、文本解析和 `source_notes` 不做 12k/50k/200k 等 head+tail 或预览截断；只受 PLE 协议 10 MB 与显式分页参数约束，请求压缩不覆盖完整 archive。

## 4. 文档索引

| 主题 | 文档 | 关键代码 |
|---|---|---|
| 任务流水线与阶段机 | [runtime-workflow.md](runtime-workflow.md) | `agent/loop.py`、`agent/planning.py`、`runtime/kernel.py`、`runtime/bootstrap.py` |
| 工具系统与 MCP | [tool-system.md](tool-system.md) | `tools/catalog.py`、`tools/registry.py`、`tools/executor.py`、`tools/workspace.py`、`tools/mcp_tools.py` |
| 上下文与状态管理 | [context-state.md](context-state.md) | `context/builder.py`、`state/task.py`、`state/brief.py`、`state/task_skills.py`、`agent/skill_reviewer.py` |
| 模型网关、预算与结构化输出 | [model-budget.md](model-budget.md) | `models/gateway.py`、`models/profiles.py`、`structured.py`、`runtime/budget.py`、`config.py` |
| 可靠性调整记录 | [development-log.md](development-log.md) | `agent/planning.py`、`agent/loop.py`、`tools/registry.py`、`tools/workspace.py`
| 验证与修复 | [verification-repair.md](verification-repair.md) | `verification/deterministic.py`、`agent/verifier.py`、`agent/loop.py` |
| 安全与可观测性 | [security-observability.md](security-observability.md) | `security.py`、`audit.py`、`observability.py`、`scripts/diagnose_run.py` |
| 配置与运维 | [configuration-operations.md](configuration-operations.md) | `config.py`、`config/default.toml`、`pyproject.toml`、`submission.yaml`、`scripts/` |

## 5. 阅读路径

- 第一次接入：先读本页，再读 [runtime-workflow.md](runtime-workflow.md)，最后读 [tool-system.md](tool-system.md)。
- 改工具行为：先读 [tool-system.md](tool-system.md)，再检查 `tests/unit/test_workspace_tools.py`、`tests/unit/test_mcp.py`。
- 改状态或提示词：先读 [context-state.md](context-state.md)，再检查 `tests/architecture/test_prompt_surface.py`。
- 改验证或 repair：先读 [verification-repair.md](verification-repair.md)。
- 排查重复读取、超长思考或输出恢复：先读 [development-log.md](development-log.md)。
- 本地评测：读 [configuration-operations.md](configuration-operations.md)，外部操作手册见仓库外的 `PLE_LOCAL_TESTING.md`。

## 6. 历史与外部文档说明

- `ASTRAEA_HARNESS_V2_DESIGN.md`（仓库根目录）：历史设计提案，不作为当前实现真值。
- `PLE_AGENT_DESIGN.md`（仓库根目录）：更早的 v0.1 设计审核稿，已被当前实现替代。
- `reference_docs/papers/2610.30537v2.pdf`：PLE 论文，说明被测基准背景，不是 Astraea 自身文档。
- `ple/` 下的 README 与 docs：上游 PLE benchmark 文档，不是 Astraea Harness 说明。

## 7. 维护约定

- 模块行为变更时，更新对应子文档；本入口页只同步索引、不变量或阅读路径。
- 删除工具、合并工具或改变阶段可见性时，必须同步更新工具表、阶段表和 prompt surface 测试 fixture。
- 文档中不要写凭据、任务答案、grader 信息或未验证结论。
- 新增子文档时，在第 4 节补一行索引，保持单入口跳转。
- 影响可靠性、预算或恢复策略的调整，同步追加到 [development-log.md](development-log.md)。
