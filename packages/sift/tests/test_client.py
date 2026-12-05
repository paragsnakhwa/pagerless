import json

from pagerless_core import ChatMessage, Completion, Severity
from pagerless_sift.client import convert

RECORD = {
    "service": "checkout",
    "severity": "critical",
    "symptom": "db pool exhausted",
    "error_signature": "pool exhausted",
    "suspected_component": "db-pool",
}


class Model:
    def __init__(self, reply: str | Exception) -> None:
        self.reply = reply
        self.calls: list[tuple[list[ChatMessage], str]] = []

    def complete(
        self, messages: list[ChatMessage], *, model: str, max_tokens: int = 1024,
        temperature: float = 0.0,
    ) -> Completion:  # fmt: skip
        self.calls.append((messages, model))
        if isinstance(self.reply, Exception):
            raise self.reply
        return Completion(
            text=self.reply, model="sift", input_tokens=1, output_tokens=1, latency_ms=1
        )


def test_ok_reply_becomes_an_incident_with_raw_copied_by_code() -> None:
    m = Model(json.dumps(RECORD))
    c = convert("ALERT: pool exhausted", m)
    assert c.status == "ok" and c.served_by == "sift"
    inc = c.incident("ALERT: pool exhausted")
    assert inc is not None and inc.severity is Severity.CRITICAL
    assert inc.raw == "ALERT: pool exhausted"
    messages, logical = m.calls[0]
    assert logical == "sift" and "<data>\nALERT: pool exhausted\n</data>" in messages[1].content


def test_invalid_reply_is_reported_not_raised() -> None:
    for bad in ["not json", json.dumps({**RECORD, "suspected_component": "router"}), '{"servi']:
        c = convert("x", Model(bad))
        assert c.status == "invalid" and c.fields is None and c.incident("x") is None


def test_failed_call_is_unavailable() -> None:
    c = convert("x", Model(RuntimeError("Gateway 502: all backends failed")))
    assert c.status == "unavailable" and "502" in c.detail
