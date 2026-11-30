# 任务流水线与阶段机

本文档说明从一个 PLE 任务信封进入系统，到最终 `done` 的完整控制流。核心约束是：**阶段顺序由运行时代码拥有，不由模型决定**。

## 1. 任务入口

主入口是 `AgentRunner.run()`，由服务层在收到 PLE 任务后构造并启动。运行时按以下顺序初始化：

1. 从任务信封构造 `TaskState`，并把原始指令放入 `archive`。
2. 创建 `Budget`（任务硬截止 + 软截止）、`TaskKernel`、`ModelGateway`、`ContextBuilder`。
3. 构建工具注册表和 `ToolContext`，其中包含 MCP 客户端、路径策略、执行超时、工具预算、读并发信号量、任务本地读缓存、写锁、幂等回执缓存和幂等锁。
4. 创建任务本地临时目录：`TaskBriefStore` 和 `TaskSkillStore`（后者位于 brief 目录下的 `skill.md`）。
5. 启用 `checkpoint_enabled` 时创建 SQLite `TaskCheckpointStore`；阶段切换和每个主执行工具轮次后保存 `TaskState`。

此时的 `TaskState.archive` 只保留不可变的任务指令；真正的大型工作区地图不会钉在每一次后续请求里，而是通过 `repository.workspace_summary` 提供给需求分析阶段。Bootstrap 地图只包含环境数据，不再包含工具命令。

每次模型请求的 system prompt 由 `policy.md` 和本轮真实工具生成；不再全局注入静态 `tools.md`。Verifier 只看到只读工具，Skill Review 明确无工具。

### 1.1 执行环境

- **官方 PLE**：harness 通过 WebSocket 接收任务，`exec` / `read_file` / `write_file` / MCP 请求由 evaluator 在真实 task 容器执行。`workdir`、虚拟根和任务依赖都由容器提供。
- **本地 Docker 评测**：`ple/eval/run.py` 复用同一协议和官方 task 镜像，是路径、cwd、依赖和 MCP 的正确性基准。
- **harness-ui 本地调试**：`LocalSandboxTransport` 用宿主目录和子进程模拟协议；文件 API、shell、Python 脚本/stdin/导入模块/`-c`/`-m` 和嵌套子进程统一映射虚拟路径，Exec cwd 为 `/app`，超时按进程组终止。它仍不是安全隔离边界，宿主 Python 包、MCP 和完整容器语义以官方 PLE 为准。

Plan→Execute 只切换阶段状态和工具权限，不更换 transport、workdir 或任务世界。如果同一路径在 Plan 可读而 Execute 的 `run_python` 不可读，应首先检查执行环境，而不是怀疑阶段切换移动了文件。

## 2. 阶段机

`TaskKernel` 维护显式阶段状态机。主路径是：

```text
RECEIVED → SURVEY → REQUIREMENTS → PLAN → EXECUTE → VERIFY → PACKAGE → FINALIZE → DONE
```

补充状态：

- `CONTRACT`：保留给旧观察者的兼容别名，当前主流程用 `REQUIREMENTS`。
- `REPAIR`：主执行失败后由验证门禁触发，修完后重新进入 `VERIFY`。
- `CANCELLED` / `ABORTED`：外部取消或致命中断路径。

不合法转移直接抛错；这比提示词里“请按顺序执行”更可靠。

## 3. Bootstrap / Survey 阶段

`BootstrapProbe` 在容器内跑一小段 Python 探针，**不调用模型**，只收集：

- 工作区真实路径和多根别名；
- 文件树（上限 2000 个文件，深度控 6）；
- 交付物风格文件的大小和 SHA-256 基线；
- Python 包和 CLI 工具是否可用。

探针失败时只记事件，继续执行。MCP 初始化失败也一样降级：提示 evaluator 日志后继续用文件与命令工具。

之后 `survey_repository` 工具负责语义化索引：文件类型、版本信号等，并写回 `state.repository`。两者区别：

- `BootstrapProbe`：零轮次、粗粒度、一次性世界地图；
- `survey_repository`：模型可调用、可刷新、写入长期状态的语义索引。

## 4. Requirements 与 Plan 阶段

`PlanningAgent` 负责需求和计划两个只读阶段（可读文件、可更新状态，不能写交付物、不能跑有副作用的命令）。

需求阶段：

