"""Errors the Gateway raises or maps to HTTP statuses."""

from __future__ import annotations


class BackendError(RuntimeError):
    """A backend failed. ``retryable`` means another backend may succeed (rate limit,
    timeout, 5xx) and counts against the backend's circuit breaker; a 400-style rejection
    does not."""

    def __init__(self, message: str, *, retryable: bool = True) -> None:
        super().__init__(message)
        self.retryable = retryable


class AllBackendsFailedError(RuntimeError):
    """Every backend in the chain failed or was skipped."""

    def __init__(self, tried: list[str], errors: list[str]) -> None:
        super().__init__(f"all backends failed: {'; '.join(errors) or 'none available'}")
        self.tried = tried
        self.errors = errors


class RateLimitedError(RuntimeError):
    def __init__(self, client: str, retry_after_s: float) -> None:
        super().__init__(f"client {client!r} is over its token budget")
        self.retry_after_s = retry_after_s


class OverBudgetError(RuntimeError):
    """One request's worst-case cost or size exceeds the per-request budget."""
