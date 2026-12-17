"""Check the vLLM wire protocol without downloading the model."""

import json
from time import perf_counter

import httpx
import pytest
from fastapi import HTTPException

from nimbus.agent import model
from nimbus.agent.engine import filter_citations
from nimbus.agent.trace import Trace


def stream(*parts, reason="stop"):
    packets = [{"choices": [{"delta": {"content": text}}]} for text in parts]
    if reason:
        packets.append({"choices": [{"delta": {}, "finish_reason": reason}]})
        packets.append(
            {
                "choices": [],
                "usage": {
                    "prompt_tokens": 70,
                    "completion_tokens": 9,
                    "total_tokens": 79,
                    "prompt_tokens_details": {"cached_tokens": 12},
                },
            }
        )
    body = "".join(f"data: {json.dumps(packet)}\n\n" for packet in packets)
    return httpx.Response(200, text=body + "data: [DONE]\n\n")


async def test_vllm_plan_and_text(monkeypatch):
    monkeypatch.setattr(model, "PROVIDER", "vllm")

    def respond(request):
        assert request.url.path == "/v1/chat/completions"
        body = json.loads(request.content)
        assert body["stream"] and body["stream_options"]["include_usage"]
        assert body["model"] == model.MODEL
        if "response_format" in body:
            fmt = body["response_format"]
            assert fmt["type"] == "json_schema"
            assert fmt["json_schema"]["schema"] == model.Plan.model_json_schema()
            return stream(
                '{"step":{"tool":"get_service_status",', '"service_id":"upload"}}'
            )
        return stream("Возможны ", "задержки.")

    trace = Trace(perf_counter())
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        llm = model.Model(client, trace, None)
        plan = await llm.plan("Есть ли проблемы с загрузкой?")
        assert plan.step.tool == "get_service_status"
        assert plan.step.service_id == "upload"
        answer = [part async for part in llm.generate("answer", "upload: degraded")]
    assert answer == ["Возможны ", "задержки."]
    assert trace.data["input_tokens"] == 140 and trace.data["output_tokens"] == 18
    assert all(
        e["cached_tokens"] == 12 and e["total_tokens"] == 79 for e in trace.data["events"]
    )
    assert all(event["ttft_ms"] is not None for event in trace.data["events"])


@pytest.mark.parametrize(
    ("reason", "error"),
    [("length", "limit_generation"), (None, "partial_generation")],
)
async def test_no_retry_after_text(monkeypatch, reason, error):
    monkeypatch.setattr(model, "PROVIDER", "vllm")
    transport = httpx.MockTransport(lambda request: stream("Часть", reason=reason))
    trace = Trace(perf_counter())
    async with httpx.AsyncClient(transport=transport) as client:
        llm = model.Model(client, trace, None)
        parts = llm.generate("answer", "Вопрос")
        assert await anext(parts) == "Часть"
        with pytest.raises(HTTPException) as interrupted:
            await anext(parts)
    assert interrupted.value.detail == error
    assert trace.data["llm_calls"] == 1


async def test_citation_without_an_answer_does_not_start_the_text_stream():
    docs = [{"citation": "[manual@v2]"}]

    async def tokens(*parts):
        for part in parts:
            yield part

    reference = tokens("[manual", "@v2]", " ")
    assert not [part async for part in filter_citations(reference, docs)]
    message = tokens("[manual@", "v2]", " Срок хранения", " истёк.")
    chunks = [part async for part in filter_citations(message, docs)]
    assert chunks == ["[manual@v2] Срок хранения", " истёк."]
