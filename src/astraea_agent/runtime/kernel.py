"""Explicit phase state machine and lifecycle events."""

from __future__ import annotations

from enum import StrEnum

from ..observability import Observer


class Phase(StrEnum):
    RECEIVED = "received"
    SURVEY = "survey"
    CONTRACT = "contract"  # Legacy alias retained for older observers.
    REQUIREMENTS = "requirements"
    PLAN = "plan"
    EXECUTE = "execute"
    REPAIR = "repair"
    VERIFY = "verify"
    PACKAGE = "package"
    FINALIZE = "finalize"
    DONE = "done"
    CANCELLED = "cancelled"
    ABORTED = "aborted"


_CONVERGE = {Phase.PACKAGE, Phase.ABORTED}

_ALLOWED = {
    Phase.RECEIVED: {Phase.SURVEY, Phase.ABORTED, Phase.PACKAGE},
    Phase.SURVEY: {
        Phase.REQUIREMENTS,
        Phase.CONTRACT,
        Phase.PLAN,
        Phase.EXECUTE,
        Phase.ABORTED,
        Phase.PACKAGE,
    },
    Phase.CONTRACT: {Phase.PLAN, Phase.EXECUTE, Phase.ABORTED, Phase.PACKAGE},
    Phase.REQUIREMENTS: {Phase.PLAN, Phase.EXECUTE, Phase.ABORTED, Phase.PACKAGE},
    Phase.PLAN: {Phase.EXECUTE, Phase.ABORTED, Phase.PACKAGE},
    Phase.EXECUTE: {Phase.EXECUTE, Phase.REPAIR, Phase.VERIFY, Phase.ABORTED, Phase.PACKAGE},
    Phase.REPAIR: {Phase.EXECUTE, Phase.VERIFY, Phase.ABORTED, Phase.PACKAGE},
    Phase.VERIFY: {Phase.REPAIR, Phase.PACKAGE, Phase.ABORTED},
    Phase.PACKAGE: {Phase.FINALIZE, Phase.ABORTED},
    Phase.FINALIZE: {Phase.DONE, Phase.ABORTED},
}

_ACTIVE_PHASES = {
    Phase.RECEIVED,
    Phase.SURVEY,
    Phase.CONTRACT,
    Phase.REQUIREMENTS,
    Phase.PLAN,
    Phase.EXECUTE,
    Phase.REPAIR,
    Phase.VERIFY,
    Phase.PACKAGE,
    Phase.FINALIZE,
}


class TaskKernel:
    def __init__(self, observer: Observer) -> None:
        self.observer = observer
        self.phase = Phase.RECEIVED

    def transition(self, target: Phase) -> None:
        if target == Phase.CANCELLED:
            previous = self.phase
            self.phase = target
            self.observer.emit("phase.changed", phase=target.value)
            self.observer.audit_event("phase.changed", previous=previous.value, phase=target.value)
            return
        if self.phase in _ACTIVE_PHASES and target in _CONVERGE:
            allowed = True
        else:
            allowed = target in _ALLOWED.get(self.phase, set())
        if not allowed:
            raise RuntimeError(f"Illegal phase transition: {self.phase.value} -> {target.value}")
        previous = self.phase
        self.phase = target
        self.observer.emit("phase.changed", previous=previous.value, phase=target.value)
        self.observer.audit_event("phase.changed", previous=previous.value, phase=target.value)
