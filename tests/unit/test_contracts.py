"""任务信封与配置契约测试。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from astraea_agent.agent.loop_helpers import MAX_TOOL_CALLS_PER_TURN
from astraea_agent.config import Settings, load_settings
from astraea_agent.ple import parse_task_message


def _payload() -> dict:
    return {
        "type": "task",
        "protocol": 1,
        "session": "session-1",
        "instruction": "完成工程计算",
        "workdir": "/app",
        "limits": {"agent_timeout_sec": 3600, "exec_timeout_sec": 600},
        "mcp_servers": [],
    }


def test_parse_valid_envelope() -> None:
    envelope = parse_task_message(json.dumps(_payload()))
    assert envelope.session == "session-1"
    assert envelope.workdir == "/app"
    assert envelope.limits.max_output_bytes == 100_000


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("protocol", 2),
        ("workdir", "relative/path"),
        ("instruction", ""),
        ("session", ""),
    ],
)
def test_reject_invalid_envelope(field: str, value: object) -> None:
    payload = _payload()
    payload[field] = value
    with pytest.raises(ValueError):
        parse_task_message(json.dumps(payload))


def test_settings_validate_thresholds(tmp_path: Path) -> None:
    invalid_thresholds = tmp_path / "invalid-thresholds.toml"
    invalid_thresholds.write_text(
        "context_soft_ratio = 0.9\ncontext_emergency_ratio = 0.8\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError):
        load_settings(invalid_thresholds)

    invalid_concurrency = tmp_path / "invalid-concurrency.toml"
    invalid_concurrency.write_text("max_inflight_requests = 9\n", encoding="utf-8")
    with pytest.raises(ValueError):
        load_settings(invalid_concurrency)

    invalid_reasoning_cap = tmp_path / "invalid-reasoning-cap.toml"
    invalid_reasoning_cap.write_text("reasoning_char_cap = -1\n", encoding="utf-8")
    with pytest.raises(ValueError, match="reasoning_char_cap"):
        load_settings(invalid_reasoning_cap)

    invalid_skill_review_timeout = tmp_path / "invalid-skill-review-timeout.toml"
    invalid_skill_review_timeout.write_text("skill_review_timeout_sec = 0\n", encoding="utf-8")
    with pytest.raises(ValueError, match="skill_review_timeout_sec"):
        load_settings(invalid_skill_review_timeout)

    invalid_phase_effort = tmp_path / "invalid-phase-effort.toml"
    invalid_phase_effort.write_text("execute_reasoning_effort = \"extreme\"\n", encoding="utf-8")
    with pytest.raises(ValueError, match="execute_reasoning_effort"):
        load_settings(invalid_phase_effort)

    invalid_audit_interval = tmp_path / "invalid-audit-interval.toml"
    invalid_audit_interval.write_text("audit_raw_stream_interval_sec = 0.01\n", encoding="utf-8")
    with pytest.raises(ValueError, match="audit_raw_stream_interval_sec"):
        load_settings(invalid_audit_interval)

    invalid_first_artifact = tmp_path / "invalid-first-artifact.toml"
    invalid_first_artifact.write_text("first_artifact_timeout_sec = 0\n", encoding="utf-8")
    with pytest.raises(ValueError, match="first_artifact_timeout_sec"):
        load_settings(invalid_first_artifact)


def test_default_reasoning_caps() -> None:
    settings = load_settings(Path(__file__).parents[2] / "config" / "default.toml")
    assert settings.reasoning_time_cap_sec == 1800
    assert settings.reasoning_char_cap == 360_000
    assert settings.max_output_tokens == 393_216
    assert settings.max_stream_tool_calls == 10
    assert MAX_TOOL_CALLS_PER_TURN == 10
    assert settings.max_optimize_turns == 3
    assert settings.max_transport_timeouts == 2
    assert settings.planning_phase_timeout_sec == 1800
    assert settings.planning_read_rounds_before_force == 2
    assert settings.execute_baseline_timeout_sec == 1800
    assert settings.baseline_deadline_enabled is False
    assert settings.first_action_timeout_sec == 1200
    assert settings.first_action_recovery_sec == 600
    assert settings.first_artifact_timeout_sec == 1800
    assert settings.checkpoint_enabled is True
    assert settings.idempotency_enabled is True
    assert settings.solver_loop_enabled is True
    assert settings.model_call_timeout_sec == 2700
    assert settings.skill_review_timeout_sec == 180
    assert settings.max_state_payload_chars == 20_000
    assert settings.requirements_reasoning_effort == ""
    assert settings.planning_reasoning_effort == ""
    assert settings.execute_reasoning_effort == ""
    assert settings.verify_reasoning_effort == ""
    assert settings.repair_reasoning_effort == ""
    assert settings.context_soft_ratio == 0.50
    assert settings.context_target_ratio == 0.20
    assert settings.context_summary_enabled is True
    assert settings.context_protect_recent_rounds == 20
    assert settings.context_summary_timeout_sec == 600
    assert settings.context_summary_input_max_chars == 160_000
    assert settings.context_summary_max_chars == 40_000
    assert settings.audit_raw_stream_interval_sec == 0.5


def test_phase_reasoning_effort_resolution() -> None:
    settings = Settings(
        reasoning_effort="max",
        requirements_reasoning_effort="high",
        planning_reasoning_effort="medium",
        execute_reasoning_effort="low",
        verify_reasoning_effort="xhigh",
    )
    assert settings.effort_for_phase("requirements") == "high"
    assert settings.effort_for_phase("plan") == "medium"
    assert settings.effort_for_phase("execute") == "low"
    assert settings.effort_for_phase("verify") == "xhigh"
    assert settings.effort_for_phase("repair") == "max"
