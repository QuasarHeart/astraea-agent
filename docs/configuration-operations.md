# 配置与运维

## 1. 配置加载顺序

`Settings` 的取值优先级：

```text
代码默认值
  → TOML 配置文件（ASTRAEA_CONFIG，默认 config/default.toml）
    → 环境变量（ASTRAEA_*，最高优先级）
```

环境变量映射：

- 大部分字段直接对应 `ASTRAEA_<FIELD_UPPER>`；
- 审计开关对应 `ASTRAEA_AUDIT`。

校验规则：

- `0 < context_soft_ratio < context_emergency_ratio <= 1`；
- `0 < context_target_ratio < context_soft_ratio`；
- `context_protect_recent_rounds >= 1`；
- `context_summary_timeout_sec`、`context_summary_input_max_chars`、`context_summary_max_chars` 必须为正数；
- `max_inflight_requests <= 8`；
- `reasoning_char_cap >= 0`，0 表示禁用隐藏推理字符上限；
- `reasoning_time_cap_sec >= 0`，0 表示禁用推理耗时上限；
- `max_consecutive_output_recoveries >= 1`；
- `max_transport_timeouts >= 1`；
- `planning_phase_timeout_sec` / `planning_read_rounds_before_force` / `skill_review_timeout_sec` / `max_state_payload_chars` 必须为正数；
- `execute_baseline_timeout_sec` / `first_action_timeout_sec` / `first_action_recovery_sec` / `first_artifact_timeout_sec` 保留为正数配置，但只有 `baseline_deadline_enabled=true` 时才生效；
- `read_cache_max_entries` / `read_cache_max_chars` 必须为正数；
- `reasoning_effort` 与所有 `*_reasoning_effort` 必须是空、`low`、`medium`、`high`、`xhigh` 或 `max`；
- `audit_raw_stream_interval_sec >= 0.1`；
- `structured_output_mode` 必须是 `auto`、`strict` 或 `off`；
- `max_structured_repairs` 必须在 0～3 之间；
- `max_compute_output_chars >= 1000`，`solver_time_limit_sec` 必须为正数；
- `read_file` 默认 `max_bytes=10_485_760`，只受 PLE 协议单次 10 MB 上限约束；工具结果、文本解析和 `source_notes` 以完整内容为准。
- parser worker 默认 `ASTRAEA_PARSE_TIMEOUT_SEC=120`，内存上限由 `ASTRAEA_PARSE_WORKER_MEMORY` 控制（默认 1536 MiB）；超时/崩溃返回明确 failed，不返回静默残缺内容。

`baseline_deadline_enabled=false` 时，Baseline 不受阶段 deadline 限制；任务总预算、模型调用总超时、stream idle、reasoning 时间/字符上限、最大调用轮次和无进展检测仍然生效。

其它配置不满足上述校验时直接抛错，不让坏配置跑起来。

## 2. 主要配置项

