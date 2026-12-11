from __future__ import annotations

import os
from typing import Any

import httpx
from fastapi import FastAPI, Query
from pydantic import BaseModel

from agent import run_agent
from rag import search as rag_search
import memory as memory_store
from pydantic import BaseModel


DOMAIN_URL = os.getenv("DOMAIN_URL", "http://domain:8001")

app = FastAPI(title="NimbusDesk app")

class MemoryPut(BaseModel):
    user_id: str
    memory_key: str
    value: str


class MemoryKey(BaseModel):
    user_id: str
    memory_key: str


class MemoryReset(BaseModel):
    user_id: str | None = None


@app.on_event("startup")
def _init_memory() -> None:
    try:
        memory_store.ensure_schema()
    except Exception as e:
        print(f"memory schema init failed: {e}")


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
        from fastapi import HTTPException
        raise HTTPException(status_code=404, detail="not found")
    return r


@app.get("/memory/list")
def memory_list(user_id: str, limit: int = 20) -> dict:
    return {"user_id": user_id, "items": memory_store.list_for_user(user_id, limit)}


@app.post("/memory/reset")
def memory_reset(body: MemoryReset) -> dict:
    return memory_store.reset(body.user_id)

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


_sessions: dict[str, list[dict]] = {}


def _get_identity(user_id: str) -> dict:
    with httpx.Client(timeout=15) as c:
        r = c.get(f"{DOMAIN_URL}/identities/{user_id}")
        r.raise_for_status()
        return r.json()


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}


@app.get("/debug/search")
def debug_search(
    q: str = Query(...),
    tenant_id: str | None = Query(None),
    role: str = Query("user"),
    top_k: int = Query(5, ge=1, le=20),
) -> dict:
    return {"query": q, "hits": rag_search(q, tenant_id=tenant_id, role=role, top_k=top_k)}


@app.post("/chat", response_model=ChatResponse)
def chat(req: ChatRequest) -> ChatResponse:
    ident = _get_identity(req.user_id)
    key = f"{req.user_id}:{req.session}"
    history = _sessions.get(key, [])

    result = run_agent(
        user_id=req.user_id,
        tenant_id=ident["tenant_id"],
        role=ident["role"],
        text=req.text,
        history=history,
    )

    history = history + [
        {"role": "user", "content": req.text},
        {"role": "assistant", "content": result["text"]},
    ]
    _sessions[key] = history[-20:]

    return ChatResponse(**result)


@app.post("/reset_sessions")
def reset_sessions() -> dict:
    _sessions.clear()
    return {"status": "ok"}