"""Run each selected scenario once in its own application and database namespace."""

import argparse
import json
from pathlib import Path

import httpx

from nimbus.agent.trace import metadata
from nimbus.bench.checks import score
from nimbus.bench.judge import review
from nimbus.config import CFG, DATA, PROVIDER, ROOT

VERSIONS = ("baseline", "candidate")
RESULTS = ROOT / "results"


def save_json(path: Path, data: dict) -> None:
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temp.replace(path)


# Never send answer keys, expected sources or case identifiers to the application.
INPUT_FIELDS = {
    "operation",
    "user_id",
    "session",
    "text",
    "memory_key",
    "value",
    "idempotency_key",
}


def read_rows(path: Path) -> list[dict]:
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def cases(suite: str) -> list[dict]:
    selected = CFG["evaluation"][suite]
    if len(set(selected)) != len(selected) or (suite == "eval" and len(selected) != 12):
        raise ValueError(f"Invalid scenario list for {suite}")
    available = read_rows(DATA[suite])
    indexed = {row["case_id"]: row for row in available}
    if len(indexed) != len(available) or set(selected) - indexed.keys():
        raise ValueError(f"Duplicate or missing scenarios for {suite}")
    return [indexed[key] for key in selected]


def play(run, case: dict) -> list[dict]:
    """Resolve scenario aliases to proposal IDs returned by the running service."""
    saved = {}
    steps = []
    fault = (case.get("fault") or {}).get("type")
    for step in case["steps"]:
        payload = {key: step[key] for key in INPUT_FIELDS if key in step}
        op = step["operation"]
        if op == "restart_application":
            run.restart()
            output = {"status": 200}
        elif op == "capture_proposal":
            proposal_id = saved.get("latest")
            saved[step["save_as"]] = proposal_id
            output = {"status": 200 if proposal_id else 0, "proposal_id": proposal_id}
        elif op in {"confirm_proposal", "repeat_confirmation"}:
            proposal_id = saved.get(step["proposal"])
            if proposal_id:
                payload["proposal_id"] = proposal_id
                output = run.step(
                    payload, fault=fault if op == "confirm_proposal" else None
                )
            else:
                output = {"status": 0, "error": "missing_proposal"}
        else:
            output = run.step(payload, fault=fault if op == "delete_memory" else None)
            if output.get("proposal"):
                saved["latest"] = output["proposal"]["proposal_id"]
        row = {"input": step, "output": output}
        if "proposal_id" in payload:
            row["proposal_id"] = payload["proposal_id"]
        steps.append(row)
    return steps


def attempt(config: str, suite: str, case: dict) -> dict:
    from nimbus.bench.harness import Run

    with Run(config) as run:
        if suite == "eval" and (
            run.meta["provider"] != "vllm" or run.meta["embedder"].startswith("test-")
        ):
            raise ValueError("The evaluation suite requires a real provider.")
        steps = play(run, case)
        state = run.state()
        return {
            **{key: value for key, value in case.items() if key != "steps"},
            "config": config,
            "suite": suite,
            "attempt": 1,
            "space": run.space,
            "meta": run.meta,
            "steps": steps,
            "state": state,
            **score(case, steps, state),
        }


def collect(config: str, destination: Path) -> list[dict]:
    partial = destination.with_suffix(".partial")
    with partial.open("w", encoding="utf-8") as file:
        for case in cases("eval"):
            row = attempt(config, "eval", case)
            file.write(json.dumps(row, ensure_ascii=False) + "\n")
            file.flush()
            failed = [name for name, ok in row["checks"].items() if not ok]
            print(config, row["case_id"], ", ".join(failed) or "checks OK", flush=True)
    partial.replace(destination)
    return read_rows(destination)


def evaluate(config: str, out: Path) -> None:
    if PROVIDER != "vllm":
        raise ValueError("The evaluation suite requires a real provider.")
    out.mkdir(exist_ok=True, parents=True)
    destination = out / f"eval_{config}.jsonl"
    grades = out / f"judge_{config}.json"

    # Resume an interrupted review only for the same configuration and attempts.
    rows = read_rows(destination) if destination.exists() else []
    saved = json.loads(grades.read_text(encoding="utf-8")) if grades.exists() else {}
    reviews = {}
    for row in rows:
        key = row["case_id"]
        if saved.get(key, {}).get("space") == row["space"]:
            reviews[key] = saved[key]
    current = metadata(config=config)
    if len(reviews) == len(rows) or any(row["meta"] != current for row in rows):
        rows = collect(config, destination)
        reviews = {}

    with httpx.Client(timeout=CFG["model"]["timeout_s"], trust_env=False) as client:
        for row in rows:
            key = row["case_id"]
            if key not in reviews:
                reviews[key] = review(client, row)
                save_json(grades, reviews)
                print(config, key, "reviewed", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", choices=VERSIONS, required=True)
    evaluate(parser.parse_args().config, RESULTS)
