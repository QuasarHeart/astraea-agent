"""Config loading: defaults, TOML, and environment overrides."""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any


@dataclass(frozen=True, slots=True)
class Settings:
    max_model_calls: int = 400
    max_tool_calls: int = 1200
    max_repair_rounds: int = 2
    max_no_progress_turns: int = 12
    model_call_timeout_sec: int = 900
    stream_idle_timeout_sec: int = 300
    summary_timeout_sec: int = 120
    max_output_tokens: int = 32768
    reasoning_char_cap: int = 300_000
    context_soft_ratio: float = 0.78
    context_emergency_ratio: float = 0.85
    context_target_ratio: float = 0.45
    max_inflight_requests: int = 6
    max_read_concurrency: int = 6
    max_tool_output_chars: int = 131_072
    max_final_message_chars: int = 131072
    reasoning_effort: str = "high"
    verification_enabled: bool = True
    audit_enabled: bool = False
    audit_raw_stream: bool = False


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
    if merged["max_inflight_requests"] > 8:
        raise ValueError("PLE in-flight requests must not exceed 8")
    if merged["reasoning_char_cap"] < 0:
        raise ValueError("reasoning_char_cap must be non-negative; use 0 to disable the cap")
    return Settings(**merged)
