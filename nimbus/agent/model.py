"""Streaming vLLM client with a request-wide budget and bounded retries."""

import asyncio
import json
import os
from collections.abc import AsyncIterator
from functools import cache
from time import perf_counter
from typing import Literal

import httpx
from fastapi import HTTPException
from pydantic import Field, field_validator

from nimbus.agent.trace import ms
from nimbus.api.contracts import StatusQuery, StrictModel, TicketOptions, TicketQuery
from nimbus.config import BASE_URL, CFG, MODEL, PROVIDER, ROOT

PARAMS = CFG["model"]
LIMITS = CFG["runtime"]["limits"]


class Action(StrictModel):
    # Put the operation name before the arguments in every generated command.
    tool: str


class Lookup(Action):
    tool: Literal["search_knowledge"]
    query: str = Field(min_length=1, max_length=512)

    @field_validator("query")
    @classmethod
    def validate_query(cls, value: str) -> str:
        if "\0" in value:
            raise ValueError("Invalid text for PostgreSQL")
        return value


class Account(Action):
    tool: Literal["get_account"]


class Status(StatusQuery, Action):
    tool: Literal["get_service_status"]


class Ticket(TicketQuery, Action):
    tool: Literal["get_ticket"]


class Propose(TicketOptions, Action):
    tool: Literal["prepare_ticket"]


class Answer(Action):
    tool: Literal["answer"]


class Plan(StrictModel):
    """The model may propose a ticket. Only the authenticated client can submit it."""

    step: Lookup | Account | Status | Ticket | Propose | Answer


@cache
def prompt(kind):
    """Combine shared answer instructions with the task-specific guidance."""
    templates = {
        "plan": ("agent",),
        "answer": ("final_answer", "answer_grounding"),
        "live": ("final_answer", "live"),
        "judge": ("judge",),
    }
    return "\n\n".join(
        (ROOT / "prompts" / f"{name}.md").read_text(encoding="utf-8").strip()
        for name in templates[kind]
    )


def messages_for(kind, content):
    return [
        {"role": "system", "content": prompt(kind)},
        {"role": "user", "content": content},
    ]


def message_bytes(messages):
    return len(json.dumps(messages, ensure_ascii=False).encode())


def headers():
    key = os.getenv("LLM_API_KEY")
    return {"Authorization": f"Bearer {key}"} if key else {}


async def health(client):
    try:
        response = await client.get(f"{BASE_URL}/models", headers=headers(), timeout=3)
        response.raise_for_status()
        return any(r["id"] == MODEL for r in response.json()["data"])
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        return False


async def _stream(client, payload, stats):
    async with client.stream(
        "POST",
        f"{BASE_URL}/chat/completions",
        headers=headers(),
        json=payload,
        timeout=PARAMS["timeout_s"],
    ) as response:
        response.raise_for_status()
        finish_reason = None
        async for line in response.aiter_lines():
            if not line.startswith("data:"):
                continue
            raw = line.removeprefix("data:").strip()
            if raw == "[DONE]":
                # vLLM sends a separate usage packet after the final choice.
                if finish_reason == "length":
                    raise HTTPException(422, "limit_generation")
                if finish_reason == "stop":
                    return
                break
            packet = json.loads(raw)
            if not isinstance(packet, dict) or packet.get("error"):
                raise httpx.RemoteProtocolError("invalid_stream_packet")
            usage = packet.get("usage")
            if usage:
                details = usage.get("prompt_tokens_details") or {}
                stats.update(
                    input_tokens=usage.get("prompt_tokens"),
                    output_tokens=usage.get("completion_tokens"),
                    total_tokens=usage.get("total_tokens"),
                    cached_tokens=details.get("cached_tokens"),
                )
            for part in packet.get("choices", []):
                text = part.get("delta", {}).get("content")
                if text:
                    if not isinstance(text, str) or "\0" in text:
                        raise httpx.RemoteProtocolError("invalid_text")
                    yield text
                if reason := part.get("finish_reason"):
                    finish_reason = reason
        raise httpx.RemoteProtocolError("unfinished_stream")


