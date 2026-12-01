import httpx

from pagerless_core import Completion, Severity
from pagerless_sift import dataset, evaluate
from pagerless_sift.schema import SiftFields, target_json

LABEL = SiftFields(service="cart", severity=Severity.INFO, symptom="fine")


def _items() -> list[dataset.Item]:
    return [
        dataset.Item(
            id=f"t{i}",
            split="test",
            source="template",
            format="java",
            seen_format=i % 2 == 0,
            injected=i == 3,
            raw=f"log {i}",
            label=LABEL,
        )
        for i in range(4)
    ]


def test_run_scores_and_summarises() -> None:
    def predict(raw: str) -> evaluate.Reply:
        if raw == "log 1":
            raise RuntimeError("boom")
        return evaluate.Reply(
            target_json(LABEL) if raw != "log 2" else "nope", 10.0, cost_usd=0.001
        )

    r = evaluate.run("fake", predict, _items(), concurrency=2)
    s = r.summary()
    assert s["n"] == 4 and s["errors"] == 1
    assert s["overall"]["valid_json"] == 0.5
    assert s["groups"]["injected"]["n"] == 1
    assert s["usd_per_1k"] == 1.0
    assert "| fake |" in evaluate.results_table([s])
    assert r.summary(gpu_usd_per_hour=3600.0)["usd_per_1k"] > 0


def test_openai_predictor_sends_schema_and_few_shot() -> None:
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = request.read()
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": target_json(LABEL)}}],
                "usage": {"prompt_tokens": 50, "completion_tokens": 20},
            },
        )

    http = httpx.Client(base_url="http://x", transport=httpx.MockTransport(handler))
    shot = _items()[0]
    predict = evaluate.openai_predictor(
        "http://x", "sift", constrained=True, shots=[shot], http=http
    )
    reply = predict("raw")
    assert reply.output_tokens == 20
    body = seen["body"].decode()
    assert '"json_schema"' in body and "log 0" in body


def test_model_client_predictor() -> None:
    class Fake:
        def complete(self, messages, *, model, max_tokens=1024, temperature=0.0):  # type: ignore[no-untyped-def]
            assert messages[0].role.value == "system"
            return Completion(
                text=target_json(LABEL),
                model="m",
                input_tokens=1,
                output_tokens=2,
                latency_ms=5,
                cost_usd=0.01,
            )

    reply = evaluate.model_client_predictor(Fake(), "frontier")("raw")
    assert reply.cost_usd == 0.01
