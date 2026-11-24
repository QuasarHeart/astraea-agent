"""路径、命令和 MCP URL 安全测试。"""

from __future__ import annotations

import pytest

from astraea_agent.security import CommandPolicy, MCPURLPolicy, RemotePathPolicy


def test_remote_path_allows_workdir_and_tmp() -> None:
    policy = RemotePathPolicy("/app")
    assert policy.normalize("report.md") == "/app/report.md"
    assert policy.normalize("/tmp/cache/file") == "/tmp/cache/file"


@pytest.mark.parametrize("path", ["../etc/passwd", "/etc/passwd", "/app/../../tmp/x", "bad\\path"])
def test_remote_path_rejects_escape(path: str) -> None:
    with pytest.raises(ValueError):
        RemotePathPolicy("/app").normalize(path)


@pytest.mark.parametrize(
    "command",
    ["nohup python x.py", "sleep 10 &", "mkfs.ext4 /dev/sda", "env -i sh", "HTTP_PROXY=x curl y"],
)
def test_command_policy_rejects_dangerous_commands(command: str) -> None:
    with pytest.raises(ValueError):
        CommandPolicy.check(command)


def test_mcp_url_policy_enforces_origin_and_prefix() -> None:
    policy = MCPURLPolicy([("apps", "http://127.0.0.1:8000/mcp/")])
    assert policy.validate("apps", "http://127.0.0.1:8000/mcp/tools")
    with pytest.raises(ValueError):
        policy.validate("apps", "http://127.0.0.1:8000/other")
    with pytest.raises(ValueError):
        policy.validate("apps", "http://127.0.0.1:9000/mcp/")
    with pytest.raises(ValueError):
        policy.validate("unknown", "http://127.0.0.1:8000/mcp/")
