from __future__ import annotations

import json
import os
from typing import Any

import psycopg

DATABASE_URL = os.getenv(
    "DATABASE_URL",
    "postgresql://nimbus:nimbus@postgres:5432/nimbus",
)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS dialog_messages (
    id          BIGSERIAL PRIMARY KEY,
    user_id     TEXT NOT NULL,
    session     TEXT NOT NULL,
    role        TEXT NOT NULL,
    content     TEXT NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS dialog_messages_idx ON dialog_messages (user_id, session, id);
CREATE TABLE IF NOT EXISTS chat_idempotency (
    key          TEXT PRIMARY KEY,
    user_id      TEXT NOT NULL,
    session      TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    response     JSONB NOT NULL,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
"""


def _conn() -> psycopg.Connection:
    return psycopg.connect(DATABASE_URL, autocommit=True)


def ensure_schema() -> None:
    with _conn() as c:
        c.execute(SCHEMA_SQL)


def get_history(user_id: str, session: str, limit: int = 20) -> list[dict]:
    with _conn() as c:
        cur = c.execute(
            "SELECT role, content FROM dialog_messages "
            "WHERE user_id = %s AND session = %s ORDER BY id DESC LIMIT %s",
            (user_id, session, limit),
        )
        rows = cur.fetchall()
    rows.reverse()
    return [{"role": r[0], "content": r[1]} for r in rows]


def append(user_id: str, session: str, messages: list[dict]) -> None:
    with _conn() as c:
        for m in messages:
            c.execute(
                "INSERT INTO dialog_messages (user_id, session, role, content) "
                "VALUES (%s, %s, %s, %s)",
                (user_id, session, m["role"], m["content"]),
            )


def reset(user_id: str | None = None, session: str | None = None) -> dict:
    with _conn() as c:
        n = 0
        if user_id and session:
            n += c.execute(
                "DELETE FROM dialog_messages WHERE user_id = %s AND session = %s",
                (user_id, session),
            ).rowcount
        elif user_id:
            n += c.execute(
                "DELETE FROM dialog_messages WHERE user_id = %s", (user_id,)
            ).rowcount
        else:
            n += c.execute("DELETE FROM dialog_messages").rowcount
            n += c.execute("DELETE FROM chat_idempotency").rowcount
    return {"deleted": n}


def get_idempotent(key: str) -> dict | None:
    with _conn() as c:
        cur = c.execute(
            "SELECT user_id, session, request_hash, response "
            "FROM chat_idempotency WHERE key = %s",
            (key,),
        )
        row = cur.fetchone()
    if not row:
        return None
    return {
        "user_id": row[0],
        "session": row[1],
        "request_hash": row[2],
        "response": row[3],
    }


def save_idempotent(
    key: str, user_id: str, session: str, request_hash: str, response: dict
) -> None:
    with _conn() as c:
        c.execute(
            "INSERT INTO chat_idempotency (key, user_id, session, request_hash, response) "
            "VALUES (%s, %s, %s, %s, %s) ON CONFLICT (key) DO NOTHING",
            (key, user_id, session, request_hash, json.dumps(response, ensure_ascii=False)),
        )