- 输入是原始指令、Bootstrap 工作区地图、仓库线索和当前状态摘要；
- 模型用 `update_task_state` 记录 deliverables、requirements、standards、constraints、evidence；同一轮同时读取/搜索时，状态更新会延后到下一轮，避免模型尚未看到工具结果就写入结论；每轮最多执行一个 `update_task_state`；
- 门禁重试：写完至少一条真实需求后才算满足条件；如果模型只读了证据却没调用 `update_task_state`，运行时会继续提示登记，并最多重试两次；重试复用同一份消息历史，上一轮 tool call/result 不会丢失；仍没写上的才落入运行时回退（至少加入任务目标本身和泛化交付项）。

计划阶段：

- 模型把工作拆成 4–7 个粗粒度里程碑，每个里程碑必须带验证条件；
- 同样在写出一条真实计划前做门禁重试；运行时回退：至少生成一个 `s1` 步骤；过长计划截断到 24 步；第一步设为 running。

两个阶段每轮最多 6 次模型往返；只要本阶段出现过一次被接受的 `update_task_state` 就提前停下。连续 2 个只读轮次仍未写状态时，下一轮强制工具调用。每个阶段有 1800 秒墙钟上限；传输超时第一次会注入立即写最小合同/计划的提示，第二次仍超时则使用运行时最小状态兜底。

Planning 与主执行一样，对 `length` / `max_tokens` / `reasoning_cap` / `tool_call_limit` 做有界恢复：保留已有消息历史，下一轮要求立即调用一个有用工具，连续达到 `max_consecutive_output_recoveries=3` 后记录 `planning.output_recovery_limit` 并结束本阶段扩张。恢复不改变当前阶段已解析的 `reasoning_effort`。Requirements 与 Plan 分别使用 `requirements_reasoning_effort` / `planning_reasoning_effort`，空值继承全局。

### 4.1 轮次定义

- **模型轮次**：一次 `gateway.call()` 到 `model.response`，包含该次生成的文本、reasoning 或 tool calls。
- **工具轮次**：一个模型轮次实际执行了一批工具调用；同一批里的多个工具仍算 1 个工具轮次。
- **Repair 轮次**：一次完整 `_repair()` 执行循环加随后一次完整 `_verify()`，不等于一次模型回复。
- **Verifier 内部轮次**：独立验证器自己的模型/工具迭代，最多 11 轮，与主执行轮次分开计数。

## 5. 主执行循环

主执行循环是单连续时间线，不做子代理交接。关键机制：

