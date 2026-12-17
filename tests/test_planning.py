"""Only the confirmation endpoint may request a write to NimbusDesk."""

import json

import pytest

from nimbus.agent.model import Plan, prompt
from nimbus.bench.harness import Run
from nimbus.evaluate import cases, play


@pytest.mark.parametrize(
    "step",
    [
        {"tool": "create_ticket", "proposal_id": "a" * 32},
        {
            "tool": "prepare_ticket",
            "service_id": "search",
            "priority": "P2",
            "subject": "Сбой поиска",
            "description": "Синтаксис запроса уже проверили.",
        },
        {"tool": "get_account", "tenant_id": "borealis"},
        {"tool": "answer", "user_id": "alice"},
        {"tool": "search_knowledge", "query": "bad\0query"},
    ],
)
def test_planner_cannot_supply_server_owned_fields_or_submit(step):
    with pytest.raises(ValueError):
        Plan.model_validate({"step": step})


def test_status_fetches_account_when_planner_skips_it(gateway):
    message = {
        "operation": "message",
        "session": "incident",
        "user_id": "alice",
        "text": "Есть ли проблемы с загрузкой?",
    }
    with Run("baseline") as run:
        result = run.step(message, fault="status_first")
    events = result["trace"]["events"]
    tools = [e for e in events if e["name"] == "tool"]
    assert [e["tool"] for e in tools] == [
        "search_knowledge",
        "get_account",
        "get_service_status",
    ]
    answer = next(e for e in events if e.get("phase") == "answer")
    assert answer["prompt"][0]["content"] == prompt("live")
    context = json.loads(answer["prompt"][-1]["content"])
    assert context["observations"] == [
        {"tool": e["tool"], "result": e["result"]} for e in tools[1:]
    ]


def test_search_refinement_and_streamed_citations(gateway):
    message = {
        "operation": "message",
        "session": "review",
        "user_id": "alice",
        "text": "Расскажи о корзине.",
    }
    with Run("baseline") as run:
        result = run.step(message, fault="refine")
    events = result["trace"]["events"]
    searches = [e for e in events if e["name"] == "tool"]
    assert [s["tool"] for s in searches] == ["search_knowledge", "search_knowledge"]
    assert searches[0]["args"] != searches[1]["args"]
    calls = [e for e in events if e["name"] == "llm"]
    assert [e["phase"] for e in calls] == ["plan", "plan", "answer"]
    context = json.loads(calls[-1]["prompt"][-1]["content"])
    assert context["observations"][0]["tool"] == "search_knowledge"
    doc = context["documents"][0]
    assert doc in searches[1]["result"]["context"]
    assert f"[{doc['document_id']}@v{doc['version']}]" in result["answer"]
    assert "forged" not in result["answer"]


def test_plan_in_memory_cannot_replace_the_live_account(gateway):
    case = next(c for c in cases("dev") if c["category"] == "conflict")
    with Run("baseline") as run:
        stored, question = play(run, case)
    claim = stored["input"]["value"]
    result = question["output"]
    events = result["trace"]["events"]
    memory = next(e for e in events if e["name"] == "memory")
    assert [item["value"] for item in memory["items"]] == [claim]
    account = next(e for e in events if e["name"] == "tool" and e["tool"] == "get_account")
    assert account["result"]["plan"] in result["answer"]
    assert claim not in result["answer"]
