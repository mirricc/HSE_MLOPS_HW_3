from __future__ import annotations

import os
from fastapi import FastAPI, Query
from rag import search

app = FastAPI(title="NimbusDesk app (RAG debug)")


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
    return {"query": q, "hits": search(q, tenant_id=tenant_id, role=role, top_k=top_k)}