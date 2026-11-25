"""Baseline security policy for remote paths, commands, and URLs."""

from __future__ import annotations

import re
import shlex
from pathlib import PurePosixPath
from urllib.parse import urlsplit

# Audit/brief dirs in the serve container must not be reachable via file tools.
_DENIED_SEGMENTS = ("astraea-audit",)


class RemotePathPolicy:
    """Restrict accessible roots inside the task container."""

    def __init__(self, workdir: str, extra_roots: tuple[str, ...] = ("/tmp",)) -> None:
        self.workdir = workdir.rstrip("/") or "/"
        self.roots = tuple({self.workdir, *extra_roots})

    def normalize(self, path: str) -> str:
        if not path or "\x00" in path or "\\" in path:
            raise ValueError("Path is empty or contains illegal characters")
        candidate = PurePosixPath(path)
        if not candidate.is_absolute():
            candidate = PurePosixPath(self.workdir) / candidate
        if ".." in candidate.parts:
            raise ValueError("Path must not contain ..")
        normalized = str(candidate)
        if any(f"/{segment}/" in f"{normalized}/" for segment in _DENIED_SEGMENTS):
            raise ValueError("Path points to a protected harness-internal directory")
        for root in self.roots:
            root = root.rstrip("/") or "/"
            if root == "/":
                return normalized
            if normalized == root or normalized.startswith(root + "/"):
                return normalized
        raise ValueError(f"Path exceeds allowed roots: {path}")

    def realpath_command(self, path: str) -> str:
        normalized = self.normalize(path)
        return f"realpath -m -- {shlex.quote(normalized)}"


# run_command path policy: system dirs like /usr/bin may only appear as executables,
# Data files (/etc, /root, /home, /var, ...) are always refused.
_SYSTEM_PREFIXES = ("/usr/", "/bin/", "/sbin/", "/lib/", "/lib64/", "/opt/")
_ALLOWED_EXACT = {"/dev/null"}
_ABS_PATH_RE = re.compile(r"/[A-Za-z0-9._\-]+(?:/[A-Za-z0-9._\-]+)*")
_TRAVERSAL_RE = re.compile(r"\.\./|\.\.\\")


class CommandPolicy:
    """Block obviously dangerous commands, background processes, proxy tampering, and path escapes.

    Denylist plus path policy, not a full sandbox; isolation relies on the container.
    """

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
    def check(cls, command: str, path_policy: RemotePathPolicy | None = None) -> None:
        if not command.strip():
            raise ValueError("Command must not be empty")
        if "\x00" in command:
            raise ValueError("Command contains NUL")
        if command.rstrip().endswith("&"):
            raise ValueError("Background processes are forbidden")
        for pattern in cls._blocked:
            if pattern.search(command):
                raise ValueError("Command rejected by security policy")
        cls._check_paths(command, path_policy)

    @classmethod
    def _check_paths(cls, command: str, path_policy: RemotePathPolicy | None) -> None:
        if _TRAVERSAL_RE.search(command):
            raise ValueError("Command contains a path escape (..)")
        if re.search(r"(?:^|[\s'\"=:(\[])~(?:/|$)", command):
            raise ValueError("Command contains ~ home expansion")
        for match in _ABS_PATH_RE.finditer(command):
            raw = match.group(0)
            if raw in _ALLOWED_EXACT or raw.startswith(_SYSTEM_PREFIXES):
                continue
            if path_policy is None:
                # Without a policy, only block obviously sensitive data dirs.
                if raw.startswith(("/etc/", "/root", "/home/", "/var/")):
                    raise ValueError(f"Command references a protected system path: {raw}")
                continue
            # With a policy: paths must fall inside workdir or /tmp.
            path_policy.normalize(raw)


class MCPURLPolicy:
    """Restrict MCP requests to task-declared server prefixes."""

    def __init__(self, servers: list[tuple[str, str]]) -> None:
        self._servers = [(name, urlsplit(url)) for name, url in servers]

    def validate(self, server_name: str, url: str) -> str:
        target = urlsplit(url)
        if target.scheme not in {"http", "https"} or target.username or target.password:
            raise ValueError("Invalid MCP URL")
        if ".." in target.path.split("/") or "\\" in target.path or ";" in target.path:
            raise ValueError("MCP URL contains a forbidden path segment")
        for name, base in self._servers:
            if name != server_name:
                continue
            target_origin = (target.scheme, target.hostname, target.port)
            base_origin = (base.scheme, base.hostname, base.port)
            if target_origin != base_origin:
                raise ValueError("MCP URL does not match the declared server")
            base_path = base.path.rstrip("/")
            if target.path != base_path and not target.path.startswith(base_path + "/"):
                raise ValueError("MCP URL exceeds the declared path prefix")
            return url
        raise ValueError(f"Unknown MCP server: {server_name}")
