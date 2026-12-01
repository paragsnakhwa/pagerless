import random

import pytest

torch = pytest.importorskip("torch")
pytest.importorskip("peft")

from pagerless_sift import train  # noqa: E402


def test_lr_schedule_warms_up_then_decays() -> None:
    lrs = [train.lr_at(s, 100, 10, 1.0) for s in range(100)]
    assert lrs[0] == pytest.approx(0.1) and lrs[9] == pytest.approx(1.0)
    assert lrs[50] < lrs[10] and lrs[-1] >= 0.1 - 1e-9


def test_collate_masks_prompt_and_padding() -> None:
    a = train.Example([1, 2, 3], [train.IGNORE, 2, 3])
    b = train.Example([4], [4])
    batch = train.collate([a, b], pad_id=0)
    assert batch["input_ids"].tolist() == [[1, 2, 3], [4, 0, 0]]
    assert batch["labels"].tolist() == [[train.IGNORE, 2, 3], [4, train.IGNORE, train.IGNORE]]
    assert batch["attention_mask"].tolist() == [[1, 1, 1], [1, 0, 0]]


def test_batches_cover_every_example_once() -> None:
    examples = [train.Example([0] * n, [0] * n) for n in range(1, 21)]
    bs = train.batches(examples, 4, random.Random(0))
    assert sorted(len(e.input_ids) for b in bs for e in b) == list(range(1, 21))
    for b in bs:  # bucketed: lengths within a batch are close
        lengths = [len(e.input_ids) for e in b]
        assert max(lengths) - min(lengths) <= 3
