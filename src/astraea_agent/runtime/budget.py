"""Monotonic-clock budget and timeout trimming."""

from __future__ import annotations

import asyncio
import math


class BudgetExceeded(RuntimeError):
    """Soft budget exhausted."""


class Budget:
    def __init__(self, timeout_sec: int | None) -> None:
        self._loop = asyncio.get_running_loop()
        self._started = self._loop.time()
        self._deadline = None if timeout_sec is None else self._started + timeout_sec
        self.reserve_sec = (
            0 if timeout_sec is None else min(600, max(120, math.ceil(timeout_sec * 0.05)))
        )
        self._soft_deadline = None if self._deadline is None else self._deadline - self.reserve_sec

    @property
    def remaining_sec(self) -> float | None:
        if self._deadline is None:
            return None
        return max(0.0, self._deadline - self._loop.time())

    @property
    def soft_remaining_sec(self) -> float | None:
        if self._soft_deadline is None:
            return None
        return max(0.0, self._soft_deadline - self._loop.time())

    @property
    def elapsed_sec(self) -> float:
        return self._loop.time() - self._started

    def ensure_active(self) -> None:
        if self.remaining_sec is not None and self.remaining_sec <= 2:
            raise BudgetExceeded("Task hard deadline reached")

    def ensure_soft_active(self) -> None:
        if self.soft_remaining_sec is not None and self.soft_remaining_sec <= 0:
            raise BudgetExceeded("Task soft deadline reached")

    def use_reserved_budget(self) -> None:
        """Allow Verify/Repair/Package to consume the hard-deadline reserve."""
        self._soft_deadline = None

    def clipped_timeout(self, requested: float, reserve: float = 2.0) -> float:
        remaining = self.remaining_sec
        if remaining is None:
            return max(1.0, requested)
        return max(1.0, min(requested, remaining - reserve))
