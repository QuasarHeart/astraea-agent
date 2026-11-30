# 验证与修复

验证的目标不是“让模型自己说它做完了”，而是：**在独立视角下，用可复核的证据判断交付物是否真的满足任务。**

## 1. 验证输入

独立审查的输入不是主执行的完整历史，而是：

- 原始指令；
- `state.verification_summary()`：任务状态的干净投影（不含执行者自我辩护）；
- 确定性检查结果 `format_issues(issues)`；
- `verification.md` 提示词。

主执行的自述只作为背景，不作为通过依据；证据不足不算通过。

## 2. 确定性检查

两层确定性检查在模型审查之前运行：

1. `DeterministicVerifier`：在进程内检查 graded artifacts 是否存在、是不是空壳、交付状态是否合法等；supporting files 不产生硬错误。运行前会根据 Bootstrap snapshot 的挂载别名与可写根刷新 `DeliveryItem.graded`，确保别名路径解析出的真实交付物不会落在 supporting 分类；
2. `ContainerDeterministicGate`：在任务容器内跑物理检查脚本，覆盖存在性、非空、zip 结构、Excel 公式错误、IFC/DXF 头实体、IFC schema validation、schema 对齐、逐字 guard 等；相对契约路径优先匹配已解析 delivery 或 Bootstrap snapshot 中的候选路径。IFC `IfcGloballyUniqueId` / GUID 格式问题降级为 warning，与官方 verifier 的评分规则保持一致；其它 schema error 仍为 error。门禁非零退出、超时、无输出或非法 JSON 都返回 `container_gate_failed` / `container_gate_invalid_output` error，不会静默放行；

检查结果统一成 `ValidationIssue(severity, ...)`。判定规则：

- 任一 `severity == "error"` → 必须 repair；
- 模型 verdict 不是 PASS（包括缺失 verdict）→ 必须 repair；
- Package 最终阶段要求 hard requirement 有 satisfied/inferred 状态和有效 evidence；unknown、violated、无证据都会阻断；
- 否则通过。

## 3. 独立模型审查（Verifier）

`Verifier` 的隔离保证：

- 使用 `copy.deepcopy(state)` 深拷贝后的独立状态，不共享主执行状态对象；
- 工具注册表只包含 `read_file`、`search_workspace`、`view_image`、`mcp_search`、`mcp_describe`、`run_verifier_command`；
- `run_verifier_command` 是有界只读检查入口，拒绝 shell 重定向、命令替换和常见文件变更命令，用于 parser/schema/format 与独立复算；执行前后比对工作区指纹，意外文件变化会标记 `verification_integrity=failed`。非零退出、超时、transport failure 或工作区变化统一返回 `ToolResult.ok=false`，并保留输出与 metadata；
- `mcp_read_only_only=True`，且清空 `mcp_exposed_tools` / `mcp_pending_tools`，远端 MCP 执行由执行器拒绝；
- `task_skills=None`，技能笔记不进审查上下文；
- 最多 11 轮，最后一轮关掉工具，强制给出结论；
- system prompt 根据本轮真实只读工具动态生成，最终无工具轮次明确要求只输出 verdict JSON；
- 请求压缩使用验证器的独立状态副本，不把主执行状态重新注入审查上下文；
- `reasoning_cap` / `length` 会触发有界恢复，下一轮用 `tool_choice=none` 要求直接给出 verdict；连续超限标记为 verification incomplete，不误判为交付物需要 repair；
- `transport_timeout` 第一次强制立即给出 verdict，连续达到 `max_transport_timeouts=2` 后标记 incomplete；
- 最终 verdict 使用 `response_format=json_schema` 请求 provider 约束，并在客户端用 `VERIFIER_SCHEMA` 完整校验；缺失或格式错误时最多进行 `max_structured_repairs` 次无工具 reformat retry；仍无 verdict 才按需要 repair 处理；
- prompt 要求只返回 verdict/summary/findings JSON object，不输出工具调用 XML 或 JSON 外说明；finding 可带可选 `requirement_id`，用于回写约束台账。

verdict 解析优先级：

1. 按出现顺序提取完整 JSON 候选，优先验证最后一个完整 verdict object；
2. 候选必须通过 `VERIFIER_SCHEMA`：verdict 只能是 PASS/FAIL/NEEDS_REPAIR/APPROVED/REJECTED，summary 必须是字符串，findings 必须是完整对象数组；Prompt 与 Schema 使用同一 enum。
3. 只要存在 JSON 候选但没有任何一个通过 Schema，就返回无结论；
4. 完全没有 JSON 候选时，回退到 `"verdict"` 片段和 `Verdict:` / `Conclusion:` 行；
5. `PASS` / `APPROVED` 算通过，其他合法 token 算需要修复；
6. 验证正常结束但完全没有 verdict，先进行有界 reformat retry；仍失败才按需要修复处理；
7. 验证因连续 reasoning/output limit 未能完成时记为 incomplete，不进入产品 repair，但运行中的计划步骤也不会被标记为验证通过。

审查结果与确定性结果一起写进 `state.verifier_summary`，并记审计事件 `verification.model_report`。带 `requirement_id` 的 finding 会由 `ConstraintLedger` 生成证据并回写 requirement 的验证状态；没有 ID 的 finding 不会猜测映射。

## 4. 有界 repair

repair 不是重跑一遍任务，而是**针对验证指出的具体阻塞问题做最小修正**：

- 先定位问题引用的证据，诊断根因；
- 做最小安全修正；
- 用工具回执或确定性检查验证修正生效；
- 把修复、验证证据、剩余不确定性写回任务状态。

主循环修完后会重新跑一次完整验证，最多 `max_repair_rounds=2` 轮。两轮还修不好时，plan 步骤标记 failed，任务仍按已有交付物进入打包和收尾——评测按实际交付物打分，不无限等待“完美”。Package 使用 fresh normalized paths 重新执行确定性门禁。

## 5. 证据分类

验证报告里的结论统一分类为：

- `verified`：有第一手证据支撑；
- `inferred`：从证据合理推断；
- `unresolved`：证据不足或可达性不够；
- `violated`：与任务硬约束冲突。

分类的用途是让修复和最终摘要清楚区分“做到了什么、推断了什么、还缺什么”，而不是把不确定性包装成确定性。

## 6. 升级边界

`Verifier` 是“具身的独立评论家”：它可以打开文件核对、搜索证据、运行只读验证命令，但不能写文件、不能改执行状态、不能用技能笔记代替证据。真正的兜底仍然是运行时代码：verdict 解析、确定性 error 门禁、repair 轮次上限、快照恢复。