| 项 | 默认 | 说明 |
|---|---|---|
| `max_model_calls` | 400 | 模型调用上限 |
| `max_tool_calls` | 1200 | 工具调用上限 |
| `max_stream_tool_calls` | 10 | 单个模型响应在流式生成阶段允许的最大工具调用数；超出即取消流，保留前 10 个完整调用执行 |
| `parallel_tool_calls` | true | 发送给 OpenAI-compatible 接口的并行工具调用开关；默认允许，读操作仍由 `max_read_concurrency=6` 限制同时并发数；provider 不支持时自动省略该参数 |
| `max_repair_rounds` | 2 | repair 轮次上限 |
| `max_optimize_turns` | 3 | 单次 Execute/Repair 循环进入 Optimize 后允许的最大模型轮次；达到后直接收尾，0 表示跳过 Optimize |
| `max_no_progress_turns` | 12 | 有效 TaskState 无进展检测阈值 |
| `max_consecutive_output_recoveries` | 3 | 连续 reasoning/length 恢复上限 |
| `max_transport_timeouts` | 2 | Planning/Execute/Verify 连续传输超时上限；达到后强制行动或兜底 |
| `planning_phase_timeout_sec` | 1800 | Requirements/Plan 单阶段墙钟上限 |
| `planning_read_rounds_before_force` | 2 | 只读未写状态的轮次阈值，之后强制下一次工具调用 |
| `execute_baseline_timeout_sec` | 1800 | 旧 Baseline 外层 deadline；仅 `baseline_deadline_enabled=true` 时生效 |
| `baseline_deadline_enabled` | false | Baseline 阶段时间门禁总开关；默认关闭，不设置首次行动/首次工件 deadline |
| `first_action_timeout_sec` | 1200 | 可选首次行动 deadline；默认不生效 |
| `first_action_recovery_sec` | 600 | 可选首次行动恢复窗口；默认不生效 |
| `first_artifact_timeout_sec` | 1800 | 可选首次工件 deadline；默认不生效 |
| `checkpoint_enabled` | true | 保存 SQLite TaskState checkpoint |
| `idempotency_enabled` | true | 非 append `write_file` 的连续重复回执重放 |
| `solver_loop_enabled` | true | Baseline 后进入 Feasibility；hard constraints、非陈旧 evidence、交付物复核和确定性门禁通过后才 Optimize；无 soft objectives 时直接 Verify |
| `max_state_payload_chars` | 20000 | 单次 `update_task_state` JSON 字符上限 |
| `model_call_timeout_sec` | 2700 | 模型调用总超时；为 30 分钟 reasoning 预留输出和工具调用余量 |
| `stream_idle_timeout_sec` | 300 | 流 idle 超时 |
| `reasoning_time_cap_sec` | 1800 | 首个可见输出/隐藏推理 episode 耗时上限；0 禁用 |
| `summary_timeout_sec` | 120 | 摘要超时 |
| `skill_review_timeout_sec` | 180 | Skill Review 首次请求与 reformat retry 共享的总上限 |
| `max_output_tokens` | 393216 | 全局输出预算默认值；DeepSeek 使用 provider 上限，其他模型受各自 ceiling 限制 |
| `reasoning_char_cap` | 360000 | 单次模型流的隐藏推理字符上限；0 禁用 |
| `read_cache_max_entries` / `read_cache_max_chars` | 64 / 32000000 | 任务本地读取缓存上限 |
| `context_soft_ratio` / `context_target_ratio` | 0.50 / 0.20 | 压缩触发/整个请求目标 |
| `context_summary_enabled` | true | 启用模型生成的旧过程 handoff summary |
| `context_protect_recent_rounds` | 20 | 结构化保护的最近 assistant-led 交互轮数 |
| `context_summary_timeout_sec` | 600 | 单次摘要模型调用超时 |
| `context_summary_input_max_chars` / `context_summary_max_chars` | 160000 / 40000 | 摘要输入/输出字符上限 |
| `max_read_concurrency` | 6 | 读工具并发 |
| `max_compute_output_chars` | 20000 | `run_python` / `solve_constraints` 返回给模型的紧凑输出上限；完整输出仍进审计 |
| `solver_time_limit_sec` | 120 | 任务容器内求解器的最大计算时间 |
| `max_final_message_chars` | 131072 | 最终消息上限 |
| `reasoning_effort` | `""` | 全局回退强度；阶段值为空时继承 |
| `requirements_reasoning_effort` | `""` | Requirements 独立强度；空=继承全局 |
| `planning_reasoning_effort` | `""` | Plan 独立强度；空=继承全局 |
| `execute_reasoning_effort` | `""` | Execute 独立强度；空=继承全局 |
| `verify_reasoning_effort` | `""` | Verify 独立强度；空=继承全局 |
| `repair_reasoning_effort` | `""` | Repair 独立强度；空=继承全局 |
| `structured_output_mode` | auto | Strict tool calling / JSON Schema 输出模式；auto 不支持时自动降级 |
| `max_structured_repairs` | 2 | Skill Review / Verifier 结构化输出最大修复次数 |
| `verification_enabled` | true | 是否跑独立验证 |
| `audit_enabled` | false | 是否开完整审计（`ASTRAEA_AUDIT`） |
| `audit_raw_stream` | false | 是否记录模型原始流 chunk |
| `audit_raw_stream_interval_sec` | 0.5 | raw reasoning/content chunk 的合并写入间隔 |

### 2.1 harness-ui 本地运行参数

本地 `harness-ui` 每次启动 run 时，从界面读取模型名、Base URL、API Key、全局回退 `reasoning_effort`、五个阶段独立强度和 `structured_output_mode`。阶段选择“继承全局”时传空值，由 `Settings.effort_for_phase()` 解析；非敏感配置可保存到浏览器 localStorage，API Key 仍只驻内存。

推理时间/字符上限、模型调用超时、输出预算等仍由 `config/default.toml` 加载，UI 当前不覆盖它们。API Key 不写浏览器 localStorage，也不写入运行配置。

