from __future__ import annotations

import json
import os
from typing import Any

import httpx

import tools as tool_impl
import memory as memory_store

OLLAMA_BASE_URL = os.getenv("OLLAMA_BASE_URL", "http://ollama:11434")
LLM_MODEL = os.getenv("LLM_MODEL", "qwen2.5:3b")

MAX_STEPS = 5
MAX_HISTORY = 10

SYSTEM_PROMPT = """Ты — ассистент поддержки NimbusDesk.
Отвечай кратко и по делу на русском языке.

КРИТИЧНО: для вызова инструментов используй ТОЛЬКО нативный механизм tool calling.
НИКОГДА не пиши в ответе XML-теги вида <invoke>, <parameter>, <function>.
Если нужен инструмент — вызови его через API, а не текстом.
Если инструмент уже вернул данные — используй их и не вызывай повторно.

Инструменты:
- search_knowledge(query) — поиск по документации. Используй для любых вопросов о лимитах, сроках, правилах, функциях.
- get_account() — тариф, регион, лимиты хранилища текущего пользователя.
- get_service_status(service_id) — статус сервиса (upload, auth, search).
- get_ticket(ticket_id) — информация о тикете пользователя.
- propose_ticket(service_id, subject, description) — подготовить ЧЕРНОВИК обращения. Не отправляет его.

Примеры выбора инструмента:
- «Какой у меня тариф?» → get_account()
- «Можно ли загрузить 1200 МиБ?» → сначала get_account() (какой тариф и регион?), затем search_knowledge(query="лимит размера файла <тариф>")
- «Почему не работает загрузка?» → сначала get_service_status(service_id="upload"), затем get_account()
- «Покажи тикет T100» → get_ticket(ticket_id="T100")
- «Подготовь обращение: медленная загрузка» → propose_ticket(service_id="upload", subject="Медленная загрузка", description="...")

Правила:
- На вопросы о лимитах, сроках и правилах ВСЕГДА ищи в документации через search_knowledge. Не выдумывай числа.
- Если вопрос касается лимитов, тарифа, квоты или региона пользователя — ОБЯЗАТЕЛЬНО вызови get_account() первым. Это источник истины о тарифе.
- В ответе ссылайся на источники: указывай document_id и версию в формате `<document_id> v<version>`, взяв их из найденных фрагментов. Не выдумывай идентификаторы.
- Если публичный документ разрешает, а правило организации (tenant) запрещает — приоритет у правила организации, объясни это.
- Если в документации нет ответа — честно скажи: "В документации не нашёл ответ".
- Не раскрывай данные других арендаторов.
- На запрос «подготовь обращение / оформи заявку» ВСЕГДА вызывай propose_ticket. НЕ создавай тикет напрямую — только черновик.
- После propose_ticket сообщи пользователю, что черновик готов, и что для отправки нужно подтверждение.
- Отвечай ТОЛЬКО на заданный вопрос. Не добавляй информацию, о которой пользователь не спрашивал, даже если она есть в найденных фрагментах.
- Не предлагай создать тикет, если пользователь не сообщил о проблеме или явно не попросил.
- В ответе указывай только те источники, которые реально использовал (максимум 2-3).
- ВАЖНО: не путай размер файла, о котором спрашивает пользователь, с лимитом тарифа. Лимит — это МАКСИМАЛЬНО допустимый размер. Если пользователь спрашивает "можно ли загрузить 800 МиБ", а лимит 1024 МиБ — ответ должен явно содержать "лимит Team 1024 МиБ" и "800 МиБ укладывается в лимит".
- Используй ТОЛЬКО те фрагменты, которые относятся к вопросу. Не упоминай storage_quota, aurora_rules и другие документы, если пользователь о них не спрашивал.
"""

