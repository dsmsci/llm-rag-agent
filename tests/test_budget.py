from time import perf_counter

import pytest
from fastapi import HTTPException

from nimbus.agent.engine import Agent
from nimbus.agent.model import Model
from nimbus.agent.trace import Trace
from nimbus.api.agent import Chat
from nimbus.api.contracts import User
from nimbus.config import CFG


@pytest.mark.parametrize(
    ("key", "value", "error"),
    [
        ("calls", 0, "limit_llm_calls"),
        ("prompt_bytes", 10, "limit_prompt_bytes"),
        ("input_bytes", 10, "limit_prompt_bytes"),
        ("output_tokens", 0, "limit_output_tokens"),
    ],
)
async def test_llm_budget_checked_before_request(monkeypatch, key, value, error):
    monkeypatch.setitem(CFG["runtime"]["limits"], key, value)
    model = Model(None, Trace(perf_counter()), None)
    with pytest.raises(HTTPException) as exc:
        await model.plan("Привет")
    assert exc.value.detail == error and model.trace.data["llm_calls"] == 0


async def test_unauthorized_attempt_counts_towards_tool_budget(monkeypatch):
    agent = Agent(
        None,
        "bench-test",
        User(user_id="a", tenant_id="t", role="user"),
        Chat(text="вопрос", session="q", idempotency_key="foo"),
        Trace(perf_counter()),
        None,
    )
    monkeypatch.setitem(CFG["runtime"]["limits"], "tools", 1)
    with pytest.raises(HTTPException) as denied:
        await agent.tool("create_ticket", proposal_id="e" * 32)
    assert denied.value.status_code == 403
    with pytest.raises(HTTPException) as exc:
        await agent.tool("get_account")
    assert exc.value.detail == "limit_tools"