`ASTRAEA_CHECKPOINT_DIR` 可改变 SQLite checkpoint 根目录；未设置时使用系统临时目录下的 `astraea-checkpoints/`。checkpoint 保存任务状态用于诊断和后续恢复，当前不自动 resume。幂等回执只在当前任务内存中生效，不写入 checkpoint。

模型侧 env：

| 变量 | 用途 |
|---|---|
| `ASTRAEA_MODEL_NAME` / `MODEL_NAME` | 模型名（决定画像和 token 记账） |
| `MODEL_BASE_URL` / `OPENAI_BASE_URL` | endpoint |
| `MODEL_API_KEY` / `OPENAI_API_KEY` | 密钥 |
| `ASTRAEA_MAX_CONTEXT_TOKENS` / `ASTRAEA_MAX_OUTPUT_TOKENS` | 上下文/输出覆盖；输出覆盖对所有模型画像生效，并与模型 ceiling 取最小值 |

凭据只从 env 读取，不要写入仓库、文档或日志。

## 3. 服务入口与提交

- PLE 协议接入在 `src/astraea_agent/server.py`；`AgentRunner.run()` 组装最终摘要，服务层通过 `transport.done(final_message)` 发送。
- `submission.yaml` 是 PLE 提交清单。
- `pyproject.toml` 负责打包、依赖、ruff/pytest 配置；`src/astraea_agent/prompts/*.md` 作为 package data 一起发布。

## 4. 测试与检查

常用命令（在 `astraea-agent/` 下）：

```bash
PYTHONPATH=src python -m pytest tests -q
python -m ruff check .
python -m mypy src
python -m compileall -q src
git diff --check
```

开发环境可使用任意 Python 3.12+ 环境执行上述检查。

其中 `tests/architecture/test_prompt_surface.py` 是 prompt 与工具 schema 的护栏：改工具或改 prompt 必须同步更新 fixture，否则架构测试会失败。重生成 fixture 时用：

```bash
PYTHONPATH=src python tests/architecture/test_prompt_surface.py --render
```

## 5. 本地评测与脚本

### 5.1 官方 Docker 评测（正确性基准）

在 `ple/` 下运行单题：

```bash
uv run python eval/run.py ../astraea-agent \
  --env-file ../local.env \
  --tasks-dir ../ple-dev-tasks/tasks \
  --tasks data-center-site-model \
  --trials 1 --attempts 1 --no-export
```

- harness serve 镜像通过 `submission.yaml.install` 在构建时联网安装依赖；
- task 容器使用官方任务镜像，运行时没有互联网；
- 任务镜像按 `environment/` 内容 hash 缓存，代码/环境不变时复用；
- 每次 run 新建 task 容器，结束后删除容器；
- `--no-export` 避免改写提交仓库的正式 `artifacts/`。

### 5.2 本地脚本与 UI 调试

- 本地 Docker 评测操作手册：`../PLE_LOCAL_TESTING.md`。
- `scripts/run_local_smoke.sh`：冒烟评测入口；
- `scripts/check_local.sh`：本地检查入口；
- `scripts/diagnose_run.py`：对已有 run 目录做诊断；
- `scripts/audit_view.py`：浏览审计日志；
- `../astraea-harness-ui/README.md`：三栏 UI 和本地沙箱说明。

harness-ui 的 `LocalSandboxTransport` 只用于快速调试：文件 API、shell、Python 脚本/stdin/导入模块/`-c`/`-m` 和嵌套子进程都会映射虚拟路径，Exec cwd 为 `/app`，超时按进程组终止；但它仍以宿主权限运行，宿主 Python 包、MCP 和完整隔离语义不等同于官方环境。凡涉及依赖、MCP 或隔离正确性的结论，都必须用官方 Docker 评测复核。

## 6. 变更节奏建议

按阶段提交，每次说明完成范围、验证结果和已知限制：

1. 基线：协议、模型、工具、验证闭环；
2. 文档与状态模型：任务简报、需求、标准、仓库清单、经验；
3. 文件解析与元数据：PDF/Excel/EML/CAD/图片、单位与量纲；
4. 规划验证与进化：规划门禁、确定性验证、干净验证、技能审查；
5. 评测固化：真实模型、Docker、dev set、最终 artifacts。

文档变更也要走同样节奏：改了模块行为，先更新子文档，再同步入口索引和必要的测试 fixture。
