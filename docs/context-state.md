# 上下文与状态管理

这一层解决一个问题：**长任务的对话会变长，但任务状态必须稳定、任务本地、且能被审计和恢复。**

## 1. 权威状态：TaskState

`TaskState` 是整个任务的唯一事实来源，包含：

- `contract`：目标、deliverables、hard/soft constraints、assumptions、acceptance criteria；模型摘要只暴露 `goal_preserved`，完整原始指令仍只在 instruction/archive 中，避免重复注入；
- `requirements` / `standards` / `constraints`：需求、标准、约束及其版本/状态；
- `repository`：语义化仓库索引（`survey_repository` 写入）；
- `evidence` / `calculations`：证据台账、计算台账；
- `plan` / `decisions`：里程碑和工程决策；
- `open_questions`：尚未解决的问题，与 decisions 分开保存；
- `lessons`：任务内踩坑清单（通过 `update_task_state` 维护）；
- `deliveries`：交付清单及其状态/大小/SHA-256；
- `archive`：当前对话归档（当前任务的 user 指令 + assistant/tool 历史）；工具调用轮的 assistant 消息可携带 provider 原生 `reasoning_content`；
- `phase_status` / `current_phase`：运行时阶段状态。

状态只在单个任务内有效，不跨任务读取，不读 Git 历史，不读 grader 或 artifacts。

## 2. 任务本地临时目录

`TaskBriefStore` 写在 serve 容器的临时目录，不进工作区、不进 artifacts、不发外部：

```text
/tmp/astraea/<session>-*/
├── task_brief.md
├── requirements.md
├── standards.md
├── evidence_index.md
├── calculation_ledger.md
└── skill.md
```

其中：

- Markdown 文件是**投影**，供审计和人类查看；真正权威的还是 `TaskState`；
- `skill.md` 由 `TaskSkillStore` 维护，是技能审查的存储位置（见第 5 节）；
- Markdown 投影只覆盖 task brief、requirements、standards、evidence、calculations；`goal`、plan、decisions、open questions、deliveries 等权威数据仍在内存 TaskState 中；
- 任务结束后删除整个目录；若后台技能审查还没跑完，cleanup 会先等审查结束再删。

同步点：bootstrap 后、需求阶段后、计划阶段后、打包后都会调用 `sync()`。

## 3. ContextBuilder：提示词组装与压缩

### 3.1 请求组装

每次模型请求都由 `ContextBuilder.build()` 组装：

```text
system（policy.md + 本轮真实工具动态指南）
  + archive（原始指令 + 历史）
  + reminder（阶段指令 + 任务状态 + 剩余时间）
```

工具指南由 `ContextBuilder.system_prompt(tools)` 根据本轮 registry 动态生成。Verifier 使用只读工具集，Skill Review 使用无工具配置。Planning 的 Plan 阶段会预加载 Contract 结束时写入共享 archive 的 assistant/tool 历史，因此跨阶段的工具结论和 reasoning 会保留在共享历史中。

状态不会在每个轮次都整篇重发：

- 阶段变化或每 10 轮，整篇刷新状态摘要；
- 否则只发 delta（变化的段落 + 被删的字段）；
- 剩余时间被量化到 5 分钟桶，帮助 provider 前缀缓存命中。

### 3.2 压缩与溢出保护

触发比例（默认值）：

| 名称 | 比例 | 含义 |
|---|---|---|
| soft | 0.50 | 超过后准备或更新旧过程摘要，并压缩请求投影 |
| target | 0.20 | 压缩后希望整个请求落到的目标；不是 hard limit |
| hard | 上下文 - 输出预留 | 超过则先降级受保护轮次内容，仍超限则拒绝发出超大请求 |

压缩只作用于**单次模型请求的投影**，不回写权威 archive：

1. 请求超过 50% 后，先确定最近 `context_protect_recent_rounds=20` 个 assistant-led 交互轮；一轮包含 assistant、其全部 tool results 和紧随的视觉消息；
2. 更早的 archive 由一次无工具模型调用生成 task-local handoff summary；已有摘要时只把新进入摘要区的记录与 previous summary 一起迭代更新，不重复总结全部历史；
3. 摘要输入先脱敏、压缩旧工具结果并按 `context_summary_input_max_chars=160000` 采样；模型输出受 `context_summary_max_chars=40000` 限制；
4. 代码额外提取 exact anchors（路径、错误、hash、URL）和非 synthetic 用户指令，避免模型改写精确标识符；
5. 请求投影由 system、原始任务、当前 TaskState、模型摘要、exact anchors、保留用户指令、最近 20 轮和动态 reminder 组成；
6. 最近 20 轮优先保持完整结构；超出 target 时从旧到新逐轮使用 `(1800,1800)/(600,600)/(200,240)/(80,96)` 档位，超过 hard 时先把轮内大结果降级为恢复指针，仍放不下才从最旧完整轮开始移除；
7. `read_file` 结果在普通压缩中不截断；只有 hard pressure 才在请求投影中替换为 `TaskState.source_notes` 恢复指针，权威 archive 和 source notes 不变；
8. 摘要失败进入 60/300/900 秒 cooldown，请求回退到现有代码生成的 TaskState checkpoint，不删除 archive；成功后清空失败状态；
9. provider 原生 reasoning 字段计入 token 估算；支持回传时按原样保留，不支持时只在请求投影中剥离；
10. 不可变内容本身超窗时抛 `ContextBudgetExceeded`，不发出超大请求。

