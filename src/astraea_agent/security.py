"""远程路径、命令与 URL 的基础安全策略。"""

from __future__ import annotations

import re
import shlex
from pathlib import PurePosixPath
from urllib.parse import urlsplit


class RemotePathPolicy:
    """限制任务容器内的可访问根目录。"""

    def __init__(self, workdir: str, extra_roots: tuple[str, ...] = ("/tmp",)) -> None:
        self.workdir = workdir.rstrip("/") or "/"
        self.roots = tuple({self.workdir, *extra_roots})

    def normalize(self, path: str) -> str:
        if not path or "\x00" in path or "\\" in path:
            raise ValueError("路径为空或包含非法字符")
        candidate = PurePosixPath(path)
        if not candidate.is_absolute():
            candidate = PurePosixPath(self.workdir) / candidate
        if ".." in candidate.parts:
            raise ValueError("路径不能包含 ..")
        normalized = str(candidate)
        for root in self.roots:
            root = root.rstrip("/") or "/"
            if root == "/":
                return normalized
            if normalized == root or normalized.startswith(root + "/"):
                return normalized
        raise ValueError(f"路径越过允许根目录: {path}")

    def realpath_command(self, path: str) -> str:
        normalized = self.normalize(path)
        return f"realpath -m -- {shlex.quote(normalized)}"


class CommandPolicy:
    """避免明显危险命令、后台进程和代理环境篡改。"""

    _blocked = (
        re.compile(r"(^|[;&|]\s*|\s)nohup\s", re.IGNORECASE),
        re.compile(r"(^|[;&|]\s*|\s)setsid\s", re.IGNORECASE),
        re.compile(r"\benv\s+-i\b"),
        re.compile(r"\bmkfs(?:\.[a-z0-9]+)?\b", re.IGNORECASE),
        re.compile(r"\bdd\s+.*\bof=/dev/", re.IGNORECASE),
        re.compile(r"\brm\s+-[a-z]*r[a-z]*f[a-z]*\s+/(?:\s|$)", re.IGNORECASE),
        re.compile(r"\b(shutdown|reboot|halt|poweroff)\b", re.IGNORECASE),
        re.compile(r"\b(HTTP_PROXY|HTTPS_PROXY|ALL_PROXY|NO_PROXY)=", re.IGNORECASE),
        re.compile(r":\(\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;"),
    )

    @classmethod
    def check(cls, command: str) -> None:
        if not command.strip():
            raise ValueError("命令不能为空")
        if "\x00" in command:
            raise ValueError("命令包含 NUL")
        if command.rstrip().endswith("&"):
            raise ValueError("禁止后台进程")
        for pattern in cls._blocked:
            if pattern.search(command):
                raise ValueError("命令被安全策略拒绝")


class MCPURLPolicy:
    """限制 MCP 请求只能访问任务声明的服务器前缀。"""

    def __init__(self, servers: list[tuple[str, str]]) -> None:
        self._servers = [(name, urlsplit(url)) for name, url in servers]

    def validate(self, server_name: str, url: str) -> str:
        target = urlsplit(url)
        if target.scheme not in {"http", "https"} or target.username or target.password:
            raise ValueError("MCP URL 不合法")
        if ".." in target.path.split("/") or "\\" in target.path or ";" in target.path:
            raise ValueError("MCP URL 包含禁止的路径段")
        for name, base in self._servers:
            if name != server_name:
                continue
            target_origin = (target.scheme, target.hostname, target.port)
            base_origin = (base.scheme, base.hostname, base.port)
            if target_origin != base_origin:
                raise ValueError("MCP URL 与声明服务器不匹配")
            base_path = base.path.rstrip("/")
            if target.path != base_path and not target.path.startswith(base_path + "/"):
                raise ValueError("MCP URL 越过声明路径前缀")
            return url
        raise ValueError(f"未知 MCP 服务器: {server_name}")
