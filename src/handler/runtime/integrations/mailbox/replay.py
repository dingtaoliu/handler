"""Request-driven replay of stored mail. No event publication or live rule dispatch."""
from __future__ import annotations

import json
from datetime import date
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict

from ...auth import Principal
from ...context import RunContext
from ...gateway.base import ToolResult, ToolSpec
from ...gateway.policy import GrantPolicy
from ...skills import SkillManifest
from ...types import Decision, Risk
from .identity import header_message_id

SKILL = SkillManifest(
    name="mailbox-reconcile", version="1", thread_types=("mail_replay",),
    tools=("mail_reconcile",), title="Repair mailbox conversation links",
    instructions="Restore missing Message-ID links to stored conversations. Preserve conflicts.",
)


class ReplayRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    since: date
    until: date
    mode: Literal["preview", "apply"] = "preview"


async def _resolve(settings):
    value, version = await settings.get("skills")
    skill, reason = settings.skill_catalog.resolve_named(
        value, SKILL.name, thread_type="mail_replay", available_tools=set(SKILL.tools))
    if not skill:
        raise HTTPException(403, reason)
    return skill, version


async def _dispatch(service, mail, job, source):
    """Closed inventory. Recheck the version and grants even after interruption."""
    skill, _ = await _resolve(service.settings)
    if (job["skill"], job["version"]) != (skill.name, skill.version):
        raise HTTPException(409, "replay skill version changed")
    account, job_id, pos = job["account_id"], job["id"], job["cursor"]
    apply = job["mode"] == "apply"
    ref = header_message_id(source["message_id"])
    conversation = source["conversation_id"]
    event = f"mail:{source['direction']}:{source['logical_id']}"

    async def reconcile(ctx, args):
        # Serialize cancellation and competing resumes on the same job. The cursor,
        # insert and receipt commit together. Verify against the actual mapping,
        # including when a simultaneous live delivery won the unique key.
        statements = [(
            "UPDATE mail_replays SET cursor=cursor+1 WHERE id=? AND account_id=? "
            "AND cursor=? AND cancelled=0 AND mode=? AND version=? "
            "AND EXISTS (SELECT 1 FROM mail_messages WHERE account_id=? AND id=?)",
            (job_id, account, pos, job["mode"], skill.version, account, source["id"]))]
        if apply:
            statements.append((
                "INSERT INTO mail_refs(account_id,ref_id,conversation_id) VALUES (?,?,?) "
                "ON CONFLICT (account_id,ref_id) DO NOTHING", (account, ref, conversation)))
        statements.append((
            "INSERT INTO mail_replay_results(job_id,position,source_id,event_key,outcome) "
            "SELECT ?,?,?,?,CASE WHEN r.conversation_id IS NULL THEN 'would_restore' "
            "WHEN r.conversation_id=? THEN 'verified' ELSE 'conflict' END "
            "FROM mail_replays j LEFT JOIN mail_refs r ON r.account_id=j.account_id "
            "AND r.ref_id=? WHERE j.id=?",
            (job_id, pos, source["id"], event, conversation, ref, job_id)))
        await mail._script(statements, require_first_write=True)
        return ToolResult(content="processed")

    spec = ToolSpec("mail_reconcile", "mail.reconcile" if apply else "mail.inspect",
                    Risk.WRITE_INTERNAL if apply else Risk.READ, SKILL.instructions,
                    {"type": "object"}, reconcile)
    ctx = RunContext(job_id, f"mail_replay:{account}:{job_id}", job["actor"])
    grants, _ = await service.settings.get("grants")
    decision, reason = GrantPolicy(grants).decide(ctx, spec, {})
    if decision != Decision.ALLOW:
        raise HTTPException(403, reason)
    await spec.handler(ctx, {})


def replay_router(service, mail, auth, readable):
    router = APIRouter(prefix="/api/mailboxes/{mailbox_id}/replays")
    admin = Depends(auth.require_admin)

    async def load(mailbox_id, job_id, principal):
        await readable(mailbox_id, principal)
        rows = await mail._query("SELECT * FROM mail_replays WHERE id=? AND account_id=?",
                                 (job_id, mailbox_id))
        if not rows:
            raise HTTPException(404, "replay not found")
        job = rows[0]
        job["sources"] = json.loads(job["sources"])
        return job

    @router.get("/{job_id}")
    async def status(mailbox_id: str, job_id: str, principal: Principal = admin):
        job = await load(mailbox_id, job_id, principal)
        total = len(job.pop("sources"))
        results = await mail._query(
            "SELECT position,source_id,event_key,outcome FROM mail_replay_results "
            "WHERE job_id=? AND position<? ORDER BY position", (job_id, job["cursor"]))
        state = ("cancelled" if job.pop("cancelled") else
                 "completed" if job["cursor"] == total else "pending")
        return dict(job, total=total, status=state, results=results)

    @router.post("", status_code=201)
    async def create(mailbox_id: str, body: ReplayRequest, principal: Principal = admin):
        await readable(mailbox_id, principal)
        if not 0 < (body.until - body.since).days <= 366:
            raise HTTPException(422, "select 1 to 366 UTC days")
        skill, version = await _resolve(service.settings)
        since, until = body.since.isoformat(), body.until.isoformat()
        rows = await mail._query(
            "SELECT id FROM mail_messages WHERE account_id=? AND date>=? AND date<? "
            "AND logical_id IS NOT NULL ORDER BY date,id LIMIT 501", (mailbox_id, since, until))
        if len(rows) > 500:
            raise HTTPException(422, "over 500 messages, narrow the range")
        job_id = uuid4().hex
        await mail._execute(
            "INSERT INTO mail_replays(id,account_id,actor,mode,since_date,until_date,"
            "skill,version,settings_version,sources) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (job_id, mailbox_id, principal.identity, body.mode, since, until, skill.name,
             skill.version, version, json.dumps([r["id"] for r in rows])))
        return await status(mailbox_id, job_id, principal)

    @router.post("/{job_id}/resume")
    async def resume(mailbox_id: str, job_id: str, limit: int = Query(25, ge=1, le=100),
                     principal: Principal = admin):
        for _ in range(limit):
            job = await load(mailbox_id, job_id, principal)
            if job["cancelled"] or job["cursor"] == len(job["sources"]):
                break
            source = await mail.get_message(job["sources"][job["cursor"]])
            if not source or source["account_id"] != mailbox_id:
                raise HTTPException(409, "source unavailable")
            await _dispatch(service, mail, job, source)
        return await status(mailbox_id, job_id, principal)

    @router.post("/{job_id}/cancel")
    async def cancel(mailbox_id: str, job_id: str, principal: Principal = admin):
        job = await load(mailbox_id, job_id, principal)
        await mail._execute("UPDATE mail_replays SET cancelled=1 WHERE id=? AND account_id=? "
                            "AND cursor<?", (job_id, mailbox_id, len(job["sources"])))
        return await status(mailbox_id, job_id, principal)

    return router
