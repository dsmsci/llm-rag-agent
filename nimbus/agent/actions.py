"""Authenticated tool calls and the user-facing half of ticket creation."""

import asyncio
import json
import os
import re
import secrets
from functools import lru_cache
from time import perf_counter
from uuid import uuid4

import httpx
from fastapi import HTTPException
from psycopg import Connection
from psycopg.types.json import Jsonb

from nimbus.api.contracts import Proposal, User, validate_result, validate_tool
from nimbus.config import CFG, DATA, domain_url
from nimbus.storage.db import connect


@lru_cache(maxsize=1)
def _directory() -> dict[str, User]:
    path = DATA["state"]
    records = json.loads(path.read_text(encoding="utf-8"))["identities"]
    return {row["user_id"]: User.model_validate(row) for row in records}


def users() -> list[User]:
    return list(_directory().values())


def identity(user_id: str) -> User:
    if user_id not in _directory():
        raise HTTPException(401, "unknown_identity")
    return _directory()[user_id]


def authenticate(authorization: str | None) -> User:
    scheme, _, value = (authorization or "").partition(" ")
    if scheme.lower() == "bearer" and value and value.isascii():
        matches = []
        for user in users():
            token = os.getenv(f"TOKEN_{user.user_id.upper()}", "")
            if token and secrets.compare_digest(value.encode(), token.encode()):
                matches.append(user)
        if len(matches) == 1:
            return matches[0]
    raise HTTPException(401, "invalid_token", headers={"WWW-Authenticate": "Bearer"})


def is_acknowledgement(text: str) -> bool:
    """A brief reply neither authorizes a write nor changes its proposed content."""
    return len(text) <= 24 and bool(
        re.fullmatch(
            r"(?:да|хорошо|ок|согласен|согласна|отправляй)(?:[\s!.,]+(?:хорошо|ок))?[\s!.,]*",
            text,
            re.I,
        )
    )


def invalidate(conn: Connection, space: str, user: User, session: str) -> dict | None:
    """Expose the old service and priority for edits, never a confirmation ID."""
    return conn.execute(
        """UPDATE proposals SET status='superseded'
           WHERE space=%s AND tenant_id=%s AND user_id=%s AND session=%s
             AND status='pending'
           RETURNING draft->>'service_id' AS service_id, draft->>'priority' AS priority""",
        (space, user.tenant_id, user.user_id, session),
    ).fetchone()


def prepare(conn: Connection, space: str, user: User, session: str, draft: dict) -> dict:
    content = validate_tool("prepare_ticket", draft)
    proposal = Proposal(proposal_id=uuid4().hex, **content)
    with conn.transaction():
        invalidate(conn, space, user, session)
        conn.execute(
            """INSERT INTO proposals
                 (space, tenant_id, user_id, session, proposal_id, draft, status)
               VALUES (%s, %s, %s, %s, %s, %s, 'pending')""",
            (
                space,
                user.tenant_id,
                user.user_id,
                session,
                proposal.proposal_id,
                Jsonb(content),
            ),
        )
    return proposal.model_dump()


def _authorize(space: str, user: User, session: str, proposal_id: str, key: str) -> dict:
    """Bind the client's retry key to a specific draft owned by this user."""
    if not key.strip() or len(key) > 256 or "\0" in key:
        raise HTTPException(422, "invalid_idempotency_key")
    owner = (space, user.tenant_id, user.user_id)
    with connect() as conn, conn.transaction():
        row = conn.execute(
            """SELECT draft, status FROM proposals
               WHERE space=%s AND tenant_id=%s AND user_id=%s AND session=%s
                 AND proposal_id=%s FOR UPDATE""",
            (*owner, session, proposal_id),
        ).fetchone()
        if not row:
            raise HTTPException(404, "proposal_not_found")
        if row["status"] == "superseded":
            raise HTTPException(409, "proposal_superseded")
        conn.execute(
            """INSERT INTO action_confirmations
                 (space, tenant_id, user_id, idempotency_key, proposal_id)
               VALUES (%s, %s, %s, %s, %s) ON CONFLICT DO NOTHING""",
            (*owner, key, proposal_id),
        )
        saved = conn.execute(
            """SELECT proposal_id FROM action_confirmations
               WHERE space=%s AND tenant_id=%s AND user_id=%s AND idempotency_key=%s""",
            (*owner, key),
        ).fetchone()
        if saved["proposal_id"] != proposal_id:
            raise HTTPException(409, "idempotency_conflict")
        # Commit the user's decision before the network call. No database lock
        # is held while waiting for the ticket service or during a retry.
        conn.execute(
            """UPDATE proposals SET status='confirmed'
               WHERE space=%s AND proposal_id=%s""",
            (space, proposal_id),
        )
        return row["draft"]


