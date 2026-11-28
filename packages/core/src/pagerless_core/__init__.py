"""Shared contracts for every Pagerless package.

Services integrate by importing these types, never by redefining them.
"""

from pagerless_core.model_client import (
    ChatMessage,
    Completion,
    ModelClient,
    Role,
)
from pagerless_core.schemas import (
    AnswerWithCitations,
    Chunk,
    Citation,
    Incident,
    Severity,
    doc_id_kind,
)

__all__ = [
    "AnswerWithCitations",
    "ChatMessage",
    "Chunk",
    "Citation",
    "Completion",
    "Incident",
    "ModelClient",
    "Role",
    "Severity",
    "doc_id_kind",
]
