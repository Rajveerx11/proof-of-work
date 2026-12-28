"""One monotonic deadline per check, shared by nested runners and replay attempts."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from time import monotonic

DEFAULT_SECONDS = 1800
_deadline: ContextVar[float | None] = ContextVar("check_deadline", default=None)


class BudgetExceeded(TimeoutError):
    def __init__(self):
        super().__init__("check time budget exhausted; rerun with a larger --time-budget SECONDS")


@contextmanager
def limit(seconds: int):
    if type(seconds) is not int or seconds <= 0:
        raise ValueError("--time-budget must be a positive integer number of seconds")
    parent = _deadline.get()
    end = monotonic() + seconds
    token = _deadline.set(min(parent, end) if parent is not None else end)
    try:
        yield
    finally:
        _deadline.reset(token)


def remaining(cap: float, *, cleanup: bool = False) -> float:
    """Clamp a step timeout. Mandatory cleanup must still run after expiry."""
    end = _deadline.get()
    if end is None:
        return cap
    left = end - monotonic()
    if cleanup:
        # All mandatory worktree removal attempts share a final two seconds.
        # No evidence can be accepted after the original deadline.
        left += 2
    if left <= 0:
        raise BudgetExceeded()
    return min(cap, left)


def checkpoint() -> None:
    remaining(float("inf"))
