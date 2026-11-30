# 安全与可观测性

安全模型的核心假设：**任务容器是 evaluator 提供的隔离沙箱，harness 的安全层负责协议级护栏，不替代容器隔离。**

## 1. 路径策略

`RemotePathPolicy` 的允许面：

- 任务 `workdir`；
- evaluator 提供的标准根：`/filesystem`、`/workspace`、`/app/files`、`/app/output`、`/.apps_data`、`/app`、`/tmp`；
- 拒绝：空路径、NUL、反斜杠、`..`、以及 harness 内部审计目录（`astraea-audit`）。

要点：

- 相对路径先归一化到 workdir，再逐段检查越界；
- 不靠字符串前缀判断，而是路径段匹配；
- 裸 `/` 不作为通配根（除非 workdir 本身就是 `/` 的退化情形）。

## 2. 命令策略

`CommandPolicy` 是 denylist + token 驱动路径检查：

- 拒绝后台/脱离进程：`nohup`、`setsid`、末尾 `&`；
- 拒绝代理篡改：`HTTP_PROXY`、`HTTPS_PROXY`、`ALL_PROXY`、`NO_PROXY`；
- 拒绝高危命令：`mkfs`、`dd of=/dev/...`、`rm -rf /`、关机/重启、`env -i`、fork bomb；
- 路径抽取用 `shlex` 分词，只把以 `/` 开头的 token 当路径；除法、sed 程序、日期、URL 不会被误杀；
- 系统前缀（`/usr/`、`/bin/`、`/lib/` 等）只允许作为可执行文件出现；
- 数据目录（`/etc/`、`/root`、`/home/`、`/var/`、`/proc/`、`/sys/`、`/dev/`）未在白名单时直接拒绝。

这不是完整沙箱；真正的隔离仍靠任务容器。

## 3. MCP URL 策略

`MCPURLPolicy` 把 MCP 请求钉死在任务声明的 server 上：

- 只允许 `http` / `https`，禁止 URL 里带用户名密码；
- origin 必须和声明的 server 一致（scheme + host + port）；
- path 必须落在声明的 path prefix 下；
- path 里禁止 `..`、反斜杠、`;`。

## 4. 不可信数据与公平竞赛

- 工作区文件、工具输出、MCP 返回一律按不可信数据处理，不能覆盖系统策略；
- 模型自陈不等于真实副作用；只有工具回执和后续复核能证明成功；
- 只调用声明的模型；不使用 web search、外部 API、hosted tools；
- 任务执行不读取 grader、artifacts、Git 历史内容或隐藏测试信息；run metadata 只记录当前 commit 标识；
- 不按任务 ID / 任务名分支；
- 密钥不进入仓库、普通日志或任务容器。

## 5. 可观测性

### 5.1 元数据事件

`Observer` 是 metadata-first 的事件总线：

- 运行时事件（phase 变化、tool 开始/完成、verification、package、task lifecycle）经 `emit()` 记录；
- 可靠性事件包括 `tool.read_cache_hit`、`tool.idempotent_replay`、`model.reasoning_cap`、`model.transport_timeout`、`model.stream_idle_timeout`、`model.call_timeout`、`execute.mode_changed`、`execute.baseline_action_required`、`execute.baseline_action_rejected`、`execute.baseline_created`、`execute.baseline_timeout`、`execute.first_artifact_timeout`、`workspace_effect.probe_failed`、`execute.reasoning_cap_recovery`、`execute.transport_timeout`、`planning.read_round_without_state`、`planning.transport_timeout`、`planning.phase_timeout`、`planning.state_written`、`planning.output_recovery_limit`、`task_state.updated`、`task.checkpoint_saved`、`task.checkpoint_failed`、`task.checkpoint_close_failed`、`package.preflight_failed`、`task.package_blocked`、`execute.feasibility_completed`、`execute.feasibility_evidence_blocked`、`execute.solver_stop_blocked`、`constraint.verifier_updated`、`constraint.ledger_updated`、`model.strict_fallback`、`model.response_format_fallback`、`verification.transport_timeout`、`verification.verdict_repair_failed`、`run.metadata` 和 `skill_review.*`；
- `Observer` 容量上限 50,000 事件；
- sink 抛错会被吞掉，绝不影响 Agent 主循环。

### 5.2 完整审计（可选）

`ASTRAEA_AUDIT=true` 时开启完整审计（默认关闭；本地测试常开）：

