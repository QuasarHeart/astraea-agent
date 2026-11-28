"""Requirement, standard, repository-entry, and in-task lesson registries."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Literal

from ..contracts import Quantity

RequirementStatus = Literal["active", "draft", "superseded", "rejected", "unknown"]
VerificationStatus = Literal["unknown", "satisfied", "violated", "inferred"]
Confidence = Literal["explicit", "inferred", "unknown"]


@dataclass(slots=True)
class Requirement:
    id: str
    title: str
    statement: str
    source: str
    revision: str = ""
    status: RequirementStatus = "unknown"
    supersedes: str = ""
    hard_constraint: bool = True
    acceptance_test: str = ""
    confidence: Confidence = "explicit"
    verification_status: VerificationStatus = "unknown"
    evidence_ids: list[str] = field(default_factory=list)
    verification_note: str = ""
    verified_at: float | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class StandardReference:
    id: str
    code: str
    title: str
    edition: str
    clause: str
    source: str
    applicability: str = ""
    status: RequirementStatus = "unknown"
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class RepositoryEntry:
    path: str
    kind: str
    size: int = 0
    mtime: float = 0.0
    sha256: str = ""
    version_signals: list[str] = field(default_factory=list)
    status: RequirementStatus = "unknown"
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class Calculation:
    id: str
    title: str
    quantity: Quantity
    formula: str
    inputs: list[str] = field(default_factory=list)
    source_refs: list[str] = field(default_factory=list)
    status: Literal["pending", "verified", "failed", "unknown"] = "unknown"
    note: str = ""


@dataclass(slots=True)
class Lesson:
    id: str
    trigger: str
    failure: str
    root_cause: str
    fix: str
    validation: str
    scope: str
    confidence: Confidence = "inferred"
    created_at: float = field(default_factory=time.time)
