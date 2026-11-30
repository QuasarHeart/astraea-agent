# 开发日志：重复读取与超长思考治理

- 更新日期：2026-11-29
- 适用范围：`astraea-agent` 主执行、Planning、Verifier 与 `harness-ui` 本地运行
- 核心约束：不通过降低 `reasoning_effort` 或缩小 `max_output_tokens` 解决问题；本地强模型测试保持 `max` 与 393,216 全局输出预算
- 阅读说明：本文件按时间保留实验与修复记录；旧条目中的“当前值/已知边界”只代表当时状态，当前实现真值以 `architecture.md`、`runtime-workflow.md`、`tool-system.md` 和 `configuration-operations.md` 为准。

## 1. 问题一：重复读取同一文件

### 1.1 现象

模型在 Requirements、Plan 或 Execute 阶段多次读取相同路径、相同分页参数的文件，尤其在门禁重试、输出恢复和 repair 开始时。重复读取不仅增加 token 和延迟，还会让后续推理反复围绕同一份证据展开。

### 1.2 根因

1. **Planning 门禁重试丢失工具历史**：早期重试会重新构造消息列表，上一轮的 `assistant(tool_calls)` 与 `tool` 结果没有完整保留，模型看不到“已经读过”。
2. **阶段归档不完整**：Planning 只保留部分文本或状态摘要，文件正文和工具回执没有稳定进入共享 archive。
3. **`read_file` 没有任务本地缓存**：相同读取会重新走容器提取、解析和渲染。
4. **写后缓存一致性风险**：即使加入缓存，如果只在写成功后失效，远端已经写入但客户端超时时仍可能读到旧内容。
5. **无进展检测使用错误信号**：曾把模型调用次数或读取次数当作进展，导致重复读取被误判为“有进展”。
6. **输出恢复提示会诱发重做分析**：模型遇到 `length` / `reasoning_cap` 后，可能从头重读证据再推导。

### 1.3 解决方案

#### Planning 历史复用

- `PlanningAgent._run()` 接受外部传入的 `messages`。
- Requirements 和 Plan 的门禁重试复用同一份消息历史。
- 工具调用与结果按批次追加，视觉块延迟到整批 tool 消息之后，保持严格 provider 的消息配对。
- `_retain_turns()` 在阶段结束时统一把真实轮次写入共享 `state.archive`，避免阶段切换后只剩摘要。

#### 任务本地读缓存

- 新增 `ReadCache` / `CachedRead`，位于 `tools/registry.py`。
- 默认上限：64 个条目、32,000,000 字符。
- 缓存 key 包含规范化路径和完整读取参数：`max_bytes`、`offset_line`、`max_lines`、`pages`、`sheet`、`raw`。
- 相同 key 的并发读取通过 `lock_for()` 合并，避免多个请求同时解析同一文件。
- 命中时返回缓存副本并标记 `cache_hit`，记录 `tool.read_cache_hit`。

#### 写前失效

- `write_file`、`edit_file`、原子替换、交付元数据刷新都会失效对应路径缓存。
- 任意 `run_command` 在执行前清空全部读缓存，因为命令可能修改任意工作区路径。
- 失效发生在第一个可能修改文件的操作之前，覆盖“远端成功、客户端超时”的边界。

#### 有效进展指纹

`AgentRunner._progress_fingerprint()` 现在综合以下内容：

- `TaskState.prompt_summary()`；
- 交付物路径、状态、大小和 SHA-256；
- 证据来源、SHA-256、完整性标记和写后陈旧标记。

模型调用次数、工具调用次数和成功读取次数不再代表任务进展。默认连续 12 轮指纹不变才判定无进展。

### 1.4 验证方式

- 相同路径、相同参数的重复读取应命中缓存，而不是再次执行远端解析。
- 写入或执行命令后，旧缓存必须失效。
- Planning 门禁重试后，archive 中仍能找回上一轮工具结果。
- 无进展检测应忽略“只读但没有新状态变化”的轮次。
- 相关回归测试位于 `tests/unit/test_workspace_tools.py`、`tests/unit/test_runtime_regressions.py`。

## 2. 问题二：超长思考、撞输出上限与无限恢复

### 2.1 现象

模型读取文件后长时间不进入可见输出或工具调用，出现以下一种或多种情况：

- 流式 reasoning 持续增加，但没有可见 content 或 tool call；
- 触发 `finish_reason=length` / `max_tokens`；
- 恢复后再次从头推导，重复读取并再次超限；
- Verifier 把执行侧的推理上限误判为交付物需要 repair。

### 2.2 根因

1. **缺少 reasoning episode 边界**：无法区分正常长推理、首个输出迟迟不来和推理空转。
2. **输出恢复没有硬上限**：`length` / `reasoning_cap` 可以无限触发继续轮次。
3. **恢复策略过于激进**：只告诉模型“继续”，没有要求立即使用已有证据调用工具。
4. **模型画像绕过统一输出预算**：部分已知模型使用画像内固定输出值，而不是 `Settings.max_output_tokens`。
5. **推理强度来源不唯一**：模型画像和本地配置可能提供不同默认值。
6. **推理上限丢失可见文本**：早期实现触发 cap 时可能丢掉已经生成的可见 content。
7. **验证器分类不准确**：验证侧连续超限被当成普通 FAIL，导致不必要的产品 repair。

### 2.3 解决方案

#### 统一推理强度与输出预算

- `settings.reasoning_effort` 成为唯一来源，模型画像不再提供独立回退值。
- 本地 `harness-ui` 在一次 run 内固定推理强度，强模型测试使用 `max`。
- 所有模型画像统一遵守 `max_output_tokens` / `ASTRAEA_MAX_OUTPUT_TOKENS`，再与模型 ceiling 取最小值。
- 默认输出预算保持 65,536，不因修复超长思考而缩小。

#### Reasoning 软上限

当前默认值：

| 配置 | 当前值 | 语义 |
|---|---:|---|
| `reasoning_time_cap_sec` | 900 | 首个可见输出或当前隐藏推理 episode 的耗时软上限 |
| `reasoning_char_cap` | 120,000 | 单次模型流的隐藏推理字符软上限 |
| `stream_idle_timeout_sec` | 300 | 流式响应空闲超时 |
| `model_call_timeout_sec` | 900 | 单次模型请求总超时 |
| `max_consecutive_output_recoveries` | 3 | 连续 reasoning/length 恢复上限 |

实现语义：

- 首次 reasoning chunk 到达后开始当前 episode 计时。
- 可见 content 会结束当前 reasoning episode；后续 reasoning 再开始新计时。
- 出现 tool call 后不再应用 reasoning 时间上限。
- 字符上限与时间上限任一达到即返回 `finish_reason=reasoning_cap`。
- 触发时保留已经生成的可见文本，不清空本轮结果。

#### 有界恢复

Planning 和主执行都采用相同策略：

1. 记录一次 recovery；
2. 保留已有消息历史和证据；
3. 注入明确的 runtime notice；
4. 下一轮使用 `tool_choice=required`，要求立即调用有用工具；
5. 连续达到 3 次后记录恢复上限并停止扩张，整理已有结果。

恢复过程不改变 `reasoning_effort`，也不缩小输出预算。

#### Strict Schema 与本地校验一致性

2026-11-27 的 Kimi 测试暴露了另一个确定性问题：Strict wire Schema 要求所有可选字段必填且允许 `null`，模型按合同传回 `sheet: null` / `pages: null`，本地却用“字段可省略但不接受 null”的原始 Schema 校验，导致第一批工具调用全部误报 `SCHEMA_VALIDATION`。

修复方式：

- 新增 `normalize_optional_nulls()`，按原始 Schema 递归识别可选字段；
- 本地校验前把可选字段的显式 `null` 归一化为省略，handler 继续使用原有默认值；
- 必填字段的 `null` 不删除，仍由 JSON Schema 拒绝；
- 工具结果 metadata 记录 `optional_nulls_omitted`，便于审计；
- 增加 Strict wire Schema、原始 Schema、ToolExecutor 和嵌套对象四类回归测试。

#### Verifier 超限分类

- Verifier 自己的 `reasoning_cap` / `length` 使用 `tool_choice=none` 要求直接给出 verdict。
- 连续超限标记为 `verification_incomplete`。
- incomplete 不再被解释为“交付物需要 repair”，也不会把 plan 步骤标记为验证通过。

### 2.4 调整记录

| 阶段 | 调整 | 原因 |
|---|---|---|
| P0/P1 首轮修复 | 增加 reasoning 时间/字符软上限、3 次有界恢复、写前缓存失效、统一输出预算 | 消除无限恢复和重复读取 |
| 初始上限 | `reasoning_time_cap_sec=300`、`reasoning_char_cap=60000` | 尽快拦截空转，但过于保守 |
| 2026-11-27 Kimi 测试 | `moonshotai/kimi-k3.1-pro`、`reasoning_effort=max` 连续 3 次触发 `first_output_timeout`，推理字符分别为 12,505、12,558、7,225 | 证明模型仍在输出 reasoning 时被 5 分钟上限截断 |
| 测试处置 | 终止 run `972b798463f0`，避免继续使用被降级门禁污染的结果 | 保证后续评测公平 |
| 当前上限 | `reasoning_time_cap_sec=900`、`reasoning_char_cap=120000` | 给 max 推理更合理空间，同时保留请求级和任务级保护 |
| Strict Schema 对齐 | 可选 `null` 本地归一化为省略，必填 `null` 仍拒绝 | 修复 provider 合法参数被原始 Schema 误拒的问题 |

