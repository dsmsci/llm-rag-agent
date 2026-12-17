"""PostgreSQL connections and schema installation."""

import os
from pathlib import Path

import psycopg
from psycopg.rows import dict_row


def connect():
    return psycopg.connect(
        os.environ["DATABASE_URL"],
        row_factory=dict_row,
        connect_timeout=3,
        options="-c statement_timeout=6000 -c lock_timeout=3000",
    )


def init():
    with connect() as conn:
        # Concurrent startup processes must install the schema one at a time.
        conn.execute("SELECT pg_advisory_xact_lock(31849)")
        conn.execute(Path(__file__).with_name("schema.sql").read_text())


def index_revision(encoder):
    """Check pgvector and the seed data in the same snapshot."""
    with connect() as conn:
        row = conn.execute(
            """SELECT index_version FROM rag_index
               WHERE encoder = %s AND ('[1]'::vector <-> '[1]'::vector) = 0""",
            (encoder,),
        ).fetchone()
    return row["index_version"] if row else None
