from __future__ import annotations

import os
import uuid
from typing import Any

import httpx

from rag import search as rag_search

DOMAIN_URL = os.getenv("DOMAIN_URL", "http://domain:8001")


def search_knowledge(query: str, tenant_id: str, role: str = "user", top_k: int = 8) -> list[dict]:
    return rag_search(query, tenant_id=tenant_id, role=role, top_k=top_k)


def get_account(user_id: str, tenant_id: str) -> dict:
    with httpx.Client(timeout=15) as c:
        r = c.get(f"{DOMAIN_URL}/accounts/{tenant_id}", params={"user_id": user_id})
        r.raise_for_status()
        return r.json()


def get_service_status(user_id: str, service_id: str, region: str | None = None) -> list[dict]:
    params: dict[str, Any] = {"service_id": service_id, "user_id": user_id}
    if region:
        params["region"] = region
    with httpx.Client(timeout=15) as c:
        r = c.get(f"{DOMAIN_URL}/service_status", params=params)
        r.raise_for_status()
        return r.json()


def get_ticket(user_id: str, ticket_id: str) -> dict:
    with httpx.Client(timeout=15) as c:
        r = c.get(f"{DOMAIN_URL}/tickets/{ticket_id}", params={"user_id": user_id})
        r.raise_for_status()
        return r.json()


def create_ticket(
    user_id: str,
    service_id: str,
    subject: str,
    description: str = "",
    priority: str = "P3",
    idempotency_key: str | None = None,
) -> dict:
    key = idempotency_key or str(uuid.uuid4())
    with httpx.Client(timeout=15) as c:
        r = c.post(
            f"{DOMAIN_URL}/tickets",
            headers={"Idempotency-Key": key},
            json={
                "user_id": user_id,
                "service_id": service_id,
                "subject": subject,
                "description": description,
                "priority": priority,
            },
        )
        r.raise_for_status()
        return r.json()