# 模型网关与预算

这一层定义：模型怎么调、失败怎么降级、任务时间怎么算账。

## 1. 网关职责

`ModelGateway` 是唯一模型调用入口，负责：

- OpenAI Chat Completions 流式请求；
- 画像感知的参数拼装（缓存、推理强度、视觉）；
- 精确类名匹配的可重试错误处理（429 / 5xx / 超时 / 连接错误）；
- 400 参数不支持错误的参数降级重试；
- 400 上下文溢出时的请求内收缩重试；
- 流式 idle 超时保护（默认 300s）。

模型名来自 `ASTRAEA_MODEL_NAME` 或 `MODEL_NAME`，默认回退到 `unknown-model`。endpoint 和 key 优先走 `MODEL_BASE_URL` / `OPENAI_BASE_URL`、`MODEL_API_KEY` / `OPENAI_API_KEY`。

## 2. 模型画像

`profile_for()` 按模型名匹配能力。当前内置画像：

| 模型族 | 上下文 | 输出 | 推理强度 | 特点 |
|---|---|---|---|---|
| Claude | 200,000 | ≤64,000 | UI/配置 | 显式前缀缓存 |
| Gemini 3/4 | 1,048,576 | 65,536 | UI/配置 | 长上下文 |
| DeepSeek | 1,048,576 | 393,216 | UI/配置 | 使用 provider 输出上限 |
| GLM | 1,048,576 | 65,536 | UI/配置 | 长上下文 |
| GPT-OSS | 131,072 | 32,768 | UI/配置 | 不支持视觉 |
| Llama / Gemma | 131,072 | 32,768 | UI/配置 | 默认不发送；UI 显式选择时由调用方覆盖能力标记 |
| openai-compatible | 131,072（可由 env 覆盖） | 同左 | UI/配置 | 通用 endpoint 画像 |
| 未知模型 | 1,048,576（可由 env 覆盖） | 同左 | UI/配置 | 不回退到小上下文窗口 |

`settings.reasoning_effort` 是全局回退值；Requirements、Plan、Execute、Verify、Repair 分别由 `*_reasoning_effort` 覆盖，阶段值为空时继承全局。`Settings.effort_for_phase()` 在每次模型调用前解析当前阶段值，`ModelGateway.call()` 收到显式 `effort` 后写入本次请求。全局和阶段都为空时不发送参数，使用 provider 默认行为。harness-ui 可分别设置五个阶段并保存非敏感配置。

所有模型画像统一遵守 `max_output_tokens` / `ASTRAEA_MAX_OUTPUT_TOKENS`，再与模型家族 ceiling 和上下文输出预留限制取最小值；默认全局输出预算为 393,216。DeepSeek 画像使用 provider 的 393,216 上限和 0.5 上下文预留比例；其他模型仍保留各自较低 ceiling。

## 3. 参数降级与错误处理

网关的错误处理是保守的（只认精确类名，不猜子串）：

- 可重试：`APIConnectionError`、`APITimeoutError`、`RateLimitError`、`InternalServerError`、状态码 429/5xx、超时/连接错误、`IncompleteStream`；
- 流读取使用独立 task + `asyncio.wait(timeout=...)`，不依赖 `asyncio.wait_for(stream.__anext__())` 的取消语义；流关闭和调用清理分别限制在 1 秒/0.5 秒内，避免 `response.aclose()` 悬挂导致 300 秒 idle 和 2700 秒总超时同时失效；
- `call()` 外层使用剩余 deadline 作为硬兜底；HTTPX 连接超时显式设为 30 秒，读超时为 `stream_idle_timeout_sec + 30s`；阶段可通过 `timeout_override` 进一步压缩单次调用超时，可选 Baseline deadline 启用时使用该能力取消在途请求；
- 400 参数不支持时按具体参数降级：`tool_choice` 按值记录；只有错误明确指向 reasoning/thinking 参数时才关闭 `reasoning_effort`，“Thinking mode does not support this tool_choice” 不会误关推理强度；
- StepFun 与 DeepSeek 画像启用 provider 原生 reasoning passback：工具调用轮的 `reasoning_content` 会写入 `ModelTurn` 和 assistant archive，并在下一轮工具请求中带回；其它画像默认只在请求投影中剥离这些字段。provider 明确拒绝该字段时记录 `model.reasoning_passback_fallback`，后续请求自动降级且不修改权威 archive；
- 隐藏推理同时受字符和耗时上限约束。默认 `reasoning_time_cap_sec=1800`、`reasoning_char_cap=360000`；计时从首次 reasoning chunk 开始，可见 content 会结束当前 episode，出现 tool call 后结束推理上限计时；触发上限时保留已生成的可见文本；
- `structured_output_mode=auto` 时对可安全规范化的 tool Schema 发送 `strict: true`。可选字段变为 required + nullable；本地执行器在原始 Schema 校验前递归省略这些可选 `null`，避免 provider 合法参数被本地拒绝，必填 `null` 仍会被拒绝；含 `$ref`、`oneOf`、`allOf`、类型数组或开放式对象的 Schema 跳过 strict 并继续本地校验；provider 明确拒绝后记录审计事件并自动移除对应参数；`strict` 模式遇到不安全 Schema 会在调用前报错且不降级；`off` 模式只使用本地校验与修复；
- 400 且文案含 context length / too long / overflow 等：收缩历史（保留前缀和完整交互组）后重试；
- 视觉输入被 provider 拒绝时，把图片块替换为文本占位符后重试。

降级的目标是“先让任务跑下去”，不是静默吞掉错误——每次降级都会有审计事件。

## 4. 任务预算

时间预算由 `Budget` 管理：