- Execute 先进入 Baseline mode：只暴露 `write_file` / `run_command` / `run_python`，强制产生最小可运行**契约交付物**；Prompt 明确禁止在首次工具调用前求解或优化整个任务，也禁止列举替代方案。`survey_repository`、重复读取和状态更新会被拒绝为 baseline action。`write_file` 的路径必须匹配显式 contract deliverable（含工作区挂载别名），成功后重新读取真实文件，要求非空、可解析且 SHA-256 相对 Bootstrap 基线发生变化；`run_command` / `run_python` 要求工具回执成功、退出码为 0，并且执行前后指纹中至少有一个**契约交付物**非空新建或修改。命令 Baseline 接受后还会重新读取并登记该交付物的大小、SHA-256 和解析 metadata，避免只切换局部 mode 却没有权威 DeliveryItem。`/tmp/astraea_compute/`、probe 文件、辅助脚本和临时输出不算工件；空 contract 也不再被当作任意文件都可通过的通配符。只读命令、空文件、未变化空壳和单纯 touch 都不能打开 Optimize mode。
- Baseline 成功后，若存在 hard requirements，进入 **Feasibility mode**：运行时注入 pending/violated 约束提示，要求用 `run_python` 构建/复用 checker，或用 `solve_constraints` 形式化变量、硬约束和目标；此时模型尝试无工具停止会被拦截。所有 hard requirements 变为 satisfied/inferred 且有有效、非陈旧 evidence 后，运行时还会重新读取全部 graded deliveries，并运行 `DeterministicVerifier(final=True)` 与 `ContainerDeterministicGate`。任一交付物缺失、不可解析、证据因写后变化而陈旧或确定性检查失败，都会记录 `execute.feasibility_evidence_blocked` 并继续要求修复。门禁全部通过后，有 soft objectives 才切 Optimize；没有 soft objectives 则直接返回执行阶段并进入 Verify。`solver_loop_enabled=false` 可关闭该中间阶段。
- Execute 使用 `execute_reasoning_effort`，Repair 使用 `repair_reasoning_effort`，Verify 使用 `verify_reasoning_effort`；阶段值为空时继承全局回退。
- Baseline 阶段时间门禁默认关闭（`baseline_deadline_enabled=false`）：不设置首次行动、首次恢复或首次工件 deadline，也不会用这些 deadline 压缩当前模型请求。`execute_baseline_timeout_sec`、`first_action_timeout_sec`、`first_action_recovery_sec`、`first_artifact_timeout_sec` 仅作为可选配置保留。
- 关闭阶段门禁后，模型仍受任务总预算、`model_call_timeout_sec`、stream idle、reasoning 时间/字符上限、最大模型/工具轮次和无进展检测约束；Baseline 不再因 1200/600/1800 秒阶段上限主动打断思考。
- 每轮只执行前 10 个工具调用（`MAX_TOOL_CALLS_PER_TURN`），超出的用失败回执补齐，保证每次 `assistant(tool_calls)` 都能配平 `tool` 消息。模型请求默认允许并行工具调用，读操作由 `max_read_concurrency=6` 限制为最多 6 路同时执行；流式生成超过 `max_stream_tool_calls=10` 时提前取消，但保留前 10 个完整调用执行，避免“停止批量生成”变成“整轮无法行动”。
- 工具结果完整追加到 `state.archive`，不再做 12,000 字符 head/tail 截断；视觉块延迟到整批工具消息之后，避免破坏严格 provider 的连续性。对于声明支持 reasoning passback 的 provider，assistant 工具调用消息同时保留 `reasoning_content` 并在下一轮回传，避免模型重新推导已有结论；不支持的 provider 只剥离请求字段，不修改权威 archive。每个主执行工具轮次完成后保存 durable checkpoint。
- `length` / `max_tokens` / `reasoning_cap` / `tool_call_limit` 是有界恢复：注入 runtime notice，要求下一轮立即调用一个有用工具；阶段请求不再发送 `tool_choice=required`。连续达到 `max_consecutive_output_recoveries=3` 后停止扩张并整理已有结果。恢复不改变 `reasoning_effort`，也不会缩小 `max_output_tokens`。连续两轮 `length` / `max_tokens` 且没有工具调用时，下一次请求切换为仅含阶段指令、原始任务和 TaskState 摘要的 compact focused recovery，完整 archive 仍保留。
- `transport_timeout` 同样进入有界恢复：第一次强制立即行动，连续达到 `max_transport_timeouts=2` 后整理已有结果；传输重试计入阶段无进展。持续 reasoning 达到 1800 秒时返回 `reasoning_cap`，总调用超时为 2700 秒，避免误报网络超时。
- 模型无工具调用时，先过**预完成门禁**（最多 3 次拦截）：缺交付物、空壳文件、确定性 error 都会被拦下并要求继续工作。
- `run_command` / `run_python` 的非零退出、超时或 transport failure 统一返回 `ToolResult.ok=false`，完整输出/JSON 回执与 `exit_code`、`timed_out` metadata 保留；Baseline、循环检测和 UI 不再把失败命令误判为成功。
- 第 35 个模型调用后，如果还没有任何交付物落盘，只发一次早期基线提醒。
- 精确重复失败会触发循环检测；无进展指纹由 `TaskState.prompt_summary()`、交付物路径/状态/大小/SHA-256、证据来源/哈希/完整性标记共同计算，不再把模型调用次数或成功读取次数当作进展。默认连续 12 轮无有效状态变化会停止扩张并整理已有结果。
- 每 10 个主执行工具轮次，调度一次异步技能审查；审查只读深拷贝，失败不影响主循环。
- Constraint Ledger 使用独立 `verification_status`（unknown/satisfied/violated/inferred）和 `evidence_ids`；模型通过 `set_requirement_status` 回写，Verifier finding 带 `requirement_id` 时也会自动生成证据并更新。
- `solve_constraints` 将每个候选追加到 `TaskState.solver_candidates`，保存变量、约束状态、目标值、可行性和求解器元数据，并返回当前候选集的 Pareto ID；Pareto 过滤只计算非支配子集，不删除任何历史候选。
- `ContextBuilder` 的请求级压缩不再把压缩投影写回 `state.archive`；完整对话保持 append-only。`read_file` 结果在请求压缩中不被截断，完整文件内容同时保留在 `TaskState.source_notes`。
- `source_notes` 保存每个已读文件的完整返回内容，不再受单条 50k 或总 150k 预算限制；`excerpt_complete` 按实际行覆盖判断，`max_lines` 大于总行数也标记完整。`update_task_state` 回执只提供 `source_note_index` 描述符，不提供容易被误认为全文的预览。

预算边界：`max_model_calls=400`、`max_tool_calls=1200`。Optimize 每个 Execute/Repair 循环最多 `max_optimize_turns=3` 个模型轮次，达到后直接进入收尾，避免可行解后无限优化。感觉排不完时，循环返回现有结果并收尾，而不是无限追加。

