import json

from pagerless_core import ChatMessage, Completion
from pagerless_triage.agent import incident_message
from pagerless_triage.intake import to_incident, unparsed_incident

RECORD = {
    "service": "checkout",
    "severity": "critical",
    "symptom": "db pool exhausted",
    "error_signature": "pool exhausted",
    "suspected_component": "db-pool",
}


class Sift:
    def __init__(self, reply: str | Exception) -> None:
        self.reply = reply

    def complete(
        self, messages: list[ChatMessage], *, model: str, max_tokens: int = 1024,
        temperature: float = 0.0,
    ) -> Completion:  # fmt: skip
        if isinstance(self.reply, Exception):
            raise self.reply
        return Completion(
            text=self.reply, model="sift", input_tokens=1, output_tokens=1, latency_ms=1
        )


RAW = "Dec  7 07:40:12 ip-10-0-3-17 checkout[4121]: ERROR pool exhausted"


def test_sift_fields_are_used_when_valid() -> None:
    inc, intake = to_incident(RAW, unparsed_incident(RAW), Sift(json.dumps(RECORD)))
    assert intake.source == "sift" and intake.skipped is None
    assert (inc.service, inc.suspected_component, inc.raw) == ("checkout", "db-pool", RAW)


def test_failures_fall_back_to_the_raw_path_without_another_call() -> None:
    fallback = unparsed_incident(RAW)
    for sift, why in [
        (None, "off"),
        (Sift(TimeoutError("timed out")), "unavailable"),
        (Sift("I think the pool is exhausted."), "invalid"),
    ]:
        inc, intake = to_incident(RAW, fallback, sift)
        assert inc is fallback and intake.source == "raw" and intake.skipped == why


def test_agent_can_hide_the_raw_alert() -> None:
    inc = unparsed_incident(RAW)
    assert RAW in incident_message(inc, ["checkout"], "n1")
    assert RAW not in incident_message(inc, ["checkout"], "n1", show_raw=False)
