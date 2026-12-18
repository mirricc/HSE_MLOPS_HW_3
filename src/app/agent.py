from __future__ import annotations

import json
import os
from typing import Any
import time
import httpx
import telemetry
import tools as tool_impl
import memory as memory_store
import proposals as proposal_store
import config as app_config
from rag import INDEX_VERSION
from typing import Iterator

OLLAMA_BASE_URL = os.getenv("OLLAMA_BASE_URL", "http://ollama:11434")
LLM_MODEL = os.getenv("LLM_MODEL", "qwen2.5:3b")
PROMPT_VERSION = "prompt-v2"

TEMPERATURE = float(app_config.LLM.get("temperature", 0.1))
SEED = int(app_config.LLM.get("seed", 42))
MAX_STEPS = int(app_config.LIMITS.get("max_steps", 5))
MAX_HISTORY = int(app_config.LIMITS.get("max_history", 10))

MAX_TOOL_CALLS = int(app_config.LIMITS.get("max_tool_calls", 10))
MAX_TOTAL_TOKENS = int(app_config.LIMITS.get("max_total_tokens", 20000))
MAX_REQUEST_SECONDS = float(app_config.LIMITS.get("max_request_seconds", 180))
LLM_MAX_RETRIES = int(app_config.LLM.get("max_retries", 3))
LLM_RETRY_BACKOFF = float(app_config.LLM.get("retry_backoff", 1.5))
TOP_K = int(app_config.RAG.get("top_k", 12))
ALLOWED_SERVICES = {"upload", "auth", "search"}

# Управляемый имитатор сбоев LLM (для тестов/демонстрации, без платных вызовов)
FAULT: dict[str, Any] = {"mode": None, "remaining": 0}


def set_fault(mode: str | None, count: int = 1) -> None:
    if not mode:
        FAULT["mode"] = None
        FAULT["remaining"] = 0
        return
    FAULT["mode"] = mode
    FAULT["remaining"] = count


def _maybe_fault() -> None:
    mode = FAULT.get("mode")
    if not mode or FAULT.get("remaining", 0) <= 0:
        return
    FAULT["remaining"] -= 1
    if FAULT["remaining"] <= 0:
        FAULT["mode"] = None
    if mode in ("llm_429_once", "llm_429_always"):
        raise httpx.ConnectError("injected 429 from LLM")
    if mode in ("llm_timeout_once", "llm_timeout_always"):
        raise httpx.ReadTimeout("injected timeout from LLM")


