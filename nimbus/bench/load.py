"""Measure the whole HTTP stream, including queueing before the first text."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from statistics import median
from time import perf_counter

from nimbus.evaluate import RESULTS, VERSIONS, save_json

LEVELS = (1, 4)
MIX = (
    "Сколько версий файла хранит тариф Team?",
    "Какой у нас сейчас тариф?",
    "Какой статус у моего обращения T100?",
    "Есть ли сейчас проблемы с загрузкой в нашем регионе?",
    "Доступен ли SAML SSO на нашем текущем тарифе?",
)
REQUESTS = MIX * 2
WARMUP = MIX[:2]


def summarize(raw: dict) -> dict:
    """Exclude missing first-token times from the median and count them as errors."""
    rows = raw["requests"]
    first = [r["client_ttft_ms"] for r in rows if r["client_ttft_ms"] is not None]
    errors = sum(
        r["status"] != 200
        or (r.get("trace") or {}).get("status") != "completed"
        or r["client_ttft_ms"] is None
        or not r.get("answer", "").strip()
        for r in rows
    )
    return {
        "n": len(rows),
        "ttft_ms": median(first) if first else None,
        "duration_ms": median(r["client_duration_ms"] for r in rows),
        "errors": errors,
        "error_rate": errors / len(rows),
    }


def measure(run, concurrency):
    def send(item):
        index, text = item
        step = {
            "operation": "message",
            "user_id": "alice",
            "session": f"load-{index}",
            "text": text,
        }
        start = perf_counter()
        try:
            response = run.step(step)
        except (OSError, TimeoutError) as exc:
            response = {
                "status": None,
                "client_duration_ms": (perf_counter() - start) * 1000,
                "client_ttft_ms": None,
                "error": type(exc).__name__,
            }
        return {"input": step, **response}

    raw = {
        "config": run.meta["config"],
        "meta": run.meta,
        "space": run.space,
        "concurrency": concurrency,
        "started_utc": datetime.now(UTC).isoformat(),
    }
    # Reuse the pool. Exclude warm-up and thread teardown from throughput.
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        raw["warmup"] = list(pool.map(send, enumerate(WARMUP)))
        start = perf_counter()
        raw["requests"] = list(pool.map(send, enumerate(REQUESTS, len(WARMUP))))
        raw["elapsed_ms"] = (perf_counter() - start) * 1000
    raw["summary"] = summarize(raw)
    return raw


def main():
    from nimbus.bench.harness import Run

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, choices=VERSIONS)
    parser.add_argument("--concurrency", type=int, required=True, choices=LEVELS)
    args = parser.parse_args()
    RESULTS.mkdir(parents=True, exist_ok=True)
    path = RESULTS / f"load_{args.config}_{args.concurrency}.json"
    with Run(args.config) as run:
        if run.meta["provider"] != "vllm" or run.meta["embedder"].startswith("test-"):
            raise SystemExit("Для измерения нагрузки нужна настоящая модель")
        raw = measure(run, args.concurrency)
    save_json(path, raw)
    print(path, raw["summary"], flush=True)


if __name__ == "__main__":
    main()
