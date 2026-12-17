"""Contracts at the boundary between the agent and the ticket service."""

import asyncio
import os
from uuid import uuid4

import httpx
import pytest
from fastapi import HTTPException

from nimbus.agent import actions
from nimbus.api.contracts import validate_tool
from nimbus.storage import db, domain

DRAFT = {
    "service_id": "upload",
    "subject": "Сбой при отправке",
    "description": "Сервер отклонил отчёт.",
    "priority": "P2",
}


@pytest.mark.parametrize(
    ("name", "args"),
    [
        ("execute", {"command": "ls"}),
        ("get_account", {"tenant_id": "borealis"}),
        ("get_service_status", {"service_id": "unknown"}),
        ("get_ticket", {"ticket_id": "T100/../T200"}),
        ("create_ticket", {"proposal_id": "да"}),
        ("prepare_ticket", DRAFT | {"user_id": "anton"}),
    ],
)
def test_invalid_tool_call(name, args):
    with pytest.raises(ValueError):
        validate_tool(name, args)


@pytest.mark.parametrize(
    "change", [{"ticket_id": None}, {"user_id": "anton"}, {"tenant_id": "borealis"}]
)
async def test_gateway_rejects_malformed_or_foreign_ticket(gateway, change):
    ticket = {
        "ticket_id": "T777",
        "status": "open",
        "tenant_id": "aurora",
        "user_id": "alice",
    }
    payload = DRAFT | ticket | change
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json=payload))
    alice = actions.identity("alice")
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(HTTPException) as error:
            await actions.read(client, "test", alice, "get_ticket", {"ticket_id": "T777"})
    assert error.value.status_code == 502


def test_domain_requires_gateway_credentials(gateway):
    headers = {"Authorization": "Bearer fake", "X-User-Id": "alice", "X-Space": "test"}
    response = httpx.get(f"{gateway}/account", headers=headers, trust_env=False)
    assert response.status_code == 401


async def test_concurrent_confirmations_create_one_ticket(gateway):
    space = uuid4().hex
    alice = actions.identity("alice")
    with db.connect() as conn:
        domain.seed(conn, space)
        draft = actions.prepare(conn, space, alice, "s1", DRAFT)

    async with httpx.AsyncClient(base_url=gateway, trust_env=False) as client:
        args = (client, space, alice, "s1", draft["proposal_id"])
        first, second = await asyncio.gather(
            actions.confirm(*args, "a"), actions.confirm(*args, "b")
        )
        assert first == second
        headers = {
            "X-User-Id": "alice",
            "X-Space": space,
            "Idempotency-Key": draft["proposal_id"],
            "Authorization": "Bearer " + os.environ["DOMAIN_SECRET"],
        }
        changed = await client.post(
            "/tickets", headers=headers, json=DRAFT | {"priority": "P3"}
        )
        assert changed.status_code == 409

    with db.connect() as conn:
        created = conn.execute(
            "SELECT ticket_id FROM domain.tickets WHERE space=%s AND proposal_id IS NOT NULL",
            (space,),
        ).fetchall()
    assert created == [{"ticket_id": first["ticket_id"]}]
