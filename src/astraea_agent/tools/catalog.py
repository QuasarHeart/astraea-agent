"""Default tool catalog."""

from __future__ import annotations

from ..state.task_skills import (
    READ_TASK_SKILL_SCHEMA,
    TASK_SKILL_INDEX_SCHEMA,
    read_task_skill,
    task_skill_index,
)
from .compute import RUN_PYTHON_SCHEMA, run_python
from .mcp_tools import (
    MCP_DESCRIBE_SCHEMA,
    MCP_SEARCH_SCHEMA,
    mcp_describe,
    mcp_search,
)
from .registry import ToolDefinition, ToolRegistry
from .solver import SOLVE_CONSTRAINTS_SCHEMA, solve_constraints
from .survey import SURVEY_SCHEMA, survey_repository
from .vision import VIEW_SCHEMA, view_image
from .workspace import (
    COMMAND_SCHEMA,
    EDIT_SCHEMA,
    READ_SCHEMA,
    SEARCH_SCHEMA,
    STATE_SCHEMA,
    WRITE_SCHEMA,
    edit_file,
    read_file,
    run_command,
    search_workspace,
    update_task_state,
    write_file,
)


def build_registry() -> ToolRegistry:
    registry = ToolRegistry()
    registry.register(
        ToolDefinition(
            "survey_repository",
            "Generate the repository file list, type classification, and version clues",
            SURVEY_SCHEMA,
            survey_repository,
            "read",
        )
    )
    registry.register(
        ToolDefinition(
            "read_file",
            "Read a file with line/page/sheet pagination. Obvious docs extracted. ",
            READ_SCHEMA,
            read_file,
            "read",
        )
    )
    registry.register(
        ToolDefinition(
            "view_image",
            "View an image or PDF page as a multimodal viewport. Crop zoom + grid overlay.",
            VIEW_SCHEMA,
            view_image,
            "read",
        )
    )
    registry.register(
        ToolDefinition(
            "write_file",
            "Write or atomically replace a file in the task container. Large files:"
            "call multiple times: first append=false, then append=true, <= ~20000 chars each"
            "(bounded by the model single-output token limit).",
            WRITE_SCHEMA,
            write_file,
            "write",
        )
    )
    registry.register(
        ToolDefinition(
            "edit_file",
            "Apply precise multi-block text replacements without rewriting the whole file.",
            EDIT_SCHEMA,
            edit_file,
            "write",
        )
    )
    registry.register(
        ToolDefinition(
            "search_workspace",
            "Search text/code in the workspace, incl. PDFs and Office docs.",
            SEARCH_SCHEMA,
            search_workspace,
            "read",
        )
    )
    registry.register(
        ToolDefinition(
            "run_command",
            "Run a shell command with a timeout in the task container",
            COMMAND_SCHEMA,
            run_command,
            "write",
        )
    )
    registry.register(
        ToolDefinition(
            "run_python",
            "Execute Python inside the task container for arithmetic, geometry, "
            "optimization, checking, and artifact generation. End the script with "
            "one compact JSON line. The full script and raw output are audited.",
            RUN_PYTHON_SCHEMA,
            run_python,
            "write",
        )
    )
    registry.register(
        ToolDefinition(
            "solve_constraints",
            "Formalize variables, hard constraints, and an objective, then solve "
            "inside the task container with OR-Tools, SciPy, or a clear unavailable "
            "receipt. Candidates are appended to task state with Pareto IDs.",
            SOLVE_CONSTRAINTS_SCHEMA,
            solve_constraints,
            "write",
        )
    )
    registry.register(
        ToolDefinition(
            "update_task_state",
            "Persist task state with a flat operations array. There are no standalone "
            "add_evidence, add_lesson, set_contract, or upsert_requirement tools; each is "
            "an operation. Required fields vary by op and are listed in the schema; "
            "add_calculation requires formula, value, unit, and dimension. "
            "Example: {\"operations\":[{\"op\":\"add_evidence\","
            "\"source\":\"file.md\",\"summary\":\"decisive receipt\"}]}",
            STATE_SCHEMA,
            update_task_state,
            "state",
        )
    )
    registry.register(
        ToolDefinition(
            "task_skill_index",
            "List skill IDs and short summaries learned from this task's interactions",
            TASK_SKILL_INDEX_SCHEMA,
            task_skill_index,
            "read",
        )
    )
    registry.register(
        ToolDefinition(
            "read_task_skill",
            "Read one skill by ID from the current task only",
            READ_TASK_SKILL_SCHEMA,
            read_task_skill,
            "read",
        )
    )
    registry.register(
        ToolDefinition(
            "mcp_search", "Search the task MCP tool catalog", MCP_SEARCH_SCHEMA, mcp_search, "state"
        )
    )
    registry.register(
        ToolDefinition(
            "mcp_describe",
            "Get the full schema of one or more MCP tools",
            MCP_DESCRIBE_SCHEMA,
            mcp_describe,
            "state",
        )
    )
    return registry
