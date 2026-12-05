import json

from pagerless_core import Severity
from pagerless_sift.schema import (
    COMPONENTS,
    SiftFields,
    clip,
    json_schema,
    parse_reply,
    target_json,
    user_prompt,
)

GOOD = SiftFields(
    service="checkout",
    severity=Severity.HIGH,
    symptom="checkout cannot reach its database",
    error_signature="connection refused",
    suspected_component="database",
)


def test_round_trip_and_fence() -> None:
    text = target_json(GOOD)
    assert parse_reply(text) == GOOD
    assert parse_reply(f"```json\n{text}\n```") == GOOD


def test_rejects_invalid_replies() -> None:
    assert parse_reply("not json") is None
    assert parse_reply("[1, 2]") is None
    bad = json.loads(target_json(GOOD))
    assert parse_reply(json.dumps({**bad, "suspected_component": "kettle"})) is None
    assert parse_reply(json.dumps({**bad, "severity": "urgent"})) is None
    assert parse_reply(json.dumps({**bad, "extra": 1})) is None
    del bad["service"]
    assert parse_reply(json.dumps(bad)) is None


def test_schema_lists_vocab_and_fields() -> None:
    schema = json_schema()
    assert set(schema["required"]) == set(SiftFields.model_fields)
    assert schema["properties"]["suspected_component"]["enum"][:-1] == list(COMPONENTS)


def test_to_incident_keeps_raw() -> None:
    assert GOOD.to_incident("raw log").raw == "raw log"


def test_long_input_is_clipped_keeping_the_tail() -> None:
    raw = "a" * 5000 + "THE ERROR"
    clipped = clip(raw)
    assert len(clipped) < 3100 and clipped.endswith("THE ERROR")
    assert "<data>" in user_prompt("x")
