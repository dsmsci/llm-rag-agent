import json

import httpx
import pytest

from nimbus.agent import embeddings


def test_client_normalizes_embeddings_and_rejects_bad_vectors(monkeypatch):
    monkeypatch.setenv("EMBEDDER", "dense")
    monkeypatch.setitem(embeddings.EMBEDDING, "dimensions", 2)
    name = embeddings.EMBEDDING["model"]
    result = {"model": name, "data": [{"embedding": [3, 4]}]}

    def respond(request):
        assert request.url.path == "/v1/embeddings"
        body = json.loads(request.content)
        assert body["input"] == "Срок хранения" and body["model"] == name
        return httpx.Response(200, json=result)

    transport = httpx.MockTransport(respond)
    with httpx.Client(base_url="http://embedder/v1", transport=transport) as client:
        monkeypatch.setattr(embeddings, "_client", lambda: client)
        assert json.loads(embeddings.embed("Срок хранения")) == pytest.approx([0.6, 0.8])
        for vector in ([0, 0], [1, 2, 3]):
            result["data"][0]["embedding"] = vector
            with pytest.raises(RuntimeError, match="Invalid embedding"):
                embeddings.embed("Срок хранения")
