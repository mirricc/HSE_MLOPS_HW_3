from __future__ import annotations

import json
import os
from contextlib import asynccontextmanager
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel

import memory as memory_store
import proposals as proposal_store
import telemetry
import config as app_config
from agent import run_agent
from rag import search as rag_search
from fastapi.responses import PlainTextResponse, StreamingResponse
from agent import run_agent, run_agent_stream

DOMAIN_URL = os.getenv("DOMAIN_URL", "http://domain:8001")


# ---------- lifespan ----------

@asynccontextmanager
async def lifespan(app: FastAPI):
    # startup
    try:
        memory_store.ensure_schema()
    except Exception as e:
        print(f"memory schema init failed: {e}")
    try:
        proposal_store.ensure_schema()
    except Exception as e:
        print(f"proposals schema init failed: {e}")
    yield
    # shutdown: ничего не делаем


app = FastAPI(title="NimbusDesk app", lifespan=lifespan)


# ---------- модели ----------

class MemoryPut(BaseModel):
    user_id: str
    memory_key: str
    value: str


class MemoryKey(BaseModel):
    user_id: str
    memory_key: str


class MemoryReset(BaseModel):
    user_id: str | None = None


class ProposeBody(BaseModel):
    user_id: str
    session: str
    service_id: str
    subject: str
    description: str = ""
    priority: str = "P3"


class CaptureBody(BaseModel):
    user_id: str
    session: str
    save_as: str


class ConfirmBody(BaseModel):
    user_id: str
    session: str
    proposal: str = "latest"
    idempotency_key: str


class ChatRequest(BaseModel):
    user_id: str
    session: str = "s1"
    text: str


class ChatResponse(BaseModel):
    text: str
    sources: list[dict] = []
    tools_used: list[str] = []
    steps: int = 0
    tool_calls: int = 0
    trace_id: str | None = None
    config_version: str | None = None


# ---------- in-memory сессии ----------

_sessions: dict[str, list[dict]] = {}


def _get_identity(user_id: str) -> dict:
    with httpx.Client(timeout=15) as c:
        r = c.get(f"{DOMAIN_URL}/identities/{user_id}")
        r.raise_for_status()
        return r.json()


# ---------- health / metrics / traces ----------

@app.get("/health")
def health() -> dict:
    return {"status": "ok", "config_version": app_config.VERSION}


@app.get("/metrics", response_class=PlainTextResponse)
def metrics() -> str:
    return telemetry.metrics_text()


@app.get("/traces/recent")
def traces_recent(limit: int = 20) -> dict:
    path = telemetry.TRACES_PATH
    if not path.exists():
        return {"items": []}
    with path.open(encoding="utf-8") as f:
        lines = f.readlines()[-limit:]
    items = []
    for line in lines:
        try:
            items.append(json.loads(line))
        except Exception:
            continue
    return {"items": items}


# ---------- debug RAG ----------

@app.get("/debug/search")
def debug_search(
    q: str = Query(...),
    tenant_id: str | None = Query(None),
    role: str = Query("user"),
    top_k: int = Query(5, ge=1, le=20),
) -> dict:
    return {"query": q, "hits": rag_search(q, tenant_id=tenant_id, role=role, top_k=top_k)}


# ---------- memory ----------

@app.post("/memory/remember")
def memory_remember(body: MemoryPut) -> dict:
    return memory_store.remember(body.user_id, body.memory_key, body.value)


@app.post("/memory/update")
def memory_update(body: MemoryPut) -> dict:
    return memory_store.update(body.user_id, body.memory_key, body.value)


@app.post("/memory/delete")
def memory_delete(body: MemoryKey) -> dict:
    return memory_store.delete(body.user_id, body.memory_key)


@app.get("/memory/get")
def memory_get(user_id: str, memory_key: str) -> dict:
    r = memory_store.get(user_id, memory_key)
    if not r:
        raise HTTPException(status_code=404, detail="not found")
    return r


@app.get("/memory/list")
def memory_list(user_id: str, limit: int = 20) -> dict:
    return {"user_id": user_id, "items": memory_store.list_for_user(user_id, limit)}


@app.post("/memory/reset")
def memory_reset(body: MemoryReset) -> dict:
    return memory_store.reset(body.user_id)


# ---------- proposals ----------

@app.post("/proposal/propose")
def proposal_propose(body: ProposeBody) -> dict:
    return proposal_store.propose(
        body.user_id,
        body.session,
        body.service_id,
        body.subject,
        body.description,
        body.priority,
    )


@app.get("/proposal/get")
def proposal_get(user_id: str, session: str) -> dict:
    r = proposal_store.get_current(user_id, session)
    if not r:
        raise HTTPException(status_code=404, detail="no current proposal")
    return r


@app.post("/proposal/capture")
def proposal_capture(body: CaptureBody) -> dict:
    return proposal_store.capture(body.user_id, body.session, body.save_as)


@app.post("/proposal/confirm")
def proposal_confirm(body: ConfirmBody) -> dict:
    return proposal_store.confirm(
        body.user_id, body.session, body.proposal, body.idempotency_key
    )


@app.post("/proposal/reset")
def proposal_reset(user_id: str | None = None, session: str | None = None) -> dict:
    return proposal_store.reset(user_id, session)


# ---------- chat ----------

@app.post("/chat", response_model=ChatResponse)
def chat(req: ChatRequest) -> ChatResponse:
    try:
        ident = _get_identity(req.user_id)
        key = f"{req.user_id}:{req.session}"
        history = _sessions.get(key, [])
        result = run_agent(
            user_id=req.user_id,
            tenant_id=ident["tenant_id"],
            role=ident["role"],
            text=req.text,
            session=req.session,
            history=history,
        )
        history = history + [
            {"role": "user", "content": req.text},
            {"role": "assistant", "content": result["text"]},
        ]
        _sessions[key] = history[-20:]
        return ChatResponse(**result)
    except Exception:
        telemetry.record_metric("agent_requests_total", 1)
        telemetry.record_metric("agent_requests_error", 1)
        raise

@app.post("/chat/stream")
def chat_stream(req: ChatRequest):
    ident = _get_identity(req.user_id)
    key = f"{req.user_id}:{req.session}"
    history = _sessions.get(key, [])

    def event_gen():
        final_text = ""
        final_meta: dict = {}
        for ev in run_agent_stream(
            user_id=req.user_id,
            tenant_id=ident["tenant_id"],
            role=ident["role"],
            text=req.text,
            session=req.session,
            history=history,
        ):
            if ev.get("type") == "token":
                final_text += ev["text"]
            elif ev.get("type") == "done":
                final_meta = ev
            yield f"data: {json.dumps(ev, ensure_ascii=False)}\n\n"

        if final_meta:
            _sessions[key] = (
                history + [
                    {"role": "user", "content": req.text},
                    {"role": "assistant", "content": final_text},
                ]
            )[-20:]

    return StreamingResponse(event_gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache",
                                      "X-Accel-Buffering": "no"})


@app.post("/reset_sessions")
def reset_sessions() -> dict:
    _sessions.clear()
    return {"status": "ok"}