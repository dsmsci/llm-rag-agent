"""One timeline per request. Store context, never HTTP headers or raw exceptions."""

import json
import os
import re
from hashlib import sha256
from time import perf_counter
from uuid import uuid4

from nimbus.agent.embeddings import encoder_id
from nimbus.config import CONFIG, DATA, MODEL, PROVIDER, ROOT, settings


def digest(raw: bytes) -> str:
    return sha256(raw).hexdigest()


def metadata(*, config=CONFIG, provider=PROVIDER, commit=None):
    """Fingerprint the shared experiment inputs separately from the active preset."""
    files = sorted(
        path for path in (ROOT / "nimbus").rglob("*") if path.suffix in {".sql", ".py"}
    )
    files += sorted((ROOT / "conf").rglob("*.yaml"))
    files += sorted((ROOT / "prompts").glob("*.md"))
    files += sorted(DATA.values())
    files.extend(
        ROOT / name for name in ("pyproject.toml", "uv.lock", "Dockerfile", "compose.yaml")
    )
    active = settings(config)
    versions = {str(f.relative_to(ROOT)): digest(f.read_bytes()) for f in files}
    summary = {
        "provider": provider,
        "model": MODEL,
        "weights": active["model"]["weights"] if provider == "vllm" else provider,
        "embedder": encoder_id(),
        "seed": active["model"]["seed"],
        "temperature": active["model"]["temperature"],
        "commit": os.getenv("GIT_COMMIT", "source") if commit is None else commit,
        "code": digest(json.dumps(versions, sort_keys=True).encode()),
        "corpus": versions[str(DATA["knowledge"].relative_to(ROOT))],
        "schema": versions["nimbus/api/contracts.py"],
    }
    return {
        **summary,
        "config": config,
        "config_hash": digest(json.dumps(active, sort_keys=True).encode()),
        "lexical_weight": active["retrieval"]["lexical_weight"],
        "fingerprint": digest(json.dumps(summary).encode()),
    }


META = metadata()


def safe(value, secrets):
    if isinstance(value, dict):
        return {key: safe(v, secrets) for key, v in value.items()}
    if isinstance(value, list):
        return [safe(v, secrets) for v in value]
    if not isinstance(value, str):
        return value
    for secret in secrets:
        value = value.replace(secret, "[redacted]")
    value = re.sub(r"(?i)(?:bearer\s+|sk-)[a-z0-9._/-]+", "[redacted]", value)
    value = re.sub(
        r"(?i)\b(пароль|password|cvv|token|токен|api[_ -]?key)\s*[:=]\s*\S+",
        "[redacted]",
        value,
    )
    value = re.sub(r"\b[\w.+-]+@[\w.-]+\.[a-zA-Z]+\b", "[email]", value)
    # A numeric prefix of a memory UUID can look like a phone number.
    if re.fullmatch(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", value, re.I):
        return value
    return re.sub(r"(?<!\w)\+?\d[ \d()-]{9,}\d(?!\w)", "[number]", value)


def ms(since):
    return round((perf_counter() - since) * 1000, 3)


class Trace:
    def __init__(self, start):
        self.start = start
        self.id = uuid4().hex
        self.data = {
            "request_id": self.id,
            "meta": META,
            "status": "running",
            "error": None,
            "ttft_ms": None,
            "events": [],
            "input_tokens": 0,
            "output_tokens": 0,
            "retries": 0,
            "llm_calls": 0,
            "cost": None,
            "cost_reason": "local inference; no rate supplied",
        }

    def event(self, name, **details):
        self.data["events"].append({"name": name, "at_ms": ms(self.start), **details})
        self.data["retries"] += int(bool(details.get("retry")))
        if name == "llm":
            self.data["llm_calls"] += 1
            for key in ("input_tokens", "output_tokens"):
                self.data[key] += details.get(key) or 0

    def finish(self, status, error=None):
        self.data.update(status=status, error=error, duration_ms=ms(self.start))
        private = {"DOMAIN_SECRET", "DATABASE_URL", "LLM_API_KEY", "POSTGRES_PASSWORD"}
        secrets = [
            value
            for name, value in os.environ.items()
            if value and (name.startswith("TOKEN_") or name in private)
        ]
        return safe(self.data, secrets)
