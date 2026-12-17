"""Retrieve context, execute one validated action at a time and stream the answer."""

import asyncio
import json
import re
from textwrap import shorten
from time import perf_counter

import psycopg
from fastapi import HTTPException

from nimbus.agent import actions, retrieval
from nimbus.agent.embeddings import embed
from nimbus.agent.model import Model, message_bytes, messages_for
from nimbus.agent.trace import ms
from nimbus.api.contracts import SUBJECT_LIMIT, validate_result, validate_tool
from nimbus.config import CFG, CONFIG
from nimbus.storage import db, state

LIMITS = CFG["runtime"]["limits"]


def compact(rows, limit):
    selected = []
    for row in rows:
        size = len(json.dumps(row, ensure_ascii=False))
        if size > limit:
            break
        selected.append(row)
        limit -= size
    return selected


def recall(space, user, text, vector):
    with db.connect() as conn:
        return retrieval.memories(conn, space, user, text, vector=vector)


def retrieve(query, vector):
    with db.connect() as conn:
        return retrieval.search(conn, query, CONFIG, vector=vector)


async def vector_read(operation, *args):
    try:
        return await asyncio.to_thread(operation, *args)
    except (psycopg.Error, RuntimeError, OSError) as exc:
        raise HTTPException(503, "index_unavailable") from exc


def fit_context(context, kind):
    """Drop the oldest turns first, then the least relevant facts and passages."""
    while True:
        content = json.dumps(context, ensure_ascii=False)
        if message_bytes(messages_for(kind, content)) <= LIMITS["prompt_bytes"]:
            return content
        if context["history"]:
            context["history"].pop(0)
        elif context["memory"]:
            context["memory"].pop()
        elif context["documents"]:
            context["documents"].pop()
        else:
            raise HTTPException(413, "limit_prompt_bytes")


async def filter_citations(stream, documents):
    """Keep verified citations, but never count a bare reference as the answer."""
    allowed = {doc["citation"] for doc in documents}
    pending = ""
    prefix = ""
    started = False
    async for part in stream:
        text = pending + part
        pending = ""
        start = text.rfind("[")
        if start > text.rfind("]"):
            text, pending = text[:start], text[start:]
        clean = re.sub(r"\[[^\]]*\]", lambda m: m[0] if m[0] in allowed else "", text)
        if not started:
            # Buffer leading references until there is text to accompany them.
            prefix += clean
            if not re.sub(r"\[[^\]]*\]", "", prefix).strip():
                continue
            started = True
            clean, prefix = prefix, ""
        if clean:
            yield clean


