"""Token estimates for budgets and routing, before a model has counted the real ones."""

from __future__ import annotations


def estimate_tokens(text: str) -> int:
    """About four characters per token for English; good enough for budgets and routing."""
    return max(1, -(-len(text) // 4))
