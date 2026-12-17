"""Private NimbusDesk HTTP service. Only the gateway knows its bearer token."""

import os
import secrets
from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException, Response
from psycopg import Connection

from nimbus.agent.actions import identity
from nimbus.api.contracts import (
    Account,
    Draft,
    ProposalID,
    Service,
    Status,
    Ticket,
    TicketID,
    User,
)
from nimbus.storage import domain as store
from nimbus.storage.db import connect

app = FastAPI(title="NimbusDesk internal service", version="1")
Space = Annotated[str, Header(alias="X-Space", pattern=r"^[A-Za-z0-9._:-]{1,128}$")]


def actor(
    authorization: Annotated[str, Header()],
    x_user_id: Annotated[str, Header()],
) -> User:
    secret = os.environ.get("DOMAIN_SECRET")
    if not secret or not secrets.compare_digest(
        authorization.encode(), f"Bearer {secret}".encode()
    ):
        raise HTTPException(401, "gateway_auth_required")
    return identity(x_user_id)


Actor = Annotated[User, Depends(actor)]


@app.get("/health")
def health() -> dict:
    store.check_database()
    if not os.getenv("DOMAIN_SECRET"):
        raise HTTPException(503, "gateway_auth_unconfigured")
    return {"ok": True}


@app.get("/account")
def account(space: Space, user: Actor) -> Account:
    result = store.account(space, user)
    if result is None:
        raise HTTPException(404, "account_not_found")
    return result


def _status(conn: Connection, space: str, user: User, service_id: Service) -> Status:
    result = store.service_status(conn, space, user, service_id)
    if result is None:
        raise HTTPException(404, "status_not_found")
    return result


@app.get("/statuses/{service_id}")
def service_status(space: Space, user: Actor, service_id: Service) -> Status:
    with connect() as conn:
        return _status(conn, space, user, service_id)


@app.get("/tickets/{ticket_id}")
def ticket(space: Space, user: Actor, ticket_id: TicketID) -> Ticket:
    result = store.ticket(space, user, ticket_id)
    # Do not let a caller distinguish other people's tickets from absent ones.
    if result is None:
        raise HTTPException(404, "ticket_not_found")
    return result


@app.post("/tickets")
def create_ticket(
    space: Space,
    user: Actor,
    draft: Draft,
    idempotency_key: Annotated[ProposalID, Header()],
    response: Response,
) -> Ticket:
    """Use the proposal ID as the retry key. Reject a changed owner or draft."""
    with connect() as conn:
        result = store.insert_ticket(conn, space, user, draft, idempotency_key)
        if result is None:
            raise HTTPException(409, "idempotency_conflict")
        saved, created = result
        if created:
            # Reject the write before commit. Retries keep the original ticket
            # even if the outage has ended since the first confirmation.
            if (
                draft.priority == "P1"
                and _status(conn, space, user, draft.service_id).status != "outage"
            ):
                raise HTTPException(409, "outage_not_confirmed")
            response.status_code = 201
        return saved
