import json
from uuid import uuid4

import httpx
import pytest

from nimbus import client as cli


@pytest.mark.parametrize(
    ("final", "code"),
    [
        ('event: finish\ndata: {"status":200,"ticket_id":"T123"}\n\n', 0),
        ('event: finish\ndata: {"status":502,"error":"partial_generation"}\n\n', 1),
        ("", 1),
    ],
)
def test_chat_streams_and_requires_terminal_event(monkeypatch, capsys, final, code):
    token = uuid4().hex
    monkeypatch.setenv("TOKEN_ALICE", token)
    args = cli.parser().parse_args(["chat", "demo", "Вопрос о правилах", "--key", "k1"])

    def serve(request):
        assert request.headers["authorization"] == "Bearer " + token
        assert request.url.path == "/chat"
        assert json.loads(request.content) == {
            "session": "demo",
            "idempotency_key": "k1",
            "text": "Вопрос о правилах",
        }
        stream = (
            'event: start\ndata: {"request_id":"r1"}\n\n'
            'event: text\ndata: {"text":"Один "}\n\n'
            'event: text\ndata: {"text":"ответ"}\n\n'
        )
        return httpx.Response(200, text=stream + final)

    with httpx.Client(
        base_url="http://api", transport=httpx.MockTransport(serve)
    ) as client:
        assert cli.run(client, args) == code
    out, err = capsys.readouterr()
    assert "Один ответ" in out and "request_id = r1" in err
    assert token not in out + err
    assert ("ticket_id = T123" in out) == (code == 0)
