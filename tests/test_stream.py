"""Use a real socket so the server observes client disconnects."""

import json
import os
import time
from uuid import uuid4

import pytest

from nimbus.agent.trace import safe
from nimbus.bench.harness import Run
from nimbus.sse import events


@pytest.fixture(scope="module")
def server(gateway):
    with Run("baseline") as run:
        yield run


def message(text="Сколько версий файла хранит Team?", session=None):
    return {
        "operation": "message",
        "user_id": "alice",
        "session": session or uuid4().hex,
        "text": text,
        "idempotency_key": uuid4().hex,
    }


@pytest.mark.parametrize("fault", ["429_once", "503_once", "timeout_once"])
def test_retry_before_content(server, fault):
    row = server.step(message(), fault)
    assert row["status"] == 200
    trace = row["trace"]
    assert trace["retries"] == 1
    assert trace["duration_ms"] >= trace["ttft_ms"] > 0
    assert row["client_duration_ms"] >= row["client_ttft_ms"] > 0
    calls = [event for event in trace["events"] if event["name"] == "llm"]
    assert calls[0]["ttft_ms"] is None
    assert calls[1]["ttft_ms"] is not None
    assert trace["input_tokens"] > 0


@pytest.mark.parametrize(
    ("fault", "error"),
    [
        ("invalid_tool", "invalid_model_command"),
        ("timeout", "model_unavailable"),
        ("503", "model_unavailable"),
        ("step_limit", "limit_steps"),
        ("vector_down", "index_unavailable"),
        ("partial", "partial_generation"),
        ("repeat_tool", "limit_repeated_tool"),
    ],
)
def test_failures_are_terminal(server, fault, error):
    step = message()
    result = server.step(step, fault)
    trace = result["trace"]
    assert trace["status"] == "failed" and trace["error"] == error
    if fault == "partial":
        assert result["answer"] and trace["retries"] == 0
        assert trace["ttft_ms"] is not None
    else:
        assert trace["ttft_ms"] is None and not result["answer"]
    replay = server.step(step)
    assert replay["request_id"] == result["request_id"] and not replay["answer"]
    assert replay["status"] == result["status"] and replay["error"] == error
    assert not server.history("alice", step["session"])


def test_http_tool_recovery(server):
    step = message("Какой у нас тариф?")
    result = server.step(step, "http_error_once")
    assert result["status"] == 200 and result["trace"]["retries"] == 1
    failed = server.step(message(step["text"]), "http_error")
    assert failed["trace"]["error"] == "domain_unavailable"


def test_replay_conflict_and_scope(server):
    step = message("Подготовь обращение: поиск не находит файл report.csv.")
    first = server.step(step)
    assert first["replay"] is False
    body = {key: step[key] for key in ("session", "text", "idempotency_key")}
    headers = {"Authorization": "Bearer " + os.environ["TOKEN_ALICE"]}
    response = server.client.post("/chat", json=body, headers=headers)
    start, text, proposal, finish = events(response.raise_for_status())
    assert start == ("start", {"request_id": first["request_id"], "replay": True})
    assert text == ("text", {"text": first["answer"]})
    assert proposal == ("proposal", first["proposal"])
    assert finish[0] == "finish" and finish[1]["status"] == 200
    assert len(server.history("alice", step["session"])) == 1
    assert server.step({**step, "text": "Другая команда"})["status"] == 409
    assert server.step({**step, "user_id": "anton"})["request_id"] != first["request_id"]


def test_disconnect_and_busy_session(server):
    step = message()
    body = {key: step[key] for key in ("session", "text", "idempotency_key")}
    headers = {"Authorization": "Bearer " + os.environ["TOKEN_ALICE"]}
    with server.client.stream(
        "POST", "/chat", json=body, headers={**headers, "X-Fault": "slow"}
    ) as response:
        stream = events(response)
        name, start = next(stream)
        assert name == "start"
        assert server.step(message(session=step["session"]))["status"] == 409
        assert server.step(message())["status"] == 200
    # Cancellation is recorded by the server after the client closes its socket.
    for _ in range(60):
        item = server.client.get("/requests/" + start["request_id"], headers=headers).json()
        if item["status"] != "running":
            break
        time.sleep(0.05)
    assert item["status"] == "cancelled" and item["ttft_ms"] is None
    assert not server.history("alice", step["session"])
    assert server.step(message(session=step["session"]))["status"] == 200


def test_redaction_preserves_memory_ids_with_numeric_prefix():
    memory_id = "79250140-4928-4f9a-8c57-9ae3c4429522"
    assert safe([memory_id, "+7 (900) 000-00-00"], []) == [memory_id, "[number]"]


def test_trace_redacts_secrets(server):
    token = os.environ["TOKEN_BORIS"]
    result = server.step(message("Что такое Team? token=" + token + " abc@demo.org"))
    raw = json.dumps(result["trace"])
    assert token not in raw and "abc@demo.org" not in raw and "redacted" in raw
