"""Prompt-surface snapshot test (Hermes-style).

Renders registered prompt assets and tool schemas deterministically and compares
them against the committed fixture. This is a source snapshot, not a claim that
every prompt is injected in every request. Runtime phase composition is covered
by agent tests.

Regenerate with: python tests/architecture/test_prompt_surface.py --render
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

from astraea_agent.agent.loop import (
    _BASELINE_ACTION_NOTICE,
    _BASELINE_CREATED_NOTICE,
    _EARLY_BASELINE_NOTICE,
    _LENGTH_NOTICE,
    _REASONING_NOTICE,
    _TOOL_CALL_LIMIT_NOTICE,
    _TRANSPORT_TIMEOUT_NOTICE,
)
from astraea_agent.agent.planning import _PLANNING_TIMEOUT_NOTICE
from astraea_agent.agent.planning import (
    _TOOL_CALL_LIMIT_NOTICE as _PLANNING_TOOL_CALL_LIMIT_NOTICE,
)
from astraea_agent.config import Settings
from astraea_agent.context import ContextBuilder, load_prompt
from astraea_agent.models import ModelProfile
from astraea_agent.runtime import WorkspaceSnapshot
from astraea_agent.structured import VERIFIER_SCHEMA, strictify_tool_schema
from astraea_agent.tools.catalog import build_registry
from astraea_agent.tools.workspace import STATE_SCHEMA

FIXTURE = Path(__file__).parent.parent / "fixtures" / "prompt_surface.txt"
PROMPT_NAMES = [
    "policy",
    "contract",
    "planning",
    "execution",
    "verification",
    "repair",
    "skill_review",
    "context_summary",
]


RUNTIME_NOTICES = {
    "length": _LENGTH_NOTICE,
    "reasoning": _REASONING_NOTICE,
    "transport_timeout": _TRANSPORT_TIMEOUT_NOTICE,
    "tool_call_limit": _TOOL_CALL_LIMIT_NOTICE,
    "planning_tool_call_limit": _PLANNING_TOOL_CALL_LIMIT_NOTICE,
    "planning_timeout": _PLANNING_TIMEOUT_NOTICE,
    "early_baseline": _EARLY_BASELINE_NOTICE,
    "baseline_action": _BASELINE_ACTION_NOTICE,
    "baseline_created": _BASELINE_CREATED_NOTICE,
}


def render_surface() -> str:
    parts: list[str] = []
    for name in PROMPT_NAMES:
        parts.append(f"===== prompt:{name} =====\n{load_prompt(name).strip()}")
    schemas = sorted(build_registry().schemas(), key=lambda s: s["function"]["name"])
    parts.append(
        "===== tools =====\n" + json.dumps(schemas, ensure_ascii=False, indent=2, sort_keys=True)
    )
    parts.append(
        "===== runtime_notices =====\n"
        + json.dumps(RUNTIME_NOTICES, ensure_ascii=False, indent=2, sort_keys=True)
    )
    return "\n\n".join(parts) + "\n"


def test_prompt_surface_matches_fixture() -> None:
    expected = FIXTURE.read_text(encoding="utf-8")
    actual = render_surface()
    assert actual == expected, (
        "Prompt surface drifted. Review the diff, then regenerate with:\n"
        "python tests/architecture/test_prompt_surface.py --render"
    )


def test_prompt_templates_and_runtime_notices_are_english() -> None:
    for name in PROMPT_NAMES:
        assert not re.search(r"[\u3400-\u4dbf\u4e00-\u9fff]", load_prompt(name)), name
    for name, notice in RUNTIME_NOTICES.items():
        assert not re.search(r"[\u3400-\u4dbf\u4e00-\u9fff]", notice), name


def test_execution_prompt_defers_optimization_until_runnable_baseline() -> None:
    prompt = load_prompt("execution")
    assert "smallest runnable artifact or generator skeleton" in prompt
    assert "Do not enumerate alternatives unless a hard constraint fails" in prompt
    assert "Do not try to solve or optimize the whole task before the first tool call" in (
        _BASELINE_ACTION_NOTICE
    )


def test_dynamic_tool_guide_matches_actual_tool_set() -> None:
    builder = ContextBuilder(Settings(), ModelProfile())
    tools = build_registry().schemas()
    prompt = builder.system_prompt(tools)
    for tool in tools:
        assert tool["function"]["name"] in prompt

    read_only_names = {"read_file", "search_workspace", "view_image"}
    read_only_tools = [tool for tool in tools if tool["function"]["name"] in read_only_names]
    read_only_prompt = builder.system_prompt(read_only_tools)
    assert "write_file" not in read_only_prompt
    assert "run_command" not in read_only_prompt
    assert "update_task_state" not in read_only_prompt

    no_tools_prompt = builder.system_prompt([])
    assert "No tools are available" in no_tools_prompt
    assert "update_task_state" not in no_tools_prompt


def test_workspace_map_is_data_only() -> None:
    snapshot = WorkspaceSnapshot(workdir="/app", real_workdir="/app")
    rendered = snapshot.render_workspace_map()
    for tool_name in ("read_file", "edit_file", "run_command", "write_file"):
        assert tool_name not in rendered


def test_state_schema_uses_flat_operations() -> None:
    assert strictify_tool_schema(STATE_SCHEMA) is None
    assert set(STATE_SCHEMA["properties"]) == {"operations"}
    operations = STATE_SCHEMA["properties"]["operations"]
    assert operations["maxItems"] == 8
    assert "oneOf" not in operations["items"]


def test_verifier_prompt_and_schema_share_verdict_enum() -> None:
    prompt = load_prompt("verification")
    verdicts = VERIFIER_SCHEMA["properties"]["verdict"]["enum"]
    for verdict in verdicts:
        assert verdict in prompt


if __name__ == "__main__":
    if "--render" in sys.argv:
        FIXTURE.parent.mkdir(parents=True, exist_ok=True)
        FIXTURE.write_text(render_surface(), encoding="utf-8")
        print(f"wrote {FIXTURE}")
