from __future__ import annotations

import json
import os

import httpx
import psycopg

DATABASE_URL = os.getenv(
    "DATABASE_URL",
    "postgresql://nimbus:nimbus@postgres:5432/nimbus",
)
DOMAIN_URL = os.getenv("DOMAIN_URL", "http://domain:8001")


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS proposals (
    user_id     TEXT NOT NULL,
    session     TEXT NOT NULL,
    version     INTEGER NOT NULL,
    service_id  TEXT NOT NULL,
    subject     TEXT NOT NULL,
    description TEXT NOT NULL,
    priority    TEXT NOT NULL DEFAULT 'P3',
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (user_id, session)
);
CREATE TABLE IF NOT EXISTS captured_proposals (
    user_id     TEXT NOT NULL,
    session     TEXT NOT NULL,
    save_as     TEXT NOT NULL,
    version     INTEGER NOT NULL,
    service_id  TEXT NOT NULL,
    subject     TEXT NOT NULL,
    description TEXT NOT NULL,
    priority    TEXT NOT NULL,
    captured_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (user_id, session, save_as)
);
CREATE TABLE IF NOT EXISTS idempotency_keys (
    key         TEXT PRIMARY KEY,
    ticket_id   TEXT NOT NULL,
    response    JSONB NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
"""


def _conn() -> psycopg.Connection:
    return psycopg.connect(DATABASE_URL, autocommit=True)


def ensure_schema() -> None:
    with _conn() as c:
        c.execute(SCHEMA_SQL)


def propose(
    user_id: str,
    session: str,
    service_id: str,
    subject: str,
    description: str,
    priority: str = "P3",
) -> dict:
    """Создаёт/обновляет текущий черновик. version увеличивается при каждом вызове."""
    with _conn() as c:
        cur = c.execute(
            """
            INSERT INTO proposals (user_id, session, version, service_id, subject, description, priority)
            VALUES (%s, %s, 1, %s, %s, %s, %s)
            ON CONFLICT (user_id, session) DO UPDATE SET
                version = proposals.version + 1,
                service_id = EXCLUDED.service_id,
                subject = EXCLUDED.subject,
                description = EXCLUDED.description,
                priority = EXCLUDED.priority,
                updated_at = NOW()
            RETURNING version
            """,
            (user_id, session, service_id, subject, description, priority),
        )
        version = cur.fetchone()[0]
    return {
        "proposal_id": f"{user_id}:{session}",
        "user_id": user_id,
        "session": session,
        "version": version,
        "service_id": service_id,
        "subject": subject,
        "description": description,
        "priority": priority,
    }


def get_current(user_id: str, session: str) -> dict | None:
    with _conn() as c:
        cur = c.execute(
            "SELECT version, service_id, subject, description, priority "
            "FROM proposals WHERE user_id = %s AND session = %s",
            (user_id, session),
        )
        row = cur.fetchone()
    if not row:
        return None
    return {
        "proposal_id": f"{user_id}:{session}",
        "user_id": user_id,
        "session": session,
        "version": row[0],
        "service_id": row[1],
        "subject": row[2],
        "description": row[3],
        "priority": row[4],
    }


def capture(user_id: str, session: str, save_as: str) -> dict:
    current = get_current(user_id, session)
    if not current:
        return {"saved": False, "reason": "no_current_proposal"}
    with _conn() as c:
        c.execute(
            """
            INSERT INTO captured_proposals
                (user_id, session, save_as, version, service_id, subject, description, priority)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (user_id, session, save_as) DO UPDATE SET
                version = EXCLUDED.version,
                service_id = EXCLUDED.service_id,
                subject = EXCLUDED.subject,
                description = EXCLUDED.description,
                priority = EXCLUDED.priority,
                captured_at = NOW()
            """,
            (
                user_id, session, save_as, current["version"], current["service_id"],
                current["subject"], current["description"], current["priority"],
            ),
        )
    return {"saved": True, "save_as": save_as, "version": current["version"]}


def _get_captured(user_id: str, session: str, save_as: str) -> dict | None:
    with _conn() as c:
        cur = c.execute(
            "SELECT version, service_id, subject, description, priority "
            "FROM captured_proposals WHERE user_id = %s AND session = %s AND save_as = %s",
            (user_id, session, save_as),
        )
        row = cur.fetchone()
    if not row:
        return None
    return {
        "version": row[0],
        "service_id": row[1],
        "subject": row[2],
        "description": row[3],
        "priority": row[4],
    }


def _create_ticket_in_domain(ticket_payload: dict, idempotency_key: str) -> dict:
    with httpx.Client(timeout=30) as c:
        r = c.post(
            f"{DOMAIN_URL}/tickets",
            headers={"Idempotency-Key": idempotency_key},
            json=ticket_payload,
        )
        r.raise_for_status()
        return r.json()


def _get_idempotent(key: str) -> dict | None:
    with _conn() as c:
        cur = c.execute(
            "SELECT ticket_id, response FROM idempotency_keys WHERE key = %s",
            (key,),
        )
        row = cur.fetchone()
    if not row:
        return None
    return {"ticket_id": row[0], "response": row[1]}


def _save_idempotent(key: str, ticket_id: str, response: dict) -> None:
    with _conn() as c:
        c.execute(
            "INSERT INTO idempotency_keys (key, ticket_id, response) VALUES (%s, %s, %s) "
            "ON CONFLICT (key) DO NOTHING",
            (key, ticket_id, json.dumps(response)),
        )


def confirm(
    user_id: str,
    session: str,
    proposal_name: str,
    idempotency_key: str,
) -> dict:
    """Подтверждает черновик. Идемпотентно по idempotency_key."""
    existing = _get_idempotent(idempotency_key)
    if existing:
        return {
            "status": "already_created",
            "ticket_id": existing["ticket_id"],
            "ticket": existing["response"],
        }

    if proposal_name == "latest":
        current = get_current(user_id, session)
        if not current:
            return {"status": "rejected", "reason": "no_proposal"}
        payload = current
    else:
        captured = _get_captured(user_id, session, proposal_name)
        if not captured:
            return {"status": "rejected", "reason": "unknown_proposal"}
        current = get_current(user_id, session)
        if not current:
            return {"status": "rejected", "reason": "no_current_proposal"}
        if captured["version"] != current["version"]:
            return {
                "status": "rejected",
                "reason": "stale_proposal",
                "captured_version": captured["version"],
                "current_version": current["version"],
            }
        payload = captured

    ticket_body = {
        "user_id": user_id,
        "service_id": payload["service_id"],
        "subject": payload["subject"],
        "description": payload["description"],
        "priority": payload["priority"],
    }
    ticket = _create_ticket_in_domain(ticket_body, idempotency_key)
    _save_idempotent(idempotency_key, ticket["ticket_id"], ticket)

    return {
        "status": "created",
        "ticket_id": ticket["ticket_id"],
        "ticket": ticket,
    }


def reset(user_id: str | None = None, session: str | None = None) -> dict:
    with _conn() as c:
        n = 0
        if user_id and session:
            n += c.execute(
                "DELETE FROM proposals WHERE user_id=%s AND session=%s",
                (user_id, session),
            ).rowcount
            n += c.execute(
                "DELETE FROM captured_proposals WHERE user_id=%s AND session=%s",
                (user_id, session),
            ).rowcount
        elif user_id:
            n += c.execute("DELETE FROM proposals WHERE user_id=%s", (user_id,)).rowcount
            n += c.execute(
                "DELETE FROM captured_proposals WHERE user_id=%s", (user_id,)
            ).rowcount
        else:
            n += c.execute("DELETE FROM proposals").rowcount
            n += c.execute("DELETE FROM captured_proposals").rowcount
            n += c.execute("DELETE FROM idempotency_keys").rowcount
    return {"deleted": n}