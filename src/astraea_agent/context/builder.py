"""Task-local prompt construction and bounded context compaction."""

from __future__ import annotations

import copy
import json
from importlib.resources import files
from typing import TYPE_CHECKING, Any

from ..config import Settings

if TYPE_CHECKING:
    from ..models.profiles import ModelProfile
from ..runtime import Budget
from ..state import TaskState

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


def _compact_message(message: dict[str, Any], arg_limit: int, text_limit: int) -> None:
    if message.get("role") == "tool" and message.get("name") == "read_file":
        # File evidence is already retained in TaskState.source_notes. Never
        # truncate the paired read result itself.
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


def _history_groups(messages: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Split history into indivisible turns and discard orphan tool messages."""
    groups: list[list[dict[str, Any]]] = []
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
                groups.append(group)
            else:
                # A truncated/legacy incomplete call group is dropped as a
                # whole; never send an assistant tool call without its result.
                if message.get("content"):
                    groups.append([{"role": "assistant", "content": message["content"]}])
            index = cursor
            continue
        groups.append([message])
        index += 1
    return groups


def _flatten(groups: list[list[dict[str, Any]]]) -> list[dict[str, Any]]:
    return [message for group in groups for message in group]


def _quantized_time_note(budget: Budget) -> str:
    remaining = budget.remaining_sec
    if remaining is None:
        return "Time remaining: unlimited"
    bucket = int((remaining + 299) // 300) * 300
    return f"Time remaining: ~{bucket // 60} min"


class ContextBuilder:
    def __init__(self, settings: Settings, profile: ModelProfile) -> None:
        self.settings = settings
        self.profile = profile
        self.policy = load_prompt("policy")
        self._frozen_phase: str | None = None
        self._frozen_summary: dict[str, Any] | None = None
        self._turns_since_refresh = REFRESH_EVERY
        self._usage_scale = 1.0
        self._last_built_estimate: int | None = None
        self._task_state: TaskState | None = None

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

    def build(
        self,
        state: TaskState,
        budget: Budget,
        phase_instruction: str,
        tools: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        if self._task_state is not state:
            # A builder normally belongs to one runner. Reset defensively if it
            # is ever reused, so frozen summaries/usage calibration cannot cross tasks.
            self._task_state = state
            self._frozen_phase = None
            self._frozen_summary = None
            self._turns_since_refresh = REFRESH_EVERY
            self._usage_scale = 1.0
            self._last_built_estimate = None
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
        messages = [
            {"role": "system", "content": self.system_prompt(tools)},
            *copy.deepcopy(state.archive),
            {"role": "user", "content": reminder},
        ]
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

    def compact(
        self,
        state: TaskState,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        *,
        persist_task_archive: bool = False,
    ) -> list[dict[str, Any]]:
        soft_limit, target_limit, hard_limit = self._limits()
        anchored_tokens = self._anchored_tokens(messages, tools)
        if anchored_tokens <= soft_limit:
            self._last_built_estimate = estimate_request_tokens(messages, tools)
            return messages

        compacted = copy.deepcopy(messages)
        prefix: list[dict[str, Any]]
        if (
            persist_task_archive
            and len(compacted) >= 3
            and compacted[-1].get("role") == "user"
        ):
            prefix = compacted[:2]  # system + this task's original brief
            tail = [compacted[-1]]  # volatile phase/state reminder
            middle = compacted[2:-1]
        else:
            # Keep system policy and the first user brief immutable, but do not
            # accidentally pin a large assistant response/tool call as a brief.
            prefix = []
            first_user_index: int | None = None
            for index, message in enumerate(compacted):
                if message.get("role") == "system":
                    prefix.append(message)
                elif message.get("role") == "user":
                    first_user_index = index
                    break
                elif prefix:
                    break
            if first_user_index is not None:
                prefix.append(compacted[first_user_index])
            prefix_indices = {id(message) for message in prefix}
            last_user_index = next(
                (
                    index
                    for index in range(len(compacted) - 1, -1, -1)
                    if compacted[index].get("role") == "user"
                    and id(compacted[index]) not in prefix_indices
                ),
                None,
            )
            tail = [compacted[last_user_index]] if last_user_index is not None else []
            tail_ids = {id(message) for message in tail}
            middle = [
                message
                for message in compacted
                if id(message) not in prefix_indices and id(message) not in tail_ids
            ]

        groups = _history_groups(middle)
        # Low-risk pass over older observations. Keep the newest three groups
        # intact until a structured task-local checkpoint is required.
        compacted_groups = copy.deepcopy(groups)
        for group in compacted_groups[:-3]:
            for message in group:
                _compact_message(message, 1800, 1800)
        candidate = [*prefix, *_flatten(compacted_groups), *tail]
        if self._anchored_tokens(candidate, tools) <= target_limit:
            result = candidate
        else:
            # No cross-task memory: this checkpoint is rendered only from this
            # TaskState and replaces only this task's older conversation turns.
            checkpoint = {
                "role": "user",
                "content": (
                    f"{CHECKPOINT_PREFIX}\n"
                    "[Historical process compacted] This snapshot belongs to this task only. "
                    "Earlier details were compacted; use task-local state and source references "
                    "below, and re-read current-task evidence when needed.\n\n"
                    "Task state:\n"
                    + json.dumps(_state_snapshot(state), ensure_ascii=False, indent=2)
                ),
            }
            selected: list[list[dict[str, Any]]] = []
            # Replace prior checkpoints instead of recursively embedding them.
            source_groups = [
                group
                for group in compacted_groups
                if not any(
                    isinstance(message.get("content"), str)
                    and CHECKPOINT_PREFIX in message["content"]
                    for message in group
                )
            ]
            base = [*prefix, checkpoint, *tail]
            if self._anchored_tokens(base, tools) > hard_limit:
                raise ContextBudgetExceeded(
                    "Immutable task prompt, task-local state, tool schemas, and output reserve "
                    "exceed this model's context window; refusing to send an oversized request."
                )
            # Carry over the most recent complete interaction groups first.
            for original_group in reversed(source_groups):
                group = copy.deepcopy(original_group)
                accepted: list[dict[str, Any]] | None = None
                for arg_limit, text_limit in ((1800, 1800), (600, 600), (200, 240), (80, 96)):
                    trial_group = copy.deepcopy(group)
                    for message in trial_group:
                        _compact_message(message, arg_limit, text_limit)
                    trial = [*prefix, checkpoint, *_flatten([*selected, trial_group]), *tail]
                    if self._anchored_tokens(trial, tools) <= target_limit:
                        accepted = trial_group
                        break
                if accepted is None:
                    # Older groups have lower priority; if the newest complete
                    # group cannot fit, the structured checkpoint remains.
                    if selected:
                        break
                    continue
                selected.insert(0, accepted)
            result = [*prefix, checkpoint, *_flatten(selected), *tail]

        result_tokens = self._anchored_tokens(result, tools)
        # Hard safety pass: remove oldest complete groups until the input fits.
        if result_tokens > hard_limit:
            checkpoint_messages = [
                message
                for message in result
                if str(message.get("content", "")).startswith(CHECKPOINT_PREFIX)
            ]
            if checkpoint_messages:
                fixed_prefix = [*prefix, *checkpoint_messages]
                retained_groups = _history_groups(
                    [
                        message
                        for message in result
                        if message not in prefix
                        and message not in tail
                        and message not in checkpoint_messages
                    ]
                )
                while retained_groups and self._anchored_tokens(
                    [*fixed_prefix, *_flatten(retained_groups), *tail], tools
                ) > hard_limit:
                    retained_groups.pop(0)
                result = [*fixed_prefix, *_flatten(retained_groups), *tail]
                result_tokens = self._anchored_tokens(result, tools)
            if result_tokens > hard_limit:
                raise ContextBudgetExceeded(
                    "Task-local context remains above the hard input budget after compaction; "
                    "refusing to send an oversized request."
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
