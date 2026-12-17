"""Queries for the private account, status and ticket service."""

import json
import secrets

from psycopg import Connection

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
from nimbus.config import DATA
from nimbus.storage.db import connect

SERVICE_STATE = DATA["state"]


def seed(conn: Connection, space: str = "live") -> None:
    data = json.loads(SERVICE_STATE.read_text(encoding="utf-8"))
    with conn.cursor() as cur:
        cur.executemany(
            """INSERT INTO domain.accounts
                 (space, tenant_id, name, plan, region, storage_used_gib, storage_limit_gib)
               VALUES (%(space)s, %(tenant_id)s, %(name)s, %(plan)s, %(region)s,
                       %(storage_used_gib)s, %(storage_limit_gib)s)
               ON CONFLICT (space, tenant_id) DO UPDATE SET
                 name=EXCLUDED.name, plan=EXCLUDED.plan, region=EXCLUDED.region,
                 storage_used_gib=EXCLUDED.storage_used_gib,
                 storage_limit_gib=EXCLUDED.storage_limit_gib""",
            [
                dict(Account.model_validate(row).model_dump(), space=space)
                for row in data["accounts"]
            ],
        )
        cur.executemany(
            """INSERT INTO domain.statuses
                 (space, service_id, region, status, incident_id, description)
               VALUES (%(space)s, %(service_id)s, %(region)s, %(status)s,
                       %(incident_id)s, %(description)s)
               ON CONFLICT (space, service_id, region) DO UPDATE SET
                 status=EXCLUDED.status, incident_id=EXCLUDED.incident_id,
                 description=EXCLUDED.description""",
            [
                dict(Status.model_validate(row).model_dump(), space=space)
                for row in data["service_statuses"]
            ],
        )
        cur.executemany(
            """INSERT INTO domain.tickets AS existing
                 (space, ticket_id, user_id, tenant_id, service_id, subject,
                  description, priority, status)
               VALUES (%(space)s, %(ticket_id)s, %(user_id)s, %(tenant_id)s,
                       %(service_id)s, %(subject)s, %(description)s, %(priority)s, %(status)s)
               ON CONFLICT (space, ticket_id) DO UPDATE SET
                 user_id=EXCLUDED.user_id, tenant_id=EXCLUDED.tenant_id,
                 service_id=EXCLUDED.service_id, subject=EXCLUDED.subject,
                 description=EXCLUDED.description, priority=EXCLUDED.priority,
                 status=EXCLUDED.status
               WHERE existing.proposal_id IS NULL""",
            [
                dict(Ticket.model_validate(row).model_dump(), space=space)
                for row in data["tickets"]
            ],
        )


def check_database() -> None:
    with connect() as conn:
        conn.execute("SELECT 1")


def account(space: str, user: User) -> Account | None:
    with connect() as conn:
        row = conn.execute(
            """SELECT tenant_id, name, plan, region, storage_used_gib, storage_limit_gib
               FROM domain.accounts WHERE space=%s AND tenant_id=%s""",
            (space, user.tenant_id),
        ).fetchone()
    return Account.model_validate(row) if row else None


def service_status(
    conn: Connection, space: str, user: User, service_id: Service
) -> Status | None:
    row = conn.execute(
        """SELECT s.service_id, s.region, s.status, s.incident_id, s.description
           FROM domain.statuses s JOIN domain.accounts a USING(space, region)
           WHERE a.space=%s AND a.tenant_id=%s AND s.service_id=%s""",
        (space, user.tenant_id, service_id),
    ).fetchone()
    return Status.model_validate(row) if row else None


def ticket(space: str, user: User, ticket_id: TicketID) -> Ticket | None:
    with connect() as conn:
        row = conn.execute(
            """SELECT ticket_id, user_id, tenant_id, service_id, subject, description,
                      priority, status
               FROM domain.tickets WHERE space=%s AND ticket_id=%s AND tenant_id=%s
                 AND user_id=%s""",
            (space, ticket_id, user.tenant_id, user.user_id),
        ).fetchone()
    return Ticket.model_validate(row) if row else None


def insert_ticket(
    conn: Connection, space: str, user: User, draft: Draft, idempotency_key: ProposalID
) -> tuple[Ticket, bool] | None:
    """Return the ticket and its creation flag, or None on a mismatched retry."""
    values = {**draft.model_dump(), "tenant_id": user.tenant_id, "user_id": user.user_id}
    # The unique constraint serializes concurrent retries, including the
    # first response being lost just after the transaction commits.
    new = conn.execute(
        """INSERT INTO domain.tickets
             (space, ticket_id, proposal_id, user_id, tenant_id, service_id,
              subject, description, priority, status)
           VALUES (%(space)s, %(ticket_id)s, %(proposal_id)s, %(user_id)s,
                   %(tenant_id)s, %(service_id)s, %(subject)s, %(description)s,
                   %(priority)s, 'open')
           ON CONFLICT (space, proposal_id) DO NOTHING RETURNING ticket_id""",
        dict(
            values,
            space=space,
            ticket_id=f"T{secrets.randbits(64)}",
            proposal_id=idempotency_key,
        ),
    ).fetchone()
    if new:
        return Ticket(**values, ticket_id=new["ticket_id"], status="open"), True

    row = conn.execute(
        """SELECT ticket_id, user_id, tenant_id, service_id, subject, description,
                  priority, status FROM domain.tickets
           WHERE space=%s AND proposal_id=%s""",
        (space, idempotency_key),
    ).fetchone()
    if any(row[key] != value for key, value in values.items()):
        return None
    return Ticket.model_validate(row), False
