"""Baseline security policy for remote paths, commands, and URLs.

V2 alignment: the task container is the evaluator-provided isolated sandbox.
This module therefore no longer blocks legitimate multi-root aliases
(/filesystem, /workspace, /app/files, /app/output, /.apps_data) and no longer
misclassifies divisions, sed expressions, URLs or dates as absolute paths.
Protocol-level guards (empty/NUL, background daemons, proxy tampering,
MCP URL pinning, harness-internal directories) remain.
"""

from __future__ import annotations

import re
import shlex
from pathlib import PurePosixPath
from urllib.parse import urlsplit

# Audit/brief dirs in the serve container must not be reachable via file tools.
_DENIED_SEGMENTS = ("astraea-audit",)

# Evaluator-provided task-container roots. All of these are live in the same
# sandbox; the evaluator decides which are authoritative per task. The harness
# must never assume the workdir alone enumerates the writable surface.
_STANDARD_ROOTS: tuple[str, ...] = (
    "/tmp",
    "/filesystem",
    "/workspace",
    "/app/files",
    "/app/output",
    "/.apps_data",
    "/app",
    "/workspace",
)


class RemotePathPolicy:
    """Restrict accessible roots inside the task container.

    Accepts the workdir plus every evaluator-provided alias root. Only
    harness-internal audit directories and lexical escapes remain denied.
    """

    def __init__(self, workdir: str, extra_roots: tuple[str, ...] = ()) -> None:
        self.workdir = workdir.rstrip("/") or "/"
        roots = {self.workdir, *_STANDARD_ROOTS, *extra_roots}
        # Drop the bare "/" wildcard; it would defeat the policy.
        self.roots = tuple(sorted({root.rstrip("/") or "/" for root in roots if root != "/"}))
        # If the workdir itself is "/", keep it (degenerate but explicit).
        if workdir.strip() == "/":
            self.roots = ("/",)

    def normalize(self, path: str) -> str:
        if not path or "\x00" in path or "\\" in path:
            raise ValueError("Path is empty or contains illegal characters")
        candidate = PurePosixPath(path)
        if not candidate.is_absolute():
            candidate = PurePosixPath(self.workdir) / candidate
        if ".." in candidate.parts:
            raise ValueError("Path must not contain ..")
        # Collapse single-dot segments without touching the filesystem.
        segments = [part for part in candidate.parts if part not in ("/", "", ".")]
        normalized = ("/" + "/".join(segments)) if candidate.is_absolute() else "/".join(segments)
        if candidate.is_absolute() and normalized == "/":
            normalized = "/"
        if any(f"/{segment}/" in f"{normalized}/" for segment in _DENIED_SEGMENTS):
            raise ValueError("Path points to a protected harness-internal directory")
        if "/" in self.roots:
            return normalized
        for root in self.roots:
            root = root.rstrip("/") or "/"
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

# Trailing shell punctuation that should not be part of a path token.
_TRAILING_STRIP = ")]};,|&<>"


def _extract_absolute_paths(command: str) -> list[str]:
    """Extract absolute-path candidates via shell tokenization.

    Only tokens that begin with "/" are treated as paths, so divisions
    (``P/1000``, ``W/m2``), sed programs (``s/a/b/``), dates and URLs are
    never misread as filesystem paths.
    """
    try:
        tokens = shlex.split(command, posix=True)
    except ValueError:
        return []
    paths: list[str] = []
    for token in tokens:
        if not token or "://" in token:
            continue
        if token.startswith("/"):
            # Support flag forms such as --out=/app/x and key:/app/x boundaries.
            paths.append(token.strip(_TRAILING_STRIP))
            continue
        # --flag=/path or -o/path style arguments: examine the substring
        # after the first "=" only when it introduces an absolute path.
        if "=" in token:
            _, _, tail = token.partition("=")
            if tail.startswith("/"):
                paths.append(tail.strip(_TRAILING_STRIP))
                continue
        # Bundled short flags such as -o/etc/passwd or -I/foo, and key:/path
        # boundaries: the absolute path starts at the first "/".
        if "/" in token and (token.startswith("-") or ":/" in token):
            candidate = token[token.index("/") :].strip(_TRAILING_STRIP)
            if candidate.startswith("/"):
                paths.append(candidate)
    return paths


class CommandPolicy:
    """Block obviously dangerous commands, background processes, proxy tampering, and path escapes.

    Denylist plus token-based path policy, not a full sandbox; isolation relies
    on the task container. Absolute paths are extracted with shlex so ordinary
    shell punctuation never triggers a false rejection.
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
        # Token-exact traversal / home checks (avoid substring false positives).
        try:
            tokens = shlex.split(command, posix=True)
        except ValueError as exc:
            raise ValueError("Command could not be tokenized for path policy checks") from exc
        for token in tokens:
            if token in ("..", "~"):
                raise ValueError("Command contains a path escape (..)")
            if token.startswith("../") or token.startswith("~/"):
                raise ValueError("Command contains a path escape (..)")
            if "/../" in token or token.endswith("/.."):
                raise ValueError("Command contains a path escape (..)")
            # Bundled flag forms such as --file=../secret or -I../secret still
            # carry parent-directory segments; reject them instead of treating
            # the whole token as opaque.
            if "../" in token or "..\\" in token:
                raise ValueError("Command contains a path escape (..)")
            if "=" in token:
                _, _, tail = token.partition("=")
                if tail in ("..", "~") or tail.startswith(("../", "~/")):
                    raise ValueError("Command contains a path escape (..)")
                if "/../" in tail or tail.endswith("/.."):
                    raise ValueError("Command contains a path escape (..)")
        if not tokens:
            raise ValueError("Command could not be tokenized for path policy checks")
        for raw in _extract_absolute_paths(command):
            if raw in _ALLOWED_EXACT or raw.startswith(_SYSTEM_PREFIXES):
                continue
            if path_policy is None:
                # Without a policy, only block obviously sensitive data dirs.
                if raw.startswith(
                    ("/etc/", "/root", "/home/", "/var/", "/proc/", "/sys/", "/dev/")
                ):
                    if raw not in _ALLOWED_EXACT:
                        raise ValueError(f"Command references a protected system path: {raw}")
                continue
            # With a policy: paths must fall inside allowed task roots.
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
