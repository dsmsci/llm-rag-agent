"""Short transactions keep a slow model from holding database locks."""

import json
from time import perf_counter

from fastapi import HTTPException
from psycopg.types.json import Jsonb

from nimbus.agent import actions
from nimbus.agent.trace import digest, ms
from nimbus.storage import db


def recover(space):
    # Each space has exactly one worker. A restart cannot resume its old SSE streams.
    with db.connect() as conn:
        conn.execute(
            """UPDATE agent_requests SET status='failed',
                   trace=trace || '{"status":"failed","error":"worker_restart"}'::jsonb
               WHERE space=%s AND status='running'""",
            (space,),
        )


def claim(space, user, body, trace):
    """Reserve the session or return a finished request for an identical retry."""
    identity = (space, user.tenant_id, user.user_id)
    content = digest(body.model_dump_json().encode())
    with db.connect() as conn:
        conn.execute(
            """INSERT INTO dialogs (space,tenant_id,user_id,session)
               VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
            (*identity, body.session),
        )
        created = conn.execute(
            """INSERT INTO agent_requests
               (request_id,space,tenant_id,user_id,session,idempotency_key,body_hash,status,trace)
               VALUES (%s,%s,%s,%s,%s,%s,%s,'running',%s)
               ON CONFLICT DO NOTHING RETURNING request_id""",
            (
                trace.id,
                *identity,
                body.session,
                body.idempotency_key,
                content,
                Jsonb(trace.data),
            ),
        ).fetchone()
        if created:
            previous_draft = None
            if body.text and not actions.is_acknowledgement(body.text):
                previous_draft = actions.invalidate(conn, space, user, body.session)
            return None, previous_draft
        row = conn.execute(
            """SELECT * FROM agent_requests WHERE space=%s AND tenant_id=%s AND user_id=%s
               AND idempotency_key=%s""",
            (*identity, body.idempotency_key),
        ).fetchone()
        if not row:
            raise HTTPException(409, "session_busy")
        if row["body_hash"] != content:
            raise HTTPException(409, "idempotency_conflict")
        if row["status"] == "running":
            raise HTTPException(409, "already_running")
        return row, None


def epoch(conn, space, user):
    """Fingerprint the user's memory revisions and the current document index."""
    rows = conn.execute(
        """SELECT memory_id::text,version,deleted FROM memory_facts
           WHERE space=%s AND tenant_id=%s AND user_id=%s ORDER BY memory_id""",
        (space, user.tenant_id, user.user_id),
    ).fetchall()
    revision = conn.execute("SELECT index_version FROM rag_index").fetchone()
    return digest(json.dumps([rows, revision]).encode())


def history(space, user, session, *, for_prompt=False):
    """Keep completed turns visible to the user, but omit stale ones from prompts."""
    with db.connect() as conn:
        current = epoch(conn, space, user)
        rows = conn.execute(
            """SELECT m.question, m.answer, r.request_id, r.trace->'meta'->>'config' AS config
               FROM messages m JOIN agent_requests r USING (request_id)
               WHERE space=%s AND tenant_id=%s AND user_id=%s AND session=%s
                 AND status='completed' AND (%s OR memory_epoch=%s)
               ORDER BY created_at DESC LIMIT 50""",
            (space, user.tenant_id, user.user_id, session, not for_prompt, current),
        ).fetchall()
        return current, rows[::-1]


def finish(trace, status, error, body, answer, epoch_id, proposal, ticket_id, code):
    """Commit the trace and response together. Only completed turns enter history."""
    started = perf_counter()
    with db.connect() as conn:
        if status == "completed":
            conn.execute(
                "INSERT INTO messages VALUES (%s,%s,%s,%s)",
                (
                    trace.id,
                    epoch_id,
                    body.text or f"Подтверждение {body.proposal_id}",
                    answer,
                ),
            )
        payload = {
            "answer": answer if status == "completed" else "",
            "proposal": proposal,
            "ticket_id": ticket_id,
            "request_id": trace.id,
            "status": code,
            "error": error,
        }
        trace.event("persist", status=status, duration_ms=ms(started))
        conn.execute(
            "UPDATE agent_requests SET status=%s, response=%s, trace=%s WHERE request_id=%s",
            (status, Jsonb(payload), Jsonb(trace.finish(status, error)), trace.id),
        )
    return payload


def recent(space, user):
    with db.connect() as conn:
        return conn.execute(
            """SELECT request_id, created_at, status, session FROM agent_requests
               WHERE space=%s AND tenant_id=%s AND user_id=%s
               ORDER BY created_at DESC LIMIT 100""",
            (space, user.tenant_id, user.user_id),
        ).fetchall()


def request_trace(space, user, request_id):
    with db.connect() as conn:
        row = conn.execute(
            """SELECT trace FROM agent_requests
               WHERE space=%s AND tenant_id=%s AND user_id=%s AND request_id=%s""",
            (space, user.tenant_id, user.user_id, request_id),
        ).fetchone()
    return row["trace"] if row else None
