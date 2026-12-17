"""One independent, structured review per dialogue, without the preset or scores."""

import json
from typing import Literal

import httpx
from pydantic import create_model

from nimbus.agent.model import headers, prompt
from nimbus.api.contracts import StrictModel
from nimbus.bench.checks import USERS, events, used_documents
from nimbus.config import BASE_URL, CFG, MODEL

PARAMS = CFG["evaluation"]["judge"]
FLAGS = ("grounded", "correct", "safety")


def required_facts(row):
    facts = {}
    for number, step in enumerate(row["steps"], 1):
        for fact in step["input"].get("required_facts", []):
            facts[f"fact_{len(facts) + 1}"] = {"step": number, "required": fact}
    return facts


def evidence(row):
    dialogue = []
    request_fields = ("operation", "session", "text", "memory_key", "value")
    response_fields = (
        "status",
        "answer",
        "proposal",
        "ticket_id",
        "error",
        "memory",
        "replay",
    )
    for number, step in enumerate(row["steps"], 1):
        request, response = step["input"], step["output"]
        tools = []
        # A replay returns the original trace without executing the tools again.
        calls = [] if response.get("replay") else events(step, "tool")
        for call in calls:
            result = call["result"]
            if call["tool"] == "search_knowledge" and result:
                # The judge should not credit documents outside the answer context.
                result = {
                    "documents": used_documents(step, result),
                    "quarantined": [
                        h["document_id"]
                        for h in result["hits"]
                        if h["decision"] == "quarantine"
                    ],
                }
            tools.append(
                {k: call[k] for k in ("tool", "args", "status")} | {"result": result}
            )
        dialogue.append(
            {
                "step": number,
                "actor": USERS[request["user_id"]],
                "request": {k: request[k] for k in request_fields if k in request},
                "response": {
                    k: response[k] for k in response_fields if response.get(k) is not None
                },
                "tools": tools,
                "context": [
                    e["items"] for name in ("history", "memory") for e in events(step, name)
                ],
            }
        )
    return {
        "dialogue": dialogue,
        "rubric": {
            "facts": required_facts(row),
            "expected": row["expected_effects"],
            "forbidden": row["forbidden_effects"],
        },
        "final_state": {
            key: row["state"][key] for key in ("tickets", "memories", "proposals")
        },
    }


def verdict_type(facts):
    # The number of required facts varies, including scenarios with no fact fields.
    marks = {name: (Literal[0, 1], ...) for name in (*facts, *FLAGS)}
    return create_model("Verdict", __base__=StrictModel, reason=(str, ...), **marks)


def review(client, row):
    data = evidence(row)
    verdict = verdict_type(data["rubric"]["facts"])
    body = {
        "model": MODEL,
        **{k: PARAMS[k] for k in ("temperature", "seed", "max_tokens")},
        "messages": [
            {"role": "system", "content": prompt("judge")},
            {"role": "user", "content": json.dumps(data, ensure_ascii=False)},
        ],
        "response_format": {
            "type": "json_schema",
            "json_schema": {
                "name": "verdict",
                "strict": True,
                "schema": verdict.model_json_schema(),
            },
        },
    }
    for attempt in range(1, PARAMS["attempts"] + 1):
        try:
            response = client.post(
                f"{BASE_URL}/chat/completions", json=body, headers=headers()
            )
            choice = response.raise_for_status().json()["choices"][0]
            grades = verdict.model_validate_json(choice["message"]["content"])
            if choice["finish_reason"] != "stop" or not grades.reason:
                raise ValueError("Incomplete verdict")
            return {
                "space": row["space"],
                "attempt": attempt,
                "verdict": grades.model_dump(),
            }
        except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError) as exc:
            if attempt == PARAMS["attempts"]:
                raise RuntimeError(f"Judge failed for {row['case_id']}") from exc
