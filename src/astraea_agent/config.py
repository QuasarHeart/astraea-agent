"""Config loading: defaults, TOML, and environment overrides."""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any

REASONING_EFFORT_LEVELS = frozenset({"", "low", "medium", "high", "xhigh", "max"})
PHASE_REASONING_EFFORT_FIELDS = {
    "requirements": "requirements_reasoning_effort",
    "plan": "planning_reasoning_effort",
    "execute": "execute_reasoning_effort",
    "verify": "verify_reasoning_effort",
    "repair": "repair_reasoning_effort",
}


@dataclass(frozen=True, slots=True)
class Settings:
    max_model_calls: int = 400
    max_tool_calls: int = 1200
    max_stream_tool_calls: int = 10
    parallel_tool_calls: bool = True
    max_repair_rounds: int = 2
    max_optimize_turns: int = 3
    max_no_progress_turns: int = 12
    max_consecutive_output_recoveries: int = 3
    max_transport_timeouts: int = 2
    planning_phase_timeout_sec: int = 1800
    planning_read_rounds_before_force: int = 2
    execute_baseline_timeout_sec: int = 1800
    baseline_deadline_enabled: bool = False
    first_action_timeout_sec: int = 1200
    first_action_recovery_sec: int = 600
    first_artifact_timeout_sec: int = 1800
    checkpoint_enabled: bool = True
    idempotency_enabled: bool = True
    solver_loop_enabled: bool = True
    max_state_payload_chars: int = 20_000
    model_call_timeout_sec: int = 2700
    stream_idle_timeout_sec: int = 300
    reasoning_time_cap_sec: int = 1800
    summary_timeout_sec: int = 120
    skill_review_timeout_sec: int = 180
    max_output_tokens: int = 393_216
    reasoning_char_cap: int = 360_000
    context_soft_ratio: float = 0.50
    context_emergency_ratio: float = 0.85
    context_target_ratio: float = 0.20
    context_summary_enabled: bool = True
    context_protect_recent_rounds: int = 20
    context_summary_timeout_sec: int = 600
    context_summary_input_max_chars: int = 160_000
    context_summary_max_chars: int = 40_000
    max_inflight_requests: int = 6
    max_read_concurrency: int = 6
    read_cache_max_entries: int = 64
    read_cache_max_chars: int = 32_000_000
    max_compute_output_chars: int = 20000
    solver_time_limit_sec: int = 120
    max_final_message_chars: int = 131072
    reasoning_effort: str = ""
    requirements_reasoning_effort: str = ""
    planning_reasoning_effort: str = ""
    execute_reasoning_effort: str = ""
    verify_reasoning_effort: str = ""
    repair_reasoning_effort: str = ""
    structured_output_mode: str = "auto"
    max_structured_repairs: int = 2
    verification_enabled: bool = True
    audit_enabled: bool = False
    audit_raw_stream: bool = False
    audit_raw_stream_interval_sec: float = 0.5

    def effort_for_phase(self, phase: str) -> str:
        field = PHASE_REASONING_EFFORT_FIELDS[phase]
        return getattr(self, field) or self.reasoning_effort


def _env_value(name: str, current: Any) -> Any:
    key = "ASTRAEA_AUDIT" if name == "audit_enabled" else f"ASTRAEA_{name.upper()}"
    if key not in os.environ:
        return current
    raw = os.environ[key]
    if isinstance(current, bool):
        return raw.lower() in {"1", "true", "yes", "on"}
    if isinstance(current, int):
        return int(raw)
    if isinstance(current, float):
        return float(raw)
    return raw