不变量：

- `state.archive` 保持 append-only，完整工具结果不会被请求投影覆盖；
- `assistant(tool_calls)` 与 `tool` 结果在投影中成组保留或成组收缩；
- 支持 reasoning passback 的 provider 在工具循环中接收上一轮 `reasoning_content`，不支持的 provider 不会收到未知字段；两种情况下权威 archive 都不被改写；
- `source_notes` 保存每个已读文件的完整返回内容，`source_note_index` 只提供描述符；
- provider 上报的实际 token 偏差会校准 `usage_scale`（夹在 0.75–2.5 之间）。

### 3.3 归档持久化

`ContextBuilder.build()` 使用 `persist_task_archive=False`。单次请求的 compact 结果只用于本次模型调用，不会覆盖 `state.archive`。完整对话由工具执行链路持续追加，阶段切换、请求压缩和 checkpoint 都不删除历史工具结果。

模型 handoff 的缓存边界和失败状态属于上下文压缩元数据，保存在 `TaskState.context_summary*` 字段并随 SQLite checkpoint round-trip；它们不进入 `prompt_summary()`，避免摘要递归引用自身。摘要调用仍受任务时间预算约束并上报 PLE usage，但不消耗主循环 `max_model_calls`。`ContextBuilder.build_async()` 在 Planning、Execute 和 Verify 请求前按需准备摘要；同步 `build()` / `compact()` 仍可用于无模型摘要的确定性投影和测试。

`update_task_state` 回执只返回 `source_note_index`，模型需要正文时从 `source_notes` 获取完整内容；后续 partial read 也不会覆盖已有的 complete evidence。

## 4. 快照与变更审计

`DeliverableTracker` 用 bootstrap 的基线哈希判断交付物是改了、没改还是缺失；`DeliverableSnapshotManager` 在验证前把当前交付物复制到 `/tmp/.astraea_snapshots/latest_good`。

快照恢复是 best-effort：按文件名在工作区里找对应文件再覆盖。它不做完整版本化，作用是兜底——repair 把好文件改坏时，能退回上一个可交付点。

## 5. 异步技能审查与 skill.md

这是任务内学习的核心设计，目标是**在不阻断主流程的前提下，把有证据的工具经验留下来**。

### 5.1 触发条件

主执行循环里每凑满 10 个工具轮次（一个模型 turn 的一批工具调用算 1 轮），就检查一次：

- 若任务还没建好 `TaskSkillStore` 或软预算已耗尽，跳过；
- 否则深拷贝 `TaskState` 和 `archive`，用 `asyncio.create_task` 起后台审查；
- 主循环只管调度，不 `await` 审查结果。

### 5.2 审查隔离

`TaskSkillReviewer` 的输入是**脱敏后的对话副本**，并具备以下硬约束：

- 没有任何工具 schema（`tools=[]`），system prompt 明确说明无工具，只能输出 JSON；
- `write_file` / `edit_file` 的参数在副本里被替换为占位符；
- 密钥、Bearer token、邮箱、私钥等模式被额外正则脱敏；
- 请求使用 `response_format=json_schema`，输出还必须通过 `SKILL_REVIEW_SCHEMA` 完整校验；
- JSON 解析或 Schema 失败时，最多进行 `max_structured_repairs` 次无工具 reformat retry；仍失败则整轮作废；
- 审查用独立的 `ModelGateway` 和 `Budget(None)`，首次请求与修复重试共享 `skill_review_timeout_sec=180` 总上限；主任务 soft budget 不足时自动缩短，超时跳过；
- 审查用量记为 `skill_review.usage` 事件，不直接改主任务预算。

### 5.3 skill.md 的结构

所有技能只存一个文件：任务 brief 目录下的 `skill.md`。

```text
<!-- ASTRAEA_TASK_SKILLS
{"skills": [ ... 结构化记录 ... ]}
-->
# Task-local tool skills
## [skill-001] 标题
- Tool: ...
- When to use: ...
- Confidence: ...
### Technique
...
### Interaction evidence
...
```

约束：

- 最多 50 条；每条字段最多 2000 字符；
- 按 `(标题, 工具, 使用时机)` 去重；
- skill ID 固定为 `skill-NNN`，`read_task_skill` 只认这个格式；
- 内容标记为不可信：只能在当前任务内使用，不能覆盖当前证据，不能跨任务复用。

### 5.4 模型如何消费

技能不是自动注入的。模型必须显式：

1. `task_skill_index` 查看索引；
2. `read_task_skill("skill-001")` 按需读取。

这比把所有笔记塞进每轮 prompt 更省 token，也避免了“笔记很多但没有一条相关”的噪声。

## 6. lessons 与 skills 的区别

- **lessons**：模型在任务执行中主动记录的踩坑清单，存在 `TaskState.lessons`，通过 `update_task_state` 维护；它是执行记录的一部分。
- **skills**：后台审查会话基于交互历史蒸馏出的工具技巧，存在 `skill.md`；它是学习产物，和 lessons 互补但不互相替代。

prompt 层面的合成只消费当前任务状态和当前阶段提示；任务经验通过 `TaskState.lessons` 与任务本地 `skill.md` 表示。