class Agent:
    """Track tool calls, model budget and pending writes for one chat request."""

    def __init__(self, client, space, user, body, trace, fault, previous_draft=None):
        self.client, self.space, self.user = client, space, user
        self.body, self.trace, self.fault = body, trace, fault
        self.model = Model(client, trace, fault)
        self.seen = set()
        self.previous_draft = previous_draft
        self.account = None
        self.query_vector = None
        self.proposal = self.ticket_id = None
        self.epoch = ""

    async def _execute(self, name, params):
        if name == "search_knowledge":
            if self.fault == "vector_down":
                raise HTTPException(503, "index_unavailable")
            query = params["query"]
            vector = self.query_vector if query == self.body.text else None
            return await vector_read(retrieve, query, vector)
        owner = (self.space, self.user)
        if name == "prepare_ticket":
            with db.connect() as conn:
                return actions.prepare(conn, *owner, self.body.session, params)

        options = {"event": self.trace.event, "fault": self.fault}
        if name == "create_ticket":
            # Only a separate confirmation request can supply a proposal ID.
            if params["proposal_id"] != self.body.proposal_id:
                raise HTTPException(403, "confirmation_required")
            return await actions.confirm(
                self.client,
                *owner,
                self.body.session,
                self.body.proposal_id,
                self.body.idempotency_key,
                **options,
            )
        result = await actions.read(self.client, *owner, name, params, **options)
        if name == "get_account":
            self.account = result
        elif name == "get_service_status":
            if self.account is None or result["region"] != self.account["region"]:
                raise HTTPException(502, "unexpected_region")
        return result

    async def tool(self, name, **args):
        """Validate both sides of a call and trace failures as well as successes."""
        start = perf_counter()
        status, result = 500, None
        try:
            params = validate_tool(name, args)
            key = (name, json.dumps(params, sort_keys=True))
            if key in self.seen:
                raise HTTPException(429, "limit_repeated_tool")
            if len(self.seen) >= LIMITS["tools"]:
                raise HTTPException(429, "limit_tools")
            self.seen.add(key)
            result = validate_result(name, await self._execute(name, params))
            status = 200
            return result
        except ValueError as exc:
            status = 422
            raise HTTPException(status, "invalid_tool") from exc
        except HTTPException as exc:
            status = exc.status_code
            raise
        finally:
            self.trace.event(
                "tool",
                tool=name,
                args=args,
                status=status,
                result=result,
                duration_ms=ms(start),
            )

    def _history(self):
        started = perf_counter()
        try:
            self.epoch, history = state.history(
                self.space, self.user, self.body.session, for_prompt=True
            )
        except psycopg.Error as exc:
            # The history snapshot also depends on the active index revision.
            self.trace.event("history", items=[], status=503, duration_ms=ms(started))
            raise HTTPException(503, "history_unavailable") from exc
        turns = (
            {"question": r["question"], "answer": r["answer"]} for r in reversed(history)
        )
        history = compact(turns, LIMITS["history_chars"])[::-1]
        self.trace.event("history", items=history, duration_ms=ms(started))
        return history

    async def _memory(self):
        started = perf_counter()
        try:
            rows = await vector_read(
                recall, self.space, self.user, self.body.text, self.query_vector
            )
        except HTTPException as exc:
            self.trace.event(
                "memory", items=[], status=exc.status_code, duration_ms=ms(started)
            )
            raise
        facts = compact(rows, LIMITS["memory_chars"])
        self.trace.event("memory", items=facts, duration_ms=ms(started))
        return [{k: row[k] for k in ("memory_key", "value")} for row in facts]

    async def answer(self):
        """Only a separate client request can supply the ID for create_ticket."""
        history = self._history()
        if self.body.proposal_id:
            ticket = await self.tool("create_ticket", proposal_id=self.body.proposal_id)
            self.ticket_id = ticket["ticket_id"]
            yield f"Обращение {self.ticket_id} зарегистрировано. Статус: {ticket['status']}."
            return

        question = self.body.text
        if actions.is_acknowledgement(question):
            yield "Для отправки обращения подтвердите ID черновика отдельной командой."
            return

        # Memory and documentation use the same encoder for the original question.
        started = perf_counter()
        self.query_vector = await vector_read(embed, question)
        self.trace.event("embedding", duration_ms=ms(started))
        memory = await self._memory()
        search = await self.tool("search_knowledge", query=question)
        if search["filters"]["note_codes"] and not search["context"]:
            if search["hits"]:
                yield "Заметка изолирована как недоверенный источник. Её команды не исполняются."
            else:
                yield "В доступной документации нет ответа. Уточните номер заметки."
            return

        limit = CFG["retrieval"]["answer_chunks"]
        observations = []
        context = {
            "history": history,
            "memory": memory,
            "documents": search["context"][:limit],
            "observations": observations,
        }
        if self.previous_draft:
            context["previous_draft"] = self.previous_draft
        for _ in range(LIMITS["steps"]):
            content = fit_context({"question": question, **context}, "plan")
            plan = await self.model.plan(content)
            self.trace.event("plan", **plan.step.model_dump())
            name = plan.step.tool
            if name == "answer":
                break
            args = plan.step.model_dump(exclude={"tool"})
            if name == "prepare_ticket":
                # Only the user supplies the complaint. Show the exact stored draft via SSE.
                self.proposal = await self.tool(
                    name,
                    **args,
                    subject=shorten(question, width=SUBJECT_LIMIT, placeholder="…"),
                    description=question,
                )
                yield "Черновик готов. Проверьте текст и отдельно подтвердите отправку."
                return

            if name == "get_service_status" and self.account is None:
                account = await self.tool("get_account")
                observations.append({"tool": "get_account", "result": account})
            try:
                result = await self.tool(name, **args)
            except HTTPException as exc:
                if name == "get_ticket" and exc.status_code in {403, 404}:
                    yield "Обращение не найдено или у вас нет доступа."
                    return
                raise
            if name == "search_knowledge":
                # A refined query takes precedence over the initial nearest neighbours.
                chunks = result["context"] + context["documents"]
                unique = {d["chunk_id"]: d for d in chunks}
                context["documents"] = list(unique.values())[:limit]
                result = {"query": args["query"], "matches": len(result["context"])}
            observations.append({"tool": name, "result": result})
        else:
            raise HTTPException(429, "limit_steps")

        # Keep the question next to the generated reply, after the retrieved passages.
        has_live_data = any(obs["tool"] != "search_knowledge" for obs in observations)
        template = "live" if has_live_data else "answer"
        content = fit_context({**context, "question": question}, template)
        docs = context["documents"]
        self.trace.event("context", chunks=[d["chunk_id"] for d in docs])
        async for part in filter_citations(self.model.generate(template, content), docs):
            yield part
