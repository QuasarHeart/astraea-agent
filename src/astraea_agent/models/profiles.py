"""Per-model capability profiles and request parameter constraints."""

from __future__ import annotations

import os
from dataclasses import dataclass

from ..config import Settings


@dataclass(frozen=True, slots=True)
class ModelProfile:
    max_context_tokens: int = 131_072
    max_output_tokens: int = 32_768
    default_effort: str = ""
    explicit_cache: bool = False
    # Only send reasoning_effort for models whose official docs explicitly support it,
    # Avoid 400s from unknown parameters on Gemma/Llama-style models.
    supports_reasoning_effort: bool = False
    reasoning_passback: bool = False
    supports_vision: bool = True
    max_output_ceiling: int = 65_536
    output_context_ratio: float = 0.25

    @property
    def effective_max_output_tokens(self) -> int:
        """Keep output reserve valid for deliberately small/custom context profiles."""
        context_limit = max(1, int(self.max_context_tokens * self.output_context_ratio))
        return min(max(1, self.max_output_tokens), self.max_output_ceiling, context_limit)


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value > 0 else default


def _resolve_effort(settings: Settings) -> str:
    return settings.reasoning_effort.strip()


def _output_budget(settings: Settings, ceiling: int) -> int:
    configured = _env_int("ASTRAEA_MAX_OUTPUT_TOKENS", settings.max_output_tokens)
    return max(1, min(configured, ceiling))


def profile_for(model_name: str, settings: Settings) -> ModelProfile:
    name = model_name.lower()
    if "claude" in name:
        return ModelProfile(
            max_context_tokens=200_000,
            max_output_tokens=_output_budget(settings, 64_000),
            default_effort=_resolve_effort(settings),
            explicit_cache=True,
            supports_reasoning_effort=True,
            supports_vision=True,
            max_output_ceiling=64_000,
        )
    if "gemini-4-argon" in name:
        return ModelProfile(
            max_context_tokens=1_048_576,
            max_output_tokens=_output_budget(settings, 65_536),
            default_effort=_resolve_effort(settings),
            supports_reasoning_effort=True,
            supports_vision=True,
            max_output_ceiling=65_536,
        )
    if "gemini-4" in name or "gemini-3" in name or "gemini" in name:
        return ModelProfile(
            max_context_tokens=1_048_576,
            max_output_tokens=_output_budget(settings, 65_536),
            default_effort=_resolve_effort(settings),
            supports_reasoning_effort=True,
            supports_vision=True,
            max_output_ceiling=65_536,
        )
    if "gpt-oss" in name:
        return ModelProfile(
            max_context_tokens=131_072,
            max_output_tokens=_output_budget(settings, 32_768),
            default_effort=_resolve_effort(settings),
            supports_reasoning_effort=True,
            supports_vision=False,
            max_output_ceiling=32_768,
        )
    if "deepseek" in name:
        # Server-reported for deepseek-flash (DeepSeek-V4.1-Flash):
        # context_window=1048576, max_output_tokens=393216,
        # effort supported levels low/high/max; the caller supplies the level.
        # Context is opened to the full window; output uses the provider's
        # 393,216-token ceiling so long reasoning is not preempted by our old
        # 65,536-token cap. Cost and latency are bounded by time/task budgets.
        return ModelProfile(
            max_context_tokens=1_048_576,
            max_output_tokens=_output_budget(settings, 393_216),
            default_effort=_resolve_effort(settings),
            supports_reasoning_effort=True,
            reasoning_passback=True,
            supports_vision=True,
            max_output_ceiling=393_216,
            output_context_ratio=0.5,
        )
    if "glm-5" in name or "glm" in name:
        # GLM-5.x on the NVIDIA endpoint exposes a 1M-token window; allow
        # the full context and raise per-turn output to the 65k ceiling.
        return ModelProfile(
            max_context_tokens=1_048_576,
            max_output_tokens=_output_budget(settings, 65_536),
            default_effort=_resolve_effort(settings),
            supports_reasoning_effort=True,
            supports_vision=True,
            max_output_ceiling=65_536,
        )
    if "llama-4" in name or "llama" in name:
        return ModelProfile(
            max_context_tokens=131_072,
            max_output_tokens=_output_budget(settings, 32_768),
            default_effort=_resolve_effort(settings),
            supports_reasoning_effort=False,
            supports_vision=True,
            max_output_ceiling=32_768,
        )
    if "gemma-4" in name or "gemma" in name:
        return ModelProfile(
            max_context_tokens=131_072,
            max_output_tokens=_output_budget(settings, 32_768),
            default_effort=_resolve_effort(settings),
            supports_reasoning_effort=False,
            supports_vision=True,
            max_output_ceiling=32_768,
        )
    if "stepfun" in name or "step-" in name:
        return ModelProfile(
            max_context_tokens=1_048_576,
            max_output_tokens=_output_budget(settings, 65_536),
            default_effort=_resolve_effort(settings),
            supports_reasoning_effort=True,
            reasoning_passback=True,
            supports_vision=True,
            max_output_ceiling=65_536,
        )
    if "openai-compatible" in name or "compatible" in name:
        ctx = _env_int("ASTRAEA_MAX_CONTEXT_TOKENS", 131_072)
        out = _output_budget(settings, 65_536)
        return ModelProfile(
            max_context_tokens=ctx,
            max_output_tokens=out,
            default_effort=_resolve_effort(settings),
            supports_reasoning_effort=True,
            supports_vision=True,
            max_output_ceiling=65_536,
        )
    # Unknown / local model: honor settings but never fall back to tiny windows.
    # Default to the same ceiling as the largest first-party profiles so an
    # unknown hosted model is never needlessly cramped.
    ctx = _env_int("ASTRAEA_MAX_CONTEXT_TOKENS", 1_048_576)
    out = _output_budget(settings, 65_536)
    return ModelProfile(
        max_context_tokens=ctx,
        max_output_tokens=out,
        default_effort=_resolve_effort(settings),
        supports_reasoning_effort=True,
        supports_vision=True,
        max_output_ceiling=65_536,
    )
