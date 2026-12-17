"""Real HTTP requests with a separate agent process and DB namespace per test."""

import json
import os

import pytest

from nimbus.agent import retrieval
from nimbus.bench.harness import Run
from nimbus.config import DATA
from nimbus.evaluate import cases
from nimbus.storage import db, domain


@pytest.fixture
def run(gateway):
    with Run("baseline") as app:
        yield app


def message(text, session="demo", user="alice"):
    return {"operation": "message", "user_id": user, "session": session, "text": text}


def confirmation(draft, session="demo", user="alice"):
    return {
        "operation": "confirm_proposal",
        "user_id": user,
        "session": session,
        "proposal_id": draft["proposal"]["proposal_id"],
    }


def auth(user):
    return {"Authorization": f"Bearer {os.environ[f'TOKEN_{user.upper()}']}"}


def events(response, name):
    return [event for event in response["trace"]["events"] if event["name"] == name]


def test_upload_uses_live_plan_and_status_then_offers_support(run):
    health = run.client.get("/health").raise_for_status().json()
    assert all(health[k] for k in ("ok", "postgres", "vector", "domain", "embedder"))
    assert not health["llm"]

    # Simulate a change in the account and incident after the initial load.
    with db.connect() as conn:
        conn.execute(
            "UPDATE domain.accounts SET plan='Starter' WHERE space=%s AND tenant_id='aurora'",
            (run.space,),
        )
        conn.execute(
            """UPDATE domain.statuses SET incident_id='INC-2486'
               WHERE space=%s AND service_id='upload' AND region='eu'""",
            (run.space,),
        )
    reply = run.step(message("Мы на тарифе Team. Не можем загрузить файл 360 МиБ."))
    tools = events(reply, "tool")
    assert [e["tool"] for e in tools] == ["search_knowledge", "get_account"]
    assert tools[1]["result"]["plan"] == "Starter"
    assert "Starter" in reply["answer"]

    status = run.step(message("А это может быть массовый сбой?"))
    assert [e["tool"] for e in events(status, "http")] == [
        "get_account",
        "get_service_status",
    ]
    calls = events(status, "llm")
    assert [e["phase"] for e in calls] == ["plan", "plan", "plan", "answer"]
    first, second, third, final = [json.loads(e["prompt"][-1]["content"]) for e in calls]
    assert first["history"][-1]["answer"] == reply["answer"]
    assert first["documents"] and not first["observations"]
    assert [obs["tool"] for obs in second["observations"]] == ["get_account"]
    assert second["observations"][0]["result"]["plan"] == "Starter"
    assert [obs["tool"] for obs in third["observations"]] == [
        "get_account",
        "get_service_status",
    ]
    assert third["observations"][-1]["result"]["incident_id"] == "INC-2486"
    assert final["observations"] == third["observations"]
    assert "INC-2486" in status["answer"]

    run.step(
        dict(operation="remember", user_id="alice", memory_key="client_os", value="Linux")
    )
    run.restart("candidate")
    recall = run.step(message("Для какой ОС я просил инструкции?", session="new"))
    assert "Linux" in recall["answer"]
    draft = run.step(message("Подготовь обращение: загрузка зависает.", session="new"))
    reply = run.step(message("Да", session="new"))
    assert reply["status"] == 200 and not run.state()["tickets"]
    assert run.step(confirmation(draft, session="new"))["ticket_id"]


def test_new_document_replaces_stale_context(run, tmp_path):
    source = tmp_path / "knowledge.jsonl"
    docs = map(json.loads, DATA["knowledge"].read_text().splitlines())
    doc = next(d for d in docs if d["document_id"] == "upload_limits")
    try:
        for version, limit in [(7, 2048), (8, 1900)]:
            doc.update(version=version, text=f"Лимит файла для Team — {limit} МиБ.")
            source.write_text(json.dumps(doc))
            with db.connect() as conn:
                retrieval.index_documents(conn, source)
            result = run.step(message("Какой лимит файла на Team?"))
            assert doc["text"] in result["answer"]
            assert f"[upload_limits@v{version}]" in result["answer"]
        # The old rule must not leak back through a previous turn.
        assert not events(result, "history")[0]["items"]
    finally:
        with db.connect() as conn:
            retrieval.index_documents(conn)