## 6. Verify / Repair 闭环

主执行结束后，运行时检查剩余硬预算：

- `Budget` 已为收尾预留 5%–600 秒的硬预算 reserve；Execute 只使用软预算，避免把验证和修复时间全部耗尽；
- 若剩余硬预算 `> 30s` 且 `verification_enabled=true`：启用 reserve，进入独立验证；Verify/Repair/Package 可使用该预留时间；
- 否则跳过模型验证，只记一条“预算不足，跳过独立验证”到 `verifier_summary`。

验证闭环：

1. 先把当前交付物备份到快照目录；
2. 跑确定性检查（`DeterministicVerifier` + 容器物理门禁，包含 IFC schema validation）；
3. 跑独立模型审查（可使用只读验证命令，见 `verification-repair.md`）；
4. 如果有 error 或模型 verdict 不是 PASS：进入 repair；
5. repair 后重新验证，最多 `max_repair_rounds=2` 轮。

验证通过后，plan 中 running 的步骤标记 done；否则标记 failed 并写明原因。

## 7. Package / Finalize / Done

打包阶段：

- 对每个已注册交付物刷新大小、SHA-256 和解析 metadata；相对路径按 workdir、Bootstrap 可写根/挂载别名和文件树父目录解析为绝对路径；
- 契约 `deliverables` 只保存规范化路径，描述单独存放；模型可提交路径字符串或 `{path, description}`；
- 交付物分为 graded artifacts 与 supporting files；只有 graded artifacts 和契约路径参与硬门禁；
- Package 重新运行 `DeterministicVerifier` 与 `ContainerDeterministicGate`，使用 fresh normalized issues，不使用上一轮 stale errors；
- deterministic error、Constraint Ledger blocker、显式 `violated` 约束、验证 incomplete 或模型仍需 repair 都会形成 Package blocker；
- 任一 blocker 存在时记录 `package.preflight_failed` / `task.package_blocked`，阶段进入 `ABORTED`，不再进入 `FINALIZE` / `DONE`；无 blocker 才标记 packaged 并继续。

最终摘要由 `_final_summary()` **程序化组装**（不是一次额外模型调用），内容包括：

- 主执行结果；
- 独立验证摘要；
- 交付物清单仅列出 graded artifacts，supporting files 单独计数；
- 未完全验证的约束。

随后服务层通过 PLE 传输发送 `done(final_message)`。这条消息是评测协议的一部分，不是给人的交互式回复。

## 8. 取消、预算耗尽与异常路径

- `TaskCancelled`：记录取消原因，阶段进 CANCELLED，返回 fallback summary（说明已注册交付物数量，评测按当前工作评分）。
- `BudgetExceeded`：尽力恢复最近一次已验证的交付物快照，再打包，最后返回 fallback summary。
- 其他异常：记录错误类型，尽力打包，返回 fallback summary。异常不会让整个任务卡死。

## 9. Durable checkpoint 与工具幂等

`TaskCheckpointStore` 使用 SQLite 保存 `TaskState` JSON，文件位于 `ASTRAEA_CHECKPOINT_DIR`（默认系统临时目录）下的 `astraea-checkpoints/`，文件名是 session 的 SHA-256 前缀，最多保留最近 8 条。保存失败只记 `task.checkpoint_failed`，不阻塞主流程；run 结束时关闭连接。当前版本用于持久化诊断和后续恢复，不自动从 checkpoint 重建阶段继续执行。`solver_candidates` 随 typed TaskState 一起 round-trip，不会因为求解器接入而丢失。

幂等保护只覆盖**非 append 的 `write_file` 覆盖写**：相同 tool name + canonical arguments 会命中回执，标记 `idempotent_replay=true`，不再次写入；按 key 加锁避免并发重复写入。append、`run_command`、`run_python`、`solve_constraints`、状态更新、MCP 写操作和任意穿插的其他 mutation 都不缓存，并会清掉旧回执。缓存仅在当前 `ToolContext` 内存中，不随 checkpoint 持久化。

## 10. 快照备份与恢复

`DeliverableSnapshotManager` 的职责很窄：

- 在每次验证前，把未标记 missing/invalid 的交付物复制到 `/tmp/.astraea_snapshots/latest_good`；
- 预算耗尽时，尽力按文件名把最后一次已验证副本恢复回来。

它不做版本管理，也不替代 VCS。它的目标只有一件事：在 repair 过程中把好的交付物弄坏时，能回到上一个可交付点。
