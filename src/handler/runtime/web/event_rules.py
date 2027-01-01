"""Authenticated event rule management."""
import json
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator

from ..auth import Principal
from ..event_rules import SCOPE_FIELDS, SOURCES
from ..skills import NAME_PATTERN
from ..types import new_id


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, strict=True)


class Action(Input):
    """`session`: run `prompt`. `skill`: run the catalog skill `skill` (skills.py),
    with `prompt` as optional extra guidance."""
    type: Literal["session", "skill"]
    prompt: str = Field(default="", max_length=32000)
    skill: str | None = Field(default=None, pattern=NAME_PATTERN)

    @model_validator(mode="after")
    def complete(self):
        if self.type == "session" and (not self.prompt or self.skill):
            raise ValueError("A session action needs a prompt and no skill")
        if self.type == "skill" and not self.skill:
            raise ValueError("A skill action needs a skill name")
        return self


class Toggle(Input):
    enabled: bool


class Rule(Toggle):
    source: str
    kind: str
    action: Action
    # Payload equality filter, e.g. {"mailbox_id": "mb_1"} or {"schedule_id": "s1"}.
    scope: dict[str, str] | None = None

    @model_validator(mode="after")
    def valid_selector(self):
        if self.source not in SOURCES.get(self.kind, ()):
            raise ValueError("Unsupported inbound source and kind")
        extra = set(self.scope or {}) - SCOPE_FIELDS.get(self.kind, set())
        if extra:
            raise ValueError(f"Unsupported scope fields for {self.kind}: {sorted(extra)}")
        return self

    def columns(self):
        return (self.source, self.kind, int(self.enabled), self.action.prompt,
                self.action.skill, json.dumps(self.scope) if self.scope else None)


def public(row):
    skill = row.get("skill")
    scope = json.loads(row["scope"]) if row.get("scope") else None
    action = (Action(type="skill", skill=skill, prompt=row["prompt"] or "") if skill
              else Action(type="session", prompt=row["prompt"]))
    return dict(id=row["id"], source=row["source"], kind=row["kind"],
                enabled=bool(row["enabled"]), action=action, scope=scope)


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
        return await one("INSERT INTO event_rules (id,owner_id,source,kind,enabled,prompt,"
                         "skill,scope) VALUES (?,?,?,?,?,?,?,?) RETURNING *",
                         (new_id("rule"), uid, *body.columns()))

    @router.get("/{rule_id}")
    async def read(rule_id: str, uid: str = user):
        return await one("SELECT * FROM event_rules WHERE owner_id=? AND id=?", (uid, rule_id))

    @router.put("/{rule_id}")
    async def update(rule_id: str, body: Rule, uid: str = user):
        return await one("UPDATE event_rules SET source=?,kind=?,enabled=?,prompt=?,skill=?,"
                         "scope=? WHERE owner_id=? AND id=? RETURNING *",
                         (*body.columns(), uid, rule_id))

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
