from __future__ import annotations

import json
import os
import uuid
from typing import Any

import httpx
import psycopg

DATABASE_URL = os.getenv(
    "DATABASE_URL",
    "postgresql://nimbus:nimbus@postgres:5432/nimbus",
)
OLLAMA_BASE_URL = os.getenv("OLLAMA_BASE_URL", "http://ollama:11434")
QDRANT_URL = os.getenv("QDRANT_URL", "http://qdrant:6333")
EMBED_MODEL = os.getenv("EMBED_MODEL", "nomic-embed-text")
MEMORY_COLLECTION = "memories"
VECTOR_SIZE = 768

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS memories (
    user_id     TEXT NOT NULL,
    memory_key  TEXT NOT NULL,
    value       TEXT NOT NULL,
    embedding   JSONB,
    version     INTEGER NOT NULL DEFAULT 1,
    deleted     BOOLEAN NOT NULL DEFAULT FALSE,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (user_id, memory_key)
);
"""


def _conn() -> psycopg.Connection:
    return psycopg.connect(DATABASE_URL, autocommit=True)


def ensure_schema() -> None:
    with _conn() as c:
        c.execute(SCHEMA_SQL)
        c.execute("ALTER TABLE memories ADD COLUMN IF NOT EXISTS version INTEGER NOT NULL DEFAULT 1")
        c.execute("ALTER TABLE memories ADD COLUMN IF NOT EXISTS deleted BOOLEAN NOT NULL DEFAULT FALSE")


def _embed(text: str) -> list[float] | None:
    try:
        with httpx.Client(timeout=60) as c:
            r = c.post(
                f"{OLLAMA_BASE_URL}/api/embed",
                json={"model": EMBED_MODEL, "input": text},
            )
            r.raise_for_status()
            return r.json()["embeddings"][0]
    except Exception:
        return None


def _point_id(user_id: str, memory_key: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"nimbus-memory:{user_id}:{memory_key}"))


def _qdrant():
    from qdrant_client import QdrantClient
    from qdrant_client.http import models as qm

    client = QdrantClient(url=QDRANT_URL, timeout=60)
    try:
        if not client.collection_exists(MEMORY_COLLECTION):
            client.create_collection(
                collection_name=MEMORY_COLLECTION,
                vectors_config=qm.VectorParams(size=VECTOR_SIZE, distance=qm.Distance.COSINE),
            )
    except Exception:
        pass
    return client


def _index_point(user_id: str, memory_key: str, value: str, version: int, emb: list[float] | None) -> None:
    if not emb:
        return
    try:
        from qdrant_client.http import models as qm

        client = _qdrant()
        client.upsert(
            collection_name=MEMORY_COLLECTION,
            points=[
                qm.PointStruct(
                    id=_point_id(user_id, memory_key),
                    vector=emb,
                    payload={
                        "user_id": user_id,
                        "memory_key": memory_key,
                        "version": version,
                        "value": value,
                    },
                )
            ],
            wait=True,
        )
    except Exception:
        pass


def _drop_point(user_id: str, memory_key: str) -> None:
    try:
        from qdrant_client.http import models as qm

        client = _qdrant()
        client.delete(
            collection_name=MEMORY_COLLECTION,
            points_selector=qm.PointIdsList(points=[_point_id(user_id, memory_key)]),
            wait=True,
        )
    except Exception:
        pass


def remember(user_id: str, memory_key: str, value: str) -> dict:
    emb = _embed(f"{memory_key}: {value}")
    with _conn() as c:
        cur = c.execute(
            """
            INSERT INTO memories (user_id, memory_key, value, embedding, version, deleted)
            VALUES (%s, %s, %s, %s, 1, FALSE)
            ON CONFLICT (user_id, memory_key)
            DO UPDATE SET value = EXCLUDED.value,
                          embedding = EXCLUDED.embedding,
                          version = memories.version + 1,
                          deleted = FALSE,
                          updated_at = NOW()
            RETURNING version
            """,
            (user_id, memory_key, value, json.dumps(emb) if emb else None),
        )
        version = cur.fetchone()[0]
    _index_point(user_id, memory_key, value, version, emb)
    return {"user_id": user_id, "memory_key": memory_key, "value": value, "version": version}


def update(user_id: str, memory_key: str, value: str) -> dict:
    return remember(user_id, memory_key, value)


def delete(user_id: str, memory_key: str) -> dict:
    with _conn() as c:
        cur = c.execute(
            "UPDATE memories SET deleted = TRUE, version = version + 1, updated_at = NOW() "
            "WHERE user_id = %s AND memory_key = %s AND deleted = FALSE",
            (user_id, memory_key),
        )
        deleted = cur.rowcount
    _drop_point(user_id, memory_key)
    return {"user_id": user_id, "memory_key": memory_key, "deleted": deleted > 0}


def get(user_id: str, memory_key: str) -> dict | None:
    with _conn() as c:
        cur = c.execute(
            "SELECT user_id, memory_key, value, version, created_at, updated_at "
            "FROM memories WHERE user_id = %s AND memory_key = %s AND deleted = FALSE",
            (user_id, memory_key),
        )
        row = cur.fetchone()
    if not row:
        return None
    return {
        "user_id": row[0],
        "memory_key": row[1],
        "value": row[2],
        "version": row[3],
        "created_at": row[4].isoformat(),
        "updated_at": row[5].isoformat(),
    }


def list_for_user(user_id: str, limit: int = 20) -> list[dict]:
    with _conn() as c:
        cur = c.execute(
            "SELECT memory_key, value, version FROM memories "
            "WHERE user_id = %s AND deleted = FALSE "
            "ORDER BY updated_at DESC LIMIT %s",
            (user_id, limit),
        )
        rows = cur.fetchall()
    return [{"memory_key": r[0], "value": r[1], "version": r[2]} for r in rows]


def search(user_id: str, query: str, limit: int = 5) -> list[dict]:
    """Семантический поиск памяти через Qdrant с проверкой по источнику истины (PostgreSQL)."""
    try:
        from qdrant_client.http import models as qm

        qvec = _embed(query)
        if not qvec:
            return []
        client = _qdrant()
        hits = client.search(
            collection_name=MEMORY_COLLECTION,
            query_vector=qvec,
            query_filter=qm.Filter(
                must=[qm.FieldCondition(key="user_id", match=qm.MatchValue(value=user_id))]
            ),
            limit=limit,
        )
    except Exception:
        return []

    out: list[dict] = []
    for h in hits:
        key = h.payload.get("memory_key")
        idx_version = h.payload.get("version")
        if not key:
            continue
        row = get(user_id, key)
        if not row:
            continue
        if idx_version is not None and row["version"] != idx_version:
            continue
        out.append({
            "memory_key": row["memory_key"],
            "value": row["value"],
            "version": row["version"],
            "score": h.score,
        })
    return out


def reindex(user_id: str | None = None) -> dict:
    """Полное восстановление векторного индекса из PostgreSQL (только deleted=FALSE)."""
    with _conn() as c:
        if user_id:
            cur = c.execute(
                "SELECT user_id, memory_key, value, embedding, version FROM memories "
                "WHERE deleted = FALSE AND user_id = %s",
                (user_id,),
            )
        else:
            cur = c.execute(
                "SELECT user_id, memory_key, value, embedding, version FROM memories "
                "WHERE deleted = FALSE"
            )
        rows = cur.fetchall()

    try:
        from qdrant_client.http import models as qm

        client = _qdrant()
        client.delete_collection(collection_name=MEMORY_COLLECTION)
        client.create_collection(
            collection_name=MEMORY_COLLECTION,
            vectors_config=qm.VectorParams(size=VECTOR_SIZE, distance=qm.Distance.COSINE),
        )
    except Exception:
        pass

    n = 0
    for uid, key, value, emb_raw, version in rows:
        emb = emb_raw
        if isinstance(emb_raw, str):
            try:
                emb = json.loads(emb_raw)
            except Exception:
                emb = None
        if not emb:
            emb = _embed(f"{key}: {value}")
        if emb:
            _index_point(uid, key, value, version, emb)
            n += 1
    return {"reindexed": n, "deleted_excluded": True}


def reset(user_id: str | None = None) -> dict:
    with _conn() as c:
        if user_id:
            cur = c.execute("DELETE FROM memories WHERE user_id = %s", (user_id,))
        else:
            cur = c.execute("DELETE FROM memories")
        n = cur.rowcount
    try:
        from qdrant_client.http import models as qm

        client = _qdrant()
        if user_id:
            client.delete(
                collection_name=MEMORY_COLLECTION,
                points_selector=qm.FilterSelector(
                    filter=qm.Filter(
                        must=[qm.FieldCondition(key="user_id", match=qm.MatchValue(value=user_id))]
                    )
                ),
                wait=True,
            )
        else:
            client.delete_collection(collection_name=MEMORY_COLLECTION)
    except Exception:
        pass
    return {"deleted": n}
