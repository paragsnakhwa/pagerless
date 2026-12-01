"""Field-level scoring of Sift outputs against labels.

Per item:
- ``valid``: the reply parsed as one JSON object matching the schema.
- ``service``, ``severity``, ``component``: exact match after lower-casing and trimming
  (``None`` must match ``None``).
- ``signature``: exact match after normalising whitespace, case and JSON escapes; both
  ``None`` counts as a match.
- ``signature_f1``, ``symptom_f1``: token-overlap F1, as partial credit (the symptom is
  free text, so only F1 is reported for it).
- ``key_fields``: service, severity, component and signature all exact.
An invalid reply scores 0 on every field.
"""

from __future__ import annotations

import re
import statistics
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass

from pagerless_sift.schema import SiftFields

_TOKEN = re.compile(r"[a-z0-9]+")
EXACT_FIELDS = ("service", "severity", "component", "signature")


def _norm(text: str | None) -> str | None:
    if text is None:
        return None
    text = text.replace('\\"', '"').replace("\\n", " ").strip().strip("\"'").strip()
    return re.sub(r"\s+", " ", text).lower() or None


def token_f1(pred: str | None, gold: str | None) -> float:
    if not pred and not gold:
        return 1.0
    p = Counter(_TOKEN.findall((pred or "").lower()))
    g = Counter(_TOKEN.findall((gold or "").lower()))
    overlap = sum((p & g).values())
    if overlap == 0:
        return 0.0
    precision, recall = overlap / sum(p.values()), overlap / sum(g.values())
    return 2 * precision * recall / (precision + recall)


@dataclass(frozen=True)
class ItemScore:
    valid: bool
    service: bool
    severity: bool
    component: bool
    signature: bool
    signature_f1: float
    symptom_f1: float

    @property
    def key_fields(self) -> bool:
        return self.service and self.severity and self.component and self.signature


INVALID = ItemScore(False, False, False, False, False, 0.0, 0.0)


def score_item(pred: SiftFields | None, gold: SiftFields) -> ItemScore:
    if pred is None:
        return INVALID
    return ItemScore(
        valid=True,
        service=_norm(pred.service) == _norm(gold.service),
        severity=pred.severity == gold.severity,
        component=_norm(pred.suspected_component) == _norm(gold.suspected_component),
        signature=_norm(pred.error_signature) == _norm(gold.error_signature),
        signature_f1=token_f1(pred.error_signature, gold.error_signature),
        symptom_f1=token_f1(pred.symptom, gold.symptom),
    )


@dataclass(frozen=True)
class Aggregate:
    n: int
    valid_json: float
    service: float
    severity: float
    component: float
    signature: float
    signature_f1: float
    symptom_f1: float
    key_fields: float
    field_accuracy: float
    """Mean of the four exact-match fields: the headline number."""

    def as_dict(self) -> dict[str, float | int]:
        return {k: (round(v, 4) if isinstance(v, float) else v) for k, v in asdict(self).items()}


def aggregate(scores: Sequence[ItemScore]) -> Aggregate:
    n = len(scores)
    if n == 0:
        return Aggregate(0, *([0.0] * 9))

    def mean(values: Iterable[float]) -> float:
        return statistics.fmean(values)

    exact = {f: mean(float(getattr(s, f)) for s in scores) for f in EXACT_FIELDS}
    return Aggregate(
        n=n,
        valid_json=mean(float(s.valid) for s in scores),
        service=exact["service"],
        severity=exact["severity"],
        component=exact["component"],
        signature=exact["signature"],
        signature_f1=mean(s.signature_f1 for s in scores),
        symptom_f1=mean(s.symptom_f1 for s in scores),
        key_fields=mean(float(s.key_fields) for s in scores),
        field_accuracy=mean(exact.values()),
    )


def percentile(values: Sequence[float], q: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, round(q / 100 * (len(ordered) - 1))))
    return ordered[idx]