class Model:
    def __init__(self, client, trace, fault):
        self.client = client
        self.trace = trace
        self.fault = fault
        self.remaining = LIMITS["output_tokens"]
        self.input_bytes = 0

    async def _provider(self, kind, payload, stats, attempt):
        if PROVIDER == "mock":
            from tests.provider import simulate

            async for text in simulate(kind, payload, stats, self.fault, attempt):
                yield text
        else:
            async for text in _stream(self.client, payload, stats):
                yield text

    async def generate(self, template, content) -> AsyncIterator[str]:
        """Retry transient failures only until the first fragment has been yielded."""
        messages = messages_for(template, content)
        kind = "plan" if template == "plan" else "answer"
        size = message_bytes(messages)
        for attempt in range(PARAMS["attempts"]):
            if self.trace.data["llm_calls"] >= LIMITS["calls"]:
                raise HTTPException(429, "limit_llm_calls")
            self.input_bytes += size
            if size > LIMITS["prompt_bytes"] or self.input_bytes > LIMITS["input_bytes"]:
                raise HTTPException(413, "limit_prompt_bytes")
            maximum = min(PARAMS[f"{kind}_output"], self.remaining)
            if maximum <= 0:
                raise HTTPException(422, "limit_output_tokens")
            self.remaining -= maximum
            payload = dict(
                model=MODEL,
                temperature=PARAMS["temperature"],
                seed=PARAMS["seed"],
                stream=True,
                stream_options={"include_usage": True},
                messages=messages,
                max_tokens=maximum,
            )
            if kind == "plan":
                schema = {
                    "name": "plan",
                    "strict": True,
                    "schema": Plan.model_json_schema(),
                }
                payload["response_format"] = {"type": "json_schema", "json_schema": schema}
            stats = dict(
                input_tokens=None, output_tokens=None, ttft_ms=None, status="cancelled"
            )
            started = perf_counter()
            sent = False
            try:
                async with asyncio.timeout(PARAMS["timeout_s"]):
                    async for token in self._provider(kind, payload, stats, attempt):
                        if stats["ttft_ms"] is None and token.strip():
                            stats["ttft_ms"] = ms(started)
                        sent = True
                        yield token
                if not sent:
                    raise httpx.RemoteProtocolError("empty")
                stats["status"] = 200
                return
            except httpx.HTTPStatusError as exc:
                stats["status"] = exc.response.status_code
                if stats["status"] < 500 and stats["status"] != 429:
                    raise HTTPException(502, "provider_rejected") from exc
            except (TimeoutError, httpx.TimeoutException):
                stats["status"] = "timeout"
            except (httpx.TransportError, ValueError, KeyError, TypeError, AttributeError):
                stats["status"] = "broken_stream"
            except HTTPException as exc:
                stats["status"] = exc.detail
                raise
            finally:
                self.trace.event(
                    "llm",
                    phase=kind,
                    model=MODEL,
                    prompt=messages,
                    temperature=PARAMS["temperature"],
                    seed=PARAMS["seed"],
                    max_tokens=maximum,
                    input_bytes=size,
                    retry=attempt,
                    duration_ms=ms(started),
                    cost=None,
                    cost_reason="local model",
                    **stats,
                )
            if sent:
                raise HTTPException(502, "partial_generation")
            if attempt + 1 < PARAMS["attempts"]:
                await asyncio.sleep(PARAMS["backoff_s"] * 2**attempt)
        raise HTTPException(503, "model_unavailable")

    async def plan(self, content: str) -> Plan:
        raw = "".join([part async for part in self.generate("plan", content)])
        try:
            return Plan.model_validate_json(raw)
        except ValueError as exc:
            raise HTTPException(422, "invalid_model_command") from exc
