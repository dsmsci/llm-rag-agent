"""Command line client for the NimbusDesk HTTP API."""

import argparse
import json
import os
import sys
from urllib.parse import quote
from uuid import uuid4

import httpx

from nimbus.config import CFG
from nimbus.sse import events


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(description=__doc__)
    commands = root.add_subparsers(dest="command", required=True)
    commands.add_parser("health", help="проверить сервисы и доступ к модели")

    def authenticated(name, help_text):
        command = commands.add_parser(name, help=help_text)
        command.add_argument("--user", default="alice", help="имя тестового пользователя")
        return command

    chat = authenticated("chat", "отправить сообщение")
    confirm = authenticated("confirm", "подтвердить конкретное предложение")
    for command in (chat, confirm):
        command.add_argument("session")
        command.add_argument("--key", help="ключ идемпотентности, по умолчанию новый UUID")
    chat.add_argument("text")
    confirm.add_argument("proposal_id")

    authenticated("history", "показать завершённые сообщения").add_argument("session")
    trace = authenticated("trace", "показать список запросов или указанную трассу")
    trace.add_argument("request_id", nargs="?")

    authenticated("memory", "показать сохранённые факты")
    remember = authenticated("remember", "запомнить или обновить факт")
    remember.add_argument("memory_key")
    remember.add_argument("value")
    authenticated("forget", "удалить факт").add_argument("memory_key")
    return root


def stream(client: httpx.Client, body: dict) -> int:
    print("idempotency_key =", body["idempotency_key"], file=sys.stderr, flush=True)
    with client.stream("POST", "/chat", json=body) as response:
        if not response.is_success:
            response.read()
            response.raise_for_status()
        for event, data in events(response):
            if event == "start":
                print("request_id =", data["request_id"], file=sys.stderr)
                print("replay =", json.dumps(data.get("replay", False)), file=sys.stderr)
            elif event == "text":
                print(data["text"], end="", flush=True)
            elif event == "proposal":
                print("\n" + json.dumps(data, ensure_ascii=False, indent=2), end="")
            elif event == "finish":
                print()
                if data["status"] != 200:
                    print(f"{data['status']} {data['error']}", file=sys.stderr)
                    return 1
                if data.get("ticket_id"):
                    print("ticket_id =", data["ticket_id"])
                return 0
    print("\nПоток оборвался до финального события.", file=sys.stderr)
    return 1


def run(client: httpx.Client, args: argparse.Namespace) -> int:
    if args.command == "health":
        response = client.get("/health")
        print(json.dumps(response.json(), ensure_ascii=False, indent=2))
        return (
            0
            if response.is_success
            and response.json().get("ok")
            and response.json().get("llm")
            else 1
        )

    name = f"TOKEN_{args.user.upper()}"
    if not os.getenv(name):
        raise SystemExit(f"Не задана переменная {name}")
    client.headers["Authorization"] = "Bearer " + os.environ[name]

    if args.command in {"chat", "confirm"}:
        body = {"session": args.session, "idempotency_key": args.key or uuid4().hex}
        if args.command == "chat":
            body["text"] = args.text
        else:
            body["proposal_id"] = args.proposal_id
        return stream(client, body)

    if args.command == "history":
        response = client.get("/history/" + quote(args.session, safe=""))
    elif args.command == "trace":
        suffix = "/" + quote(args.request_id, safe="") if args.request_id else ""
        response = client.get("/requests" + suffix)
    elif args.command == "memory":
        response = client.get("/memory")
    else:
        path = "/memory/" + quote(args.memory_key, safe="")
        if args.command == "forget":
            response = client.delete(path)
        else:
            response = client.put(path, json={"value": args.value})
    result = response.raise_for_status().json()
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def main() -> int:
    args = parser().parse_args()
    try:
        with httpx.Client(
            base_url=os.getenv("DESK_URL", CFG["runtime"]["client_url"]),
            timeout=CFG["runtime"]["limits"]["deadline_s"] + 5,
            trust_env=False,
        ) as client:
            return run(client, args)
    except httpx.HTTPStatusError as exc:
        print(f"HTTP {exc.response.status_code} {exc.response.text}", file=sys.stderr)
    except (httpx.HTTPError, json.JSONDecodeError) as exc:
        print(f"Ошибка клиента: {type(exc).__name__}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
