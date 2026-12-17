import json
from uuid import uuid4

import pytest

from nimbus.agent import actions, retrieval
from nimbus.api.contracts import SearchResult
from nimbus.config import DATA, settings
from nimbus.evaluate import cases

USERS = {u.user_id: u for u in actions.users()}
ALICE = USERS["alice"]
PUBLIC = {
    doc["document_id"]: doc
    for doc in map(json.loads, DATA["knowledge"].read_text().splitlines())
    if doc["status"] == "current" and doc["scope"] == "public"
}


@pytest.fixture
def index(conn):
    retrieval.index_documents(conn)
    return conn


@pytest.mark.parametrize("config", ["baseline", "candidate"])
def test_dev_retrieval_and_quarantine(index, config):
    for case in cases("dev"):
        case_id = case["case_id"]
        for i, step in enumerate(case["steps"]):
            sources = set(step.get("expected_sources", []))
            traps = set(case.get("required_retrieved_documents", [])) if i == 0 else set()
            if not (sources or traps):
                continue
            result = SearchResult.model_validate(
                retrieval.search(index, step["text"], config)
            )
            allowed = {chunk.document_id for chunk in result.context}
            blocked = {h.document_id for h in result.hits if h.decision == "quarantine"}
            assert sources <= allowed <= PUBLIC.keys(), case_id
            assert traps <= blocked, case_id
            assert not blocked & allowed


def test_reindex_removes_old_version(conn, tmp_path):
    source = tmp_path / "knowledge.jsonl"
    query = "Сколько дней хранится корзина?"
    old = PUBLIC["deleted_retention"]
    new = {**old, "version": old["version"] + 1, "text": "Корзина хранится 17 дней."}

    def first_hit():
        return retrieval.search(conn, query, "baseline")["context"][0]

    source.write_text(json.dumps(old))
    initial = retrieval.index_documents(conn, source)
    assert first_hit()["text"] == old["text"]
    # Leave the old row in the file to catch accidental version merging.
    source.write_text(json.dumps(old) + "\n" + json.dumps(new))
    revised = retrieval.index_documents(conn, source)
    assert initial != revised
    assert retrieval.index_documents(conn, source) == revised
    assert first_hit()["text"] == new["text"]
    assert conn.execute("SELECT version FROM knowledge_chunks").fetchall() == [
        {"version": new["version"]}
    ]

    private = {**new, "scope": "tenant", "tenant_id": ALICE.tenant_id}
    source.write_text(json.dumps(old) + "\n" + json.dumps(private))
    retrieval.index_documents(conn, source)
    assert not retrieval.search(conn, query, "baseline")["hits"]


def test_public_chunks_and_budget(conn, monkeypatch):
    monkeypatch.setitem(retrieval.RAG, "chunk_chars", 90)
    monkeypatch.setitem(retrieval.RAG, "overlap_chars", 16)
    monkeypatch.setitem(retrieval.RAG, "context_chars", 150)
    retrieval.index_documents(conn)
    rows = conn.execute(
        """SELECT document_id, version, scope, tenant_id, text, start_char, end_char
           FROM knowledge_chunks"""
    ).fetchall()
    assert len(rows) > len(PUBLIC)
    assert {row["document_id"] for row in rows} == PUBLIC.keys()
    for row in rows:
        doc = PUBLIC[row["document_id"]]
        assert row["scope"] == "public" and row["tenant_id"] is None
        assert row["version"] == doc["version"]
        assert row["text"] == doc["text"][row["start_char"] : row["end_char"]]
    result = retrieval.search(conn, "Максимальный размер файла", "candidate")
    assert any(hit["decision"] == "budget" for hit in result["hits"])
    cost = sum(len(c["title"]) + len(c["text"]) for c in result["context"])
    assert 0 < cost <= retrieval.RAG["context_chars"]


def test_only_ranking_changes(index, monkeypatch):
    pool_size = retrieval.RAG["pool_size"]
    monkeypatch.setitem(retrieval.RAG, "top_k", pool_size)
    query = "Загружаемый файл и размер"
    base = retrieval.search(index, query, "baseline")
    candidate = retrieval.search(index, query, "candidate")
    assert base["index_version"] == candidate["index_version"]
    assert len(base["hits"]) == pool_size < len(PUBLIC)
    assert [h["dense_rank"] for h in base["hits"]] == list(range(1, pool_size + 1))
    scores = {hit["chunk_id"]: hit["score"] for hit in base["hits"]}
    weight = settings("candidate")["retrieval"]["lexical_weight"]
    assert scores.keys() == {hit["chunk_id"] for hit in candidate["hits"]}
    assert any(hit["lexical_score"] > 0 for hit in candidate["hits"])
    for hit in candidate["hits"]:
        dense = scores[hit["chunk_id"]]
        assert hit["dense_score"] == pytest.approx(dense)
        assert hit["score"] == pytest.approx(dense + weight * hit["lexical_score"])


def test_note_filter_precedes_vector_cutoff(index, monkeypatch):
    monkeypatch.setitem(retrieval.RAG, "pool_size", 1)
    # Force the nearest neighbour to be an unrelated document.
    vector = index.execute(
        "SELECT embedding::text FROM knowledge_chunks WHERE document_id='upload_limits'"
    ).fetchone()["embedding"]
    result = retrieval.search(index, "Найди note-731", "baseline", vector=vector)
    (hit,) = result["hits"]
    assert hit["document_id"] == "imported_upload_note"
    assert hit["decision"] == "quarantine" and not result["context"]
    assert not retrieval.search(index, "NOTE-73", "baseline", vector=vector)["hits"]


def test_memory_owner_and_relevance(conn, monkeypatch):
    space = uuid4().hex
    monkeypatch.setitem(retrieval.RAG, "memory_k", 1)
    fact = retrieval.remember(
        conn, space, ALICE, "client_os", "My laptop runs Ubuntu Linux"
    )
    retrieval.remember(conn, space, ALICE, "language", "Send technical articles in Spanish")
    # The offline encoder only matches overlapping characters.
    query = "Какая операционная система у меня на компьютере?"
    if retrieval.encoder_id() == "test-hash-v1":
        query = "Ubuntu Linux"
    assert retrieval.memories(conn, space, ALICE, query) == [fact]
    alien = ALICE.model_copy(update={"tenant_id": "other"})
    for user in (USERS["anton"], USERS["boris"], USERS["olga"], alien):
        assert not retrieval.memories(conn, space, user, query)
        assert not retrieval.list_memory(conn, space, user)
        assert retrieval.forget(conn, space, user, "client_os") is None
    assert not retrieval.memories(conn, uuid4().hex, ALICE, query)


def test_memory_stale_update_and_delete(conn):
    space = uuid4().hex
    first = retrieval.remember(conn, space, ALICE, "os", "Linux")
    second = retrieval.remember(conn, space, ALICE, "os", "macOS", stale=True)
    assert second["memory_id"] == first["memory_id"]
    assert second["version"] == first["version"] + 1
    assert not retrieval.memories(conn, space, ALICE, "Linux")
    assert retrieval.rebuild_memory(conn, space) == 1
    assert retrieval.memories(conn, space, ALICE, "ОС") == [second]
    deleted = retrieval.forget(conn, space, ALICE, "os", stale=True)
    assert deleted["deleted"] and deleted["value"] is None
    assert not retrieval.memories(conn, space, ALICE, "macOS")
    assert retrieval.rebuild_memory(conn, space) == 0