def load_settings(path: str | os.PathLike[str] | None = None) -> Settings:
    """Load config; environment variables take highest precedence."""

    config_path = (
        Path(path) if path else Path(os.environ.get("ASTRAEA_CONFIG", "config/default.toml"))
    )
    values: dict[str, Any] = {}
    if config_path.is_file():
        with config_path.open("rb") as handle:
            values = tomllib.load(handle)

    valid_names = {item.name for item in fields(Settings)}
    defaults = Settings()
    merged = {name: values.get(name, getattr(defaults, name)) for name in valid_names}
    merged = {name: _env_value(name, value) for name, value in merged.items()}

    if not 0 < merged["context_soft_ratio"] < merged["context_emergency_ratio"] <= 1:
        raise ValueError("Compaction thresholds must satisfy 0 < soft < emergency <= 1")
    if not 0 < merged["context_target_ratio"] < merged["context_soft_ratio"]:
        raise ValueError("Compaction target must be below the soft threshold")
    if merged["context_protect_recent_rounds"] < 1:
        raise ValueError("context_protect_recent_rounds must be at least 1")
    if merged["context_summary_timeout_sec"] < 1:
        raise ValueError("context_summary_timeout_sec must be positive")
    if merged["context_summary_input_max_chars"] < 1000:
        raise ValueError("context_summary_input_max_chars must be at least 1000")
    if merged["context_summary_max_chars"] < 1000:
        raise ValueError("context_summary_max_chars must be at least 1000")
    if merged["max_inflight_requests"] > 8:
        raise ValueError("PLE in-flight requests must not exceed 8")
    if merged["reasoning_char_cap"] < 0:
        raise ValueError("reasoning_char_cap must be non-negative; use 0 to disable the cap")
    if merged["reasoning_time_cap_sec"] < 0:
        raise ValueError("reasoning_time_cap_sec must be non-negative; use 0 to disable the cap")
    if merged["max_consecutive_output_recoveries"] < 1:
        raise ValueError("max_consecutive_output_recoveries must be at least 1")
    if merged["max_transport_timeouts"] < 1:
        raise ValueError("max_transport_timeouts must be at least 1")
    if merged["max_optimize_turns"] < 0:
        raise ValueError("max_optimize_turns must be non-negative")
    if merged["max_stream_tool_calls"] < 1:
        raise ValueError("max_stream_tool_calls must be positive")
    if merged["planning_phase_timeout_sec"] < 1:
        raise ValueError("planning_phase_timeout_sec must be positive")
    if merged["planning_read_rounds_before_force"] < 1:
        raise ValueError("planning_read_rounds_before_force must be positive")
    if merged["execute_baseline_timeout_sec"] < 1:
        raise ValueError("execute_baseline_timeout_sec must be positive")
    if merged["first_artifact_timeout_sec"] < 1:
        raise ValueError("first_artifact_timeout_sec must be positive")
    if merged["first_action_timeout_sec"] < 1:
        raise ValueError("first_action_timeout_sec must be positive")
    if merged["first_action_recovery_sec"] < 1:
        raise ValueError("first_action_recovery_sec must be positive")
    if merged["max_compute_output_chars"] < 1000:
        raise ValueError("max_compute_output_chars must be at least 1000")
    if merged["solver_time_limit_sec"] < 1:
        raise ValueError("solver_time_limit_sec must be positive")
    if merged["skill_review_timeout_sec"] < 1:
        raise ValueError("skill_review_timeout_sec must be positive")
    if merged["audit_raw_stream_interval_sec"] < 0.1:
        raise ValueError("audit_raw_stream_interval_sec must be at least 0.1")
    if merged["max_state_payload_chars"] < 1:
        raise ValueError("max_state_payload_chars must be positive")
    if merged["read_cache_max_entries"] < 1 or merged["read_cache_max_chars"] < 1:
        raise ValueError("read cache limits must be positive")
    if merged["structured_output_mode"] not in {"auto", "strict", "off"}:
        raise ValueError("structured_output_mode must be auto, strict, or off")
    for name in ("reasoning_effort", *PHASE_REASONING_EFFORT_FIELDS.values()):
        if merged[name] not in REASONING_EFFORT_LEVELS:
            raise ValueError(f"{name} must be empty, low, medium, high, xhigh, or max")
    if not 0 <= merged["max_structured_repairs"] <= 3:
        raise ValueError("max_structured_repairs must be between 0 and 3")
    return Settings(**merged)
