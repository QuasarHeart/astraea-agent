"""Task-local prompt construction and bounded context compaction."""

from __future__ import annotations

import copy
import hashlib
import json
import time
from collections.abc import Awaitable, Callable
from importlib.resources import files
from typing import TYPE_CHECKING, Any

from ..config import Settings

if TYPE_CHECKING:
    from ..models import ModelGateway
    from ..models.profiles import ModelProfile
from ..runtime import Budget
from ..state import TaskState
from .summary import ContextSummarizer, extract_anchors, extract_user_messages

try:
    import tiktoken  # type: ignore[import-not-found]
except ImportError:
    tiktoken = None  # type: ignore[assignment]


class ContextBudgetExceeded(RuntimeError):
    """The task's immutable prompt content cannot fit the model input window."""


def load_prompt(name: str) -> str:
    return files("astraea_agent.prompts").joinpath(f"{name}.md").read_text(encoding="utf-8")


def _fold_tool_arguments(args_text: str, limit: int) -> str:
    """Fold oversized write payloads to a path stub, preserving valid JSON."""
    if len(args_text) <= limit:
        return args_text
    try:
        payload = json.loads(args_text)
    except (json.JSONDecodeError, TypeError):
        return json.dumps(
            {
                "_compacted": f"Tool arguments compacted; original {len(args_text)} chars",
                "preview": args_text[: limit // 2],
            },
            ensure_ascii=False,
        )
    if isinstance(payload, dict):
        stub: dict[str, Any] = {}
        for key, value in payload.items():
            if isinstance(value, str) and len(value) > 2000:
                stub[key] = f"<archived {len(value)} chars>"
            else:
                stub[key] = value
        stub["_compacted"] = f"Tool arguments compacted; original {len(args_text)} chars"
        stub["_archived_bytes"] = len(args_text)
        folded = json.dumps(stub, ensure_ascii=False)
        if len(folded) > limit:
            stub = {
                key: value
                for key, value in stub.items()
                if key in {"path", "file_path", "_compacted", "_archived_bytes"}
            }
            folded = json.dumps(stub, ensure_ascii=False)
        return folded
    return json.dumps(
        {
            "_compacted": f"Tool arguments compacted; original {len(args_text)} chars",
            "preview": args_text[: limit // 2],
        },
        ensure_ascii=False,
    )


def _compact_tool_arguments(message: dict[str, Any], limit: int) -> None:
    """Compact overlong historical arguments without breaking JSON validity."""
    for call in message.get("tool_calls") or []:
        function = call.get("function") or {}
        arguments = function.get("arguments")
        if isinstance(arguments, str) and len(arguments) > limit:
            function["arguments"] = _fold_tool_arguments(arguments, limit)


def _estimate_text_tokens(text: str) -> int:
    if not text:
        return 0
    if tiktoken is not None:
        try:
            return len(tiktoken.get_encoding("cl100k_base").encode(text))
        except Exception:
            pass
    non_ascii = sum(1 for char in text if ord(char) > 127)
    ascii_len = len(text) - non_ascii
    # Conservative fallback for mixed-language engineering tasks.
    return max(1, int(ascii_len * 0.30 + non_ascii * 1.0))


def _content_token_estimate(content: Any) -> int:
    if isinstance(content, str):
        return _estimate_text_tokens(content)
    if not isinstance(content, list):
        return _estimate_text_tokens(json.dumps(content, ensure_ascii=False, default=str))

    total = 0
    for part in content:
        if not isinstance(part, dict):
            total += _estimate_text_tokens(str(part))
            continue
        part_type = part.get("type")
        if part_type == "text":
            total += _estimate_text_tokens(str(part.get("text", "")))
        elif part_type in {"image", "image_url", "input_image"}:
            # Image billing depends on provider resizing/tiling. Reserve a
            # conservative fixed allowance instead of tokenizing base64 bytes.
            total += 4096
        elif "audio" in str(part_type):
            # Audio payload cost is provider-specific; reserve an allowance and
            # count any accompanying textual transcription.
            total += 4096
            for key in ("text", "transcript"):
                if part.get(key):
                    total += _estimate_text_tokens(str(part[key]))
        else:
            safe_part = {k: v for k, v in part.items() if k not in {"image_url", "data"}}
            total += _estimate_text_tokens(json.dumps(safe_part, ensure_ascii=False, default=str))
    return total


def estimate_tokens(messages: list[dict[str, Any]]) -> int:
    """Estimate message tokens, including roles, structure and multimodal allowances."""
    total = 0
    for message in messages:
        total += 4  # role/message framing overhead
        total += _estimate_text_tokens(str(message.get("role", "")))
        total += _content_token_estimate(message.get("content"))
        for key in ("name", "tool_call_id", "reasoning_content", "reasoning", "thinking"):
            if message.get(key):
                total += _estimate_text_tokens(str(message[key]))
        tool_calls = message.get("tool_calls") or []
        if tool_calls:
            total += _estimate_text_tokens(json.dumps(tool_calls, ensure_ascii=False, default=str))
    return max(1, total)


def estimate_request_tokens(
    messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None
) -> int:
    """Estimate input usage for both messages and function schemas."""
    schema_tokens = 0
    for tool in tools or []:
        schema_tokens += 8 + _estimate_text_tokens(
            json.dumps(tool, ensure_ascii=False, sort_keys=True, default=str)
        )
    return estimate_tokens(messages) + schema_tokens


# Each ContextBuilder belongs to one AgentRunner/task. Nothing in this module
# stores or retrieves task content globally or across task lifetimes.
REFRESH_EVERY = 10
CHECKPOINT_PREFIX = "[Task-local context checkpoint]"


def _state_snapshot(state: TaskState) -> dict[str, Any]:
    return json.loads(state.prompt_summary())


def _delta_note(state: TaskState, frozen: dict[str, Any]) -> str:
    """Render actual changed task-state sections, including in-place updates/deletes."""
    current = _state_snapshot(state)
    changed = {
        key: value
        for key, value in current.items()
        if frozen.get(key) != value
    }
    removed = [key for key in frozen if key not in current]
    if not changed and not removed:
        return "Task state unchanged since the last full summary."
    payload: dict[str, Any] = {"changed_sections": changed}
    if removed:
        payload["removed_sections"] = removed
    return "Task state changes since the last full summary:\n" + json.dumps(
        payload, ensure_ascii=False, indent=2
    )


def _evict_image_blocks(content: Any) -> Any:
    """Replace historical image payloads with task-local re-read hints."""
    if not isinstance(content, list):
        return content
    parts: list[dict[str, Any]] = []
    for part in content:
        if not isinstance(part, dict):
            parts.append(part)
            continue
        part_type = part.get("type")
        if part_type in {"image_url", "image", "input_image"}:
            image_url = part.get("image_url")
            hint = "[historical image payload compacted"
            if isinstance(image_url, dict) and image_url.get("url"):
                url = str(image_url["url"])
                if not url.startswith("data:"):
                    hint += f"; source={url[:300]}"
            hint += "; re-read from this task's source if needed]"
            parts.append({"type": "text", "text": hint})
        elif part_type == "text":
            text = str(part.get("text", ""))
            if len(text) > 1200 and text.startswith("[Visual attachment"):
                parts.append({"type": "text", "text": text[:400] + " ...[truncated]"})
            else:
                parts.append(part)
        else:
            parts.append(part)
    return parts


def _truncate_text(text: str, limit: int, role: str) -> str:
    if len(text) <= limit:
        return text
    head = max(1, int(limit * 0.75))
    tail = max(0, limit - head)
    label = (
        "[Historical tool results compacted]"
        if role == "tool"
        else "[Historical process compacted]"
    )
    suffix = f"\n...[{len(text) - head - tail} chars omitted]...\n"
    return f"{label}\n{text[:head]}{suffix}{text[-tail:] if tail else ''}"


def _compact_message(
    message: dict[str, Any], arg_limit: int, text_limit: int, *, pressure: bool = False
) -> None:
    if message.get("role") == "tool" and message.get("name") == "read_file":
        if not pressure:
            # File evidence is already retained in TaskState.source_notes. Never
            # truncate the paired read result during ordinary request compaction.
            return
        # Hard-budget pressure keeps the interaction structure but replaces the
        # bulky body with a task-local recovery pointer. The authoritative
        # archive and source notes remain unchanged.
        message["content"] = (
            "[read_file result omitted from this request projection; full evidence "
            "remains in TaskState.source_notes and the task archive]"
        )
        return
    _compact_tool_arguments(message, arg_limit)
    content = message.get("content")
    if isinstance(content, list):
        content = _evict_image_blocks(content)
        message["content"] = content
        for part in content:
            if isinstance(part, dict) and part.get("type") == "text":
                part["text"] = _truncate_text(
                    str(part.get("text", "")), text_limit, message.get("role", "")
                )
    elif isinstance(content, str):
        message["content"] = _truncate_text(content, text_limit, message.get("role", ""))


def _is_visual_attachment(message: dict[str, Any]) -> bool:
    content = message.get("content")
    return isinstance(content, list) and any(
        isinstance(part, dict) and part.get("type") in {"image_url", "image", "input_image"}
        for part in content
    )


def _history_spans(messages: list[dict[str, Any]]) -> list[tuple[int, int, list[dict[str, Any]]]]:
    """Split history into indivisible turns and discard orphan tool messages."""

    spans: list[tuple[int, int, list[dict[str, Any]]]] = []
    index = 0
    while index < len(messages):
        message = messages[index]
        role = message.get("role")
        calls = message.get("tool_calls") or []
        if role == "tool":
            # A tool result without its assistant call is not valid model history.
            index += 1
            continue
        if role == "assistant" and calls:
            expected = {str(call.get("id", "")) for call in calls if call.get("id")}
            outputs: list[dict[str, Any]] = []
            cursor = index + 1
            while cursor < len(messages) and messages[cursor].get("role") == "tool":
                outputs.append(messages[cursor])
                cursor += 1
            received = {str(output.get("tool_call_id", "")) for output in outputs}
            if expected and received == expected and len(outputs) == len(expected):
                group = [message, *outputs]
                while cursor < len(messages) and _is_visual_attachment(messages[cursor]):
                    group.append(messages[cursor])
                    cursor += 1
                spans.append((index, cursor, group))
            else:
                # A truncated/legacy incomplete call group is dropped as a
                # whole; never send an assistant tool call without its result.
                if message.get("content"):
                    spans.append(
                        (
                            index,
                            index + 1,
                            [{"role": "assistant", "content": message["content"]}],
                        )
                    )
            index = cursor
            continue
        spans.append((index, index + 1, [message]))
        index += 1
    return spans


def _history_groups(messages: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Return only the messages of each indivisible history group."""

    return [group for _, _, group in _history_spans(messages)]


def _assistant_round_start(groups: list[list[dict[str, Any]]], protect_rounds: int) -> int:
    """Return the first group index needed to retain the newest assistant-led rounds."""

    round_indexes = [
        index
        for index, group in enumerate(groups)
        if group and group[0].get("role") == "assistant"
    ]
    if len(round_indexes) <= protect_rounds:
        return 0
    return round_indexes[-protect_rounds]


def _flatten(groups: list[list[dict[str, Any]]]) -> list[dict[str, Any]]:
    return [message for group in groups for message in group]


def _quantized_time_note(budget: Budget) -> str:
    remaining = budget.remaining_sec
    if remaining is None:
        return "Time remaining: unlimited"
    bucket = int((remaining + 299) // 300) * 300
    return f"Time remaining: ~{bucket // 60} min"


class ContextBuilder:
    def __init__(
        self,
        settings: Settings,
        profile: ModelProfile,
        summary_gateway: ModelGateway | None = None,
        summary_usage_callback: Callable[[Any], Awaitable[None]] | None = None,
        summary_observer: Any | None = None,
    ) -> None:
        self.settings = settings
        self.profile = profile
        self.policy = load_prompt("policy")
        self._frozen_phase: str | None = None
        self._frozen_summary: dict[str, Any] | None = None
        self._turns_since_refresh = REFRESH_EVERY
        self._usage_scale = 1.0
        self._last_built_estimate: int | None = None
        self._task_state: TaskState | None = None
        summary_observer = summary_observer or getattr(summary_gateway, "observer", None)
        if summary_observer is None and summary_gateway is not None:
            from ..observability import Observer

            summary_observer = Observer()
        self._summarizer = (
            ContextSummarizer(
                settings,
                summary_gateway,
                summary_observer,
                summary_usage_callback,
            )
            if settings.context_summary_enabled and summary_gateway is not None
            else None
        )

    def system_prompt(self, tools: list[dict[str, Any]] | None = None) -> str:
        if not tools:
            return (
                f"{self.policy}\n\nNo tools are available for this request. "
                "Return only the output requested by the phase instruction."
            )
        lines = [self.policy, "", "Available tools for this request:"]
        for tool in tools:
            function = tool.get("function") if isinstance(tool, dict) else None
            if not isinstance(function, dict):
                continue
            name = str(function.get("name", "unknown"))
            description = str(function.get("description", "")).strip()
            lines.append(f"- {name}: {description[:500]}")
        lines.extend(
            [
                "",
                "Use only the listed tools. Their schemas and execution results are authoritative.",
            ]
        )
        return "\n".join(lines)

    def note_usage(self, input_tokens: int) -> None:
        if input_tokens > 0 and self._last_built_estimate:
            observed_scale = input_tokens / self._last_built_estimate
            # Do not let an outlier provider report permanently distort budgets.
            self._usage_scale = max(0.75, min(2.5, observed_scale))
        self._last_built_estimate = None

    def _anchored_tokens(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None
    ) -> int:
        estimated = estimate_request_tokens(messages, tools)
        return max(1, int(estimated * self._usage_scale))

    def _reset_task(self, state: TaskState) -> None:
        if self._task_state is state:
            return
        # A builder normally belongs to one runner. Reset defensively if it
        # is ever reused, so frozen summaries/usage calibration cannot cross tasks.
        self._task_state = state
        self._frozen_phase = None
        self._frozen_summary = None
        self._turns_since_refresh = REFRESH_EVERY
        self._usage_scale = 1.0
        self._last_built_estimate = None

    def _assemble(
        self,
        state: TaskState,
        budget: Budget,
        phase_instruction: str,
        tools: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        self._reset_task(state)
        self._turns_since_refresh += 1
        needs_refresh = (
            self._frozen_summary is None
            or phase_instruction != self._frozen_phase
            or self._turns_since_refresh >= REFRESH_EVERY
        )
        if needs_refresh:
            self._frozen_phase = phase_instruction
            self._frozen_summary = _state_snapshot(state)
            self._turns_since_refresh = 0
            state_block = "Task state:\n" + json.dumps(
                self._frozen_summary, ensure_ascii=False, indent=2
            )
        else:
            assert self._frozen_summary is not None
            state_block = _delta_note(state, self._frozen_summary)
        reminder = "\n\n".join(
            [
                f"Current phase instruction:\n{phase_instruction}",
                state_block,
                _quantized_time_note(budget),
            ]
        )
        return [
            {"role": "system", "content": self.system_prompt(tools)},
            *copy.deepcopy(state.archive),
            {"role": "user", "content": reminder},
        ]

    def build(
        self,
        state: TaskState,
        budget: Budget,
        phase_instruction: str,
        tools: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        messages = self._assemble(state, budget, phase_instruction, tools)
        result = self.compact(state, messages, tools=tools, persist_task_archive=False)
        self._last_built_estimate = estimate_request_tokens(result, tools)
        return result

    async def build_async(
        self,
        state: TaskState,
        budget: Budget,
        phase_instruction: str,
        tools: list[dict[str, Any]] | None = None,
        cancel_event: Any | None = None,
    ) -> list[dict[str, Any]]:
        """Assemble a request after ensuring the model handoff covers older history."""

        messages = self._assemble(state, budget, phase_instruction, tools)
        await self.prepare(state, budget, messages, tools=tools, cancel_event=cancel_event)
        result = self.compact(state, messages, tools=tools, persist_task_archive=False)
        self._last_built_estimate = estimate_request_tokens(result, tools)
        return result

    def _limits(self) -> tuple[int, int, int]:
        context = max(1, self.profile.max_context_tokens)
        output_reserve = min(
            max(0, self.profile.max_output_tokens), max(1, context // 4), context - 1
        )
        # The emergency ratio is a compaction trigger, not the provider's hard
        # window. The true request ceiling is context minus reserved output.
        hard_input = max(1, context - output_reserve)
        soft = max(1, min(hard_input, int(context * self.settings.context_soft_ratio)))
        target = max(1, min(soft, int(context * self.settings.context_target_ratio)))
        return soft, target, hard_input

    @staticmethod
    def _summary_body_start(state: TaskState) -> int:
        if state.archive and state.archive[0].get("role") == "user":
            return 1
        return 0

    def _summary_boundary(self, state: TaskState) -> int:
        """Archive index covered by the handoff while protecting recent rounds."""

        body_start = self._summary_body_start(state)
        spans = _history_spans(state.archive[body_start:])
        rounds = [span for span in spans if span[2] and span[2][0].get("role") == "assistant"]
        if len(rounds) <= self.settings.context_protect_recent_rounds:
            return body_start
        return body_start + rounds[-self.settings.context_protect_recent_rounds][0]

    @staticmethod
    def _summary_fingerprint(messages: list[dict[str, Any]]) -> str:
        raw = json.dumps(messages, ensure_ascii=False, sort_keys=True, default=str)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    @staticmethod
    def _reset_summary(state: TaskState) -> None:
        state.context_summary = ""
        state.context_summary_anchors = ""
        state.context_summary_user_messages = ""
        state.context_summary_covered_messages = 0
        state.context_summary_fingerprint = ""
        state.context_summary_generation = 0
        state.context_summary_updated_at = None
        state.context_summary_retry_after = 0.0
        state.context_summary_failures = 0

    async def prepare(
        self,
        state: TaskState,
        budget: Budget,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        cancel_event: Any | None = None,
    ) -> None:
        """Ensure one cached model handoff covers history older than the protected rounds."""

        if self._summarizer is None:
            return
        soft_limit, _, _ = self._limits()
        if self._anchored_tokens(messages, tools) <= soft_limit:
            return
        body_start = self._summary_body_start(state)
        boundary = self._summary_boundary(state)
        if boundary <= body_start:
            return
        covered = state.archive[body_start:boundary]
        fingerprint = self._summary_fingerprint(covered)
        previous_boundary = state.context_summary_covered_messages
        previous_fingerprint = (
            self._summary_fingerprint(state.archive[body_start:previous_boundary])
            if previous_boundary > body_start
            else ""
        )
        if previous_boundary > boundary or (
            state.context_summary_fingerprint
            and state.context_summary_fingerprint != previous_fingerprint
        ):
            self._reset_summary(state)
            previous_boundary = 0
        if (
            state.context_summary
            and previous_boundary == boundary
            and state.context_summary_fingerprint == fingerprint
        ):
            return
        now = time.time()
        if state.context_summary_retry_after > now:
            self._summarizer.observer.audit_event(
                "context.summary_cooldown",
                retry_after=state.context_summary_retry_after,
            )
            return
        new_messages = state.archive[max(body_start, previous_boundary) : boundary]
        outcome = await self._summarizer.summarize(
            state,
            state.context_summary,
            new_messages,
            covered,
            budget,
            cancel_event=cancel_event,
        )
        if not outcome.ok:
            state.context_summary_failures += 1
            ladder = (60, 300, 900)
            delay = ladder[min(state.context_summary_failures, len(ladder)) - 1]
            state.context_summary_retry_after = time.time() + delay
            self._summarizer.observer.audit_event(
                "context.summary_failed",
                reason=outcome.reason,
                failures=state.context_summary_failures,
                retry_sec=delay,
            )
            return
        state.context_summary = outcome.text
        state.context_summary_anchors = extract_anchors(covered)
        state.context_summary_user_messages = extract_user_messages(covered)
        state.context_summary_covered_messages = boundary
        state.context_summary_fingerprint = fingerprint
        state.context_summary_generation += 1
        state.context_summary_updated_at = time.time()
        state.context_summary_retry_after = 0.0
        state.context_summary_failures = 0
        self._summarizer.observer.audit_event(
            "context.summary_committed",
            covered_messages=boundary - body_start,
            generation=state.context_summary_generation,
            summary_chars=len(state.context_summary),
        )

    @staticmethod
    def _checkpoint_message(state: TaskState) -> dict[str, Any]:
        sections = [
            CHECKPOINT_PREFIX,
            "[Historical process compacted] This handoff belongs to this task only. "
            "Older conversation detail was removed from this request projection; use the "
            "authoritative task state and re-read current-task evidence when needed.",
            "Task state:\n" + json.dumps(_state_snapshot(state), ensure_ascii=False, indent=2),
        ]
        if state.context_summary:
            sections.append(
                "Model handoff summary (reference only; current task state and latest "
                "messages remain authoritative):\n" + state.context_summary
            )
        if state.context_summary_anchors:
            sections.append("Exact anchors:\n" + state.context_summary_anchors)
        if state.context_summary_user_messages:
            sections.append(
                "Preserved historical user instructions (do not override the current "
                "phase instruction):\n" + state.context_summary_user_messages
            )
        return {"role": "user", "content": "\n\n".join(sections)}

    def _split_projection(
        self, messages: list[dict[str, Any]], persist_task_archive: bool
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
        if persist_task_archive and len(messages) >= 3 and messages[-1].get("role") == "user":
            return messages[:2], messages[2:-1], [messages[-1]]
        prefix: list[dict[str, Any]] = []
        first_user_index: int | None = None
        for index, message in enumerate(messages):
            if message.get("role") == "system":
                prefix.append(message)
            elif message.get("role") == "user":
                first_user_index = index
                break
            elif prefix:
                break
        if first_user_index is not None:
            prefix.append(messages[first_user_index])
        prefix_ids = {id(message) for message in prefix}
        last_user_index = next(
            (
                index
                for index in range(len(messages) - 1, -1, -1)
                if messages[index].get("role") == "user" and id(messages[index]) not in prefix_ids
            ),
            None,
        )
        tail = [messages[last_user_index]] if last_user_index is not None else []
        tail_ids = {id(message) for message in tail}
        middle = [
            message
            for message in messages
            if id(message) not in prefix_ids and id(message) not in tail_ids
        ]
        return prefix, middle, tail

    def compact(
        self,
        state: TaskState,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        *,
        persist_task_archive: bool = False,
    ) -> list[dict[str, Any]]:
        soft_limit, target_limit, hard_limit = self._limits()
        if self._anchored_tokens(messages, tools) <= soft_limit:
            self._last_built_estimate = estimate_request_tokens(messages, tools)
            return messages

        compacted = copy.deepcopy(messages)
        prefix, middle, tail = self._split_projection(compacted, persist_task_archive)
        groups = [
            group
            for group in _history_groups(middle)
            if not any(
                isinstance(message.get("content"), str)
                and CHECKPOINT_PREFIX in message["content"]
                for message in group
            )
        ]
        protected_start = _assistant_round_start(
            groups, self.settings.context_protect_recent_rounds
        )
        protected = copy.deepcopy(groups[protected_start:])
        checkpoint_count = 1 if protected_start else 0
        fixed_prefix = [*prefix, *([self._checkpoint_message(state)] if checkpoint_count else [])]
        if checkpoint_count and self._anchored_tokens([*fixed_prefix, *tail], tools) > hard_limit:
            raise ContextBudgetExceeded(
                "Immutable task prompt, task handoff, tool schemas, and output reserve "
                "exceed this model's context window; refusing to send an oversized request."
            )

        selected: list[list[dict[str, Any]]] = []
        for original_group in reversed(protected):
            accepted: list[dict[str, Any]] | None = None
            for arg_limit, text_limit in ((1800, 1800), (600, 600), (200, 240), (80, 96)):
                trial_group = copy.deepcopy(original_group)
                for message in trial_group:
                    _compact_message(message, arg_limit, text_limit)
                trial = [*fixed_prefix, *_flatten([*selected, trial_group]), *tail]
                if self._anchored_tokens(trial, tools) <= target_limit:
                    accepted = trial_group
                    break
            if accepted is None:
                # The protected round keeps its complete structure. Older protected
                # rounds receive the strongest bounded projection rather than being
                # silently dropped from the request.
                accepted = copy.deepcopy(original_group)
                for message in accepted:
                    _compact_message(message, 80, 96)
            selected.insert(0, accepted)

        result = [*fixed_prefix, *_flatten(selected), *tail]
        if self._anchored_tokens(result, tools) > hard_limit:
            pressure = copy.deepcopy(selected)
            for group in pressure:
                for message in group:
                    _compact_message(message, 80, 96, pressure=True)
            # Hermes-style hard pressure: first demote bulky bodies inside the
            # protected rounds, then surrender only the oldest complete rounds
            # when their structure alone cannot fit the provider input budget.
            while pressure and self._anchored_tokens(
                [*fixed_prefix, *_flatten(pressure), *tail], tools
            ) > hard_limit:
                pressure.pop(0)
            result = [*fixed_prefix, *_flatten(pressure), *tail]
        if self._anchored_tokens(result, tools) > hard_limit:
            raise ContextBudgetExceeded(
                "Task-local context remains above the hard input budget after preserving "
                "the protected interaction rounds; refusing to send an oversized request."
            )

        state.context_generation += 1
        self._last_built_estimate = estimate_request_tokens(result, tools)
        if persist_task_archive:
            self.persist_projection(state, result)
        return result

    @staticmethod
    def persist_projection(state: TaskState, messages: list[dict[str, Any]]) -> None:
        """Persist a validated request projection to this task's archive only."""
        if len(messages) <= 1:
            return
        # The system policy is static and added at request time; keep only this
        # task's conversation projection in its state archive.
        state.archive = copy.deepcopy(messages[1:-1])