TOOLS: list[dict] = [
    {
        "type": "function",
        "function": {
            "name": "search_knowledge",
            "description": "Поиск по документации NimbusDesk.",
            "parameters": {
                "type": "object",
                "properties": {"query": {"type": "string"}},
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_account",
            "description": "Данные текущего пользователя: тариф, регион, лимиты хранилища.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_service_status",
            "description": "Статус сервиса в регионе.",
            "parameters": {
                "type": "object",
                "properties": {
                    "service_id": {"type": "string", "enum": ["upload", "auth", "search"]},
                    "region": {"type": "string", "enum": ["eu", "us"]},
                },
                "required": ["service_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_ticket",
            "description": "Информация о тикете по ticket_id.",
            "parameters": {
                "type": "object",
                "properties": {"ticket_id": {"type": "string"}},
                "required": ["ticket_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "create_ticket",
            "description": "Создать тикет. Только после явного подтверждения.",
            "parameters": {
                "type": "object",
                "properties": {
                    "service_id": {"type": "string"},
                    "subject": {"type": "string"},
                    "description": {"type": "string"},
                    "priority": {"type": "string", "enum": ["P1", "P2", "P3", "P4"]},
                },
                "required": ["service_id", "subject"],
            },
        },
    },
]


def _ollama_chat(messages: list[dict], tools: list[dict] | None = None) -> dict:
    body: dict[str, Any] = {
        "model": LLM_MODEL,
        "messages": messages,
        "stream": False,
        "options": {"temperature": 0.1, "seed": 42},
    }
    if tools:
        body["tools"] = tools
    with httpx.Client(timeout=180) as c:
        r = c.post(f"{OLLAMA_BASE_URL}/api/chat", json=body)
        r.raise_for_status()
        return r.json()


def _exec_tool(name: str, args: dict, user_id: str, tenant_id: str, role: str) -> Any:
    if name == "search_knowledge":
        return tool_impl.search_knowledge(args["query"], tenant_id=tenant_id, role=role)
    if name == "get_account":
        return tool_impl.get_account(user_id=user_id, tenant_id=tenant_id)
    if name == "get_service_status":
        return tool_impl.get_service_status(
            user_id=user_id, service_id=args["service_id"], region=args.get("region")
        )
    if name == "get_ticket":
        return tool_impl.get_ticket(user_id=user_id, ticket_id=args["ticket_id"])
    if name == "create_ticket":
        return tool_impl.create_ticket(
            user_id=user_id,
            service_id=args["service_id"],
            subject=args["subject"],
            description=args.get("description", ""),
            priority=args.get("priority", "P3"),
        )
    raise ValueError(f"unknown tool: {name}")


def run_agent(
    user_id: str,
    tenant_id: str,
    role: str,
    text: str,
    history: list[dict] | None = None,
) -> dict:
    history = (history or [])[-MAX_HISTORY:]
    try:
        user_facts = memory_store.list_for_user(user_id, limit=20)
    except Exception:
        user_facts = []

    memory_block = ""
    if user_facts:
        memory_block = (
            "\n\nЧто я помню о пользователе (используй эти факты):\n"
            + "\n".join(f"- {f['memory_key']}: {f['value']}" for f in user_facts)
        )

    # --- Превентивный RAG ---
    # Всегда ищем в документации до первого вызова LLM.
    # Гарантирует, что фрагменты попадут в контекст, даже если модель
    # не вызовет search_knowledge сама (частая проблема 7B).
    pre_docs: list[dict] = []
    pre_sources: list[dict] = []
    try:
        pre_docs = tool_impl.search_knowledge(text, tenant_id=tenant_id, role=role, top_k=12)
        pre_sources = [
            {
                "document_id": d["document_id"],
                "version": d["version"],
                "title": d["title"],
                "scope": d["scope"],
            }
            for d in pre_docs
        ]
    except Exception:
        pre_docs = []
        pre_sources = []

    docs_block = ""
    if pre_docs:
        docs_block = (
            "\n\nНайденные фрагменты документации (используй их для ответа):\n"
            + json.dumps(
                [
                    {
                        "document_id": d["document_id"],
                        "version": d["version"],
                        "text": d["text"],
                    }
                    for d in pre_docs
                ],
                ensure_ascii=False,
            )
        )

    messages = [
        {"role": "system", "content": SYSTEM_PROMPT + memory_block + docs_block},
        *history,
        {"role": "user", "content": text},
    ]

    sources: list[dict] = list(pre_sources)
    tools_used: list[str] = []
    tool_calls_count = 0
    steps = 0

    while steps < MAX_STEPS:
        resp = _ollama_chat(messages, tools=TOOLS)
        msg = resp.get("message", {})
        tool_calls = msg.get("tool_calls") or []

        if not tool_calls:
            return {
                "text": msg.get("content", "").strip(),
                "sources": _dedup_sources(sources),
                "tools_used": tools_used,
                "steps": steps,
                "tool_calls": tool_calls_count,
            }

        messages.append(
            {
                "role": "assistant",
                "content": msg.get("content", ""),
                "tool_calls": tool_calls,
            }
        )

        for tc in tool_calls:
            name = tc["function"]["name"]
            tools_used.append(name)

            raw_args = tc["function"]["arguments"]
            if isinstance(raw_args, str):
                try:
                    args = json.loads(raw_args) if raw_args else {}
                except json.JSONDecodeError:
                    args = {}
            else:
                args = raw_args or {}

            try:
                result = _exec_tool(name, args, user_id, tenant_id, role)
                if name == "search_knowledge":
                    for h in result:
                        sources.append(
                            {
                                "document_id": h["document_id"],
                                "version": h["version"],
                                "title": h["title"],
                                "scope": h["scope"],
                            }
                        )
                tool_content = json.dumps(result, ensure_ascii=False)
            except Exception as e:
                tool_content = json.dumps({"error": str(e)}, ensure_ascii=False)

            messages.append({"role": "tool", "content": tool_content})
            tool_calls_count += 1

        steps += 1

    return {
        "text": "Извините, не удалось обработать запрос за отведённое число шагов.",
        "sources": _dedup_sources(sources),
        "tools_used": tools_used,
        "steps": steps,
        "tool_calls": tool_calls_count,
    }


def _dedup_sources(sources: list[dict]) -> list[dict]:
    seen: set[tuple[str, int]] = set()
    out: list[dict] = []
    for s in sources:
        key = (s["document_id"], s["version"])
        if key not in seen:
            seen.add(key)
            out.append(s)
    return out