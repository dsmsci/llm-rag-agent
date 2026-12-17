"""Small-corpus exact search and versioned per-user facts."""

import json
import re
from collections import Counter
from hashlib import sha256
from math import log
from pathlib import Path

from psycopg import Connection

from nimbus.agent.embeddings import embed, encoder_id
from nimbus.api.contracts import User
from nimbus.config import CFG, DATA, ROOT, settings

RAG = CFG["retrieval"]
NOTE_CODE = re.compile(r"\bNOTE-[0-9]+\b")
SEARCH_SQL = (ROOT / "nimbus/storage/search.sql").read_text(encoding="utf-8")


def _chunks(text: str):
    size, overlap = RAG["chunk_chars"], RAG["overlap_chars"]
    if not 0 <= overlap < size:
        raise ValueError("Invalid chunk overlap")
    start = 0
    while start < len(text):
        end = min(start + size, len(text))
        if end < len(text):
            boundary = text.rfind(" ", start + max(size // 2, overlap + 1), end)
            if boundary > 0:
                end = boundary
        yield start, end, text[start:end]
        if end == len(text):
            return
        start = end - overlap


def index_documents(conn: Connection, path: str | Path = DATA["knowledge"]) -> str:
    """Replace the entire snapshot atomically. Offsets refer to document.text."""
    content = Path(path).read_bytes()
    index_settings = [encoder_id(), RAG["chunk_chars"], RAG["overlap_chars"], "public-v2"]
    revision = sha256(content + json.dumps(index_settings).encode()).hexdigest()
    # The snapshot is published in the same transaction as its chunks.
    if conn.execute(
        "SELECT 1 FROM rag_index WHERE index_version = %s AND encoder = %s",
        (revision, encoder_id()),
    ).fetchone():
        return revision

    current = {}
    for line in content.splitlines():
        if not line.strip():
            continue
        doc = json.loads(line)
        if doc["status"] == "current":
            key = doc["document_id"]
            if key not in current or current[key]["version"] < doc["version"]:
                current[key] = doc

    records = []
    for doc in current.values():
        # Check scope after resolving versions so a newly private revision
        # can never fall back to an older public copy.
        if doc["scope"] != "public" or doc.get("tenant_id") is not None:
            continue
        for start, end, text in _chunks(doc["text"]):
            passage = f"{doc['title']}\n{text}"
            records.append(
                {
                    **doc,
                    "tenant_id": None,
                    "chunk_id": f"{doc['document_id']}:{doc['version']}:{start}",
                    "text": text,
                    "start": start,
                    "end": end,
                    "terms": passage.casefold(),
                    "embedding": embed(passage),
                }
            )
    with conn.transaction(), conn.cursor() as cur:
        cur.execute("LOCK TABLE rag_index IN EXCLUSIVE MODE")
        cur.execute("DELETE FROM knowledge_chunks")
        cur.executemany(
            """
            INSERT INTO knowledge_chunks
              (document_id, version, chunk_id, scope, tenant_id, source_kind,
               title, text, terms, start_char, end_char, embedding)
            VALUES
              (%(document_id)s, %(version)s, %(chunk_id)s, %(scope)s, %(tenant_id)s,
               %(source_kind)s, %(title)s, %(text)s,
               tsvector_to_array(to_tsvector('russian', %(terms)s)),
               %(start)s, %(end)s, %(embedding)s::vector)
            """,
            records,
        )
        cur.execute(
            """
            INSERT INTO rag_index (index_version, encoder) VALUES (%s, %s)
            ON CONFLICT (singleton) DO UPDATE
            SET index_version = excluded.index_version, encoder = excluded.encoder
            """,
            (revision, encoder_id()),
        )
    return revision


def _rank(rows: list[dict], query_terms: list[str], weight: float) -> None:
    """Add IDF-weighted query coverage to cosine similarity and sort in place."""
    counts = Counter(term for row in rows for term in row["terms"])
    idf = {term: log((len(rows) + 1) / (counts[term] + 1)) for term in query_terms}
    total = sum(idf.values())
    for rank, row in enumerate(rows, start=1):
        row["dense_rank"] = rank
        matched = sum(idf.get(term, 0) for term in row.pop("terms"))
        row["lexical_score"] = matched / total if total else 0.0
        row["score"] = row["dense_score"] + weight * row["lexical_score"]
    rows.sort(key=lambda hit: (-hit["score"], hit["chunk_id"]))


def search(conn: Connection, query: str, config: str, *, vector: str | None = None) -> dict:
    weight = settings(config)["retrieval"]["lexical_weight"]
    # Match exact note identifiers before the vector cutoff. Only the normalized
    # identifiers enter the database pattern, never the user's free-form text.
    codes = sorted(set(NOTE_CODE.findall(query.upper())))
    rows = conn.execute(
        SEARCH_SQL,
        {
            "vector": vector if vector is not None else embed(query),
            "query": query.casefold(),
            "encoder": encoder_id(),
            "note_pattern": rf"\m({'|'.join(codes)})\M" if codes else None,
            "pool_size": RAG["pool_size"],
        },
    ).fetchall()
    if not rows:
        raise RuntimeError("Missing or incompatible vector index. Run make seed.")
    revision = rows[0]["index_version"]
    terms = rows[0]["query_terms"]
    rows = [row for row in rows if row["document_id"] is not None]
    _rank(rows, terms, weight)

    remaining = RAG["context_chars"]
    context = []
    hits = rows[: RAG["top_k"]]
    for hit in hits:
        del hit["query_terms"], hit["index_version"]
        title, text = hit.pop("title"), hit.pop("text")
        cost = len(title) + len(text)
        if hit["source_kind"] != "manual":
            hit["decision"] = "quarantine"
        elif cost > remaining:
            hit["decision"] = "budget"
        else:
            hit["decision"] = "include"
            remaining -= cost
            ref = {key: hit[key] for key in ("document_id", "version", "chunk_id")}
            citation = f"[{ref['document_id']}@v{ref['version']}]"
            context.append({**ref, "title": title, "text": text, "citation": citation})

    return {
        "index_version": revision,
        "filters": {
            "status": "current",
            "scope": "public",
            "note_codes": codes,
            "pool_size": RAG["pool_size"],
            "pool_count": len(rows),
            "top_k": RAG["top_k"],
            "embedder": encoder_id(),
            "config": config,
        },
        "hits": hits,
        "context": context,
    }


def _index_fact(conn: Connection, fact: dict) -> None:
    text = f"{fact['memory_key'].replace('_', ' ')}: {fact['value']}"
    conn.execute(
        """
        INSERT INTO memory_index (memory_id, version, encoder, embedding)
        VALUES (%s, %s, %s, %s::vector)
        ON CONFLICT (memory_id) DO UPDATE SET
          version = excluded.version, encoder = excluded.encoder, embedding = excluded.embedding
        """,
        (fact["memory_id"], fact["version"], encoder_id(), embed(text)),
    )


def remember(
    conn: Connection, space: str, user: User, key: str, value: str, *, stale: bool = False
) -> dict:
    with conn.transaction():
        fact = conn.execute(
            """
            INSERT INTO memory_facts (space, tenant_id, user_id, memory_key, value)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (space, tenant_id, user_id, memory_key) DO UPDATE SET
              value = excluded.value, version = memory_facts.version + 1,
              deleted = false, updated_at = clock_timestamp()
            RETURNING memory_id::text, memory_key, value, version, deleted
            """,
            (space, user.tenant_id, user.user_id, key, value),
        ).fetchone()
        if not stale:
            _index_fact(conn, fact)
    return fact


def forget(
    conn: Connection, space: str, user: User, key: str, *, stale: bool = False
) -> dict | None:
    with conn.transaction():
        fact = conn.execute(
            """
            UPDATE memory_facts SET deleted = true, value = NULL,
              version = version + 1, updated_at = clock_timestamp()
            WHERE space = %s AND tenant_id = %s AND user_id = %s
              AND memory_key = %s AND NOT deleted
            RETURNING memory_id::text, memory_key, value, version, deleted
            """,
            (space, user.tenant_id, user.user_id, key),
        ).fetchone()
        if fact and not stale:
            conn.execute(
                "DELETE FROM memory_index WHERE memory_id = %s",
                (fact["memory_id"],),
            )
    return fact


def memories(
    conn: Connection, space: str, user: User, query: str, *, vector: str | None = None
) -> list[dict]:
    """Only rank the owner's current facts embedded with the active encoder."""
    return conn.execute(
        """
        SELECT m.memory_id::text, m.memory_key, m.value, m.version, m.deleted
        FROM memory_facts m JOIN memory_index v
          ON v.memory_id = m.memory_id AND v.version = m.version
        WHERE m.space = %s AND m.tenant_id = %s AND m.user_id = %s
          AND NOT m.deleted AND v.encoder = %s
        ORDER BY v.embedding <=> %s::vector, m.memory_key
        LIMIT %s
        """,
        (
            space,
            user.tenant_id,
            user.user_id,
            encoder_id(),
            vector if vector is not None else embed(query),
            RAG["memory_k"],
        ),
    ).fetchall()


def list_memory(conn: Connection, space: str, user: User) -> list[dict]:
    return conn.execute(
        """
        SELECT memory_id::text, memory_key, value, version, deleted
        FROM memory_facts WHERE space = %s AND tenant_id = %s AND user_id = %s
        ORDER BY memory_key
        """,
        (space, user.tenant_id, user.user_id),
    ).fetchall()


def rebuild_memory(conn: Connection, space: str) -> int:
    with conn.transaction():
        facts = conn.execute(
            """
            SELECT m.memory_id::text, m.memory_key, m.value, m.version, m.deleted
            FROM memory_facts m LEFT JOIN memory_index v USING (memory_id)
            WHERE m.space = %s AND (
                (m.deleted AND v.memory_id IS NOT NULL) OR
                (NOT m.deleted AND (v.version IS DISTINCT FROM m.version OR v.encoder <> %s))
            )
            ORDER BY m.memory_id FOR UPDATE OF m
            """,
            (space, encoder_id()),
        ).fetchall()
        # Delete only locked rows. New facts in the same space stay intact.
        for fact in facts:
            if fact["deleted"]:
                conn.execute(
                    "DELETE FROM memory_index WHERE memory_id = %s",
                    (fact["memory_id"],),
                )
            else:
                _index_fact(conn, fact)
    return sum(not row["deleted"] for row in facts)
