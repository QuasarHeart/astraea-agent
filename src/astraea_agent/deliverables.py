"""Generic deliverable path normalization and candidate resolution."""
from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import PurePosixPath
from typing import Any

_DESCRIPTION_SEPARATOR = re.compile(r"\s+[—–]\s+")


def delivery_spec_parts(value: str | dict[str, Any]) -> tuple[str, str]:
    """Return a path and optional description from a deliverable specification."""
    if isinstance(value, dict):
        return str(value.get("path", "")).strip(), str(value.get("description", "")).strip()
    text = str(value).strip()
    match = _DESCRIPTION_SEPARATOR.search(text)
    if match:
        return text[: match.start()].strip(), text[match.end() :].strip()
    return text, ""


def canonical_delivery_path(path: str) -> str:
    text = str(path).strip().replace("\\", "/")
    if not text:
        return ""
    normalized = str(PurePosixPath(text))
    return normalized.rstrip("/") or normalized


def delivery_path_candidates(
    path: str,
    *,
    workdir: str,
    snapshot: Any | None,
    normalize: Callable[[str], str],
) -> list[str]:
    """Build deterministic absolute candidates for a declared delivery path."""
    candidates: list[str] = []

    def add(raw: str) -> None:
        try:
            normalized = normalize(raw)
        except (TypeError, ValueError):
            return
        if normalized and normalized not in candidates:
            candidates.append(normalized)

    add(path)
    aliases = getattr(snapshot, "mount_aliases", {}) or {}
    for alias, real in aliases.items():
        alias_text, real_text = str(alias), str(real)
        if path == alias_text or path.startswith(alias_text + "/"):
            add(real_text + path[len(alias_text) :])
        if path == real_text or path.startswith(real_text + "/"):
            add(alias_text + path[len(real_text) :])
    if path.startswith("/"):
        return candidates

    roots = [workdir]
    if snapshot is not None:
        roots.extend(
            [
                getattr(snapshot, "real_workdir", ""),
                *getattr(snapshot, "writable_roots", []),
                *getattr(snapshot, "mount_aliases", {}).keys(),
                *getattr(snapshot, "mount_aliases", {}).values(),
            ]
        )
    for root in roots:
        if root:
            add(str(PurePosixPath(root) / path))

    parents: set[str] = set()
    for line in getattr(snapshot, "tree_lines", []) or []:
        source = str(line).split("\t", 1)[0]
        if source.startswith("/"):
            parents.add(str(PurePosixPath(source).parent))
    for parent in sorted(parents, key=lambda item: item.count("/"), reverse=True)[:64]:
        add(str(PurePosixPath(parent) / path))
    return candidates


def is_contract_delivery(path: str, contract: Any, workdir: str) -> bool:
    """Classify a path as graded only when it matches a contract deliverable."""
    declared = list(getattr(contract, "deliverables", []) or [])
    if not declared:
        return True
    candidate = canonical_delivery_path(path)
    if not candidate:
        return False
    for raw in declared:
        expected, _ = delivery_spec_parts(raw)
        expected = canonical_delivery_path(expected)
        if not expected:
            continue
        variants = {expected}
        if not expected.startswith("/"):
            variants.add(canonical_delivery_path(str(PurePosixPath(workdir) / expected)))
        if candidate in variants:
            return True
    return False


def is_explicit_contract_delivery(
    path: str,
    contract: Any,
    *,
    workdir: str,
    snapshot: Any | None = None,
    normalize: Callable[[str], str] | None = None,
) -> bool:
    """Match only concrete declared deliveries, including workspace aliases.

    Unlike :func:`is_contract_delivery`, an empty contract is not a wildcard.
    Baseline acceptance uses this strict form so arbitrary probe or helper files
    cannot satisfy the artifact gate.
    """
    declared = list(getattr(contract, "deliverables", []) or [])
    if not declared:
        return False
    normalizer = normalize or canonical_delivery_path
    try:
        candidate = normalizer(path)
    except (TypeError, ValueError):
        return False
    for raw in declared:
        expected, _ = delivery_spec_parts(raw)
        if not expected:
            continue
        for variant in delivery_path_candidates(
            expected,
            workdir=workdir,
            snapshot=snapshot,
            normalize=normalizer,
        ):
            if candidate == variant:
                return True
    return False
