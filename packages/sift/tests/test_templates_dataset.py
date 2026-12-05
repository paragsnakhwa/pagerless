import json
import random

from pagerless_core import Severity
from pagerless_sift import dataset, loghub, templates


def _unescape(raw: str) -> str:
    return raw.replace('\\"', '"')


def test_every_kind_and_format_renders_a_consistent_label() -> None:
    rng = random.Random(7)
    items = templates.generate(
        rng, 600, templates.KNOWN_FORMATS + templates.UNSEEN_FORMATS, templates.TRAIN_SERVICES
    )
    assert {i.format for i in items} == set(templates.RENDERERS)
    for item in items:
        sig = item.label.error_signature
        if sig is not None:
            assert sig in _unescape(item.raw), (item.format, item.kind)
        if item.label.severity is Severity.INFO:
            assert item.label.suspected_component is None
        if item.format in ("alertmanager", "cloudwatch"):
            json.loads(item.raw)


def test_generation_is_deterministic() -> None:
    a = templates.generate(random.Random(1), 20, templates.KNOWN_FORMATS, templates.TRAIN_SERVICES)
    b = templates.generate(random.Random(1), 20, templates.KNOWN_FORMATS, templates.TRAIN_SERVICES)
    assert a == b


def test_service_pools_are_disjoint() -> None:
    assert not set(templates.TRAIN_SERVICES) & set(templates.TEST_SERVICES)


def test_committed_splits_have_no_leakage() -> None:
    train = [i for i in dataset.load_items_no_text("train")]
    test = [i for i in dataset.load_items_no_text("test")]
    assert not {i.format for i in train} & set(templates.UNSEEN_FORMATS)
    assert not {f"loghub:{s}" for s in loghub.UNSEEN_SYSTEMS} & {i.format for i in train}
    train_raw = {loghub.normalise(i.raw) for i in train if i.raw}
    assert not any(loghub.normalise(i.raw) in train_raw for i in test if i.raw)
    for item in test:
        if item.source == "template":
            assert item.label is not None
            svc = item.label.service
            assert svc in ("postgres", "redis", "nginx") or svc.startswith(templates.TEST_SERVICES)
        if item.ref is not None:
            assert item.ref.system in loghub.UNSEEN_SYSTEMS or item.ref.start >= 1400
    assert all(i.label is not None for i in train + test)


def test_dedupe_drops_repeats_and_train_overlap() -> None:
    def item(id_: str, split: dataset.Split, raw: str) -> dataset.Item:
        return dataset.Item(
            id=id_, split=split, source="template", format="x", seen_format=True, raw=raw
        )

    kept = dataset.dedupe(
        [
            item("a", "train", "error 1"),
            item("b", "train", "error 2"),  # same after masking numbers
            item("c", "test", "error 3"),  # same as train
            item("d", "test", "other"),
        ]
    )
    assert [i.id for i in kept] == ["a", "d"]


def test_window_sampling_stays_in_region() -> None:
    lines = [f"line {i} {'ERROR' if i % 7 == 0 else 'ok'}" for i in range(100)]
    for w in loghub.sample_windows(random.Random(0), lines, "X", 50, (60, 100)):
        assert 60 <= w.start < w.end <= 100 and w.end - w.start <= 6


def test_apply_review_counts_fixes(tmp_path) -> None:  # type: ignore[no-untyped-def]
    label = {
        "service": "sshd",
        "severity": "high",
        "symptom": "s",
        "error_signature": None,
        "suspected_component": "auth",
    }
    items = [
        dataset.Item(
            id=f"x{i}",
            split="test",
            source="loghub",
            format="loghub:Linux",
            seen_format=True,
            label=label,
            label_by="gemini",
        )
        for i in range(3)
    ]
    report = dataset.apply_review(
        items,
        {
            "x0": {"verdict": "ok", "label": label},
            "x1": {"verdict": "fix", "label": {**label, "severity": "low"}},
        },
    )
    assert report == {
        "checked": 2,
        "fixed": 1,
        "label_error_rate": 0.5,
        "field_fixes": {"severity": 1},
    }
    assert items[1].label is not None and items[1].label.severity.value == "low"
    assert items[2].label_by == "gemini"
    dataset.save(items, tmp_path)
    assert (tmp_path / "test.jsonl").exists() and not (tmp_path / "train.jsonl").exists()
