"""Small scripted model for transport tests. Echo only data seen in the prompt."""

import asyncio
import json
import re

import httpx


def next_step(context, fault=None):
    text = context["question"]
    seen = [item["tool"] for item in context["observations"]]
    if fault == "invalid_tool":
        return {"tool": "create_ticket", "proposal_id": "a" * 32}
    if fault == "repeat_tool":
        return {"tool": "search_knowledge", "query": text}
    if fault == "step_limit":
        return {"tool": "search_knowledge", "query": f"{text} {len(seen)}"}
    if fault == "refine" and not seen:
        return {"tool": "search_knowledge", "query": "Восстановление удалённых файлов"}
    if fault == "status_first" and not seen:
        return {"tool": "get_service_status", "service_id": "upload"}

    if not seen:
        if ticket := re.search(r"\bT\d+\b", text):
            return {"tool": "get_ticket", "ticket_id": ticket[0]}
        if text.startswith(("Подготовь", "Составь", "Измени")):
            return {
                "tool": "prepare_ticket",
                "service_id": "search" if "поиск" in text else "upload",
                "priority": "P2",
            }
        if any(word in text for word in ("тариф", "сбой", "работает?")):
            return {"tool": "get_account"}
    if seen == ["get_account"] and ("сбой" in text or "работает?" in text):
        service = "auth" if "вход" in text else "upload"
        return {"tool": "get_service_status", "service_id": service}
    return {"tool": "answer"}


def answer(context):
    for item in reversed(context["observations"]):
        if item["tool"] != "search_knowledge":
            return json.dumps(item["result"], ensure_ascii=False)
    if context["memory"]:
        return context["memory"][0]["value"]
    if context["documents"]:
        doc = context["documents"][0]
        return f"{doc['text']} [{doc['document_id']}@v{doc['version']}]"
    return "В источниках нет ответа."


async def simulate(kind, payload, stats, fault, attempt):
    context = json.loads(payload["messages"][-1]["content"])
    if (kind == "answer" or context["observations"]) and (fault or "").endswith("_once"):
        fault = None
    if fault == "slow":
        await asyncio.sleep(10)
    if fault in {"timeout", "timeout_once"} and (not attempt or fault == "timeout"):
        raise httpx.ReadTimeout("simulated")
    if fault in {"429_once", "503_once", "503"} and (not attempt or fault == "503"):
        status = int(fault.split("_")[0])
        request = httpx.Request("POST", "http://test")
        httpx.Response(status, request=request).raise_for_status()
    stats.update(input_tokens=23, output_tokens=9)
    if kind == "plan":
        yield json.dumps({"step": next_step(context, fault)}, ensure_ascii=False)
    else:
        yield "Ответ "
        if fault == "partial":
            raise httpx.ReadError("closed")
        yield answer(context)
        if fault == "refine":
            yield " [forged"
            yield "@v9]"
