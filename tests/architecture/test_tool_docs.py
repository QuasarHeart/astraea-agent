"""Tool documentation examples must stay valid against the model-facing schema."""
from __future__ import annotations

import json
import re
from pathlib import Path

from astraea_agent.structured import validate_structured
from astraea_agent.tools.workspace import STATE_SCHEMA, _state_update_from_operations

DOC = Path(__file__).resolve().parents[2] / "docs" / "tool-system.md"


def test_tool_document_state_examples_are_valid() -> None:
    text = DOC.read_text(encoding="utf-8")
    examples = []
    for block in re.findall(r"```json\s*(.*?)```", text, re.DOTALL):
        value = json.loads(block)
        if isinstance(value, dict) and "operations" in value:
            examples.append(value)
    assert len(examples) >= 4
    for example in examples:
        validate_structured(example, STATE_SCHEMA)
        assert _state_update_from_operations(example)
    assert "不是工具名" in text
