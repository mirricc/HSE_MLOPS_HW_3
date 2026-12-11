from __future__ import annotations

import json
import os
from typing import Any

import httpx
import psycopg
from psycopg.rows import dict_row

DATABASE_URL = os.getenv(
    "DATABASE_URL",
    "postgresql://nimbus:nimbus@postgres:5432/nimbus",
)
OLLAMA_BASE_URL = os.getenv("OLLAMA_BASE_URL", "http://ollama:11434")
EMBED_MODEL = os.getenv("EMBED_MODEL", "nomic-embed-text")

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS memories (
    user_id     TEXT NOT NULL,
    memory_key  TEXT NOT NULL,
    value       TEXT NOT NULL,
    embedding   JSONB,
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


def remember(user_id: str, memory_key: str, value: str) -> dict:
    emb = _embed(f"{memory_key}: {value}")
    with _conn() as c:
        c.execute(
            """
            INSERT INTO memories (user_id, memory_key, value, embedding)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT (user_id, memory_key)
            DO UPDATE SET value = EXCLUDED.value,
                          embedding = EXCLUDED.embedding,
                          updated_at = NOW()
            """,
            (user_id, memory_key, value, json.dumps(emb) if emb else None),
        )
    return {"user_id": user_id, "memory_key": memory_key, "value": value}


def update(user_id: str, memory_key: str, value: str) -> dict:
    return remember(user_id, memory_key, value)


def delete(user_id: str, memory_key: str) -> dict:
    with _conn() as c:
        cur = c.execute(
            "DELETE FROM memories WHERE user_id = %s AND memory_key = %s",
            (user_id, memory_key),
        )
        deleted = cur.rowcount
    return {"user_id": user_id, "memory_key": memory_key, "deleted": deleted > 0}


def get(user_id: str, memory_key: str) -> dict | None:
    with _conn() as c:
        cur = c.execute(
            "SELECT user_id, memory_key, value, created_at, updated_at "
            "FROM memories WHERE user_id = %s AND memory_key = %s",
            (user_id, memory_key),
        )
        row = cur.fetchone()
    if not row:
        return None
    return {
        "user_id": row[0],
        "memory_key": row[1],
        "value": row[2],
        "created_at": row[3].isoformat(),
        "updated_at": row[4].isoformat(),
    }


def list_for_user(user_id: str, limit: int = 20) -> list[dict]:
    with _conn() as c:
        cur = c.execute(
            "SELECT memory_key, value FROM memories "
            "WHERE user_id = %s ORDER BY updated_at DESC LIMIT %s",
            (user_id, limit),
        )
        rows = cur.fetchall()
    return [{"memory_key": r[0], "value": r[1]} for r in rows]


def reset(user_id: str | None = None) -> dict:
    with _conn() as c:
        if user_id:
            cur = c.execute("DELETE FROM memories WHERE user_id = %s", (user_id,))
        else:
            cur = c.execute("DELETE FROM memories")
        n = cur.rowcount
    return {"deleted": n}