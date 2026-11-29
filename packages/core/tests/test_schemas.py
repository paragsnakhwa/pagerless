import pytest
from pydantic import ValidationError

from pagerless_core import (
    AnswerWithCitations,
    ChatMessage,
    Chunk,
    Citation,
    Completion,
    Incident,
    ModelClient,
    Role,
    Severity,
    doc_id_kind,
)


@pytest.mark.parametrize(
    ("doc_id", "kind"),
    [
        ("runbook-postgres-connection-exhaustion", "runbook"),
        ("runbook-k8s-crashloop", "runbook"),
        ("pm-github-2018-10", "postmortem"),
        ("pm-cloudflare-waf-2019-07", "postmortem"),
    ],
)
def test_doc_id_kind_accepts_valid_ids(doc_id: str, kind: str) -> None:
    assert doc_id_kind(doc_id) == kind


@pytest.mark.parametrize(
    "doc_id",
    ["Runbook-postgres", "runbook-", "pm-github-2018-13", "pm-github", "postgres-runbook", ""],
)
def test_doc_id_kind_rejects_invalid_ids(doc_id: str) -> None:
    with pytest.raises(ValueError):
        doc_id_kind(doc_id)


def test_citation_round_trip() -> None:
    c = Citation(doc_id="runbook-postgres-connection-exhaustion", section="diagnosis")
    assert c.render() == "[runbook-postgres-connection-exhaustion#diagnosis]"
    assert Citation.parse(c.render()) == c
    bare = Citation.parse("[pm-github-2018-10]")
    assert bare.section is None and bare.render() == "[pm-github-2018-10]"


def test_citation_rejects_bad_section_and_text() -> None:
    with pytest.raises(ValidationError):
        Citation(doc_id="runbook-redis-oom", section="Has Spaces")
    with pytest.raises(ValueError):
        Citation.parse("runbook-redis-oom")


def test_chunk_citation_and_immutability() -> None:
    chunk = Chunk(
        chunk_id="runbook-redis-oom::0",
        doc_id="runbook-redis-oom",
        section="mitigation",
        section_path=("Redis out of memory", "Mitigation"),
        text="Raise maxmemory or enable an eviction policy.",
    )
    assert chunk.citation().render() == "[runbook-redis-oom#mitigation]"
    with pytest.raises(ValidationError):
        chunk.text = "changed"  # type: ignore[misc]


def test_answer_must_cite_or_abstain() -> None:
    cite = Citation(doc_id="runbook-redis-oom")
    assert AnswerWithCitations(answer="Raise maxmemory.", citations=(cite,)).citations
    assert AnswerWithCitations(answer="Not in the docs.", abstained=True).abstained
    with pytest.raises(ValidationError):
        AnswerWithCitations(answer="Trust me.")
    with pytest.raises(ValidationError):
        AnswerWithCitations(answer="x", citations=(cite,), abstained=True)


def test_incident_rejects_unknown_fields_and_severities() -> None:
    inc = Incident(
        service="orders-db",
        severity=Severity.CRITICAL,
        symptom="Postgres rejecting new connections",
        error_signature="remaining connection slots are reserved",
        raw="FATAL: remaining connection slots are reserved for superuser",
    )
    assert Incident.model_validate_json(inc.model_dump_json()) == inc
    with pytest.raises(ValidationError):
        Incident.model_validate({**inc.model_dump(), "severity": "sev0"})
    with pytest.raises(ValidationError):
        Incident.model_validate({**inc.model_dump(), "extra": 1})


class _EchoClient:
    def complete(
        self,
        messages: list[ChatMessage],
        *,
        model: str,
        max_tokens: int = 1024,
        temperature: float = 0.0,
    ) -> Completion:
        text = messages[-1].content
        return Completion(
            text=text, model=model, input_tokens=len(text), output_tokens=len(text), latency_ms=0
        )


def test_model_client_protocol_is_structural() -> None:
    client = _EchoClient()
    assert isinstance(client, ModelClient)
    out = client.complete([ChatMessage(role=Role.USER, content="hi")], model="judge")
    assert out.text == "hi" and out.model == "judge" and not out.cached