```text
hard deadline = started + agent_timeout_sec
reserve        = min(600, max(120, 5% * timeout))（最后保留，给收尾用）
soft deadline  = hard deadline - reserve
```

- `ensure_active()`：超硬截止抛错；
- `ensure_soft_active()`：超软截止抛错；
- `clipped_timeout(requested)`：每次子请求取 min(请求超时, 剩余时间 - 2s)。

调用/生成上限（默认值，见 `config/default.toml`）：

| 项 | 默认 | 说明 |
|---|---|---|
| `max_model_calls` | 400 | 主/子阶段模型调用总上限 |
| `max_tool_calls` | 1200 | 工具调用总量上限 |
| `max_repair_rounds` | 2 | 有界 repair 轮次 |
| `max_no_progress_turns` | 12 | 有效状态无进展检测阈值 |
| `max_consecutive_output_recoveries` | 3 | 连续 reasoning/length 恢复上限 |
| `max_transport_timeouts` | 2 | 传输超时恢复上限；Planning/Execute/Verify 使用 |
| `planning_phase_timeout_sec` | 1800 | Requirements/Plan 阶段墙钟上限 |
| `planning_read_rounds_before_force` | 2 | Planning 只读未写状态的强制行动阈值 |
| `execute_baseline_timeout_sec` | 1800 | 可选 Baseline 外层 deadline；默认不生效 |
| `baseline_deadline_enabled` | false | Baseline 阶段时间门禁开关；默认关闭 |
| `first_action_timeout_sec` | 1200 | 可选首次行动 deadline；默认不生效 |
| `first_action_recovery_sec` | 600 | 可选恢复窗口；默认不生效 |
| `first_artifact_timeout_sec` | 1800 | 可选首次工件 deadline；默认不生效 |
| `checkpoint_enabled` | true | SQLite TaskState checkpoint 持久化 |
| `idempotency_enabled` | true | 非 append `write_file` 的连续重复回执重放 |
| `max_state_payload_chars` | 20000 | 单次状态更新 JSON 上限 |
| `model_call_timeout_sec` | 2700 | 单次模型调用总超时 |
| `stream_idle_timeout_sec` | 300 | 流 idle 超时 |
| `reasoning_time_cap_sec` | 1800 | 首个可见输出/当前隐藏推理 episode 的耗时上限 |
| `max_output_tokens` | 393,216 | 全局单轮输出预算，DeepSeek 使用 provider 上限，其他模型受各自 ceiling 限制 |
| `reasoning_char_cap` | 360,000 | 隐藏推理字符上限 |
| `structured_output_mode` | auto | auto / strict / off |
| `max_structured_repairs` | 2 | 结构化输出解析或校验失败后的最大修复次数 |
| `read_cache_max_entries` / `read_cache_max_chars` | 64 / 32,000,000 | 任务本地读取缓存上限 |
| `summary_timeout_sec` | 120 | 摘要/收尾超时 |
| `skill_review_timeout_sec` | 180 | 异步 Skill Review 总上限；主任务 soft budget 不足时进一步缩短 |
| `max_read_concurrency` | 6 | 读工具并发 |
| `max_final_message_chars` | 131072 | 最终消息上限 |
| `context_soft_ratio` / `context_target_ratio` | 0.50 / 0.20 | 压缩触发/整个请求目标 |
| `context_summary_enabled` | true | 启用模型生成的旧过程 handoff summary |
| `context_protect_recent_rounds` | 20 | 结构化保护的最近 assistant-led 交互轮数 |
| `max_inflight_requests` | 6（上限 8） | PLE 并发请求上限 |
| `audit_raw_stream_interval_sec` | 0.5 | raw stream reasoning/content 合并审计间隔 |

当前嵌套时间边界：任务总超时由 UI/任务信封决定；单次模型调用总超时 2700 秒；流 idle 超时 300 秒；首个可见输出/隐藏推理 episode 软上限 1800 秒；Planning 单阶段墙钟上限 1800 秒。Baseline 专属的首次行动、恢复和首次工件 deadline 默认关闭，不压缩 Baseline 模型请求。持续 reasoning 仍可能触发 `reasoning_cap`，模型调用仍受总 deadline 约束。

Planning、Execute 和 Verify 调用网关时设置 `retry_timeouts=false`：第一次传输超时返回 `finish_reason=transport_timeout`，由阶段循环注入明确的立即行动提示；阶段请求不发送 `tool_choice=required`，Baseline 通过工具集和 Prompt 约束行动，Verifier 最终 verdict 轮次使用 `tool_choice=none`。连续达到 `max_transport_timeouts=2` 后，Planning 使用最小状态兜底，Execute 整理已有结果，Verifier 标记 incomplete。

网络稳定性边界：持续 reasoning chunk 会刷新 idle timer，但不会刷新单次调用总 deadline；`RemoteProtocolError` 等瞬态断流仍按共享 deadline 重试。raw stream 审计按时间合并，避免每个 token chunk 同步写盘造成事件循环压力。

预算纪律：

- 技能审查在软预算耗尽时跳过，不抢任务完成时间；
- 验证投票只有在剩余软预算 > 30s 时才运行，否则标记跳过；
- 工具侧的软/硬截止是让执行在最后一刻仍能收尾，而不是中途直接掐断。

## 5. Token 估算

压缩和发请求前用 `tiktoken` 的 `cl100k_base` 估计 token，缺失时回退到保守的混合语种系数。图片按固定 allowance 计（不数 base64 字节）。估计值只用于“要不要压缩/能不能发出”，真实 usage 由 provider 回报并校准 `usage_scale`。

这意味着文档里看到的 token 数是**估计值**，不是账单值；正式对账以 provider 的 usage 报告为准。
