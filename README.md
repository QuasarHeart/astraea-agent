# Astraea Agent

Astraea Agent 是面向 PLE（Physical-Engineering's Last Exam）的长程工程交付 Agent Runtime。它把需求分析、任务规划、工件执行、独立验证、修复和打包收尾拆成由代码强制执行的阶段，适用于结构、土木、电气和机械等工程任务。

## 核心能力

- **显式阶段机**：阶段顺序、预算、取消和收敛由 `TaskKernel` 与 `AgentRunner` 控制，不依赖模型自觉遵守。
- **证据与状态闭环**：`TaskState` 是任务内权威状态，需求、标准、约束、证据、计算、计划和交付物均使用 typed operations 更新。
- **Baseline → Feasibility → Optimize**：先产出可解析的真实工件，再解决全部硬约束，最后才优化软目标。
- **独立验证与 Package preflight**：确定性检查、格式/Schema 校验、只读模型验证和 fresh 文件指纹共同决定能否进入 `DONE`。
- **可靠模型接入**：OpenAI-compatible 流式调用、分阶段推理强度、结构化输出、provider 降级、有界恢复和完整审计。
- **通用工具平面**：文件、搜索、视觉、命令、状态、MCP 与任务本地技能；任务差异来自输入和证据，不来自硬编码任务分支。

## 架构

```mermaid
flowchart TB
    Client["PLE Evaluator / Local Client"] --> Entry["WebSocket Entry"]
    Entry --> Runner["AgentRunner"]

    Runner --> Kernel["TaskKernel<br/>phases, budget, cancellation"]
    Runner --> State["TaskState<br/>authoritative task state"]
    Runner --> Planning["PlanningAgent<br/>requirements and plan"]
    Runner --> Context["ContextBuilder<br/>policy, stage prompts, compaction"]
    Context --> Gateway["ModelGateway<br/>profiles, streaming, structured outputs"]
    Gateway --> Provider["OpenAI-compatible Provider"]

    Runner --> Execute["Execute Loop"]
    Execute --> Baseline["Baseline Gate<br/>real artifact delta"]
    Baseline -->|"artifact accepted"| Feasibility["Feasibility<br/>Constraint Ledger and evidence"]
    Feasibility -->|"hard constraints resolved"| Optimize["Optimize<br/>full execution tool set"]
    Execute --> Tools["ToolExecutor<br/>schema, policy, concurrency, receipts"]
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
    Package -->|"pass"| Done["done(final_message)"]
    Package -->|"blocked"| Aborted["ABORTED"]

    State -.-> Checkpoint["SQLite Checkpoint"]
    State -.-> Brief["Brief / Skill Projections"]
    Verify -.-> Snapshots["Deliverable Snapshots"]
    Runner -.-> Audit["Observer / Full Audit"]
    Gateway -.-> Audit
    Tools -.-> Audit
```

更详细的模块边界与阅读索引见 [docs/architecture.md](docs/architecture.md)。

## 快速开始

要求 Python 3.12+：

```bash
python -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
python serve.py
```

服务默认监听 `0.0.0.0:8000`，遵循 PLE WebSocket 任务协议。模型名、Base URL、API Key、推理强度和审计开关从环境变量或 `config/default.toml` 读取；凭据不要写入仓库。

## 测试

```bash
PYTHONPATH=src python -m pytest tests -q
python -m ruff check .
python -m mypy src
python -m compileall -q src
git diff --check
```

## 文档

- [架构说明](docs/architecture.md)
- [任务流水线与阶段机](docs/runtime-workflow.md)
- [工具系统与调用示例](docs/tool-system.md)
- [上下文与状态管理](docs/context-state.md)
- [模型网关与预算](docs/model-budget.md)
- [验证与修复](docs/verification-repair.md)
- [安全与可观测性](docs/security-observability.md)
- [配置与运维](docs/configuration-operations.md)
- [开发日志](docs/development-log.md)

本地浏览器测试台位于独立的 `astraea-harness-ui` 仓库；两者可克隆为同级目录。

## License

本项目使用 [Apache License 2.0](LICENSE)。
