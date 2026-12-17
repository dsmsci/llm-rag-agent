"""HTTP boundary. No user-controlled tenant, scope, configuration or test hooks."""

import asyncio
import json
import logging
import os
from contextlib import asynccontextmanager
from time import perf_counter
from typing import Annotated, Self

import httpx
import psycopg
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import Field, model_validator

from nimbus.agent import actions, model, retrieval
from nimbus.agent.embeddings import encoder_id, encoder_ready
from nimbus.agent.engine import Agent
from nimbus.agent.trace import META, Trace, ms
from nimbus.api.contracts import ProposalID, StrictModel, User
from nimbus.config import CFG, PROVIDER, domain_url
from nimbus.storage import db, state

SPACE = os.getenv("APP_SPACE", "live")
LIMITS = CFG["runtime"]["limits"]
LOG = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app):
    state.recover(SPACE)
    async with httpx.AsyncClient(trust_env=False) as client:
        app.state.client = client
        app.state.slots = asyncio.Semaphore(LIMITS["parallel"])
        yield


app = FastAPI(title="NimbusDesk", lifespan=lifespan, version="1")


class Arrival:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            scope.setdefault("state", {})["started"] = perf_counter()
        await self.app(scope, receive, send)


app.add_middleware(Arrival)


def authenticated(authorization: Annotated[str | None, Header()] = None):
    return actions.authenticate(authorization)


Actor = Annotated[User, Depends(authenticated)]
Key = Annotated[str, Field(pattern=r"^[a-zA-Z0-9._:-]{1,120}$")]


class Chat(StrictModel):
    session: Key
    idempotency_key: Key
    text: str | None = Field(
        default=None,
        min_length=1,
        max_length=LIMITS["message_chars"],
        pattern=r"^[^\x00]+$",
    )
    proposal_id: ProposalID | None = None

    @model_validator(mode="after")
    def one_operation(self) -> Self:
        if bool(self.text) == bool(self.proposal_id):
            raise ValueError("Provide text or proposal_id")
        return self


class Memory(StrictModel):
    value: str = Field(min_length=1, max_length=400, pattern=r"^[^\x00]+$")


def injection(request):
    if SPACE.startswith("bench-"):
        return request.headers.get("X-Fault")
    return None


@app.get("/meta")
def meta():
    return META


@app.get("/health")
async def health():
    revision = None
    try:
        revision = await asyncio.to_thread(db.index_revision, encoder_id())
        postgres = True
    except psycopg.Error:
        postgres = False
    checks = {"postgres": postgres, "vector": bool(revision)}
    try:
        checks["domain"] = (
            await app.state.client.get(domain_url() + "/health", timeout=3)
        ).is_success
    except httpx.HTTPError:
        checks["domain"] = False
    checks["embedder"] = await encoder_ready(app.state.client)
    llm = PROVIDER != "mock" and await model.health(app.state.client)
    return {
        "ok": all(checks.values()),
        **checks,
        "llm": llm,
        "index_revision": revision,
        "config": META["config"],
        "commit": META["commit"],
        "model": META["weights"],
        "embedding_model": META["embedder"],
    }


@app.get("/memory")
def list_memory(user: Actor):
    with db.connect() as conn:
        return retrieval.list_memory(conn, SPACE, user)


@app.put("/memory/{key}")
def remember(key: Key, body: Memory, user: Actor):
    with db.connect() as conn:
        return retrieval.remember(conn, SPACE, user, key, body.value)


@app.delete("/memory/{key}")
def forget(key: Key, user: Actor, request: Request):
    with db.connect() as conn:
        result = retrieval.forget(
            conn, SPACE, user, key, stale=injection(request) == "stale_vector_memory"
        )
        if not result:
            raise HTTPException(404, "memory_not_found")
        return result


@app.get("/history/{session}")
def history(session: Key, user: Actor):
    return state.history(SPACE, user, session)[1]


@app.get("/requests")
def recent(user: Actor):
    return state.recent(SPACE, user)


@app.get("/requests/{request_id}")
def get_trace(request_id: str, user: Actor):
    trace = state.request_trace(SPACE, user, request_id)
    if trace is None:
        raise HTTPException(404, "not_found")
    return trace


def sse(name, payload):
    return f"event: {name}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


def finish_events(result):
    """Emit the same proposal and terminal status for an original request or replay."""
    frames = ""
    if result["status"] == 200 and result.get("proposal"):
        frames = sse("proposal", result["proposal"])
    fields = ("request_id", "status", "error", "ticket_id")
    return frames + sse("finish", {key: result.get(key) for key in fields})


async def replay(row):
    result = row["response"] or {
        "request_id": row["request_id"],
        "status": 503,
        "error": "worker_restart",
    }
    yield sse("start", {"request_id": row["request_id"], "replay": True})
    if row["status"] == "completed":
        yield sse("text", {"text": result["answer"]})
    yield finish_events(result)


async def stream(agent):
    """Stream one answer and record its outcome even if the client disconnects."""
    trace = agent.trace
    parts = []
    status, error, code = "cancelled", "disconnect", 499
    try:
        yield sse("start", {"request_id": trace.id, "replay": False})
        async with (
            asyncio.timeout_at(
                asyncio.get_running_loop().time()
                + LIMITS["deadline_s"]
                - (perf_counter() - trace.start)
            ),
            app.state.slots,
        ):
            trace.event("admit")
            async for chunk in agent.answer():
                if trace.data["ttft_ms"] is None and chunk.strip():
                    trace.data["ttft_ms"] = ms(trace.start)
                parts.append(chunk)
                yield sse("text", {"text": chunk})
            if trace.data["ttft_ms"] is None:
                raise HTTPException(502, "empty_generation")
        status, error, code = "completed", None, 200
    except TimeoutError:
        status, error, code = "failed", "limit_deadline", 504
    except HTTPException as exc:
        status, error, code = "failed", exc.detail, exc.status_code
    except Exception as exc:
        LOG.error("Request %s failed: %s", trace.id, type(exc).__name__)
        status, error, code = "failed", "internal_error", 500
    finally:
        trace.event(
            "delivery", fragments=len(parts), characters=sum(map(len, parts)), status=status
        )
        # No await here: persist cancellation even inside the ASGI cancel scope.
        result = state.finish(
            trace,
            status,
            error,
            agent.body,
            "".join(parts),
            agent.epoch,
            agent.proposal,
            agent.ticket_id,
            code,
        )
    yield finish_events(result)


@app.post("/chat")
async def chat(body: Chat, user: Actor, request: Request):
    trace = Trace(request.state.started)
    old, previous_draft = state.claim(SPACE, user, body, trace)
    agent = Agent(
        app.state.client, SPACE, user, body, trace, injection(request), previous_draft
    )
    return StreamingResponse(
        replay(old) if old else stream(agent),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