### 2.5 业界处理依据

- **Anthropic**：extended thinking 主要使用 `budget_tokens` 控制推理深度；官方指出推理会增加响应时间，流式事件之间也可能有延迟，大预算长请求需要专门处理。参考 [Amazon Bedrock Claude extended thinking](https://docs.aws.amazon.com/bedrock/latest/userguide/claude-messages-extended-thinking.html)。
- **请求超时**：Anthropic SDK 对非流式 Messages 请求使用 10 分钟默认超时；OpenAI 官方 SDK 的常见默认请求超时也是 10 分钟，长任务需要显式调大。参考 [Claude API errors](https://docs.anthropic.com/en/api/errors)、[OpenAI Flex processing](https://developers.openai.com/api/docs/guides/flex-processing)。
- **Agent Runtime**：LangGraph 强调 long-running stateful agent、streaming、checkpoint 和 durable execution，而不是给每次思考固定一个很短的时限。参考 [LangGraph overview](https://docs.langchain.com/oss/python/langgraph/overview)。

据此，当前实现把“推理软上限”作为保护边界，把请求总超时、流 idle 超时、任务总预算和连续恢复上限作为多层兜底。

## 3. 当前回归检查清单

- [ ] Planning 重试后工具历史仍然完整。
- [ ] 相同 `read_file` 参数命中任务本地缓存。
- [ ] 写文件或执行命令后旧缓存立即失效。
- [ ] reasoning cap 触发后已生成的可见文本不丢失。
- [ ] 连续 reasoning/length 恢复最多 3 次。
- [ ] 恢复不改变 `reasoning_effort=max`。
- [ ] 输出预算保持 393,216，DeepSeek 使用 provider 上限。
- [ ] Verifier 连续超限归类为 incomplete，而不是产品 repair。
- [ ] 无进展指纹不受模型调用次数影响。
- [ ] Skill Review 仍为异步，不阻塞主执行。
- [ ] Strict 可选字段的 `null` 可执行，必填字段的 `null` 仍被拒绝。

## 4. 已知边界与后续观察

- 当前 `reasoning_time_cap_sec=900` 与 `model_call_timeout_sec=900` 相等，请求总 deadline 仍是最终保护边界。若强模型仍频繁触发 15 分钟上限，下一步应优先把单次调用总超时提高到 1800 秒，再评估是否需要进一步放宽 reasoning 软上限。
- 本地 `harness-ui` 使用 kaggle conda 环境，包集合可能与官方任务镜像不同。依赖 `ifcopenshell` 等库的本地通过结果，必须在干净任务镜像中复核。
- 缓存解决的是“相同读取重复执行”，不能替代模型对证据的主动整理；无进展指纹和门禁仍然是防止语义层空转的核心。

## 5. 2026-11-27：Prompt、状态工具与超时恢复治理

### 5.1 触发问题

Kimi 在 Requirements 阶段连续出现：

- Strict 可选字段 null 被旧 Schema 误拒，六个文件读取两次；
- 读取完整证据后累计约 44,000 推理字符仍未调用 `update_task_state`；
- 两次流 idle timeout，原样重试没有强制行动；
- 模型试图一次生成巨型 requirement JSON；
- Contract prompt 要求再次保存 immutable goal，但该字段已存在且不在工具 Schema/摘要中；
- 全局 `tools.md` 被注入 Verifier/Skill Review，Bootstrap 地图在只读阶段要求写文件和跑命令。

### 5.2 Prompt 组装改造

- 删除全局静态 `tools.md`；
- `ContextBuilder.system_prompt(tools)` 根据本轮真实工具动态生成英文工具指南；
- Verifier 每轮按只读工具集更新 system prompt，最终无工具轮次明确只输出 JSON；
- Skill Review 明确无工具；
- Bootstrap workspace map 改为纯数据，不再包含工具命令；
- Contract prompt 明确原始指令已保存在 `TaskState.instruction` / `TaskContract.goal`，禁止重复复制；
- 只读阶段只记录公式和验证方法，执行阶段才运行脚本；
- Verifier Prompt 与 `VERIFIER_SCHEMA` 统一为同一 verdict enum；
- Workspace map 不再在 Planning extra 中重复注入。

### 5.3 `update_task_state` 精简

- 模型可见 Schema 改为扁平 canonical 结构；
- Requirement 仅保留 `statement`、`source`、`acceptance`、`hard`、可选 `id`；
- Plan 仅保留 `title`、`verification`、`status`、可选 `id`；
- requirements 单次最多 8 条，plan 最多 7 条，其他列表最多 20 条；
- JSON 默认上限 20,000 字符，超限返回 `PAYLOAD_TOO_LARGE`；
- `open_questions` 成为独立 TaskState 字段，不再并入 decisions；
- Schema 变为 strict-friendly，Auto 可以直接对状态工具启用 strict；
- 内部归一化保留旧 alias 兼容，但不再暴露给模型。

### 5.4 超时恢复

- 新增 `retry_timeouts=false` 的阶段调用模式；
- 第一次 `transport_timeout` 注入明确提示，下一轮强制工具调用或 verdict；
- Planning 连续 2 个只读轮次未写状态后强制行动；
- Planning 单阶段墙钟上限 1800 秒；
- 连续 2 次传输超时后：Planning 使用最小状态兜底，Execute 整理已有结果，Verifier 标记 incomplete；
- 新增 `model.transport_timeout`、`planning.*`、`execute.transport_timeout`、`verification.transport_timeout`、`task_state.updated` 审计事件。

### 5.5 Prompt 治理测试

- Prompt 模板与 runtime notice 英文 lint；
- 动态工具指南与真实 registry 一致性测试；
- 无工具/只读阶段不得出现写工具指令；
- Bootstrap map 数据-only 测试；
- 状态 Schema strict-friendly 与字段最小化测试；
- Verifier Prompt/Schema enum 一致性测试；
- Prompt surface fixture 增加 runtime notices，覆盖原来遗漏的隐藏提示。

## 6. 2026-11-27：Baseline 硬门禁、typed operations 与超时分类

### 6.1 实验证据

Run `9b73bd24c93b` 使用 `moonshotai/kimi-k3.1-pro`、`reasoning_effort=max`。Requirements 和 Plan 正常完成，但 Execute 出现两轮纯推理：

- 第一轮 42,656 reasoning chars、900 秒、0 tool call；
- 恢复后只调用一次 `survey_repository`；
- 第二轮 48,608 reasoning chars、900 秒、0 tool call；
- 两轮合计 91,264 reasoning chars、约 30 分钟，没有 write/run action；
- 最终进入 Verify，确定性检查报 `no_deliveries`，IFC stub 未变化。

同时发现状态工具虽已精简记录字段，但 Strict 仍迫使模型发送 16 个顶层字段，其中大量为 null。

### 6.2 业界调研结论

- Anthropic interleaved thinking：推理应穿插工具结果，而不是一次性长独白。
- OpenAI Agents SDK：max turns、model timeout、guardrails 和 tool error behavior 应由 runtime 管理。
- LangGraph：用离散节点和固定控制流约束 Agent，错误按类型重试或兜底。
- Temporal：区分总超时、单次执行超时和 heartbeat，长操作必须持续表达进展。
- OpenAI Structured Outputs：strict 要求所有 properties required，宽 optional patch 会产生大量 null；小工具或 typed operations 更合适。
- AWS gated review：先运行确定性门禁，再让 Agent 做有界 self-correction。

### 6.3 P0 改动

- Execute 初始进入 Baseline mode，只暴露 `write_file` / `run_command`；
- `survey_repository`、重复读取和状态更新在 baseline 未完成时被拒绝；
- 成功 write/command 后记录 `execute.baseline_created`，切到 Optimize mode；
- Baseline wall-clock deadline 900 秒，超时记录 `execute.baseline_timeout` 并结束 Execute；
- `model_call_timeout_sec` 提高到 1800 秒，reasoning 软上限保持 900 秒，持续 reasoning 不再被误报为 transport timeout。

### 6.4 P1 改动

- `update_task_state` 改为 typed `update.operations`；
- 每个 operation 只包含该动作需要的字段；
- 单次最多 8 个 operations，JSON 上限 20,000 字符；
- operations 使用 `oneOf`，Auto 跳过 state tool strict，避免宽 null JSON；
- 保留内部 legacy flat shape 兼容，但不再暴露给模型。

### 6.5 P2 改动

- 新增 baseline/mode/action/timeout 审计事件；
- harness-ui 展示 Baseline/Optimize mode、baseline 创建和拒绝事件；
- 修复阶段事件双通道重复显示；
- Inspector 将工具 Schema 数量改名为 `tool_schemas`，与顶部已执行 tools 统计区分；
- Baseline 限制工具集是 Provider 无关方案，不依赖 forced specific function，兼容 Claude thinking 和 OpenAI-compatible 模型。

## 7. 2026-11-27：A 方案延长推理实验

### 7.1 实验动机

Run `a723c40e48a0` 证明 typed operations、超时分类和 baseline deadline 均生效，但模型在 Baseline mode 仍产生 43,578 reasoning chars、900 秒内 0 tool call，随后触发 `reasoning_cap` 和 `baseline_timeout`。为判断模型是否只是需要更长推理时间，按用户要求先执行 A 方案。

### 7.2 配置调整

- `reasoning_time_cap_sec`: 900 → 1800；
- `execute_baseline_timeout_sec`: 900 → 1800；
- `model_call_timeout_sec`: 1800 → 2700；
- `reasoning_effort=max` 与 `max_output_tokens=65536` 保持不变；
- `reasoning_char_cap=120000` 与 `stream_idle_timeout_sec=300` 保持不变。

### 7.3 观察指标

- 30 分钟内是否产生首次 write/command action；
- 是否触发 `execute.baseline_created`；
- reasoning chars 是否继续增长但无工具；
- 是否仍出现 `reasoning_cap` 或 `baseline_timeout`；
- 延长推理是否最终改善可解析 baseline 产出。

## 8. 2026-11-28：Skill Review 180 秒与 Execute 空转复盘

### 8.1 Skill Review 时间预算调整

Run `6544cd5ec497` 中 Skill Review 实际触发了 3 次，但全部记录为 `skill_review.skipped(reason=review_timeout)`。原实现把首次请求和 reformat retry 的总上限硬编码为 30 秒，对 `reasoning_effort=max` 的强模型过短。

本次调整：

- 新增 `skill_review_timeout_sec` 配置，默认 180 秒；
- `TaskSkillReviewer.review()` 使用该配置计算统一 deadline，首次请求与所有 reformat retry 共享；
- 主任务 soft budget 不足时仍按 `soft_remaining - 5s` 自动缩短；
- Skill Review 继续异步运行，不阻塞主执行；
- 增加默认值、非法配置和实际 `asyncio.wait_for` 超时参数回归测试。

### 8.2 Execute 阶段日志还原

Run `6544cd5ec497` 的 Execute 从第 904.9 秒持续到第 12,569.2 秒，共 11,664 秒（约 3 小时 14 分）。首个被接受的动作直到第 3,200.8 秒才出现，即 Execute 开始后 2,295.9 秒（约 38 分 16 秒）。

| 请求/事件 | 耗时 | 可观察输出 | 结果 |
|---|---:|---|---|
| Baseline request #1 | 21分11秒 | 66,188 reasoning chars，0 content，0 tool call | `RemoteProtocolError` |
| Baseline retry #2 | 17分04秒 | 65,192 reasoning chars，0 content，1 个 tool delta | 调用 `run_command` 探测 Python 包 |
| 首个命令 | <0.01秒 | heredoc 语法错误，`exit_code=2` | `ToolResult.ok=true`，Baseline 被接受 |
| Optimize request #3 | 22分24秒 | 包探测 + `update_task_state` | 没有写文件 |
| Optimize request #4 | 30分00秒 | 90,892 reasoning chars，0 tool call | `reasoning_cap` |
| Recovery request #5 | 13分43秒 | 仅 `update_task_state` | 没有写文件 |
| Request #6 及重试 | 45分00秒 | 两次 incomplete read，第三次剩余预算超时 | `transport_timeout` #1 |
| Request #7 及重试 | 45分00秒 | 两次 incomplete read，第三次剩余预算超时 | `transport_timeout` #2，结束 Execute |

关键证据：

- Execute 全程没有任何 `write_file`；
- 第一个 `run_command` 只是环境探测，而且以 `exit_code=2` 失败；
- `execute.baseline_created` 仍被记录，随后切到 Optimize；
- Baseline 期间 `tool_choice=required`，Optimize 期间变为 `None`；
- Verify 只能看到原始空 shell，确定性检查为 `no_deliveries`。

### 8.3 Harness 根因

1. **Baseline 接受条件过弱**：`agent/loop.py` 只检查 `call.name in {write_file, run_command}` 和 `result.ok`。`run_command` 的非零退出码被当作正常工具回执，因此失败的环境探测也会打开 Optimize。
2. **首次行动约束在 false positive 后消失**：Baseline 打开后 `tool_choice` 从 `required` 变为 `None`，模型重新进入可只推理、可只更新状态、不写文件的路径。
3. **`tool_choice=required` 不是时间上界**：Provider 允许模型先输出任意长 hidden reasoning，再在末尾才给工具调用；本次两次 Baseline 请求分别产生 66k/65k reasoning chars。
4. **Baseline deadline 只在模型调用之间检查**：单次调用可达到 2,700 秒，所以 1,800 秒 baseline deadline 实际被拖到约 2,296 秒。
5. **Transport 重试吞掉大量墙钟时间**：两轮逻辑请求各消耗约 45 分钟；日志只有 incomplete chunked read，无法证明是纯网络问题还是长请求/上下文导致 provider 主动断流。
6. **Skill Review 30 秒上限不足**：3 次异步审查都在首个模型响应前超时，没有形成可复用 skill。

### 8.4 后续 harness 改造建议

- Baseline 接受条件改为“写文件成功，或命令退出码为 0 且产生可验证的工件/状态变化”；单纯包探测不能打开 Optimize。
- 将 Baseline 的剩余时间传入 Gateway，实现在途请求取消，而不是仅在循环顶部检查 deadline。
- 对“首次具体动作”使用独立短 deadline 和强制行动策略，避免一次请求耗尽整个 Baseline 预算。
- Skill Review 默认 180 秒后继续观察完成率；若仍超时，再评估独立 reviewer 模型或更激进的 transcript 压缩。

## 9. 2026-11-28：行动优先 Prompt 与动态推理强度核查

### 9.1 Prompt 审查结论

模型可见 Prompt 中没有“必须找到最优解”或“必须比较多种方案”的直接指令，但以下表述会间接诱发首次工具调用前的完整求解：

- `Create a complete, schema-valid baseline early`：模型可能把 complete 理解为所有约束都已想完；
- `review every acceptance criterion`：可能被提前理解成每轮都重新推导全部要求；
- 原始任务的 `minimize` 目标会通过 `TaskState.instruction`、contract goal 和 soft objectives 重复出现。

### 9.2 Prompt 改动

- Execute 改为“最小可运行 artifact 或 generator skeleton 优先”，允许首个产物不完整，但必须可解析或可执行；
- Baseline notice 明确禁止在首次工具调用前求解或优化整个任务，并声明粗糙可运行 baseline 优于延迟的完美设计；
- 验收检查改为按 milestone 增量进行，不重复推导已有证据支持的 criteria；
- 软目标只在可行 baseline 存在后优化；除非硬约束失败，否则不枚举替代方案；
- Early baseline notice 从 `COMPLETE/compliant` 改为 `minimal runnable`；
- Prompt surface fixture 与架构测试同步更新。

### 9.3 PLE `models.md` 与动态推理强度

`ple/docs/models.md` 明确说明：Google-sponsored 模型请求可以不指定 reasoning level，此时 gateway 默认使用最高档；也可以在请求中显式传入 `reasoning_effort` 或 `thinking` 使用较低档。因此从 API 能力看，推理强度可以按请求动态调整。

当前 `ModelGateway.call()` 已提供单次 `effort` 参数，但 Requirements/Plan/Execute/Verify 等阶段统一传 `None`，最终使用 `profile.default_effort`，而该值来自固定 `settings.reasoning_effort`。所以当前 harness 实际是一次 run 固定强度。

本次只核查能力，没有实行动态降档：项目既有约束仍是本地强模型测试固定 `max`，不得通过降低推理强度规避空转。若未来要启用阶段化强度，需要用户明确修改该约束，并为每个阶段定义可审计的策略。

## 10. 2026-11-28：分阶段推理强度解耦

### 10.1 需求变更

用户明确要求不再用单一全局值统一覆盖整个流程，改为按阶段分别设置推理强度，并可在 harness-ui 中直接配置。输出预算仍保持 65,536，不随本次调整缩小。

### 10.2 配置与解析

- 保留 `reasoning_effort` 作为全局回退；
- 新增 `requirements_reasoning_effort`、`planning_reasoning_effort`、`execute_reasoning_effort`、`verify_reasoning_effort`、`repair_reasoning_effort`；
- `Settings.effort_for_phase()` 优先返回阶段值，阶段值为空时继承全局；
- TOML 与环境变量覆盖均沿用现有配置加载链路；
- 所有强度值只允许空、`low`、`medium`、`high`、`xhigh`、`max`。

### 10.3 调用链接入

- Requirements / Plan：`PlanningAgent` 按 `prompt_name` 解析；
- Execute / Repair：`AgentRunner._execute_loop()` 按 `prompt_name` 解析；
- Verify：`Verifier` 主循环与 verdict reformat retry 都使用 verify 阶段值；
- Skill Review 等辅助审查仍继承全局回退，不单独占阶段配置；
- `ModelGateway.call()` 接收显式 `effort`，审计中的模型请求会显示实际发送值。

### 10.4 harness-ui

- 新增全局回退和五个阶段下拉框；
- 阶段选择“继承全局”时发送空字符串；
- 非敏感配置保存到 localStorage，API Key 仍不落盘；
- `/api/run` 校验阶段 key 和强度值，拒绝未知阶段；
- 运行详情显示每个阶段最终解析值。

### 10.5 验证

- 配置解析、非法值、Planning、Execute、Repair、Verify 均有回归测试；
- 全量 pytest、Ruff、Mypy 与 harness-ui Python 语法检查通过；
- 本次提交只调整推理强度来源，不改变 reasoning/timeout 控制流。

## 11. 2026-11-28：24 万推理字符上限实验

### 11.1 实验证据

Run `6921932a02cc` 使用 `deepseek-flash`。Execute 的一次请求在约 213.6 秒内累计 120,001 reasoning chars，触发 `reasoning_chars` cap；该轮 `text=""`、`tool_calls=[]`，随后进入 reasoning-cap recovery。

这说明 120,000 字符确实会在模型形成首个工具调用前截断当前请求，但仅凭该事件不能证明 cap 是空转根因：提高上限也可能只是延长无动作推理。

### 11.2 调整

- `reasoning_char_cap`: 120,000 → 240,000；
- `reasoning_time_cap_sec=1800`、`model_call_timeout_sec=2700`、`execute_baseline_timeout_sec=1800` 保持不变；
- `max_output_tokens=65536` 与分阶段 `reasoning_effort` 配置保持不变。

### 11.3 观察指标

下一轮重点比较：

- 首次 `write_file` / `run_command` 的延迟；
- 是否仍在 240,000 字符前没有任何工具调用；
- reasoning cap 触发次数；
- 任务完成率与 0 分原因；
- token、时间和 API 成本；
- 是否增加 `RemoteProtocolError` 或流中断。

当前正在运行的 run 不会加载新值；下一次启动 run 时才生效。

## 12. 2026-11-28：36 万推理字符上限实验

### 12.1 调整

- `reasoning_char_cap`: 240,000 → 360,000；
- 30 分钟 reasoning 时间上限、30 分钟 baseline deadline、45 分钟模型调用总超时和 65,536 输出预算均保持不变；
- 分阶段 `reasoning_effort` 配置保持不变。

### 12.2 实验边界

36 万字符不是默认认知中的“安全最优值”，而是用于判断模型是否在 24 万字符附近仍能形成首个工具调用。继续提高上限可能同时增加无动作推理时间、token 成本和 provider 断流概率。

下一轮继续观察首次动作延迟、reasoning cap 次数、有效交付率、成本与 `RemoteProtocolError`。当前 run 已按用户要求停止，新值从下一轮开始加载。

## 13. 2026-11-28：DeepSeek 输出上限、移除强制工具选择与降级修复

### 13.1 实验证据

Run `96263d6c0f55` 中，`deepseek-flash` 在一次 Execute 请求里累计 183,765 reasoning chars 后返回 `finish_reason=length`，provider usage 为 `completion_tokens=65536`。此时 360,000 字符上限尚未触发，说明旧的 65,536 输出预算先耗尽了隐藏推理预算。

同一 run 还出现 `Thinking mode does not support this tool_choice`。Gateway 正确移除了不支持的 `required`，但由于错误文本包含 `Thinking`，也误将 `reasoning_effort` 标记为不受支持。

### 13.2 改动

- 全局 `max_output_tokens`: 65,536 → 393,216；
- DeepSeek 画像 ceiling 提升到 393,216，并允许使用 0.5 上下文输出预留比例，避免旧 1/4 规则把实际值压到 262,144；
- Planning、Execute、Repair 不再发送 `tool_choice=required`；Verifier 最终 verdict 仍使用 `tool_choice=none`；
- reasoning 参数降级改为精确匹配 `reasoning_effort`、thinking budget/config 等明确错误，不再因为普通 “Thinking mode” 文案误关推理强度；
- 增加真实错误文本回归测试，确认只移除 `tool_choice`，保留 `reasoning_effort`；
- 当前 run 已停止，下一轮加载新配置。

## 14. 2026-11-28：流取消/关闭硬超时与审计减负

### 14.1 故障证据

Run `059483d35736` 的最后一次请求在开始后 529 秒仍输出正常 reasoning chunk，随后静默。300 秒 stream idle timeout 与 2700 秒 model call timeout 均未触发，服务进程仍能响应 HTTP，说明单个调用任务卡在流读取或关闭路径。

### 14.2 根因

- `asyncio.wait_for(stream.__anext__(), timeout=...)` 依赖取消完成；OpenAI `AsyncStream` 的异步生成器在取消时会执行 `await response.aclose()`，底层关闭不返回时 `wait_for` 会无限等待。
- `_call_once` 的 `finally: await close()` 没有独立超时。
- `call()` 外层 `asyncio.wait` 没有 timeout，finally 的 `gather` 也没有界，因此没有兜底。

### 14.3 修复

- 流读取改为 task + `asyncio.wait(timeout=...)`，超时后记录 `model.stream_idle_timeout` 并有界取消任务；
- `stream.close()` 限制在 1 秒内，调用任务取消限制在 0.5 秒内，不无界 gather；
- `call()` 外层增加剩余 deadline 硬超时，记录 `model.call_timeout`；
- HTTPX 显式设置 connect=30s、read=stream_idle+30s、write/pool=60s；
- raw reasoning/content chunk 按 0.5 秒合并审计，工具调用/finish_reason/usage 仍立即记录。

### 14.4 回归测试

新增读取忽略取消、关闭忽略取消、外层调用挂死三类硬超时测试，以及 raw stream 审计合并测试。全量测试、Ruff、Mypy 通过后提交。

## 15. 2026-11-28：真实工件门禁、首次工件截止、checkpoint 与 Package preflight

### 15.1 问题与目标

此前 Baseline 只看工具名和 `result.ok`：`cat` / `ls` / 包探测也能打开 Optimize，`run_command` 的非零退出码或空写入可能被误认为已有可行产物。长 run 中还可能在首次真实工件出现前持续思考，Package 阶段则只记录 invalid，仍允许进入 DONE。

本轮参照 LangGraph 的 durable state / side-effect 思路、Temporal 的 activity deadline、OpenAI Agents SDK 的 tool guardrail 和 metadata-first tracing，把“模型说做了”升级为“运行时观察到真实副作用”。

### 15.2 改动

- 新增 `runtime/effects.py`：保守 shell 命令分类 + 工作区非空文件差分；扫描 workdir、`/tmp/astraea_work` 和已知输出根，跳过缓存/依赖目录，最多 2000 个文件，≤20MB 文件计算 SHA-256；mtime 单独变化不算工件变化。
- Baseline `write_file` 重新读取真实文件，要求非空、可解析且相对 Bootstrap SHA 发生变化；`run_command` 要求 exit 0 且前后至少一个非空文件新建或修改。拒绝原因和 `changed_paths` 进入审计。
- 新增 `first_artifact_timeout_sec=900`；模型请求通过 `timeout_override` 压缩到剩余截止时间，截止时记录 `execute.first_artifact_timeout` 并结束 Execute。
- 新增 SQLite `TaskCheckpointStore`，阶段切换和每个主执行工具轮次后保存 typed `TaskState`，最多保留最近 8 条；保存失败不阻塞主流程，run 结束关闭连接。
- 工具幂等只覆盖非 append 的 `write_file` 覆盖写；按 canonical arguments 加锁重放，穿插 mutation 清空回执。`run_command`、append、状态和 MCP 写不缓存。
- Package preflight 刷新真实大小/SHA/parse metadata，解析相对交付路径，检查空文件、缺失契约交付物、deterministic error、显式 violated 约束和验证 incomplete/repair；任一 blocker 进入 `ABORTED`，不再进入 DONE。

### 15.3 回归覆盖

- 只读 Baseline 命令拒绝、非空工作区差分接受、未变化空壳拒绝；
- 首次工件 deadline 取消在途模型请求；
- checkpoint JSON/SQLite round-trip 与关闭后重新打开；
- 并发相同覆盖写只产生一次远端写、append 和穿插 mutation 不重放；
- Package 相对路径解析、空文件/缺失契约交付物 blocker、失败后阶段为 ABORTED。

全量验证：206 项 pytest 通过，Ruff 全仓通过，Mypy 59 个源文件通过，compileall 与 `git diff --check` 通过。

### 15.4 已知边界

- checkpoint 当前用于持久化诊断和后续恢复，不自动 resume；
- 幂等回执仅在任务内存中，不随 checkpoint 持久化；
- 尚未实现完整 Constraint Ledger 和 Feasibility-first Solver Loop；未知约束仍作为摘要提示，不一律视为 hard failure。

## 16. 2026-11-28：首次工件硬截止调整为 30 分钟

### 16.1 调整

- `first_artifact_timeout_sec`: 900 → 1800（15 → 30 分钟）；
- `Settings` 默认值、`config/default.toml`、配置契约测试和运维/预算/流程文档同步更新；
- 判定逻辑不变：仍要求首个非空、真实变化的工件，超时仍会压缩并取消当前模型请求；
- 与 `execute_baseline_timeout_sec=1800` 同值，运行时先检查首次工件截止。

### 16.2 生效边界

配置在 run 启动时加载，只影响新启动的 run；已在运行的任务不会动态变更。下一轮重点观察首次动作延迟、30 分钟内有效交付率、reasoning cap 次数和 API 成本。

验证：全量 206 项 pytest 通过，Ruff 与 `git diff --check` 通过，`load_settings()` 实测返回 `first_artifact_timeout_sec=1800`。

## 17. 2026-11-28：P0 交付路径归一化与 Package fresh gate

### 17.1 实验证据

run `45c8bbfe5968` 的最终 IFC 实际存在且几何自检通过，但 Package 因契约描述字符串和相对路径 `gate_missing` 误入 ABORTED；12 条交付记录中大部分是辅助脚本。

### 17.2 通用修复

- 新增 `deliverables.py`：路径/描述分离、规范化候选路径、graded 分类；不包含任务名、工程类型或固定目录分支。
- `set_contract.deliverables` 支持路径字符串或 `{path, description}`，契约只保存路径；`DeliveryItem.graded` 区分正式产物与 supporting files。
- Container Gate 只检查 graded artifacts 和契约路径，相对路径先按 workdir 解析。
- Package 重新运行 state/container deterministic checks，使用 fresh issues，不再被旧 errors 误拦。
- 增加契约归一化、相对路径、supporting files、fresh Package 回归测试。

## 18. 2026-11-28：P1 IFC schema 校验与 Armed Verifier

### 18.1 实验证据

run `45c8bbfe5968` 的 IFC 几何自检通过，但 `ifcopenshell.validate` 发现 `IfcSite.ObjectPlacement` 类型非法；原 Verifier 只能读文件，无法执行 parser/schema 检查，因此给出 PASS 时漏掉该 hard-gate 风险。

### 18.2 通用修复

- Container Gate 在 IFC 解析后调用 `ifcopenshell.validate`，schema error 记为 `gate_ifc_schema`；库不可用时仅 warning，不伪造通过。
- Verifier 新增 `run_verifier_command`：有界执行只读检查命令，拒绝重定向、命令替换和常见 mutation 命令；不暴露通用 `run_command`。
- Verifier finding 增加可选 `requirement_id`，为后续 Constraint Ledger 回写预留通用映射。
- 增加 verifier command 策略、registry 和 IFC schema gate 回归测试。

## 19. 2026-11-28：P1 通用 Constraint Ledger

### 19.1 实验证据

run `45c8bbfe5968` 的 7 条 hard requirements 最终仍为 unknown，constraints 为空；模型只通过脚本和 verifier 自检，没有把满足状态写回权威 TaskState，导致无法形成可审计约束闭环。

### 19.2 通用实现

- Requirement 新增独立 `verification_status`、`evidence_ids`、`verification_note`、`verified_at`，不复用生命周期 status。
- 新增 typed `set_requirement_status` operation；satisfied/inferred 必须引用真实 evidence， violated/unknown/无证据在最终 Package 阻断。
- `ConstraintLedger` 提供 pending/violated/resolved/blockers 通用视图；Verifier finding 带 `requirement_id` 时自动生成证据并回写。
- Prompt、TaskState 投影、brief、确定性验证和 Package 同步接入；不含任务名、工程类型或固定条款。
- 增加 ledger、typed operation、verifier finding 回写与最终门禁测试。

## 20. 2026-11-28：P1/P2 Feasibility-first Solver Loop

### 20.1 实验证据

run `45c8bbfe5968` 在 Baseline 后直接进入 Optimize，模型长时间反复推导约束和自检脚本，hard requirements 仍为 unknown；软优化与可行性验证混在同一循环，缺乏明确收敛条件。

### 20.2 通用实现

- 新增 `solver_loop_enabled=true`；Execute 状态扩展为 Baseline → Feasibility → Optimize。
- Feasibility 阶段根据 Constraint Ledger 注入 pending/violated requirement 提示，要求复用 checker、运行、记录证据、更新状态；无工具停止会被 `execute.solver_stop_blocked` 拦截。
- 所有 hard requirements 满足/inferred 且有证据后记录 `execute.feasibility_completed` 并切 Optimize；Repair 同样从 Feasibility 开始。
- Prompt 与 harness-ui 模式标签同步；不包含任务名、领域公式或固定输出路径。
- 增加 Feasibility 阻止早停、证据后切 Optimize、关闭开关后保持 Baseline 行为的回归测试。

## 21. 2026-11-28：P2 异步审计与上下文减负

### 21.1 实验证据

run `45c8bbfe5968` 产生 81MB audit、84,032 条 stream chunk、203 次 model request；每次 request 重复携带历史消息，工具原始内容也反复进入 archive/checkpoint，造成明显 I/O 和上下文膨胀。

### 21.2 通用实现

- AuditLogger 改为有界后台队列，磁盘写入不再阻塞事件循环；提供 flush/close，服务退出和 harness-ui run 结束时收尾。
- `model.request` 只记录最近 8 条消息、messages_total、messages_omitted 和全历史 SHA-256；大段工具 content/raw_content/output/arguments 保存长度、SHA-256 与预览。
- TaskState archive 当时采用约 12,000 字符 head/tail 摘要；该有损投影已在第 27 节移除。
- 增加异步 flush、增量 request、大内容摘要和 archive 有界性测试。

### 21.3 真实产物回归

- 用 run `45c8bbfe5968` 的最终 checkpoint 和真实沙箱复跑新 Container Gate：契约规范化为 `submission/model.ifc`，graded artifacts 只剩 `/app/submission/model.ifc`，不再出现相对路径 `gate_missing`；
- 新 IFC schema validation 准确捕获 `IfcSite.ObjectPlacement` 类型错误，说明 P0 误拦已修复且 P1 没有漏掉真实 hard-gate 风险；
- 全量 226 项 pytest、Ruff、Mypy、compileall 与 diff 检查通过；源码/ Prompt 中未发现任务 ID 或任务名硬编码。

## 22. 2026-11-28：完整审计优先与轮转

### 22.1 需求修正

P2 曾为降低磁盘压力截断 request 前缀和大工具内容，但用户明确要求保留完整模型执行过程用于事后复盘。因此恢复完整 trace，只保留不丢信息的优化。

### 22.2 实现

- `model.request` 保存完整 messages；工具参数、原始返回、完整 reasoning_content、reasoning cap 与失败响应均写入审计；
- AuditLogger 继续异步写入，但队列不丢弃事件；单文件超过 200MB 轮转为 part 文件，不截断、不停止；
- stdout 仅记录事件元数据，避免完整内容重复膨胀；
- harness-ui tail 支持审计轮转后从新 inode 继续读取；
- 增加完整 request、大工具内容、reasoning 全文和轮转不丢记录测试。

验证：全量 228 项 pytest、Ruff、Mypy、compileall 与 diff 检查通过。

## 23. 2026-11-28：并行工具调用与流式批量调用治理

### 23.1 实验证据

run `ff740563dc9d` 在 Requirements 首轮生成 42 个不同 index 的工具调用，其中包含重复读取、搜索以及在无 MCP 服务时的 `mcp_search` / `mcp_describe`；UI 将流式生成事件显示为 `calling ...`，但实际 `tool.call` 执行数为 0。原始 chunk 核对排除了重复计数和拼接错误，问题来自请求未关闭并行工具调用、无 MCP 时仍暴露元工具、流式阶段缺少提前熔断。

### 23.2 通用实现

- 请求默认发送 `parallel_tool_calls=false`；provider 返回 400 且明确指向该参数时，仅省略此参数并保留 reasoning effort。
- 新增 `max_stream_tool_calls=20`；流式生成超过上限立即关闭流并返回 `finish_reason=tool_call_limit`，不执行该轮任何工具调用。Planning / Execute / Verify 接入有界恢复。
- MCP 元工具只在初始化成功且目录中确有工具时暴露；无 MCP 的本地模式不再广告 `mcp_search` / `mcp_describe`。
- Requirements / Plan 增加“先读结果、下一轮再写状态”的运行时 barrier；每轮最多执行一个 `update_task_state`，防止模型在尚未看到文件内容时预先写入结论。
- harness-ui 将流式状态改为 `generating N tool calls`，与真正的 `tool.call` 执行计数区分。
- 增加并行参数默认值/降级、流式调用上限、MCP 工具裁剪和 Planning 状态写入 barrier 回归测试。

### 23.3 并行读取语义修正

上一版将 `parallel_tool_calls` 默认设为 false，属于过度修复：`read_file` 原本支持并行读取，实际并发由 `max_read_concurrency=6` 控制。现恢复默认 `parallel_tool_calls=true`，保留六路读并发；单轮总调用数仍受 20 限制，流式生成超过 20 个不同 index 仍提前熔断。新增六路读并发回归测试。

### 23.4 熔断语义修正

run `8fa9587163b5` 连续两轮生成到第 21 个调用，验证发现“超出 20 个就丢弃整轮”会让模型完全无法行动。现改为停止继续生成，但解析并保留前 20 个完整调用执行；只有前 20 个都无法解析时才返回 `tool_call_limit` 恢复信号。这样既阻止大批量继续膨胀，也保留原本的并行读取与工具执行能力。

## 24. 2026-11-28：扁平状态 Schema 与工具调用文档

### 24.1 实验证据

run `70f214acd59f` 把 `add_evidence` / `add_lesson` 误当成独立工具。根因是 `update_task_state` 使用 `update.operations[].oneOf` 深层结构，provider strict 被跳过，且 Prompt/文档裸列 operation 名、缺少 canonical JSON 示例。

### 24.2 通用实现

- 模型可见 Schema 改为根级扁平 `operations` 数组，移除 `update` 包装和 operation 级大型 `oneOf`；每个 operation 只保留 `op` 与所需字段。
- JSON Schema 负责公共类型、枚举和数组长度；handler 按 `op` 校验必填/非空字段和状态枚举，失败路径精确到 `operations[i].field`。
- 保留旧 `update.operations` 与 legacy flat shape 的内部兼容，但不再作为模型可见契约。
- 工具描述、Contract/Planning/Execution Prompt 和 feasibility notice 明确区分 operation 与工具，并给出完整 JSON 示例。
- 未知 operation 名被当作工具调用时，错误回传直接提示应改用 `update_task_state`。
- `tool-system.md` 补全扁平 Schema、字段表和契约/证据/计划/计算/交付示例；修正 lesson 字段与 MCP 工具描述。
- 根目录历史设计稿增加“非当前实现真值”提示，避免旧工具名继续误导。
- 增加扁平 Schema、必填字段语义校验、未知工具纠正提示和端到端状态更新回归测试。

## 25. 2026-11-28：开源发布准备与可移植性

### 25.1 许可与仓库边界

- `astraea-agent` 与 `astraea-harness-ui` 保持独立仓库，分别采用 Apache-2.0；Agent 正式提交入口不包含本地 UI 或 grader 导出代码。
- `pyproject.toml` 增加 SPDX `license = "Apache-2.0"` 与 `license-files = ["LICENSE"]`，构建后端要求 setuptools 77+。
- 两个仓库补充 LICENSE、顶层 README 和 Mermaid 架构图；架构图标签使用英文，说明文字保持中文。

### 25.2 内容与可移植性检查

- 扫描当前受控文件与全部历史 blob：没有真实凭据、超过 1 MiB 的历史 blob 或提交进版本的运行产物；测试中的密钥样式均为人工假值。
- `astraea-harness-ui` 移除个人绝对路径；启动脚本支持 `ASTRAEA_UI_PYTHON`，沙箱子进程使用 UI server 的 `sys.executable` 所在环境。
- 两个仓库扩展 `.gitignore`，排除 `.env*`、虚拟环境、artifacts、日志、SQLite/数据库和系统缓存；保留 `.env.example` 例外。

## 26. 2026-11-29：P0/P1 代码优先执行与约束求解

### 26.1 实验证据

run `70f214acd59f` 的 Execute 30 分钟内产生 76,101 字符隐藏推理、0 个可见文本、0 个工具调用，最终触发首次工件超时。模型反复心算场地面积、hall count、wetland buffer、噪声距离与路由边界，没有进入“写脚本 → 执行 → 读取结果”的行动循环。

### 26.2 P0：任务容器代码执行与首次行动门禁

- 新增 `run_python`：通过 PLE `write_file` 把脚本写入 `/tmp/astraea_compute/`，再用 `exec` 在任务容器执行；返回最后一个单行 JSON 和紧凑 output tail，完整脚本与原始输出分别进入 `tool.call` / `compute.execution` 审计。
- `run_python` 临时脚本不算 Baseline 工件；必须额外产生非空真实文件变化才能接受。执行后失效读缓存，不进入通用幂等缓存。
- 新增 `first_action_timeout_sec=120` 与一次 `first_action_recovery_sec=60`：首次工具执行前压缩模型请求 timeout，超时注入立即行动 notice；仍无工具则结束 Execute。
- Baseline 工具集加入 `run_python`，Policy/Execution/Planning/Repair Prompt 明确 code-first，禁止长时间心算边界和反复推演。

### 26.3 P1：Constraint IR、求解器适配与候选存档

- 新增 typed Constraint IR：变量、硬/软约束、目标、求解器和候选数；线性表达式在 harness 侧解析为系数矩阵，非线性表达式编译为任务容器内的 SciPy 约束函数。
- 新增 `solve_constraints`：支持 `linprog`、`milp`、`cp_sat`、`scipy` 和 `auto`；在任务容器实际探测模块，缺失时返回 `unavailable`，不伪造可解或分数。线性不可行问题执行删除式冲突检测并返回 `conflict_constraint_ids`，其它求解器返回 `conflict_candidates`。
- 候选追加到 `TaskState.solver_candidates`，保存变量、约束状态、目标值、violation count、feasible 和 metadata；自动生成 derived evidence。
- Pareto 过滤只返回非支配子集，不删除任何候选；typed checkpoint round-trip 保留候选与原有 archive。

### 26.4 无损失边界

- 没有新增工具结果清理、历史摘要替换、消息删除或有损上下文压缩。
- 既有 `TaskState`、requirements、evidence、decisions、archive 和审计全部保留；求解器只做追加。
- 模型上下文仍只接收紧凑计算结果，完整原始输出留在审计，避免用丢信息换 Token。

## 27. 2026-11-29：移除文件读取与上下文投影截断

### 27.1 实验证据

run `f92e1057502b` 的 `agent_view.json` 实际为 11,572 bytes、201 行，首次 `read_file` 原始返回完整包含 L1-L201；但下一次模型请求中，工具结果被 `_ARCHIVE_TOOL_RESULT_CHARS=12000` 做 head+tail 压缩，head 停在约 L145，中间内容丢失。模型因此误判文件只到 145 行，并反复用 `max_lines=145` 重读。

### 27.2 修复

- 删除 `_ARCHIVE_TOOL_RESULT_CHARS` 与 `_archive_tool_content` head/tail 截断，工具结果完整进入 archive。
- 删除 ToolExecutor、run_command、run_verifier_command 的 `max_tool_output_chars` 二次截断；只保留 evaluator 协议自己的 `truncated` 标记。
- 删除 TextParser 200k、PDF 200 页/12k 字符、Excel 50 sheet/500 row/100 column/30k 字符、Email 200k、容器提取 500k/80k 等内部截断。
- `read_file` 默认 `max_bytes` 提升到协议上限 10 MB；`excerpt_complete` 按实际行覆盖判断，`max_lines` 超过总行数也标记完整。
- `source_notes` 保存完整返回内容，不再有单条 50k、总 150k 或 2k preview 预算；`update_task_state` 回执改为不带正文的 `source_note_index`。
- 请求级 compact 不再覆盖完整 `state.archive`；`read_file` 工具结果在请求压缩中不截断。

### 27.3 无损失边界

- 完整对话、文件证据、工具结果与审计继续保留；没有新增消息删除、摘要替换或有损压缩。
- 只有 PLE 协议单次 10 MB 读取上限、模型显式分页参数和 evaluator 自身输出上限会形成边界。

## 28. 2026-11-29：论文文件类型覆盖审计与首次行动窗口调整

### 28.1 原文核对

核对论文第 3、4 节、第 10 页 Figure 6/7 与第 20 页附录 C：85 个任务包含 5,170 个环境文件和 249 个交付文件；Figure 6 为 8 类环境格式，Figure 7 为 5 类交付格式，合计 16 个具体后缀与 `archives` 类别。附录 C 的 LV Cable Sizing 示例确认 XLSX、DXF、PDF 输入和 XLSX、DXF、JSON 输出。

### 28.2 覆盖审计与残留截断清理

- 本地 transport 的读取上限仍为 4 MB，与 Agent 默认 10 MB 不一致；现统一为 10 MB，协议截断时返回原始文件大小。
- ZIP/FCStd 容器提取仍跳过第 501 个之后条目和第 400,000 字符之后文本；现列出全部条目并提取全部可 UTF-8 解码成员。
- GIF 未在 ImageParser 注册；现补充 GIF，并移除图片像素、缩略图与 OCR 文本截断。
- 移除 EML 附件数量/大小、JSON 顶层 key、Excel defined names、工程 quantity、IFC/DXF 实体与图层、交付解析 1 MB、统一解析 25 MB 与 XLSX 解压 120 MB/压缩比阈值等隐藏上限；重解析仍受独立 worker 的资源与超时边界保护。
- `.xls` 不再注册为可解析后缀，而是在 dispatch 层明确返回 unsupported；DWG 继续返回需要外部转换器的清晰错误。
- 文件类型覆盖、输入/输出边界和冗余项记录在 `docs/tool-system.md` 第 2.4 节。

### 28.3 首次行动窗口

按用户要求将 `first_action_timeout_sec` 从 120 秒调整为 1200 秒，将 `first_action_recovery_sec` 从 60 秒调整为 600 秒。1200+600 与 `first_artifact_timeout_sec=1800` 对齐：首次行动前给 20 分钟，超时后只恢复一次并给 10 分钟，总窗口仍不超过 30 分钟。配置默认值、契约测试、预算/流程/运维文档同步更新。

## 29. 2026-11-29：补齐论文文件类型解析能力

### 29.1 统一解析入口

- PDF、XLSX、DOCX、EML、HTML、archives、FCStd、IFC、DXF、DWG 和图片统一走 `ArtifactParsingService`；只保留 PPTX 容器原生探针，删除其它重复容器提取分支。
- `parse()` / `parse_async()` 支持 PDF `pages` 与 Excel `sheet` 过滤；重解析 worker 默认超时从 20 秒提高到 120 秒，避免 OCR、转换和递归归档被过早终止。
- 新增 `python-docx`、`beautifulsoup4`、`charset-normalizer`、`py7zr`、`PyMuPDF` 运行依赖与 `playwright` 可选 Web extra。

### 29.2 新增与深化能力

- DWG：接入 ODA File Converter / LibreDWG `dwg2dxf`，转换失败或缺少转换器时明确回执。
- PDF：无文本层页面使用 PyMuPDF 渲染和 Tesseract OCR；保留注释、页码和 OCR 元数据。
- FCStd：解析 Document.xml 对象元数据；FreeCAD 可用时追加对象树、Shape 有效性和包围盒。
- archives：支持 ZIP/TAR/TGZ/GZ/7z/RAR，完整列出条目并递归解析受支持成员；RAR 依赖 `unrar`、`7z/7zz` 或 `bsdtar` 后端。
- DOCX：补页眉、页脚、文本框、批注、脚注、尾注和嵌入文件。
- EML：解析 HTML 正文、全部头信息和受支持附件内容。
- HTML：BeautifulSoup 静态语义提取；动态脚本页面尝试离线 Playwright 或系统 Chromium。
- 文本：charset-normalizer 编码检测，非 UTF-8 CSV/JSON/MD 不再直接失败。
- CAD：DXF 增加 paper space、块、尺寸和范围；IFC 增加关系、空间结构、几何类型和属性集统计。

### 29.3 边界

DWG 转换器、FreeCAD、RAR 后端和动态浏览器属于可选外部能力；缺失时返回 warning/unsupported，不静默省略内容。未知归档二进制成员仍只保留条目/错误信息，不伪装为完整语义解析。

## 30. 2026-11-29：执行环境审计、Docker 测试规范与文档图更新

### 30.1 run `3ae09716de1c` 根因

Plan 阶段 `read_file /app/files/...` 成功，Execute 阶段同一路径在 `run_python` 中 FileNotFound。后续探测显示 Python cwd 为 `/home/yys/astraea`，`/app` 不存在。代码核对确认：阶段切换只修改 `TaskKernel` 状态，不更换 transport 或 workdir；根因是 `LocalSandboxTransport.exec` 只在宿主 shell 命令字符串上替换虚拟根，`run_python` 脚本内容不翻译，且 subprocess 未设置容器 cwd。该 run 最后在途请求因 UI 重启被终止。

### 30.2 本地测试规范

- 正确性基准改为官方 `ple/eval/run.py`：harness serve 容器 + 官方 task 容器 + Harbor verifier。
- `submission.yaml.install` 可在 harness 镜像构建时联网装库；task 容器运行时无互联网，依赖不能从 serve 镜像自动继承。
- task 镜像按 `environment/` 内容 hash 缓存；每次 run 新建容器，结束后删除容器，不每次重建镜像。
- harness-ui 当前 `LocalSandboxTransport` 明确标为 debug-only，不用于路径、cwd、依赖或 MCP 结论。

### 30.3 文档修正

- 更新 `PLE_LOCAL_TESTING.md` 的 Docker 状态、单题命令、镜像/容器生命周期和排错流程。
- 修正 `context-state.md` 中“压缩投影写回 archive、丢弃旧轮次”的过时描述，改为请求投影与 append-only 权威 archive 分离。
- 架构入口、README、harness-ui README 与七模块架构图统一使用 12 px Mermaid 主题，缩短节点标签并补充官方 Docker 执行链路。

## 31. 2026-11-29：关闭 Baseline 专属时间门禁

run `9f00f124b25a` 在 Execute 1200 秒触发首次行动恢复、1800 秒触发首次工件截止，随后 Verify 失败并进入 Repair。用户要求避免 Baseline deadline 打断长推理。

- 新增 `baseline_deadline_enabled`，默认 `false`；
- 关闭时不计算 first-action/first-artifact deadline，也不通过 `timeout_override` 压缩 Baseline 模型请求；
- `execute_baseline_timeout_sec=1800`、`first_action_timeout_sec=1200`、`first_action_recovery_sec=600`、`first_artifact_timeout_sec=1800` 保留为可选配置，只有显式开启才生效；
- 任务总预算、2700 秒模型调用、300 秒 stream idle、1800 秒 reasoning 时间上限、360,000 字符 reasoning 上限和轮次/无进展保护保持不变；
- 增加“默认关闭不产生 Baseline deadline 事件”和“显式开启仍可恢复原门禁”的回归测试。

## 32. 2026-11-29：Baseline 契约路径、本地沙箱世界与 reasoning 回传

### 32.1 问题与根因

run `9f00f124b25a` 暴露出三个相互放大的通用问题：

1. Baseline 只检查“任意非空文件变化”，`/app/submission/_probe.txt` 这类 probe 文件可以假通过，真正的 contract deliverable 仍未生成；
2. harness-ui 将 `/app/files` 与 `/filesystem` 复制成两份独立世界，Exec 未设置 `/app` cwd，`run_python` 脚本源码中的虚拟绝对路径也不翻译，导致模型在错误路径上反复探测；
3. Gateway 已读取 `reasoning_content / thinking / reasoning`，但 `ModelTurn` 和 assistant archive 没有保存，工具循环下一轮无法回传，模型容易重新推导已有结论。Planning 的 Plan 阶段此前也没有预加载 Contract archive。

### 32.2 通用修复

- 新增 `is_explicit_contract_delivery()`：Baseline 只接受显式契约交付路径及其挂载别名，空 contract 不再通配任意文件；`write_file` 和 command/Python 的 workspace delta 都必须命中契约路径；
- `_has_changed_artifact()` 同样忽略 probe、辅助脚本和非契约文件，避免 Repair 重启时继承假 Baseline；
- harness-ui 只复制一份 canonical world 到 `sandbox/app/files`，`/filesystem` 与 `/workspace` 作为兼容别名共享该目录；transport 与官方 artifact 导出使用同一路径映射；
- Exec 默认 cwd 为 `/app`，shell 命令与 `python3 script.py` 源码中的虚拟根会翻译到沙箱，输出宿主路径还原为虚拟路径；临时翻译脚本执行后清理；
- `ModelTurn` 新增 `reasoning_content`，assistant 工具调用消息按 provider 能力回传；StepFun/DeepSeek 默认启用，其它 provider 默认剥离，provider 拒绝时记录 `model.reasoning_passback_fallback` 并自动降级；
- token 估算计入 reasoning 字段；Plan 阶段把 Contract archive 作为独立 history 注入请求投影，阶段局部 `messages` 只保存新轮次，`_retain_turns()` 因此不会重复写回历史；

### 32.3 验证

- 新增跨任务回归：probe 写入不能打开 Baseline、非契约 workspace delta 不能打开 Baseline、已有 probe 不被识别为交付物、挂载别名可匹配契约路径；
- 新增沙箱回归：三个世界别名共享同一文件、Exec cwd 为 `/app`、Python 源码虚拟路径可读写、stage_sandbox 只维护一份 world、官方导出使用同一映射；
- 新增 reasoning 回归：返回与回传、不支持 provider 剥离、provider 400 后降级且不修改 archive、StepFun/DeepSeek 能力标记、Contract→Plan 端到端回传；
- Prompt surface fixture 同步更新。全量测试与静态检查结果见本次提交记录。

## 33. Baseline workspace effect 探针失效修复

### 33.1 实验证据

run `ee7e2d3d8508` 的 `run_command` 已成功写出 11,170 字节的 `submission/model.ifc`，`ifcopenshell` 也可解析，但 Baseline 始终记录 `no non-empty declared deliverable change`。还原 turn 11 后确认工具回执 `exit_code=0`，文件确实变化，拒绝来自 runtime 的 workspace effect 判定。

### 33.2 根因

`WorkspaceEffectProbe` 生成的 Python 脚本混用了字符串替换与 `.format()` 的花括号转义，并错误嵌套额外根目录列表：

1. `extra_roots` 被作为单个列表元素放入 `dict.fromkeys()`，触发 `TypeError: unhashable type: 'list'`；
2. `skip` 与 `out` 使用 `{{...}}`，生成非法集合/字典；
3. 指纹 f-string 使用 `{{...}}`，即使脚本执行也只会输出字面量占位符。

探针因此以非零退出码结束，`fingerprint()` 返回 `None`，Baseline 得到空变化列表。原有 Baseline 测试 mock 了 `fingerprint()`，没有执行真实探针脚本，因此未覆盖该缺陷。

### 33.3 修复与验证

- 修正根目录展开、集合/字典字面量和指纹 f-string，探针现在输出真实的 `size:mtime_ns:sha256`；
- 探针失败统一记录 `workspace_effect.probe_failed`，区分 transport error、非零退出、空输出、非法 JSON 和非法 payload，不再静默返回空差分；
- 新增真实子进程回归测试，覆盖 workdir、额外根目录、未变辅助文件和非空交付物变化；
- 在当前 run 的沙箱上直接复测，探针可返回 9 个文件指纹，并正确包含 `model.ifc`。

## 34. 官方 1.0 工件 run 的评分链与验证闭环修复

### 34.1 实验证据

run `39993de4b58a` 在 UI 中显示 Agent completed、grader failed。审计确认最终 `model.ifc` 已由官方 verifier 实际评分 `1.0`；UI 失败发生在 evaluator 启动前：grader 日志被写进 `--out` 目录，导致官方 runner 以 “--out is not an empty folder” 退出。

同一 run 还暴露三个 Agent 侧问题：6 小时软预算耗尽后跳过 Verify/Repair；Package gate 把已解析的 `/app/files/<task>/submission/model.ifc` 与未解析契约路径 `/app/submission/model.ifc` 同时检查，产生假 missing；通用 IFC GUID schema error 阻断了官方实际可评分工件。

### 34.2 P0/P1 修复

- harness-ui grader 日志改写 staging 根目录 `grader.log`，评分结束后镜像到 `grading/official/grader.log`，不再提前创建或污染 evaluator `--out`；
- evaluator 非零退出且缺少 results 时，错误信息直接包含退出码与原始 log tail，不再只报 “results.json 不存在”；
- `AgentRunner` 新增 `outcome`，区分 completed、blocked、budget_exceeded、cancelled、error；harness-ui 按真实终态回传 API/SSE，不再把预算耗尽或 Package blocker 报成 completed；
- `ContainerDeterministicGate` 接收 Bootstrap snapshot，相对契约路径先匹配已解析 graded delivery 候选，命中后不再重复检查未解析路径；
- IFC `IfcGloballyUniqueId` / GUID 格式问题降级为 warning，其它 IFC schema error 仍为 error；
- Verify/Repair/Package 可启用 `Budget` 硬预算 reserve；Execute 仍只使用软预算，避免把收尾验证时间全部耗尽。

### 34.3 P2 与验证

- 按用户要求仅将单轮工具调用生成/执行上限从 20 降为 10：`max_stream_tool_calls=10`、`MAX_TOOL_CALLS_PER_TURN=10`；并行工具开关和六路读并发保持不变；
- 新增回归：evaluator 启动前 `--out` 不存在、非零退出暴露 log、Agent 非成功终态映射、resolved contract alias 不产生假 missing、GUID warning、reserve budget、10 调用熔断与执行上限；
- 配置、工具系统、运行时流程、验证修复文档与 harness-ui README 同步更新。

## 35. 最小执行成本治理：Optimize 轮数闸门与聚焦恢复

### 35.1 实验证据

run `39993de4b58a` 在 Feasibility 已完成并最终官方评分 1.0 后，仍执行 40 分 49 秒 Optimize；另有 4 个零工具 `length` 轮次合计 83 分钟。run `d1bf256cee6e` 又在 Repair/Baseline 长时间 reasoning，运行约 113 分钟后由用户要求停止，日志与沙箱保留。

### 35.2 最小改动

- Execute prompt 将“是否继续优化”交给 runtime：只有 runtime optimization budget 仍存在时才继续，否则在首个可行解停止；
- 新增 `max_optimize_turns=3`，每个 Execute/Repair 循环进入 Optimize 后最多 3 个模型轮次，达到后记录 `execute.optimize_budget_reached` 并收尾；
- 连续两轮 `length` / `max_tokens` 且零工具调用时，下一次请求使用仅含阶段指令、原始任务和 TaskState 摘要的 compact focused recovery；完整 archive 不删除、不改写；
- 不新增统一 action 时间/输出硬上限，不引入模型路由，也不改评分分类逻辑。

### 35.3 验证

- 新增 Optimize 三轮后停止的回归；
- 新增两次零工具 length 后第三次请求为 compact 两消息结构的回归；
- Prompt surface fixture、配置文档、运行时流程和开发日志同步更新。

## 36. State operation 必填字段的 Schema 契约统一

### 36.1 实验证据

run `aaab0edf2505` 的 Plan 阶段连续 5 次因 `add_calculation` 缺少 `value` 被拒绝。模型看到的扁平 Schema 只要求 `op`，代码却要求 `formula/value/unit/dimension`；Plan Prompt 又要求先记录公式，导致首次失败。随后模型在精确错误回执下仍重复遗漏 `value`，浪费约 158 秒。

### 36.2 修复

- 从 `_STATE_REQUIRED_FIELDS` 自动生成 `allOf` + `if/then` 条件必填约束，模型可见 Schema 现在直接表达每个 op 的必填字段；
- Schema description 同步列出各 op 必填字段，工具 description 明确 `add_calculation` 需要 `formula/value/unit/dimension`；
- handler 保留同一份规则作为语义兜底；
- Plan Prompt 不再要求只记公式，而是禁止本阶段调用 `add_calculation`，公式放入 milestone verification 或 requirement acceptance，数值记录在 Execute 计算后写入；
- 更新 Schema、工具错误分类和 Prompt surface 回归测试。

## 37. run aaab0edf2505 复盘后的可靠性补强

### 37.1 实验证据

run `aaab0edf2505` 暴露三类问题：Plan 的 `add_calculation` 契约不一致与 `add_lesson.scope` Schema 缺字段；本地 Python 复合命令/嵌套子进程路径翻译缺陷；Feasibility 在模型长时间隐藏推理后仍未完成。复盘还确认 `run_command` / `run_python` 非零退出仍被包装成 `ToolResult.ok=true`，命令 Baseline 接受后也没有把交付物 metadata 写回权威 TaskState。

### 37.2 通用修复

- 补齐 `update_task_state` 的模型可见字段，覆盖 requirement 版本/替代关系/验收条件、standard edition/applicability、calculation source/symbol，以及 lesson 的 `failure`、`root_cause`、`scope`、`confidence`，避免代码支持但 Schema 拒绝。
- 新增 `ToolExecutionError`：`run_command` / `run_python` 的非零退出、超时或 transport failure 统一返回 `ToolResult.ok=false`，保留完整输出/JSON 回执和 `exit_code`、`timed_out` metadata。
- 命令 Baseline 接受后重新读取并登记交付物的大小、SHA-256 和解析 metadata，确保局部 mode 切换与 `TaskState.deliveries` 一致。
- Feasibility 在 ledger 已解决后继续执行运行时证据门禁：重新读取 graded deliveries、运行 `DeterministicVerifier(final=True)` 与容器格式门禁，并拒绝陈旧 evidence。无 soft objectives 时直接进入 Verify；有 soft objectives 时才进入 Optimize。
- 文件 evidence 没有已知 SHA-256 时，在首次权威复核中绑定当前哈希；只有后续已知哈希变化才标记 `stale_after_write`，避免复核一次就立即失效的死循环。
- 本地 transport 增加进程组超时清理、敏感模型环境变量过滤、Python stdin/heredoc 与编码声明支持；workspace effect 探针使用 `lstat` 跳过符号链接，文件工具继续拒绝逃逸 sandbox 的符号链接。
- harness-ui 新增 `run.json` 与 `run.metadata` 审计事件，记录 Agent/harness commit、Agent 版本、配置 SHA-256、Python 版本、模型与关键预算，不记录 API Key 或 Base URL；task_id 增加路径穿越校验。

### 37.3 验证

- Agent 全量回归：`301 passed`；harness-ui 全量回归：`34 passed`。
- `ruff check` 两个仓库全部通过；`mypy` 检查 69 个 Agent 源文件通过。
- 新增回归覆盖：非零退出/超时工具回执、完整 lesson Schema、命令 Baseline 交付登记、Feasibility 证据门禁与 Optimize 分流、无哈希 evidence 绑定与后续失效、Python stdin 路径翻译、超时子进程组清理、符号链接逃逸、task_id 穿越和 run metadata 脱敏。
- Prompt surface、工具系统、运行时流程、安全可观测性、配置运维、harness-ui README 与本地测试手册同步更新。

## 38. 验证器交付物分类与只读命令回执修复

### 38.1 实验证据

run `8469853fec43` 的 Baseline 已接受 `/app/files/frontier__DCBim__p6_002/submission/model.ifc`，但 checkpoint 显示该 `DeliveryItem.graded=false`。Verify 因此报 `no_deliveries`，容器门禁又退回检查不存在的 `/app/submission/model.ifc`，触发错误 Repair。进一步审计还发现 `run_verifier_command` 在 `exit_code=1` 时仍返回 `ToolResult.ok=true`，且 Verifier 请求压缩使用主执行状态而非独立状态副本。

### 38.2 修复

- 新增 `AgentRunner._refresh_delivery_grades()`，在 Baseline 接受、Feasibility 证据门禁、预完成检查、Verify 和 Package 前按 Bootstrap snapshot 的挂载别名与可写根重新分类交付物；
- `ContainerDeterministicGate` 优先匹配全部已知 delivery 与 snapshot 候选路径，避免把别名解析后的正式工件误判为未解析相对路径；
- 容器门禁非零退出、超时、无输出或非法 JSON 返回明确 error，不再静默放行；
- `run_verifier_command` 的非零退出、超时、transport failure 或工作区变化统一返回 `ToolResult.ok=false`，保留输出、退出码和完整性 metadata；
- Verifier 请求压缩改用 `self.context.state` 独立副本，避免主执行状态重新进入审查上下文。

### 38.3 验证

- 新增回归：未分类别名交付物可被容器门禁解析、容器门禁失败返回 error、验证命令失败不报成功、工作区变化使验证命令失败、验证压缩使用独立状态、Verify/Package 前刷新 graded 分类；
- 更新验证修复与运行时流程文档。
