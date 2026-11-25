"""Per-model capability profiles and request parameter constraints."""

from __future__ import annotations

from dataclasses import dataclass

from ..config import Settings


@dataclass(frozen=True, slots=True)
class ModelProfile:
    max_context_tokens: int = 65_536
    max_output_tokens: int = 8_192
    default_effort: str = "medium"
    explicit_cache: bool = False
    # Only send reasoning_effort for models whose official docs explicitly support it,
    # Avoid 400s from unknown parameters on Gemma/Llama-style models.
    supports_reasoning_effort: bool = False

    @property
    def effective_max_output_tokens(self) -> int:
        """Keep output reserve valid for deliberately small/custom context profiles."""
        return min(max(1, self.max_output_tokens), max(1, self.max_context_tokens // 4))


def profile_for(model_name: str, settings: Settings) -> ModelProfile:
    name = model_name.lower()
    if "claude" in name:
        return ModelProfile(
            max_context_tokens=200_000,
            max_output_tokens=32_000,
            default_effort="max",
            explicit_cache=True,
            supports_reasoning_effort=True,
        )
    if "gemini-4-argon" in name:
        return ModelProfile(
            max_context_tokens=1_048_576,
            max_output_tokens=65_536,
            default_effort="high",
            supports_reasoning_effort=True,
        )
    if "gemini" in name:
        return ModelProfile(
            max_output_tokens=32_768,
            default_effort="high",
            supports_reasoning_effort=True,
        )
    if any(marker in name for marker in ("gpt-oss", "glm", "deepseek", "gpt-6")):
        return ModelProfile(
            max_output_tokens=32_768,
            default_effort="high",
            supports_reasoning_effort=True,
        )
    return ModelProfile(
        max_output_tokens=settings.max_output_tokens,
        default_effort=settings.reasoning_effort,
    )