def _snapshot(messages: list[dict], limit: int = 240) -> list[dict]:
    return [
        {
            "role": m.get("role"),
            "content_len": len(str(m.get("content", ""))),
            "preview": str(m.get("content", ""))[:limit],
        }
        for m in messages
    ]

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
            "name": "propose_ticket",
            "description": "Подготовить ЧЕРНОВИК обращения. Не отправляет его; для отправки пользователь должен отдельно подтвердить.",
            "parameters": {
                "type": "object",
                "properties": {
                    "service_id": {"type": "string", "enum": ["upload", "auth", "search"]},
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
        "options": {"temperature": TEMPERATURE, "seed": SEED},
    }
    if tools:
        body["tools"] = tools

    last_exc: Exception | None = None
    for attempt in range(LLM_MAX_RETRIES):
        t0 = time.time()
        try:
            _maybe_fault()
            with httpx.Client(timeout=180) as c:
                r = c.post(f"{OLLAMA_BASE_URL}/api/chat", json=body)
                if r.status_code == 429 or 500 <= r.status_code < 600:
                    raise httpx.HTTPStatusError(
                        f"retryable status {r.status_code}", request=r.request, response=r
                    )
                r.raise_for_status()
                data = r.json()
            duration = time.time() - t0
            tokens_in = int(data.get("prompt_eval_count", 0) or 0)
            tokens_out = int(data.get("eval_count", 0) or 0)
            telemetry.record_llm_call(duration, tokens_in, tokens_out)
            with telemetry.span(
                "agent.llm_call",
                attributes={
                    "model": LLM_MODEL,
                    "prompt_version": PROMPT_VERSION,
                    "config_version": app_config.VERSION,
                    "temperature": TEMPERATURE,
                    "seed": SEED,
                    "duration_ms": round(duration * 1000, 3),
                    "tokens_input": tokens_in,
                    "tokens_output": tokens_out,
                    "tool_calls_requested": len(data.get("message", {}).get("tool_calls") or []),
                    "attempt": attempt + 1,
                    "context_snapshot": _snapshot(messages),
                },
            ):
                pass
            return data
        except (httpx.ReadTimeout, httpx.ConnectError, httpx.HTTPStatusError) as e:
            last_exc = e
            telemetry.record_metric("agent_llm_retries_total", 1)
            if attempt == LLM_MAX_RETRIES - 1:
                raise
            time.sleep(LLM_RETRY_BACKOFF ** attempt)
    raise last_exc or RuntimeError("llm call failed")

def _ollama_chat_stream(
    messages: list[dict], tools: list[dict] | None = None
) -> Iterator[dict]:
    """Генерирует чанки из Ollama /api/chat stream=true.
    Yield: {"type": "token", "text": ...} | {"type": "tool_calls", "tool_calls": [...]}
    """
    body: dict[str, Any] = {
        "model": LLM_MODEL,
        "messages": messages,
        "stream": True,
        "options": {"temperature": TEMPERATURE, "seed": SEED},
    }
    if tools:
        body["tools"] = tools

    _maybe_fault()
    collected_calls: list[dict] = []
    t0 = time.time()
    first_chunk = True
    tokens_in = 0
    tokens_out = 0
    with telemetry.span(
        "agent.llm_call_stream",
        attributes={
            "model": LLM_MODEL,
            "prompt_version": PROMPT_VERSION,
            "config_version": app_config.VERSION,
            "temperature": TEMPERATURE,
            "seed": SEED,
            "stream": True,
            "context_snapshot": _snapshot(messages),
        },
    ) as sp:
        with httpx.Client(timeout=180) as c:
            with c.stream("POST", f"{OLLAMA_BASE_URL}/api/chat", json=body) as r:
                r.raise_for_status()
                for line in r.iter_lines():
                    if not line:
                        continue
                    try:
                        chunk = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    msg = chunk.get("message", {})
                    if first_chunk and (msg.get("content") or msg.get("tool_calls")):
                        first_chunk = False
                        dt = time.time() - t0
                        sp.attributes["llm_ttft_ms"] = round(dt * 1000, 3)
                        telemetry.record_llm_ttft(dt)
                    if msg.get("content"):
                        yield {"type": "token", "text": msg["content"]}
                    if msg.get("tool_calls"):
                        collected_calls.extend(msg["tool_calls"])
                    if chunk.get("done"):
                        tokens_in = int(chunk.get("prompt_eval_count", 0) or 0)
                        tokens_out = int(chunk.get("eval_count", 0) or 0)
                        break
        duration = time.time() - t0
        sp.attributes["duration_ms"] = round(duration * 1000, 3)
        sp.attributes["tokens_input"] = tokens_in
        sp.attributes["tokens_output"] = tokens_out
        if tokens_in or tokens_out:
            telemetry.record_llm_call(duration, tokens_in, tokens_out)

    if collected_calls:
        yield {"type": "tool_calls", "tool_calls": collected_calls}

def _require(args: Any, tool: str, keys: list[str]) -> None:
    if not isinstance(args, dict):
        raise ValueError(f"{tool}: arguments must be an object")
    missing = [k for k in keys if k not in args or args[k] in (None, "")]
    if missing:
        raise ValueError(f"{tool}: missing required arguments: {missing}")


def _exec_tool(
    name: str, args: dict, user_id: str, tenant_id: str, role: str, session: str = "s1"
) -> Any:
    if name == "search_knowledge":
        _require(args, name, ["query"])
        return tool_impl.search_knowledge(
            str(args["query"]), tenant_id=tenant_id, role=role, top_k=TOP_K
        )
    if name == "get_account":
        _require(args, name, [])
        return tool_impl.get_account(user_id=user_id, tenant_id=tenant_id)
    if name == "get_service_status":
        _require(args, name, ["service_id"])
        if args["service_id"] not in ALLOWED_SERVICES:
            raise ValueError(f"unknown service_id: {args['service_id']}")
        return tool_impl.get_service_status(
            user_id=user_id, service_id=args["service_id"], region=args.get("region")
        )
    if name == "get_ticket":
        _require(args, name, ["ticket_id"])
        return tool_impl.get_ticket(user_id=user_id, ticket_id=str(args["ticket_id"]))
    if name == "propose_ticket":
        _require(args, name, ["service_id", "subject"])
        if args["service_id"] not in ALLOWED_SERVICES:
            raise ValueError(f"unknown service_id: {args['service_id']}")
        priority = args.get("priority", "P3")
        if priority not in ("P1", "P2", "P3", "P4"):
            raise ValueError(f"invalid priority: {priority}")
        return proposal_store.propose(
            user_id=user_id,
            session=session,
            service_id=str(args["service_id"]),
            subject=str(args["subject"]),
            description=str(args.get("description", "")),
            priority=priority,
        )
    raise ValueError(f"unknown tool: {name}")

def run_agent_stream(
    user_id: str,
    tenant_id: str,
    role: str,
    text: str,
    history: list[dict] | None = None,
    session: str = "s1",
) -> Iterator[dict]:
    """Yield: {"type": "token"|"tool_call"|"done"|"error", ...}"""
    tid = telemetry.new_trace_id()
    start = time.time()
    ttft_recorded = False
    total_tokens = 0
    tool_calls_total = 0
    steps = 0
    sources: list[dict] = []
    tools_used: list[str] = []

    with telemetry.span(
        "agent.request.stream",
        trace_id=tid,
        attributes={"user_id": user_id, "tenant_id": tenant_id, "session": session,
                    "text_len": len(text), "config_version": app_config.VERSION,
                    "prompt_version": PROMPT_VERSION},
    ) as root_span:
        try:
            # память + превентивный RAG (как в не-стриминговом)
            try:
                with telemetry.span("agent.memory_search", trace_id=tid,
                                    attributes={"user_id": user_id}) as sp:
                    user_facts = []
                    method = "semantic"
                    try:
                        user_facts = memory_store.search(user_id, text, limit=5)
                    except Exception:
                        user_facts = []
                    if not user_facts:
                        method = "list_fallback"
                        user_facts = memory_store.list_for_user(user_id, limit=20)
                    sp.attributes["method"] = method
                    sp.attributes["facts_count"] = len(user_facts)
                    sp.attributes["memory_keys"] = [f["memory_key"] for f in user_facts]
            except Exception:
                user_facts = []

            memory_block = ""
            if user_facts:
                memory_block = (
                    "\n\nЧто я помню о пользователе:\n"
                    + "\n".join(f"- {f['memory_key']}: {f['value']}" for f in user_facts)
                )

            pre_docs: list[dict] = []
            try:
                with telemetry.span("agent.rag_search.preemptive", trace_id=tid,
                                    attributes={"top_k": TOP_K}) as sp:
                    pre_docs = tool_impl.search_knowledge(
                        text, tenant_id=tenant_id, role=role, top_k=TOP_K
                    )
                    sp.attributes["hits"] = len(pre_docs)
                    sp.attributes["index_version"] = INDEX_VERSION
                    sp.attributes["filters"] = {
                        "status": "current",
                        "tenant_id": tenant_id,
                        "role": role,
                        "scope": "public|tenant|operator_if_role",
                    }
                    sp.attributes["chunks"] = [
                        {
                            "document_id": d["document_id"],
                            "version": d["version"],
                            "chunk_id": d.get("chunk_id"),
                            "score": round(float(d.get("score", 0.0)), 4),
                        }
                        for d in pre_docs
                    ]
                telemetry.record_metric("agent_rag_searches_total", 1)
                sources.extend(
                    {"document_id": d["document_id"], "version": d["version"],
                     "title": d["title"], "scope": d["scope"]}
                    for d in pre_docs
                )
            except Exception:
                pre_docs = []

            docs_block = ""
            if pre_docs:
                docs_block = (
                    "\n\nНайденные фрагменты документации:\n"
                    + json.dumps(
                        [{"document_id": d["document_id"], "version": d["version"],
                          "text": d["text"]} for d in pre_docs],
                        ensure_ascii=False,
                    )
                )

            hist_slice = (history or [])[-MAX_HISTORY:]
            messages = [
                {"role": "system", "content": SYSTEM_PROMPT + memory_block + docs_block},
                *hist_slice,
                {"role": "user", "content": text},
            ]
            root_span.attributes["context_composition"] = {
                "docs_count": len(pre_docs),
                "doc_ids": list(dict.fromkeys(d["document_id"] for d in pre_docs)),
                "memory_facts": len(user_facts),
                "history_messages": len(hist_slice),
                "system_prompt_chars": len(SYSTEM_PROMPT),
            }

            while steps < MAX_STEPS:
                if time.time() - start > MAX_REQUEST_SECONDS:
                    telemetry.record_metric("agent_requests_timeout", 1)
                    root_span.status = "ERROR"
                    root_span.error = "request_timeout"
                    yield {"type": "error", "reason": "request_timeout"}
                    break
                pending_calls: list[dict] = []
                streamed_text = ""

                for chunk in _ollama_chat_stream(messages, tools=TOOLS):
                    if chunk["type"] == "token":
                        if not ttft_recorded:
                            telemetry.record_ttft(time.time() - start)
                            ttft_recorded = True
                        streamed_text += chunk["text"]
                        total_tokens += 1  # грубая оценка
                        yield {"type": "token", "text": chunk["text"]}
                    elif chunk["type"] == "tool_calls":
                        pending_calls.extend(chunk["tool_calls"])

                if not pending_calls:
                    break

                if tool_calls_total + len(pending_calls) > MAX_TOOL_CALLS:
                    telemetry.record_metric("agent_budget_exceeded_total", 1)
                    root_span.status = "ERROR"
                    root_span.error = "tool_budget_exceeded"
                    yield {"type": "error", "reason": "tool_budget_exceeded",
                           "limit": MAX_TOOL_CALLS}
                    break

                messages.append(
                    {"role": "assistant", "content": streamed_text,
                     "tool_calls": pending_calls}
                )

                for tc in pending_calls:
                    name = tc["function"]["name"]
                    tools_used.append(name)
                    tool_calls_total += 1
                    raw_args = tc["function"]["arguments"]
                    try:
                        args = json.loads(raw_args) if isinstance(raw_args, str) and raw_args else (
                            raw_args or {}
                        )
                    except json.JSONDecodeError:
                        args = {}

                    yield {"type": "tool_call", "name": name, "args": args}

                    telemetry.record_metric("agent_tool_calls_total", 1)
                    try:
                        with telemetry.span("agent.tool_call", trace_id=tid,
                                            attributes={"tool": name, "args": args}) as sp:
                            result = _exec_tool(
                                name, args, user_id, tenant_id, role, session
                            )
                            if name == "search_knowledge":
                                sp.attributes["index_version"] = INDEX_VERSION
                                sp.attributes["filters"] = {
                                    "status": "current",
                                    "tenant_id": tenant_id,
                                    "role": role,
                                }
                                sp.attributes["chunks"] = [
                                    {
                                        "document_id": h["document_id"],
                                        "version": h["version"],
                                        "chunk_id": h.get("chunk_id"),
                                        "score": round(float(h.get("score", 0.0)), 4),
                                    }
                                    for h in result
                                ]
                        telemetry.record_metric("agent_tool_calls_ok", 1)
                        if name == "search_knowledge":
                            sources.extend(
                                {"document_id": h["document_id"], "version": h["version"],
                                 "title": h["title"], "scope": h["scope"]}
                                for h in result
                            )
                        messages.append(
                            {"role": "tool", "content": json.dumps(result, ensure_ascii=False)}
                        )
                    except Exception as e:
                        telemetry.record_metric("agent_tool_calls_error", 1)
                        messages.append(
                            {"role": "tool",
                             "content": json.dumps({"error": str(e)}, ensure_ascii=False)}
                        )

                steps += 1
                if total_tokens > MAX_TOTAL_TOKENS:
                    telemetry.record_metric("agent_budget_exceeded_total", 1)
                    root_span.status = "ERROR"
                    root_span.error = "token_budget_exceeded"
                    yield {"type": "error", "reason": "token_budget_exceeded",
                           "limit": MAX_TOTAL_TOKENS}
                    break

            # dedup sources
            seen = set()
            dedup = []
            for s in sources:
                k = (s["document_id"], s["version"])
                if k not in seen:
                    seen.add(k)
                    dedup.append(s)

            root_span.attributes.update({
                "steps": steps, "tool_calls": tool_calls_total,
                "tools_used": tools_used, "sources_count": len(dedup),
                "ttft_recorded": ttft_recorded,
            })
            telemetry.record_metric("agent_requests_total", 1)
            telemetry.record_metric("agent_requests_ok", 1)
            yield {
                "type": "done",
                "trace_id": tid,
                "sources": dedup,
                "tools_used": tools_used,
                "steps": steps,
                "tool_calls": tool_calls_total,
                "config_version": app_config.VERSION,
            }
        except Exception as e:
            telemetry.record_metric("agent_requests_total", 1)
            telemetry.record_metric("agent_requests_error", 1)
            yield {"type": "error", "reason": "internal_error", "detail": str(e),
                   "trace_id": tid}


def run_agent(
    user_id: str,
    tenant_id: str,
    role: str,
    text: str,
    history: list[dict] | None = None,
    session: str = "s1",
) -> dict:
    tid = telemetry.new_trace_id()
    with telemetry.span(
        "agent.request",
        trace_id=tid,
        attributes={
            "user_id": user_id,
            "tenant_id": tenant_id,
            "role": role,
            "session": session,
            "text_len": len(text),
            "config_version": app_config.VERSION,
            "prompt_version": PROMPT_VERSION,
        },
    ) as root_span:
        try:
            result = _run_agent_inner(
                user_id, tenant_id, role, text, history, session, tid
            )
        except Exception as e:
            telemetry.record_metric("agent_requests_total", 1)
            telemetry.record_metric("agent_requests_error", 1)
            root_span.status = "ERROR"
            root_span.error = f"{type(e).__name__}: {e}"
            return {
                "text": "Не удалось обработать запрос: сервис модели временно недоступен. Попробуйте позже.",
                "sources": [],
                "tools_used": [],
                "steps": 0,
                "tool_calls": 0,
                "trace_id": tid,
                "config_version": app_config.VERSION,
                "error": "llm_unavailable",
            }

        root_span.attributes.update({
            "steps": result.get("steps", 0),
            "tool_calls": result.get("tool_calls", 0),
            "tools_used": result.get("tools_used", []),
            "sources_count": len(result.get("sources", [])),
        })
        result["trace_id"] = tid
        result["config_version"] = app_config.VERSION

        telemetry.record_metric("agent_requests_total", 1)
        telemetry.record_metric("agent_requests_ok", 1)
        return result

def _run_agent_inner(
    user_id: str,
    tenant_id: str,
    role: str,
    text: str,
    history: list[dict] | None,
    session: str,
    trace_id: str,
) -> dict:
    history = (history or [])[-MAX_HISTORY:]
    t_start = time.time()

    try:
        with telemetry.span(
            "agent.memory_search",
            trace_id=trace_id,
            attributes={"user_id": user_id},
        ) as sp:
            user_facts = []
            method = "semantic"
            try:
                user_facts = memory_store.search(user_id, text, limit=5)
            except Exception:
                user_facts = []
            if not user_facts:
                method = "list_fallback"
                user_facts = memory_store.list_for_user(user_id, limit=20)
            sp.attributes["method"] = method
            sp.attributes["facts_count"] = len(user_facts)
            sp.attributes["memory_keys"] = [f["memory_key"] for f in user_facts]
    except Exception:
        user_facts = []

    memory_block = ""
    if user_facts:
        memory_block = (
            "\n\nЧто я помню о пользователе (используй эти факты):\n"
            + "\n".join(f"- {f['memory_key']}: {f['value']}" for f in user_facts)
        )

    # --- Превентивный RAG ---
    pre_docs: list[dict] = []
    pre_sources: list[dict] = []
    try:
        with telemetry.span(
            "agent.rag_search.preemptive",
            trace_id=trace_id,
            attributes={"top_k": TOP_K, "tenant_id": tenant_id, "role": role},
        ) as sp:
            pre_docs = tool_impl.search_knowledge(
                text, tenant_id=tenant_id, role=role, top_k=TOP_K
            )
            sp.attributes["hits"] = len(pre_docs)
            sp.attributes["document_ids"] = [d["document_id"] for d in pre_docs]
            sp.attributes["index_version"] = INDEX_VERSION
            sp.attributes["filters"] = {
                "status": "current",
                "tenant_id": tenant_id,
                "role": role,
                "scope": "public|tenant|operator_if_role",
            }
            sp.attributes["chunks"] = [
                {
                    "document_id": d["document_id"],
                    "version": d["version"],
                    "chunk_id": d.get("chunk_id"),
                    "score": round(float(d.get("score", 0.0)), 4),
                }
                for d in pre_docs
            ]
        telemetry.record_metric("agent_rag_searches_total", 1)
        pre_sources = [
            {
                "document_id": d["document_id"],
                "version": d["version"],
                "title": d["title"],
                "scope": d["scope"],
            }
            for d in pre_docs
        ]
    except Exception as e:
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
    with telemetry.span(
        "agent.context.build",
        trace_id=trace_id,
        attributes={
            "docs_count": len(pre_docs),
            "doc_ids": list(dict.fromkeys(d["document_id"] for d in pre_docs)),
            "memory_facts": len(user_facts),
            "history_messages": len(history),
            "system_prompt_chars": len(SYSTEM_PROMPT),
        },
    ):
        pass

    sources: list[dict] = list(pre_sources)
    tools_used: list[str] = []
    tool_calls_count = 0
    steps = 0

    while steps < MAX_STEPS:
        if time.time() - t_start > MAX_REQUEST_SECONDS:
            telemetry.record_metric("agent_requests_timeout", 1)
            return {
                "text": "Превышен лимит времени обработки запроса.",
                "sources": _dedup_sources(sources),
                "tools_used": tools_used,
                "steps": steps,
                "tool_calls": tool_calls_count,
                "error": "request_timeout",
            }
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

        if tool_calls_count + len(tool_calls) > MAX_TOOL_CALLS:
            telemetry.record_metric("agent_budget_exceeded_total", 1)
            return {
                "text": "Превышен лимит вызовов инструментов.",
                "sources": _dedup_sources(sources),
                "tools_used": tools_used,
                "steps": steps,
                "tool_calls": tool_calls_count,
                "error": "tool_budget_exceeded",
            }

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

            telemetry.record_metric("agent_tool_calls_total", 1)
            try:
                with telemetry.span(
                    "agent.tool_call",
                    trace_id=trace_id,
                    attributes={"tool": name, "args": args},
                ) as sp:
                    result = _exec_tool(
                        name, args, user_id, tenant_id, role, session
                    )
                    sp.attributes["ok"] = True
                    if name == "search_knowledge":
                        sp.attributes["index_version"] = INDEX_VERSION
                        sp.attributes["filters"] = {
                            "status": "current",
                            "tenant_id": tenant_id,
                            "role": role,
                        }
                        sp.attributes["chunks"] = [
                            {
                                "document_id": h["document_id"],
                                "version": h["version"],
                                "chunk_id": h.get("chunk_id"),
                                "score": round(float(h.get("score", 0.0)), 4),
                            }
                            for h in result
                        ]
                telemetry.record_metric("agent_tool_calls_ok", 1)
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
                telemetry.record_metric("agent_tool_calls_error", 1)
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