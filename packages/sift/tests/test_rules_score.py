import json

import pytest

from pagerless_core import Severity
from pagerless_sift import rules
from pagerless_sift.schema import SiftFields
from pagerless_sift.score import aggregate, percentile, score_item, token_f1

GOLD = SiftFields(
    service="orders",
    severity=Severity.HIGH,
    symptom="orders database connection pool is exhausted",
    error_signature="pool exhausted",
    suspected_component="db-pool",
)


def test_alertmanager_payload() -> None:
    payload = {
        "alerts": [
            {
                "labels": {"alertname": "DBPoolSaturated", "service": "orders", "severity": "P2"},
                "annotations": {
                    "summary": "pool full",
                    "description": "pool full. Last error: could not acquire db connection: "
                    "pool exhausted",
                },
            }
        ]
    }
    f = rules.parse(json.dumps(payload))
    assert (f.service, f.severity, f.suspected_component) == ("orders", Severity.HIGH, "db-pool")
    assert f.error_signature == "could not acquire db connection: pool exhausted"


def test_json_lines_pick_the_worst_record() -> None:
    raw = "\n".join(
        [
            json.dumps({"level": "info", "service": "cart", "msg": "ok"}),
            json.dumps(
                {
                    "level": "error",
                    "service": "cart",
                    "msg": "failed",
                    "error": "dial tcp 10.0.0.1:6379: i/o timeout",
                }
            ),
        ]
    )
    f = rules.parse(raw)
    assert (f.service, f.severity, f.suspected_component) == ("cart", Severity.HIGH, "cache")


def test_postgres_behind_compose_prefix() -> None:
    raw = "orders-db-1  | 2026-01-01 00:00:00.000 UTC [42] FATAL:  sorry, too many clients already"
    f = rules.parse(raw)
    assert f.service == "orders-db" and f.error_signature == "sorry, too many clients already"


def test_k8s_events_and_suffix_stripping() -> None:
    raw = (
        "LAST SEEN   TYPE      REASON      OBJECT   MESSAGE\n"
        "12s         Warning   BackOff     pod/billing-5b66749b49-jw56n   Back-off restarting"
    )
    f = rules.parse(raw)
    assert f.service == "billing" and f.severity is Severity.HIGH
    assert rules.strip_suffix("orders-db-0") == "orders-db"


def test_unknown_text_never_raises() -> None:
    f = rules.parse("Jul  1 09:00:55 host sshd[42]: error: kex_exchange_identification")
    assert f.service == "sshd" and f.severity is Severity.HIGH
    assert rules.parse("hello").severity is Severity.INFO


def test_scoring() -> None:
    assert score_item(GOLD, GOLD).key_fields
    other = GOLD.model_copy(update={"service": "Orders ", "error_signature": '"pool exhausted"'})
    s = score_item(other, GOLD)
    assert s.service and s.signature
    wrong = GOLD.model_copy(update={"severity": Severity.LOW, "suspected_component": None})
    s = score_item(wrong, GOLD)
    assert not s.severity and not s.component and not s.key_fields
    invalid = score_item(None, GOLD)
    assert not invalid.valid and invalid.symptom_f1 == 0
    agg = aggregate([score_item(GOLD, GOLD), invalid])
    assert agg.valid_json == 0.5 and agg.field_accuracy == 0.5
    assert aggregate([]).n == 0


def test_token_f1_and_percentile() -> None:
    assert token_f1(None, None) == 1.0
    assert token_f1("a b", "a c") == pytest.approx(0.5)
    assert percentile([1, 2, 3, 4, 100], 50) == 3
    assert percentile([], 95) == 0.0
