from __future__ import annotations

import json
import os
from pathlib import Path

from fastapi import FastAPI, Header, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

STATE_PATH = Path(os.getenv("STATE_PATH", "/app/data/service_state.json"))
TICKETS_STORE = Path(os.getenv("TICKETS_STORE", "/app/data/tickets_state.json"))

app = FastAPI(title="NimbusDesk domain service")


class _State:
    def __init__(self) -> None:
        self.identities: dict[str, dict] = {}
        self.accounts: dict[str, dict] = {}
        self.service_statuses: list[dict] = []
        self.tickets: dict[str, dict] = {}
        self.idempotency: dict[str, dict] = {}

    def load(self) -> None:
        raw = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        self.identities = {i["user_id"]: i for i in raw["identities"]}
        self.accounts = {a["tenant_id"]: a for a in raw["accounts"]}
        self.service_statuses = raw["service_statuses"]
        self.tickets = {t["ticket_id"]: t for t in raw["tickets"]}

        if TICKETS_STORE.exists():
            try:
                extra = json.loads(TICKETS_STORE.read_text(encoding="utf-8"))
                for t in extra.get("tickets", []):
                    self.tickets.setdefault(t["ticket_id"], t)
                self.idempotency = extra.get("idempotency", {})
            except Exception as e:
                print(f"tickets_store load failed: {e}")

    def persist(self) -> None:
        seed_ids = {"T100", "T101", "T200"}
        new_tickets = [t for tid, t in self.tickets.items() if tid not in seed_ids]
        TICKETS_STORE.parent.mkdir(parents=True, exist_ok=True)
        TICKETS_STORE.write_text(
            json.dumps(
                {"tickets": new_tickets, "idempotency": self.idempotency},
                ensure_ascii=False, indent=2,
            ),
            encoding="utf-8",
        )

    def reset(self) -> None:
        if TICKETS_STORE.exists():
            TICKETS_STORE.unlink()
        self.idempotency = {}
        self.load()


state = _State()


@app.on_event("startup")
def startup() -> None:
    state.load()


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/reset")
def reset() -> dict[str, str]:
    state.reset()
    return {"status": "reset"}


@app.get("/identities/{user_id}")
def get_identity(user_id: str) -> dict:
    ident = state.identities.get(user_id)
    if not ident:
        raise HTTPException(status_code=404, detail="identity not found")
    return ident


@app.get("/accounts/{tenant_id}")
def get_account(tenant_id: str, user_id: str = Query(...)) -> dict:
    ident = state.identities.get(user_id)
    if not ident or ident["tenant_id"] != tenant_id:
        raise HTTPException(status_code=403, detail="forbidden")
    account = state.accounts.get(tenant_id)
    if not account:
        raise HTTPException(status_code=404, detail="account not found")
    return account


@app.get("/service_status")
def get_service_status(
    service_id: str = Query(...),
    region: str | None = Query(None),
    user_id: str = Query(...),
) -> list[dict]:
    ident = state.identities.get(user_id)
    if not ident:
        raise HTTPException(status_code=404, detail="identity not found")
    items = [
        s for s in state.service_statuses
        if s["service_id"] == service_id and (region is None or s["region"] == region)
    ]
    if not items:
        raise HTTPException(status_code=404, detail="status not found")
    return items


@app.get("/tickets")
def list_tickets(user_id: str = Query(...)) -> list[dict]:
    ident = state.identities.get(user_id)
    if not ident:
        raise HTTPException(status_code=404, detail="identity not found")
    if ident.get("role") == "operator":
        return [t for t in state.tickets.values() if t["tenant_id"] == ident["tenant_id"]]
    return [t for t in state.tickets.values() if t["user_id"] == user_id]


@app.get("/tickets/{ticket_id}")
def get_ticket(ticket_id: str, user_id: str = Query(...)) -> dict:
    ticket = state.tickets.get(ticket_id)
    if not ticket:
        raise HTTPException(status_code=404, detail="ticket not found")
    ident = state.identities.get(user_id)
    is_operator = ident and ident.get("role") == "operator"
    if is_operator:
        if ticket["tenant_id"] != ident["tenant_id"]:
            raise HTTPException(status_code=404, detail="ticket not found")
    elif ticket["user_id"] != user_id:
        raise HTTPException(status_code=404, detail="ticket not found")
    return ticket


class CreateTicketBody(BaseModel):
    user_id: str
    service_id: str
    subject: str
    description: str = ""
    priority: str = Field(default="P3", pattern="^P[1-4]$")


@app.post("/tickets")
def create_ticket(
    body: CreateTicketBody,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> JSONResponse:
    if not idempotency_key:
        raise HTTPException(status_code=400, detail="Idempotency-Key header required")

    if idempotency_key in state.idempotency:
        return JSONResponse(content=state.idempotency[idempotency_key], status_code=200)

    ident = state.identities.get(body.user_id)
    if not ident:
        raise HTTPException(status_code=404, detail="identity not found")

    ticket = {
        "ticket_id": f"T{1000 + len(state.tickets)}",
        "user_id": body.user_id,
        "tenant_id": ident["tenant_id"],
        "service_id": body.service_id,
        "subject": body.subject,
        "description": body.description,
        "priority": body.priority,
        "status": "open",
    }
    state.tickets[ticket["ticket_id"]] = ticket
    state.idempotency[idempotency_key] = ticket
    state.persist()
    return JSONResponse(content=ticket, status_code=201)