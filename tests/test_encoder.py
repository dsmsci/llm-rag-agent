from hashlib import sha256
from io import BytesIO
from unittest.mock import Mock, call

import httpx
import numpy as np
import pytest

from nimbus import encoder


async def test_embedding_endpoint(monkeypatch):
    tokenizer = Mock()
    tokenizer.encode.return_value = Mock(ids=[0, 12, 2], attention_mask=[1, 1, 1])
    session = Mock()
    session.run.return_value = [np.array([[[3, 4], [1, 0], [1, 0]]], dtype=np.float32)]
    monkeypatch.setitem(encoder.EMBEDDING, "dimensions", 2)
    monkeypatch.setattr(encoder, "load_model", lambda: (tokenizer, session))
    transport = httpx.ASGITransport(app=encoder.app)
    async with (
        encoder.lifespan(encoder.app),
        httpx.AsyncClient(transport=transport, base_url="http://encoder") as client,
    ):
        request = {"model": encoder.EMBEDDING["model"], "input": ["запрос", "текст"]}
        response = await client.post("/v1/embeddings", json=request)
        result = response.raise_for_status().json()
        assert result["model"] == request["model"]
        assert [row["index"] for row in result["data"]] == [0, 1]
        assert result["data"][0]["embedding"] == pytest.approx([0.6, 0.8])
        assert tokenizer.encode.call_args_list == [call("запрос"), call("текст")]
        session.run.return_value = [np.zeros((1, 3, 2))]
        assert (await client.post("/v1/embeddings", json=request)).status_code == 503


def test_download_verifies_checksum_and_reuses_cached_weights(tmp_path, monkeypatch):
    monkeypatch.setenv("EMBEDDING_DIR", str(tmp_path))
    digest = sha256(b"ok").hexdigest()
    monkeypatch.setitem(encoder.EMBEDDING, "files", {"onnx/model_int8.onnx": digest})
    monkeypatch.setattr(encoder.time, "sleep", lambda _: None)
    fetch = Mock(side_effect=[BytesIO(b"bad"), BytesIO(b"ok")])
    monkeypatch.setattr(encoder, "urlopen", fetch)
    path = encoder.fetch_model() / "model_int8.onnx"
    assert path.read_bytes() == b"ok"
    assert encoder.fetch_model() == tmp_path
    assert fetch.call_count == 2
