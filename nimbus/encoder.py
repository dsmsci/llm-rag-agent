"""One CPU session for dense BGE-M3 embeddings of questions and passages."""

import asyncio
import os
import shutil
import tempfile
import time
from contextlib import asynccontextmanager
from hashlib import file_digest
from pathlib import Path
from typing import Annotated, Literal
from urllib.request import urlopen

import numpy as np
import onnxruntime as ort
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field
from tokenizers import Tokenizer

from nimbus.agent.embeddings import EMBEDDING, encoder_id

Text = Annotated[str, Field(min_length=1)]


class EmbeddingRequest(BaseModel, extra="forbid"):
    model: str
    input: Text | Annotated[list[Text], Field(min_length=1)]
    encoding_format: Literal["float"] = "float"


def _valid(path: Path, sha256: str) -> bool:
    if not path.is_file():
        return False
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest() == sha256


def fetch_model() -> Path:
    directory = Path(os.getenv("EMBEDDING_DIR", ".cache/bge-m3"))
    directory.mkdir(parents=True, exist_ok=True)
    base = f"https://huggingface.co/{EMBEDDING['model']}/resolve/{EMBEDDING['revision']}"
    for name, digest in EMBEDDING["files"].items():
        dest = directory / Path(name).name
        if _valid(dest, digest):
            continue
        # Never publish an interrupted download as a complete model.
        with tempfile.TemporaryDirectory(dir=directory) as tmp:
            part = Path(tmp) / dest.name
            for attempt in range(3):
                try:
                    with (
                        urlopen(f"{base}/{name}", timeout=90) as response,
                        part.open("wb") as out,
                    ):
                        shutil.copyfileobj(response, out)
                    if not _valid(part, digest):
                        raise OSError(f"SHA256 mismatch for {name}")
                    part.replace(dest)
                    break
                except OSError:
                    if attempt == 2:
                        raise
                    time.sleep(2**attempt)
    return directory


def load_model():
    path = fetch_model()
    tokenizer = Tokenizer.from_file(str(path / "tokenizer.json"))
    tokenizer.enable_truncation(max_length=EMBEDDING["max_length"])
    options = ort.SessionOptions()
    options.intra_op_num_threads = 2
    options.inter_op_num_threads = 1
    model = ort.InferenceSession(
        str(path / "model_int8.onnx"),
        sess_options=options,
        providers=["CPUExecutionProvider"],
    )
    return tokenizer, model


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.encoder = await asyncio.to_thread(load_model)
    yield


app = FastAPI(title="NimbusDesk embeddings", lifespan=lifespan)


@app.get("/health")
def health():
    return {"model": encoder_id()}


@app.post("/v1/embeddings")
def embeddings(request: EmbeddingRequest):
    if request.model != EMBEDDING["model"]:
        raise HTTPException(404, "model_not_found")
    tokenizer, model = app.state.encoder
    texts = [request.input] if isinstance(request.input, str) else request.input
    data = []
    count = 0
    for i, text in enumerate(texts):
        tokens = tokenizer.encode(text)
        inputs = {
            "input_ids": np.asarray([tokens.ids], dtype=np.int64),
            "attention_mask": np.asarray([tokens.attention_mask], dtype=np.int64),
        }
        # The dense representation is the normalized first token of the last layer.
        cls = model.run(["last_hidden_state"], inputs)[0][0, 0]
        norm = np.linalg.norm(cls)
        if cls.shape != (EMBEDDING["dimensions"],) or not np.isfinite(norm) or norm == 0:
            raise HTTPException(503, "invalid_embedding")
        data.append({"object": "embedding", "index": i, "embedding": (cls / norm).tolist()})
        count += len(tokens.ids)
    return {
        "object": "list",
        "model": request.model,
        "data": data,
        "usage": {"prompt_tokens": count, "total_tokens": count},
    }