def _check_owner(name: str, args: dict, result: dict, user: User) -> None:
    if result.get("tenant_id", user.tenant_id) != user.tenant_id:
        raise HTTPException(502, "unexpected_tenant")
    if name == "get_service_status" and result["service_id"] != args["service_id"]:
        raise HTTPException(502, "unexpected_service")
    if name == "get_ticket" and result["ticket_id"] != args["ticket_id"]:
        raise HTTPException(502, "unexpected_ticket")
    if name in {"get_ticket", "create_ticket"} and result["user_id"] != user.user_id:
        raise HTTPException(502, "unexpected_owner")


async def _request(
    client: httpx.AsyncClient,
    space: str,
    user: User,
    name: str,
    args: dict,
    path: str,
    *,
    event,
    fault: str | None,
    draft: dict | None = None,
) -> dict:
    secret = os.environ["DOMAIN_SECRET"]
    headers = {
        "Authorization": f"Bearer {secret}",
        "X-User-Id": user.user_id,
        "X-Space": space,
    }
    method = "POST" if draft else "GET"
    if draft:
        # Distinct client keys for one proposal must still map to one write.
        headers["Idempotency-Key"] = args["proposal_id"]
    url = domain_url() + path
    settings = CFG["runtime"]["tools"]
    timeout = settings["timeout_s"]
    if space == "live":
        fault = None
    for attempt in range(settings["attempts"]):
        start = perf_counter()
        status = "cancelled"
        try:
            if fault == "http_error" or (fault == "http_error_once" and not attempt):
                status = 503
                raise httpx.TransportError("simulated failure")
            async with (
                asyncio.timeout(timeout),
                client.stream(
                    method, url, json=draft, headers=headers, timeout=timeout
                ) as response,
            ):
                status = response.status_code
                if status in {403, 404, 409, 422}:
                    raise HTTPException(status, "tool_denied_or_unavailable")
                if status == 429 or status >= 500:
                    raise httpx.TransportError("retryable status")
                if not response.is_success:
                    raise HTTPException(502, "domain_protocol_error")
                if fault == "lost_write_response_once" and draft and status == 201:
                    # The service sends 201 only after COMMIT. Close the stream
                    # here, before reading any bytes of the ticket payload.
                    status = "lost_response"
                    raise httpx.RemoteProtocolError("write result lost")
                await response.aread()
                result = validate_result(name, response.json())
                _check_owner(name, args, result, user)
                if draft and any(result[key] != value for key, value in draft.items()):
                    raise HTTPException(502, "unexpected_ticket_content")
                return result
        except (TimeoutError, httpx.TimeoutException):
            status = "timeout"
        except httpx.TransportError:
            if status == "cancelled":
                status = "transport_error"
        except ValueError as exc:
            status = "invalid_result"
            raise HTTPException(502, "invalid_domain_result") from exc
        finally:
            if event:
                event(
                    "http",
                    tool=name,
                    args=args,
                    status=status,
                    retry=attempt,
                    duration_ms=round((perf_counter() - start) * 1000, 3),
                )
        if attempt + 1 < settings["attempts"]:
            await asyncio.sleep(settings["backoff_s"] * 2**attempt)
    raise HTTPException(503, "domain_unavailable")


async def read(
    client: httpx.AsyncClient,
    space: str,
    user: User,
    name: str,
    args: dict,
    *,
    event=None,
    fault: str | None = None,
) -> dict:
    params = validate_tool(name, args)
    match name:
        case "get_account":
            path = "/account"
        case "get_service_status":
            path = f"/statuses/{params['service_id']}"
        case "get_ticket":
            path = f"/tickets/{params['ticket_id']}"
        case _:
            raise ValueError("read_only_tool_required")
    return await _request(client, space, user, name, params, path, event=event, fault=fault)


async def confirm(
    client: httpx.AsyncClient,
    space: str,
    user: User,
    session: str,
    proposal_id: str,
    idempotency_key: str,
    *,
    event=None,
    fault: str | None = None,
) -> dict:
    args = validate_tool("create_ticket", {"proposal_id": proposal_id})
    draft = _authorize(space, user, session, args["proposal_id"], idempotency_key)
    return await _request(
        client,
        space,
        user,
        "create_ticket",
        args,
        "/tickets",
        event=event,
        fault=fault,
        draft=draft,
    )
