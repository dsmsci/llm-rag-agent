"""One private application process and one database namespace per experiment."""

import json
import os
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from urllib.parse import quote
from uuid import uuid4

import httpx

from nimbus.config import CFG, ROOT
from nimbus.sse import events
from nimbus.storage import db, domain


def _headers(user_id: str) -> dict[str, str]:
    token = os.environ[f"TOKEN_{user_id.upper()}"]
    return {"Authorization": f"Bearer {token}"}


def _elapsed(start: float) -> float:
    return round((time.perf_counter() - start) * 1000, 3)


def _wait_ready(process: subprocess.Popen, client: httpx.Client, path: str) -> dict:
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"Uvicorn exited with {process.returncode}")
        try:
            return client.get(path, timeout=2).raise_for_status().json()
        except httpx.TransportError:
            time.sleep(0.1)
    raise TimeoutError(f"{client.base_url.join(path)} did not become ready")


@contextmanager
def serve(app: str, ready: str, **env: str) -> Iterator[tuple[httpx.Client, dict]]:
    """Run a local ASGI service and wait for its readiness endpoint."""
    # Keep the port reserved until uvicorn inherits the bound socket.
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{sock.getsockname()[1]}"
        fd = sock.fileno()
        command = [sys.executable, "-m", "uvicorn", app, "--log-level", "warning"]
        process = subprocess.Popen(
            [*command, "--fd", str(fd)], pass_fds=(fd,), env=os.environ | env, cwd=ROOT
        )
    try:
        timeout = CFG["runtime"]["limits"]["deadline_s"] + 5
        with httpx.Client(base_url=url, trust_env=False, timeout=timeout) as client:
            yield client, _wait_ready(process, client, ready)
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


class Run:
    """Share a thread-safe HTTP client across independent user sessions."""

    def __init__(self, config: str, space: str | None = None):
        self.config = config
        self.space = space or f"bench-{uuid4().hex}"
        if self.space == "live":
            raise ValueError("Tests must have their own namespace")
        self._server = ExitStack()
        self.client: httpx.Client | None = None
        self.meta: dict = {}

    def __enter__(self):
        with db.connect() as conn:
            domain.seed(conn, self.space)
        self.restart()
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self) -> None:
        self._server.close()
        self.client = None

    def restart(self, config: str | None = None) -> None:
        self.close()
        if config is not None:
            self.config = config
        server = serve(
            "nimbus.api.agent:app", "/meta", APP_SPACE=self.space, CONFIG=self.config
        )
        self.client, self.meta = self._server.enter_context(server)
        if self.meta.get("config") != self.config:
            self.close()
            raise RuntimeError("Unexpected configuration after restart")

    def history(self, user_id: str, session: str) -> list[dict]:
        response = self.client.get(
            "/history/" + quote(session, safe=""), headers=_headers(user_id)
        )
        return response.raise_for_status().json()

    def state(self) -> dict:
        queries = {
            "tickets": """SELECT * FROM domain.tickets WHERE space=%s
                          AND proposal_id IS NOT NULL ORDER BY ticket_id""",
            "memories": """SELECT space, tenant_id, user_id, memory_key,
                                  memory_id::text, value, version, deleted
                           FROM memory_facts WHERE space=%s ORDER BY user_id, memory_key""",
            "memory_vectors": """SELECT v.memory_id::text, v.version
                                 FROM memory_index v JOIN memory_facts m USING (memory_id)
                                 WHERE m.space=%s ORDER BY m.user_id, m.memory_key""",
            "proposals": "SELECT * FROM proposals WHERE space=%s ORDER BY proposal_id",
        }
        with db.connect() as conn:
            return {
                name: conn.execute(query, (self.space,)).fetchall()
                for name, query in queries.items()
            }

    def step(self, step: dict, fault: str | None = None) -> dict:
        headers = _headers(step["user_id"])
        if fault:
            headers["X-Fault"] = fault
        result = {
            "status": 0,
            "answer": "",
            "proposal": None,
            "ticket_id": None,
            "trace": {},
            "memory": None,
            "client_ttft_ms": None,
        }
        start = time.perf_counter()
        try:
            if step["operation"] in {"remember", "update_memory", "delete_memory"}:
                path = "/memory/" + quote(step["memory_key"], safe="")
                if step["operation"] == "delete_memory":
                    response = self.client.delete(path, headers=headers)
                else:
                    response = self.client.put(
                        path, headers=headers, json={"value": step["value"]}
                    )
                result["status"] = response.status_code
                if response.is_success:
                    result["memory"] = response.json()
                else:
                    result["error"] = f"HTTP {response.status_code}"
            else:
                self._chat(step, headers, result, start)
        except (httpx.HTTPError, json.JSONDecodeError) as exc:
            result.update(status=0, error=type(exc).__name__)
        result["client_duration_ms"] = _elapsed(start)
        # Fetch the persisted trace outside the end-to-end response timer.
        if request_id := result.get("request_id"):
            try:
                trace = self.client.get(
                    "/requests/" + quote(request_id, safe=""),
                    headers=_headers(step["user_id"]),
                    timeout=10,
                )
                result["trace"] = trace.raise_for_status().json()
            except (httpx.HTTPError, json.JSONDecodeError) as exc:
                result["trace_error"] = type(exc).__name__
        return result

    def _chat(self, step: dict, headers: dict, result: dict, start: float) -> None:
        body = {
            "session": step["session"],
            "idempotency_key": step.get("idempotency_key", uuid4().hex),
        }
        if step["operation"] == "message":
            body["text"] = step["text"]
        elif step["operation"] in {"confirm_proposal", "repeat_confirmation"}:
            body["proposal_id"] = step["proposal_id"]
        else:
            raise ValueError(f"Unsupported operation: {step['operation']}")

        with self.client.stream("POST", "/chat", json=body, headers=headers) as response:
            if not response.is_success:
                result.update(
                    status=response.status_code, error=f"HTTP {response.status_code}"
                )
                return
            for event, data in events(response):
                if event == "start":
                    result["request_id"] = data["request_id"]
                    result["replay"] = data.get("replay", False)
                elif event == "text":
                    if result["client_ttft_ms"] is None and data["text"].strip():
                        result["client_ttft_ms"] = _elapsed(start)
                    result["answer"] += data["text"]
                elif event == "proposal":
                    result["proposal"] = data
                elif event == "finish":
                    result["status"] = data["status"]
                    result["ticket_id"] = data.get("ticket_id")
                    if data.get("error"):
                        result["error"] = data["error"]
        if not result["status"]:
            result["error"] = "incomplete_stream"
