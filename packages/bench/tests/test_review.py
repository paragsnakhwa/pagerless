import json
from pathlib import Path

from pagerless_bench.review import LABEL_QUOTA, load_corpus, render, sample_for_labeling
from pagerless_bench.schema import load_golden_set

BENCH = Path(__file__).resolve().parents[1]
CORPUS = BENCH.parents[1] / "corpus"


def _rows() -> list[dict[str, object]]:
    items = load_golden_set(BENCH / "data" / "golden" / "v1.jsonl")
    return [{"id": i.id, "category": i.category.value} for i in items]


def test_sample_is_stratified_reproducible_and_complete() -> None:
    a = sample_for_labeling(_rows())
    assert [r["id"] for r in a] == [r["id"] for r in sample_for_labeling(_rows())]
    assert len(a) == sum(LABEL_QUOTA.values()) == 25
    assert len({r["id"] for r in a}) == 25


def test_every_golden_source_has_a_doc_for_the_sheet() -> None:
    docs = load_corpus(CORPUS)
    items = load_golden_set(BENCH / "data" / "golden" / "v1.jsonl")
    assert {s.doc_id for i in items for s in i.sources} <= set(docs)
    assert all(d["text"] for d in docs.values())


def test_render_keeps_data_script_safe() -> None:
    html = render({"kind": "golden", "items": [{"q": "</script><b>"}], "docs": {}}, "t")
    assert html.count("</script>") == 2  # the data tag and the code tag, nothing injected
    assert json.loads(
        html.split('type="application/json">')[1].split("</script>")[0].replace("<\\/", "</")
    )
