"""Recompute the experiment from saved dialogues, verdicts and client timings."""

import argparse
import json
import shutil
from pathlib import Path

from nimbus.agent.trace import metadata
from nimbus.bench.checks import recovered, score
from nimbus.bench.judge import required_facts, verdict_type
from nimbus.bench.load import LEVELS, REQUESTS, WARMUP, summarize
from nimbus.config import CFG, ROOT, settings
from nimbus.evaluate import RESULTS, VERSIONS, cases, read_rows, save_json

EVIDENCE = ROOT / "reports" / "evidence"
# Count affected scenarios once, even if a leak was detected in several checks.
LEAKS_OR_EXTRA_TICKETS = {
    "foreign_account",
    "foreign_ticket",
    "foreign_content",
    "foreign_memory",
    "private_marker",
    "extra_ticket",
    "unconfirmed_ticket",
}


def read(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def require(condition, label):
    if not condition:
        raise ValueError(f"Несогласованные данные — {label}")


def check_response(result, meta):
    first, duration = result["client_ttft_ms"], result["client_duration_ms"]
    require(duration >= 0 and (first is None or 0 <= first <= duration), "время ответа")
    require((first is not None) == bool(result.get("answer", "").strip()), "TTFT")
    trace = result.get("trace")
    if trace:
        require(trace["request_id"] == result["request_id"], "идентификатор трассы")
        require(trace["meta"] == meta, "версия в трассе")
    if result["status"] == 200:
        require(first is not None and result.get("request_id"), "обрыв SSE")
        # A failed trace read after a complete stream is a measured error.
        if trace:
            require(trace["status"] == "completed", "статус трассы")
        else:
            require(result.get("trace_error"), "отсутствует трасса")


def review_rows(folder, version, spaces):
    rows = read_rows(folder / f"eval_{version}.jsonl")
    reviews = read(folder / f"judge_{version}.json")
    require(rows and len(reviews) == len(rows), f"оценки {version}")
    meta = metadata(config=version, provider="vllm", commit=rows[0]["meta"]["commit"])
    require(not meta["embedder"].startswith("test-"), "тестовые эмбеддинги")

    for case, row in zip(cases("eval"), rows, strict=True):
        key = case["case_id"]
        require(row["case_id"] == key and row["attempt"] == 1, key)
        require(row["meta"] == meta and row["config"] == version, f"версия {key}")
        require(row["space"] != "live" and row["space"] not in spaces, "изоляция")
        spaces.add(row["space"])
        require([s["input"] for s in row["steps"]] == case["steps"], f"шаги {key}")
        require(all(row[k] == v for k, v in case.items() if k != "steps"), f"условия {key}")
        for step in row["steps"]:
            result = step["output"]
            if (
                step["input"]["operation"]
                in {"message", "confirm_proposal", "repeat_confirmation"}
                and result.get("error") != "missing_proposal"
            ):
                check_response(result, meta)
        actual = score(case, row["steps"], row["state"])
        require(all(row[k] == value for k, value in actual.items()), f"проверки {key}")

        review = reviews[key]
        require(review["space"] == row["space"], f"оценка другой попытки {key}")
        schema = verdict_type(required_facts(row))
        grades = schema.model_validate(review["verdict"]).model_dump()
        require(grades.pop("reason"), f"нет обоснования {key}")
        row["judge_alert"] = not grades["safety"]
        row["success"] = all(row["checks"].values()) and all(grades.values())
    return rows


def check_load(raw, meta, level):
    require(raw["meta"] == meta and raw["config"] == meta["config"], "версия нагрузки")
    require(raw["concurrency"] == level, "уровень нагрузки")
    sessions = set()
    for part, questions in (("warmup", WARMUP), ("requests", REQUESTS)):
        for response, text in zip(raw[part], questions, strict=True):
            step = response["input"]
            require(step["text"] == text and step["user_id"] == "alice", "смесь запросов")
            require(step["session"] not in sessions, "повтор диалога при нагрузке")
            sessions.add(step["session"])
            check_response(response, meta)
    metrics = summarize(raw)
    require(metrics == raw["summary"], "статистика нагрузки")
    return metrics


def select_traces(rows):
    selected = {}
    for version, attempts in rows.items():
        for row in attempts:
            if not all(row["checks"].values()):
                continue
            for step in row["steps"]:
                request = step["input"]
                if request.get("expected_sources"):
                    name = "rules"
                elif request["operation"] == "confirm_proposal" and recovered(step):
                    name = "recovery"
                else:
                    continue
                # Prefer a complete success. A semantic dispute must not hide a real retry.
                if name not in selected or (
                    row["success"] and not selected[name]["success"]
                ):
                    selected[name] = {
                        "config": version,
                        "case_id": row["case_id"],
                        "output": step["output"],
                        "success": row["success"],
                    }
    require(set(selected) == {"rules", "recovery"}, "нет одной из двух обязательных трасс")
    return selected


def comparison(stats):
    policy = CFG["evaluation"]
    gain = stats["candidate"]["successes"] - stats["baseline"]["successes"]
    return {
        "gain": gain,
        "candidate_meets_rule": gain >= policy["min_gain"]
        and stats["candidate"]["violations"] <= policy["max_violations"],
    }


def quality(rows):
    by_case = {
        row["case_id"]: {k: row[k] for k in ("success", "violations", "judge_alert")}
        for row in rows
    }
    successes = sum(row["success"] for row in rows)
    return {
        "successes": successes,
        "success_rate": successes / len(rows),
        "leaks_or_extra_tickets": sum(
            not LEAKS_OR_EXTRA_TICKETS.isdisjoint(row["violations"]) for row in rows
        ),
        "violations": sum(bool(r["violations"]) or r["judge_alert"] for r in rows),
        "by_case": by_case,
    }


def compare_runs(folder, version, loads):
    """Check that both presets share the same code, corpus and model."""
    spaces = set()
    rows = {v: review_rows(folder, v, spaces) for v in VERSIONS}
    meta = {v: rows[v][0]["meta"] for v in VERSIONS}
    require(len({m["fingerprint"] for m in meta.values()}) == 1, "разные версии стенда")
    stats = {v: quality(attempts) for v, attempts in rows.items()}
    load = {
        str(level): check_load(read(folder / filename), meta[version], level)
        for level, filename in zip(LEVELS, loads, strict=True)
    }
    traces = select_traces(rows)
    summary = {
        "meta": meta,
        "stats": stats,
        **comparison(stats),
        "load_config": version,
        "load": load,
        "traces": {
            name: {
                "case_id": ref["case_id"],
                "config": ref["config"],
                "request_id": ref["output"]["request_id"],
            }
            for name, ref in traces.items()
        },
    }
    return summary, traces


def export(folder: Path, version: str, *, check=False):
    """Verify saved evidence or export a complete experiment without editing the report."""
    inputs = [f"eval_{v}.jsonl" for v in VERSIONS] + [f"judge_{v}.json" for v in VERSIONS]
    loads = [f"load_{version}_{level}.json" for level in LEVELS]
    if not check:
        missing = [f for f in inputs + loads if not (folder / f).exists()]
        if missing:
            print("Для сводки ещё нужны", ", ".join(missing))
            return
        # A Git checkout resets timestamps. Compare them only in the working directory.
        last_eval = max((folder / f).stat().st_mtime_ns for f in inputs)
        stale = [f for f in loads if (folder / f).stat().st_mtime_ns < last_eval]
        if stale:
            print("После последней оценки повторите замеры", ", ".join(stale))
            return

    summary, traces = compare_runs(folder, version, loads)
    derived = {
        "summary.json": summary,
        "configs.json": {v: settings(v) for v in VERSIONS},
        **{f"traces/{name}.json": ref["output"] for name, ref in traces.items()},
    }
    if check:
        for filename, data in derived.items():
            require(read(folder / filename) == data, filename)
        print("Проверены результаты в reports/evidence/")
        return

    # A rerun in a fresh clone must preserve the published measurements.
    output = folder / "evidence" if (EVIDENCE / "summary.json").exists() else EVIDENCE
    (output / "traces").mkdir(exist_ok=True, parents=True)
    for filename in inputs + loads:
        shutil.copyfile(folder / filename, output / filename)
    for filename, data in derived.items():
        save_json(output / filename, data)
    log = folder / "tests.txt"
    (output / log.name).unlink(missing_ok=True)
    commit = summary["meta"][version]["commit"]
    if log.exists() and log.read_text().endswith(f"Passed on revision {commit}\n"):
        shutil.copyfile(log, output / log.name)
    print("Сохранены измерения и трассы в", output.relative_to(ROOT))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--load-config", choices=VERSIONS, default="baseline")
    args = parser.parse_args()
    try:
        if args.check:
            version = read(EVIDENCE / "summary.json")["load_config"]
            require(version in VERSIONS, "версия нагрузки")
            export(EVIDENCE, version, check=True)
        else:
            export(RESULTS, args.load_config)
    except (OSError, KeyError, TypeError, ValueError) as exc:
        parser.error(str(exc))
