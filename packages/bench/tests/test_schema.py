import json
from pathlib import Path

import pytest

from pagerless_bench.schema import GoldenItem, GoldenSetError, coverage_report, load_golden_set

SEED = Path(__file__).parent / "fixtures" / "seed.jsonl"


def _item(**over: object) -> dict[str, object]:
    base: dict[str, object] = {
        "id": "q1",
        "question": "How do I restart the thing?",
        "reference_answer": "Run the restart script.",
        "sources": [{"doc_id": "rb-1"}],
        "category": "runbook_lookup",
        "provenance": {"method": "hand_written", "created": "2026-11-28"},
    }
    base.update(over)
    return base


def test_seed_file_is_valid() -> None:
    items = load_golden_set(SEED)
    assert len(items) == 5
    report = coverage_report(items)
    assert report["category"]["unanswerable"] == 1


def test_unanswerable_must_have_no_sources() -> None:
    with pytest.raises(ValueError, match="must not list sources"):
        GoldenItem.model_validate(_item(category="unanswerable"))


def test_answerable_needs_sources() -> None:
    with pytest.raises(ValueError, match="at least one source"):
        GoldenItem.model_validate(_item(sources=[]))


def test_multi_hop_needs_two_docs() -> None:
    with pytest.raises(ValueError, match="at least 2 docs"):
        GoldenItem.model_validate(_item(category="multi_hop"))


def test_relevance_map_defaults_to_primary() -> None:
    assert GoldenItem.model_validate(_item()).relevance_map() == {"rb-1": 3}


def test_loader_reports_all_problems(tmp_path: Path) -> None:
    p = tmp_path / "g.jsonl"
    p.write_text(
        "\n".join(
            [
                json.dumps(_item()),
                json.dumps(_item()),  # duplicate id
                "{not json",
                json.dumps(_item(id="q2", sources=[{"doc_id": "ghost"}])),
            ]
        )
    )
    with pytest.raises(GoldenSetError) as exc:
        load_golden_set(p, known_doc_ids={"rb-1"})
    joined = "\n".join(exc.value.problems)
    assert "duplicate id: q1" in joined
    assert "line 3: invalid JSON" in joined
    assert "unknown doc_id 'ghost'" in joined
