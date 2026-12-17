"""Client for the local BGE-M3 endpoint and the contract-test encoder."""

import os
import re
from functools import cache
from hashlib import blake2b

import httpx
import numpy as np

from nimbus.config import CFG

EMBEDDING = CFG["retrieval"]["embedding"]
BASE_URL = os.getenv("EMBEDDINGS_BASE_URL", EMBEDDING["base_url"]).rstrip("/")


def encoder_id() -> str:
    mode = os.getenv("EMBEDDER", "dense")
    if mode == "offline":
        return "test-hash-v1"
    if mode != "dense":
        raise ValueError(f"Unknown EMBEDDER: {mode}")
    return f"{EMBEDDING['model']}@{EMBEDDING['revision']}/int8-cls-l2"


async def encoder_ready(client: httpx.AsyncClient) -> bool:
    if encoder_id() == "test-hash-v1":
        return True
    try:
        response = await client.get(f"{BASE_URL.removesuffix('/v1')}/health", timeout=3)
        response.raise_for_status()
        return response.json()["model"] == encoder_id()
    except (httpx.HTTPError, KeyError, TypeError, ValueError):
        return False


def _offline(text: str):
    vector = np.zeros(EMBEDDING["dimensions"], dtype=np.float32)
    for word in re.findall(r"\w+(?:-\w+)*", text.casefold()):
        for feature in [word, *(word[i : i + 3] for i in range(len(word) - 2))]:
            key = int.from_bytes(blake2b(feature.encode(), digest_size=4).digest())
            vector[key % len(vector)] += 1 if key >> 31 else -1
    if not vector.any():
        vector[0] = 1
    return vector


@cache
def _client() -> httpx.Client:
    return httpx.Client(base_url=BASE_URL, timeout=EMBEDDING["timeout_s"], trust_env=False)


def embed(text: str) -> str:
    """Return one normalized pgvector parameter. BGE-M3 uses no query prefix."""
    if encoder_id() == "test-hash-v1":
        vector = _offline(text)
    else:
        body = {"input": text, "model": EMBEDDING["model"], "encoding_format": "float"}
        try:
            response = _client().post("/embeddings", json=body)
            response.raise_for_status()
            payload = response.json()
            if payload["model"] != body["model"] or len(payload["data"]) != 1:
                raise ValueError("Unexpected embedding response")
            vector = np.asarray(payload["data"][0]["embedding"], dtype=np.float32)
        except (httpx.HTTPError, KeyError, TypeError, ValueError, IndexError) as exc:
            raise RuntimeError("Embedding service unavailable") from exc
    norm = np.linalg.norm(vector)
    if vector.shape != (EMBEDDING["dimensions"],) or not np.isfinite(norm) or norm == 0:
        raise RuntimeError("Invalid embedding")
    return str((vector / norm).tolist())
