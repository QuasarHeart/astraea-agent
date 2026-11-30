# Astraea Agent

Astraea Agent 是面向 PLE（Physical-Engineering's Last Exam）的长程工程交付 Agent Runtime。它把需求分析、任务规划、工件执行、独立验证、修复和打包收尾拆成由代码强制执行的阶段，适用于结构、土木、电气和机械等工程任务。

## 核心能力

- **显式阶段机**：阶段顺序、预算、取消和收敛由 `TaskKernel` 与 `AgentRunner` 控制，不依赖模型自觉遵守。
- **证据与状态闭环**：`TaskState` 是任务内权威状态，需求、标准、约束、证据、计算、计划和交付物均使用 typed operations 更新。
- **Baseline → Feasibility → Optimize/Verify**：先产出可解析的真实工件，再解决全部硬约束；有软目标才进入 Optimize，无软目标直接进入 Verify。
- **独立验证与 Package preflight**：确定性检查、格式/Schema 校验、只读模型验证和 fresh 文件指纹共同决定能否进入 `DONE`。
- **可靠模型接入**：OpenAI-compatible 流式调用、分阶段推理强度、结构化输出、provider 降级、有界恢复和完整审计。
- **通用工具平面**：文件、搜索、视觉、命令、状态、MCP 与任务本地技能；任务差异来自输入和证据，不来自硬编码任务分支。
- **完整文件解析**：PDF/OCR、Office、EML、HTML、CAD/BIM、图片与 ZIP/TAR/GZ/7z/RAR；可选 DWG 转换、FreeCAD 和动态浏览器能力明确降级。
- **容器语义对齐**：官方 PLE 评测在真实 task 容器执行；镜像按内容缓存，容器按 run 创建和销毁。

## 架构

```mermaid
%%{init: {"themeVariables": {"fontSize": "10px"}, "flowchart": {"htmlLabels": true, "nodeSpacing": 16, "rankSpacing": 26, "curve": "basis"}}}%%
flowchart TB
    Client["PLE / Docker Evaluator"] --> Entry["WebSocket Entry"]
    Entry --> Runner["AgentRunner"]
    Runner --> State["TaskState"]
    Runner --> Plan["PlanningAgent"]
    Runner --> Context["ContextBuilder"]
    Context --> Gateway["ModelGateway"]
    Gateway --> Provider["Model Provider"]

    Runner --> Exec["Execute"]
    Exec --> Gate["Artifact Delta"]
    Gate -->|"accepted"| Feasible["Feasibility"]
    Feasible --> Evidence{"Evidence gate"}
    Evidence -->|"blocked"| Feasible
    Evidence -->|"passed + soft objectives"| Optimize["Optimize"]
    Evidence -->|"passed + no soft objectives"| Verify
    Exec --> Tools["ToolExecutor"]
    Exec --> Compute["run_python / solver"]
    Tools --> Transport["PLE Transport"]
    Compute --> Transport
    Transport --> World["Task Container"]

    Runner --> Verify["Verification"]
    Verify -->|"repair"| Repair["Repair"]
    Repair --> Verify
    Verify -->|"passed"| Package["Package"]
    Package -->|"pass"| Done["Done"]
    Package -->|"blocked"| Aborted["ABORTED"]
    State -.-> Audit["Full Audit / Checkpoint"]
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

官方 Docker 单题评测（在 `ple/` 下执行）：

```bash
uv run python eval/run.py ../astraea-agent \
  --env-file ../local.env \
  --tasks-dir ../ple-dev-tasks/tasks \
  --tasks data-center-site-model \
  --trials 1 --attempts 1 --no-export
```

首次构建后镜像按内容缓存；后续测试只新建容器，不重复构建。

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
