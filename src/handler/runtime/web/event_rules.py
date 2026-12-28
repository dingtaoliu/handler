"""Authenticated event rule management."""
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator

from ..auth import Principal
from ..event_rules import SOURCES
from ..types import new_id


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, strict=True)


class Action(Input):
    type: Literal["session"]
    prompt: str = Field(min_length=1, max_length=32000)


class Toggle(Input):
    enabled: bool


class Rule(Toggle):
    source: str
    kind: str
    action: Action

    @model_validator(mode="after")
    def valid_selector(self):
        if self.source not in SOURCES.get(self.kind, ()):
            raise ValueError("Unsupported inbound source and kind")
        return self


def public(row):
    return dict(id=row["id"], source=row["source"], kind=row["kind"],
                enabled=bool(row["enabled"]), action=Action(type="session", prompt=row["prompt"]))


def event_rules_router(store, auth):
    router = APIRouter(prefix="/api/event-rules")

    async def owner(principal: Principal = Depends(auth.require_principal)):
        if not principal.user_id:
            raise HTTPException(403, "User identity required")
        return principal.user_id

    user = Depends(owner)

    async def one(sql, params):
        rows = await store._thread_query(sql, params)
        if not rows:
            raise HTTPException(404, "Unknown rule")
        return public(rows[0])

    @router.get("")
    async def listing(uid: str = user):
        return [public(row) for row in await store._thread_query(
            "SELECT * FROM event_rules WHERE owner_id=? ORDER BY id", (uid,))]

    @router.post("", status_code=201)
    async def create(body: Rule, uid: str = user):
        return await one("INSERT INTO event_rules (id,owner_id,source,kind,enabled,prompt) "
                         "VALUES (?,?,?,?,?,?) RETURNING *",
                         (new_id("rule"), uid, body.source, body.kind,
                          int(body.enabled), body.action.prompt))

    @router.get("/{rule_id}")
    async def read(rule_id: str, uid: str = user):
        return await one("SELECT * FROM event_rules WHERE owner_id=? AND id=?", (uid, rule_id))

    @router.put("/{rule_id}")
    async def update(rule_id: str, body: Rule, uid: str = user):
        return await one("UPDATE event_rules SET source=?,kind=?,enabled=?,prompt=? "
                         "WHERE owner_id=? AND id=? RETURNING *",
                         (body.source, body.kind, int(body.enabled), body.action.prompt, uid, rule_id))

    @router.patch("/{rule_id}")
    async def toggle(rule_id: str, body: Toggle, uid: str = user):
        return await one("UPDATE event_rules SET enabled=? WHERE owner_id=? AND id=? RETURNING *",
                         (int(body.enabled), uid, rule_id))

    @router.delete("/{rule_id}")
    async def delete(rule_id: str, uid: str = user):
        return await one("DELETE FROM event_rules WHERE owner_id=? AND id=? RETURNING *",
                         (uid, rule_id))

    @router.put("/managed-email/{source}")
    async def manage(source: Literal["email", "mailbox", "crontal"], body: Toggle, uid: str = user):
        await store._thread_query(
            "INSERT INTO managed_email(owner_id,source) VALUES (?,?) ON CONFLICT DO NOTHING RETURNING source"
            if body.enabled else "DELETE FROM managed_email WHERE owner_id=? AND source=? RETURNING source",
            (uid, source))
        return body

    @router.get("/managed-email/{source}")
    async def managed(source: Literal["email", "mailbox", "crontal"], uid: str = user):
        return Toggle(enabled=bool(await store._thread_query(
            "SELECT source FROM managed_email WHERE owner_id=? AND source=?", (uid, source))))

    return router