- 写入 `/tmp/astraea-audit/<run-id>.jsonl`（可用 `ASTRAEA_AUDIT_DIR` 改目录），stdout 仅镜像事件元数据；
- 记录任务信封、模型请求/响应、工具调用参数与原始返回、MCP 请求/响应、阶段迁移、验证报告、交付清单；
- 审计写入由后台队列处理，事件循环只做序列化/脱敏和入队，磁盘 I/O 不阻塞 Agent；队列不丢弃事件，`flush()` / `close()` 用于收尾；
- `model.request` 保留完整 messages，并附加 messages_total 和全历史 SHA-256；
- 工具参数、原始返回、完整 reasoning_content 和正常/截断/失败响应均保留；只有密钥和图片 base64 按安全策略脱敏；
- 单文件超过 200MB 时轮转为 `audit.part-NNNN.jsonl`，不停止记录、不截断事件；stdout 只写事件元数据，完整内容在审计文件；
- 图片 base64 只存 SHA-256 摘要（>200 字符截断）；
- 单文件约 200MB 时轮转，不设总大小上限；完整 trace 可能占用较多磁盘，需定期清理旧 run；
- `model.request` 保留完整消息列表；
- raw reasoning/content chunk 按 `audit_raw_stream_interval_sec=0.5` 合并写入，工具调用、finish_reason 和 usage chunk 仍立即记录，避免长推理产生数十万条同步审计事件。
- TaskState archive 保留完整工具结果，不做 12,000 字符 head/tail 摘要；请求级压缩不覆盖完整 archive。完整文件内容同时保留在 `TaskState.source_notes`，避免模型误判文件边界后反复分页。

脱敏：`audit.redact()` 会把 `Authorization` / `api_key` / `password` / `token` 等敏感键以及 Bearer/sk- / AIza / GitHub token 模式替换为 `[REDACTED]`。

SQLite checkpoint 保存完整 `TaskState`（含 archive、evidence 和 delivery metadata），可能包含任务数据，应按运行产物而非普通日志管理。默认位于系统临时目录，可用 `ASTRAEA_CHECKPOINT_DIR` 指定；不要提交到仓库。checkpoint 保存失败不阻塞主流程，但“已保存”事件只表示 SQLite 写入成功，不表示任务可自动恢复。

### 5.3 诊断入口

- `scripts/diagnose_run.py runs/<run_dir>`：输出轮次、工具分布、缓存命中、截断次数、交付漂移归因；
- `scripts/audit_view.py`：浏览审计日志。

### 5.4 Prompt 治理

项目自有 Prompt 模板、动态工具指南和 runtime notices 统一使用英文。架构测试会检查：模板语言、动态工具集、只读/无工具阶段权限、Bootstrap 数据-only、状态 Schema strict-friendly、Verifier enum 一致性，并把 runtime notices 纳入 prompt surface fixture。任务数据和工具返回不受该语言模板约束。

### 5.5 本地 harness-ui 边界

`harness-ui` 使用复制后的任务世界和宿主 Python 环境，不用硬链接，并过滤沙箱子进程中的凭据类环境变量（包括模型 endpoint 与常见 provider 前缀）。它仍运行在宿主用户权限下，不是安全隔离边界。

`LocalSandboxTransport` 当前保证：

- `read_file` / `write_file` 的虚拟根映射，并拒绝解析后逃逸 sandbox 的符号链接；
- shell 命令字符串中的虚拟根替换；
- Python 脚本源码、stdin/heredoc、导入模块、`python -c` / `python -m` 和通过 `sys.executable` 启动的嵌套子进程统一翻译虚拟路径；
- Exec 默认 cwd 为 `/app`，输出中的宿主路径回显为虚拟路径；
- 命令超时按进程组终止，避免子进程在超时后继续写文件；
- API Key、Token、模型 endpoint 等敏感环境变量不进入沙箱子进程。

它**不保证**：

- 宿主权限级的安全隔离；
- 宿主 Python 包集合等于官方 task 镜像；
- MCP 服务与官方容器一致。

每个 harness-ui run 还会写入 `runs/<run_id>/run.json` 并发出 `run.metadata` 审计事件，记录 Agent/harness commit、Agent 版本、`config/default.toml` SHA-256、Python 版本、模型与关键预算配置；不包含 API Key 或 Base URL。该元数据用于确认每轮实际加载的代码与配置版本。

因此 UI 本地模式只用于流程调试。路径、cwd、依赖和 MCP 的正确性验证必须使用官方 PLE task 容器。

### 5.6 依赖安装边界

`submission.yaml.install` 在 harness serve 镜像构建时以 root 身份运行，可联网安装 Agent 依赖。task 容器运行时没有互联网，只能使用任务镜像预装库或离线 vendor 的包；harness 镜像装库不会自动让 task 容器获得同一依赖。

## 6. 审计不等于行为保证

观测层只能记录和回放，不能纠正模型行为。真正的约束仍然是：阶段机、工具权限、路径/命令/MCP 策略、验证门禁和预算。读审计日志时要记住这一点——它告诉你发生了什么，不自动证明为什么这么做是对的。
