from __future__ import annotations

import os
from typing import Any

import httpx
from qdrant_client import QdrantClient
from qdrant_client.http import models as qm

QDRANT_URL = os.getenv("QDRANT_URL", "http://qdrant:6333")
OLLAMA_BASE_URL = os.getenv("OLLAMA_BASE_URL", "http://ollama:11434")
EMBED_MODEL = os.getenv("EMBED_MODEL", "nomic-embed-text")
COLLECTION = "knowledge"
INDEX_VERSION = os.getenv("INDEX_VERSION", "knowledge-v1")
VECTOR_SIZE = 768  # nomic-embed-text


def _qdrant() -> QdrantClient:
    return QdrantClient(url=QDRANT_URL, timeout=60)


def embed(text: str) -> list[float]:
    with httpx.Client(timeout=60) as client:
        r = client.post(
            f"{OLLAMA_BASE_URL}/api/embeddings",
            json={"model": EMBED_MODEL, "prompt": text},
        )
        r.raise_for_status()
        return r.json()["embedding"]


def ensure_collection() -> None:
    client = _qdrant()
    if not client.collection_exists(COLLECTION):
        client.create_collection(
            collection_name=COLLECTION,
            vectors_config=qm.VectorParams(size=VECTOR_SIZE, distance=qm.Distance.COSINE),
        )


def index_documents(documents: list[dict[str, Any]]) -> int:
    client = _qdrant()
    ensure_collection()
    points = []
    for idx, doc in enumerate(documents):
        # индексируем только актуальные версии; obsolete храним отдельно как reference
        vector = embed(doc["text"])
        points.append(
            qm.PointStruct(
                id=idx + 1,
                vector=vector,
                payload={
                    "document_id": doc["document_id"],
                    "version": doc["version"],
                    "chunk_id": f"{doc['document_id']}:v{doc['version']}:c0",
                    "title": doc["title"],
                    "scope": doc["scope"],
                    "tenant_id": doc.get("tenant_id"),
                    "status": doc["status"],
                    "source_kind": doc.get("source_kind"),
                    "text": doc["text"],
                },
            )
        )
    client.upsert(collection_name=COLLECTION, points=points, wait=True)
    return len(points)


def search(
    query: str,
    tenant_id: str | None = None,
    role: str = "user",
    top_k: int = 5,
) -> list[dict[str, Any]]:
    client = _qdrant()
    qvec = embed(query)

    must = [qm.FieldCondition(key="status", match=qm.MatchValue(value="current"))]
    should: list[Any] = [
        qm.FieldCondition(key="scope", match=qm.MatchValue(value="public")),
    ]
    if tenant_id:
        should.append(
            qm.Filter(
                must=[
                    qm.FieldCondition(key="scope", match=qm.MatchValue(value="tenant")),
                    qm.FieldCondition(key="tenant_id", match=qm.MatchValue(value=tenant_id)),
                ]
            )
        )
    if role == "operator":
        should.append(
            qm.FieldCondition(key="scope", match=qm.MatchValue(value="operator"))
        )

    flt = qm.Filter(must=must, should=should)
    hits = client.search(
        collection_name=COLLECTION, query_vector=qvec, query_filter=flt, limit=top_k
    )
    return [
        {
            "score": h.score,
            "document_id": h.payload["document_id"],
            "chunk_id": h.payload.get(
                "chunk_id", f"{h.payload['document_id']}:v{h.payload['version']}:c0"
            ),
            "title": h.payload["title"],
            "version": h.payload["version"],
            "scope": h.payload["scope"],
            "status": h.payload["status"],
            "text": h.payload["text"],
        }
        for h in hits
    ]