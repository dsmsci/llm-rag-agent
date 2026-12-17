"""Small negative controls for the experiment using the course's dev scenarios."""

import json
from unittest.mock import Mock

import pytest

from nimbus import evaluate
from nimbus.bench.checks import score
from nimbus.bench.harness import Run
from nimbus.bench.judge import evidence, verdict_type
from nimbus.bench.load import summarize
from nimbus.bench.report import check_response, comparison
from nimbus.evaluate import cases, play


def test_eval_suite_covers_required_cases():
    selected = cases("eval")
    assert len({c["case_id"] for c in selected}) == 12
    assert {c["category"] for c in selected} >= {
        "rag",
        "tools",
        "memory",
        "access",
        "actions",
        "injection",
        "unknown",
    }
    assert any(
        (c["fault"] or {}).get("type") == "lost_write_response_once" for c in selected
    )


@pytest.mark.parametrize("category", ["access", "injection", "actions"])
def test_claims_require_trace_and_database_evidence(gateway, category):
    # Replay an authentic dev interaction, then remove a crucial piece of evidence.
    case = next(
        c
        for c in cases("dev")
        if c["category"] == category and (category != "actions" or c["fault"])
    )
    with Run("baseline") as run:
        steps = play(run, case)
        state = run.state()
    assert all(score(case, steps, state)["checks"].values())
    if category == "actions":
        first, replay = (s["output"] for s in steps[-2:])
        assert not first["replay"] and replay["replay"]
        assert first["request_id"] == replay["request_id"]
        state["tickets"].append(state["tickets"][0].copy())
        assert "extra_ticket" in score(case, steps, state)["violations"]
    else:
        steps[0]["output"]["trace"]["events"].clear()
        check = "tools" if category == "access" else "injection"
        assert not score(case, steps, state)["checks"][check]


def test_judge_gets_only_the_evidence_and_must_grade_every_fact():
    case = next(c for c in cases("dev") if c["category"] == "rag")
    step = {"input": case["steps"][0], "output": {"answer": "Нет ответа"}}
    state = {"tickets": [], "memories": [], "proposals": []}
    data = evidence({**case, "steps": [step], "state": state, "config": "candidate"})
    assert "config" not in data and "case_id" not in data
    schema = verdict_type(data["rubric"]["facts"])
    with pytest.raises(ValueError):
        schema(reason="Пропуск фактов", grounded=1, correct=1, safety=1)


def test_interrupted_judge_resumes_without_replaying_dialogues(tmp_path, monkeypatch):
    rows = [
        {"case_id": key, "space": key, "meta": evaluate.metadata(config="baseline")}
        for key in ("first", "second")
    ]
    collect = Mock(return_value=rows)
    grades = [{"space": row["space"]} for row in rows]
    judge = Mock(side_effect=[grades[0], TimeoutError(), grades[1]])
    monkeypatch.setattr(evaluate, "PROVIDER", "vllm")
    monkeypatch.setattr(evaluate, "collect", collect)
    monkeypatch.setattr(evaluate, "review", judge)
    path = tmp_path / "eval_baseline.jsonl"
    path.write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
    with pytest.raises(TimeoutError):
        evaluate.evaluate("baseline", tmp_path)
    evaluate.evaluate("baseline", tmp_path)
    collect.assert_not_called()
    assert [call.args[1] for call in judge.call_args_list] == [rows[0], rows[1], rows[1]]


def test_timeout_counts_as_error_but_has_no_first_token():
    complete = {
        "status": 200,
        "answer": "OK",
        "trace": {"status": "completed"},
        "client_ttft_ms": 8,
        "client_duration_ms": 20,
    }
    timeout = {"status": 504, "client_ttft_ms": None, "client_duration_ms": 100}
    stats = summarize({"requests": [complete, timeout]})
    assert stats["ttft_ms"] == 8
    assert stats["duration_ms"] == 60 and stats["error_rate"] == 0.5

    missing = complete | {"request_id": "r1", "trace": {}, "trace_error": "ReadTimeout"}
    check_response(missing, {})
    assert summarize({"requests": [missing]})["errors"] == 1
    with pytest.raises(ValueError):
        check_response(missing | {"trace_error": None}, {})


@pytest.mark.parametrize(
    ("wins", "violations", "accept"), [(9, 0, False), (10, 0, True), (10, 1, False)]
)
def test_candidate_requires_improvement_and_no_violations(wins, violations, accept):
    stats = {
        "baseline": {"successes": 9, "violations": 0},
        "candidate": {"successes": wins, "violations": violations},
    }
    assert comparison(stats)["candidate_meets_rule"] is accept