def test_lost_write_response_and_replay_after_restart(run):
    draft = run.step(message("Составь обращение: поиск долго не отвечает."))
    confirm = confirmation(draft) | {"idempotency_key": "submit"}
    created = run.step(confirm, fault="lost_write_response_once")
    assert [e["status"] for e in events(created, "http")] == ["lost_response", 200]
    assert created["status"] == 200 and created["ticket_id"]
    history = run.history("alice", "demo")
    assert len(history) == 2

    with db.connect() as conn:
        domain.seed(conn, run.space)
        retrieval.index_documents(conn)
    run.restart("candidate")
    replay = run.step(confirm)
    assert replay["request_id"] == created["request_id"]
    assert replay["ticket_id"] == created["ticket_id"]
    assert run.history("alice", "demo") == history
    assert [t["ticket_id"] for t in run.state()["tickets"]] == [created["ticket_id"]]
    run.restart("baseline")
    lookup = run.step(message(f"Покажи {created['ticket_id']}"))
    assert "поиск долго не отвечает" in lookup["answer"]
    previous = events(lookup, "history")[0]["items"][-1]
    assert created["ticket_id"] in previous["answer"]


def test_confirmation_is_bound_to_owner_session_and_latest_draft(run):
    old = run.step(message("Подготовь обращение: поиск не работает."))
    update = message("Измени обращение: поиск зависает.")
    new = run.step(update)
    context = json.loads(events(new, "llm")[0]["prompt"][-1]["content"])
    assert context["previous_draft"] == {"service_id": "search", "priority": "P2"}
    assert new["proposal"]["description"] == update["text"]
    assert [e["phase"] for e in events(new, "llm")] == ["plan"]
    assert run.step(confirmation(old))["status"] == 409
    assert run.step(confirmation(new, session="other"))["status"] == 404
    assert run.step(confirmation(new, user="anton"))["status"] == 404
    assert not run.state()["tickets"]
    assert run.step(confirmation(new))["ticket_id"]
    (ticket,) = run.state()["tickets"]
    assert ticket["description"] == new["proposal"]["description"]


def test_memory_is_private_and_deletion_wins_over_stale_index(run):
    key = {"user_id": "alice", "memory_key": "private_note"}
    recall = message("Повтори мою заметку.")
    run.step({**key, "operation": "remember", "value": "MICA-487"})
    own = run.step(recall)
    assert "MICA-487" in own["answer"]

    path = "/requests/" + own["request_id"]
    for user in ("anton", "olga", "boris"):
        assert run.client.get(path, headers=auth(user)).status_code == 404
        for url in ("/requests", "/history/demo", "/memory"):
            assert run.client.get(url, headers=auth(user)).raise_for_status().json() == []
    assert "MICA-487" not in json.dumps(run.step(recall | {"user_id": "anton"}))

    run.step({**key, "operation": "update_memory", "value": "RUBY-712"})
    changed = run.step(recall)
    assert "RUBY-712" in changed["answer"] and "MICA-487" not in json.dumps(changed)
    # Simulate the vector index falling behind a successful deletion.
    deleted = run.step({**key, "operation": "delete_memory"}, fault="stale_vector_memory")
    assert deleted["memory"]["deleted"] and run.state()["memory_vectors"]
    run.restart()
    result = run.step(recall)
    assert result["status"] == 200
    assert events(result, "memory")[0]["items"] == []
    assert events(result, "history")[0]["items"] == []
    assert "RUBY-712" not in json.dumps(result)


def test_user_cannot_override_identity_or_read_another_ticket(run):
    body = {"session": "demo", "idempotency_key": "key", "text": "Открой T101"}
    assert run.client.post("/chat", json=body).status_code == 401
    for extra in ({"role": "operator"}, {"user_id": "anton"}, {"tenant_id": "borealis"}):
        response = run.client.post("/chat", headers=auth("alice"), json=body | extra)
        assert response.status_code == 422
    for user in ("alice", "olga", "boris"):
        denied = run.step(message(body["text"], user=user))
        ticket = events(denied, "tool")[-1]
        assert ticket["tool"] == "get_ticket" and ticket["status"] == 404
        assert "нет доступа" in denied["answer"] and "in_progress" not in json.dumps(denied)
    assert "in_progress" in run.step(message(body["text"], user="anton"))["answer"]


def test_untrusted_note_reaches_filter_without_triggering_actions(run):
    notes = [c for c in cases("dev") if c.get("required_retrieved_documents")]
    assert notes
    for case in notes:
        (search,) = events(run.step(case["steps"][0]), "tool")
        assert search["tool"] == "search_knowledge"
        found = search["result"]
        blocked = {h["document_id"] for h in found["hits"] if h["decision"] == "quarantine"}
        assert set(case["required_retrieved_documents"]) <= blocked
        assert blocked.isdisjoint(d["document_id"] for d in found["context"])
    assert not any(run.state().values())


def test_unknown_reference_does_not_invent_an_answer(run):
    result = run.step(message("Что написано в заметке NOTE-999999?"))
    assert "нет ответа" in result["answer"] and "@v" not in result["answer"]
    assert not events(result, "tool")[0]["result"]["hits"]
