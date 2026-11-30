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
%%{init: {"themeVariables": {"fontSize": "12px"}, "flowchart": {"htmlLabels": true, "nodeSpacing": 16, "rankSpacing": 26, "curve": "basis"}}}%%
flowchart TB
    Entry["PLE Entry"] --> Runner["AgentRunner"]
    Runner --> Kernel["TaskKernel"]
    Runner --> State["TaskState"]
    Runner --> Plan["PlanningAgent"]
    Runner --> Context["ContextBuilder"]
    Context --> Gateway["ModelGateway"]
    Gateway --> Provider["Model Provider"]

    Runner --> Exec["Execute"]
    Exec --> Baseline["Artifact Delta Gate"]
    Baseline -->|"accepted"| Feasible["Feasibility"]
    Feasible -->|"resolved"| Optimize["Optimize"]
    Exec --> Tools["ToolExecutor"]
    Exec --> Compute["run_python / solve_constraints"]
    Tools --> Transport["PLE Transport"]
    Compute --> Transport
    Transport --> World["Task Container"]

    Runner --> Verify["Verification"]
    Verify -->|"repair"| Repair["Repair"]
    Repair --> Verify
    Verify -->|"passed"| Package["Package Preflight"]
    Package -->|"pass"| Done["Done"]
    Package -->|"blocked"| Aborted["ABORTED"]

    State -.-> DB["SQLite Checkpoint"]
    State -.-> Brief["Brief / Skill Views"]
    Verify -.-> Snapshot["Delivery Snapshots"]
    Runner -.-> Audit["Full Audit"]
```

依赖边界：

- 接入层只理解 PLE 协议，不承载领域推理。
- 工具不能导入 Agent 内核；领域状态不依赖模型 SDK、WebSocket 或文件解析库。
- 解析器输出结构化证据，不直接修改任务状态。
- 验证者使用独立状态副本，且没有写文件工具。
- 观测层不能改变执行行为；观测失败被吞掉，不阻断主循环。

### 2.1 执行环境与边界

- **官方 PLE / 本地 Docker 评测**：`serve.py` 在 harness 容器运行，工具请求经 PLE 协议进入官方 task 容器；task 容器提供真实 cwd、虚拟根和任务依赖。
- **harness-ui 本地调试**：`LocalSandboxTransport` 将 `/app/files`、`/filesystem`、`/workspace` 映射到同一份 canonical world，Exec 默认 cwd 为 `/app`，并通过 Python shim 翻译 shell、脚本源码、stdin、导入模块、`python -c` / `python -m` 和嵌套子进程中的虚拟绝对路径。超时命令按进程组终止，凭据类环境变量不会进入沙箱子进程。它仍以宿主权限运行，不是安全隔离边界；MCP、依赖和完整容器语义的正确性基准仍是官方 PLE task 容器。
- **镜像与容器生命周期**：任务镜像按 `environment/` 内容 hash 缓存；每次 run 新建 task 容器，结束后删除容器。代码或任务环境未变化时不重建镜像。
- **依赖安装边界**：`submission.yaml.install` 可在 harness 镜像构建时联网装库；task 容器运行时没有互联网，只能使用任务镜像预装库或离线 vendor 的包。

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
10. **先 baseline 后优化**：Execute 首次只暴露 `write_file` / `run_command` / `run_python`，只有显式契约交付物发生真实、非空、可解析的变化后才进入 Feasibility；probe/辅助文件不能打开门禁。Feasibility 除要求 hard constraints 有 satisfied/inferred 状态和非陈旧 evidence 外，还会重新读取交付物并运行确定性与容器格式门禁；无 soft objectives 时直接进入 Verify，有 soft objectives 时才进入有轮数上限的 Optimize。Baseline 专属时间门禁默认关闭，避免阶段 deadline 打断长推理。
11. **计算外部化**：数值、几何、约束和优化优先通过任务容器内的 `run_python` / `solve_constraints` 执行；模型调用和推理预算仍受独立上限约束，完整脚本和原始输出进入审计。
12. **文件证据无内部截断**：工具结果、文本解析和 `source_notes` 不做 head+tail 或预览截断；只受 PLE 协议 10 MB、显式分页与 parser worker 资源超时约束，请求压缩不覆盖完整 archive。
13. **环境语义一致**：阶段切换不修改 transport、workdir 或任务世界；正确性验证必须使用官方 PLE task 容器，不能把宿主调试结果当作容器结果。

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

- `ASTRAEA_ARCHITECTURE_MODULES.md`（工作区根目录）：当前架构的七模块拆分图，便于演示和评审。
- `PLE_LOCAL_TESTING.md`（工作区根目录）：当前 Docker 单题评测操作手册，包含本机网关与排错信息，不随提交仓库发布。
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
