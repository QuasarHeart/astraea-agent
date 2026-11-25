"""Prompt-surface snapshot test (Hermes-style).

Renders the production prompt surface (system policy + every phase prompt +
all tool schemas) deterministically and compares it against the committed
fixture. Any change to prompts or tool descriptions/schemas fails this test
until the fixture is regenerated and reviewed, so prompt changes are visible
in the diff like code changes.

Regenerate with: python tests/architecture/test_prompt_surface.py --render
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from astraea_agent.context import load_prompt
from astraea_agent.tools.catalog import build_registry

FIXTURE = Path(__file__).parent.parent / "fixtures" / "prompt_surface.txt"
PROMPT_NAMES = ["policy", "survey", "contract", "planning", "execution", "verification", "finalize"]


def render_surface() -> str:
    parts: list[str] = []
    for name in PROMPT_NAMES:
        parts.append(f"===== prompt:{name} =====\n{load_prompt(name).strip()}")
    schemas = sorted(build_registry().schemas(), key=lambda s: s["function"]["name"])
    parts.append(
        "===== tools =====\n" + json.dumps(schemas, ensure_ascii=False, indent=2, sort_keys=True)
    )
    return "\n\n".join(parts) + "\n"


def test_prompt_surface_matches_fixture() -> None:
    expected = FIXTURE.read_text(encoding="utf-8")
    actual = render_surface()
    assert actual == expected, (
        "Prompt surface drifted. Review the diff, then regenerate with:\n"
        "python tests/architecture/test_prompt_surface.py --render"
    )


if __name__ == "__main__":
    if "--render" in sys.argv:
        FIXTURE.parent.mkdir(parents=True, exist_ok=True)
        FIXTURE.write_text(render_surface(), encoding="utf-8")
        print(f"wrote {FIXTURE}")
