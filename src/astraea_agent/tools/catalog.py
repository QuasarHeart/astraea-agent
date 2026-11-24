"""默认工具目录。"""

from __future__ import annotations

from .mcp_tools import (
    MCP_CALL_SCHEMA,
    MCP_DESCRIBE_SCHEMA,
    MCP_SEARCH_SCHEMA,
    mcp_call,
    mcp_describe,
    mcp_search,
)
from .playbook import RECORD_LESSON_SCHEMA, record_lesson
from .registry import ToolDefinition, ToolRegistry
from .survey import SURVEY_SCHEMA, survey_repository
from .workspace import (
    COMMAND_SCHEMA,
    INSPECT_SCHEMA,
    READ_SCHEMA,
    STATE_SCHEMA,
    WRITE_SCHEMA,
    inspect_workspace,
    read_file,
    run_command,
    update_task_state,
    write_file,
)


def build_registry() -> ToolRegistry:
    registry = ToolRegistry()
    registry.register(
        ToolDefinition(
            "survey_repository",
            "生成仓库文件清单、类型分类和版本线索",
            SURVEY_SCHEMA,
            survey_repository,
            "read",
        )
    )
    registry.register(
        ToolDefinition(
            "inspect_workspace",
            "列出工作区目录、文件类型和大小",
            INSPECT_SCHEMA,
            inspect_workspace,
            "read",
        )
    )
    registry.register(
        ToolDefinition(
            "read_file",
            "读取任务容器中的文本文件或二进制元数据",
            READ_SCHEMA,
            read_file,
            "read",
        )
    )
    registry.register(
        ToolDefinition(
            "write_file",
            "写入或原子替换任务容器中的文件",
            WRITE_SCHEMA,
            write_file,
            "write",
        )
    )
    registry.register(
        ToolDefinition(
            "run_command",
            "在任务容器中执行有超时限制的 Shell 命令",
            COMMAND_SCHEMA,
            run_command,
            "write",
        )
    )
    registry.register(
        ToolDefinition(
            "update_task_state",
            "更新任务契约、约束、证据、计划、决策和交付清单",
            STATE_SCHEMA,
            update_task_state,
            "state",
        )
    )
    registry.register(
        ToolDefinition(
            "record_lesson",
            "记录任务内踩坑、根因、修复方法和验证方式",
            RECORD_LESSON_SCHEMA,
            record_lesson,
            "state",
        )
    )
    registry.register(
        ToolDefinition("mcp_search", "搜索任务 MCP 工具目录", MCP_SEARCH_SCHEMA, mcp_search, "read")
    )
    registry.register(
        ToolDefinition(
            "mcp_describe",
            "获取单个 MCP 工具的完整 schema",
            MCP_DESCRIBE_SCHEMA,
            mcp_describe,
            "read",
        )
    )
    registry.register(
        ToolDefinition("mcp_call", "调用指定 MCP 工具", MCP_CALL_SCHEMA, mcp_call, "write")
    )
    return registry
