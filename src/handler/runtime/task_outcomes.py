"""Derived task status: computed from what the runtime records.

A finished run is not automatically a finished task. The run-level part of that
answer (status, approvals, write errors) needs no model report. Since #20 every
communication a run processes (mail) also needs a verified disposition: the
model reports findings once (record_outcome), and the runtime checks each
mutation claim against the task's write receipts. See docs/rebuild/task-outcomes.md.
"""
from __future__ import annotations

import hashlib
import json
import logging
from typing import Any

from .context import RunContext
from .types import RunStatus

log = logging.getLogger("handler.runtime.task_outcomes")

# Names shared with the badges in Handler's console and Crontal's task panel.
OUTCOMES = ["in_progress", "awaiting_approval", "blocked", "partial", "completed"]
_STOPPED = (RunStatus.FAILED, RunStatus.ABANDONED, RunStatus.CANCELLED)

# Version of the task_outcome and /api/outcomes response shape (docs/rebuild/
# task-outcomes-sample.json).
OUTCOME_VERSION = "task-outcome/2"
# Source events that need a disposition: one communication each.
COMMUNICATION_TYPES = frozenset({"mail.received", "mail.sent", "email.received"})
DISPOSITIONS = ("created", "updated", "matched", "duplicate", "review", "irrelevant", "failed")
MUTATIONS = frozenset({"created", "updated"})
# verified: a successful write receipt of the named tool backs the claim;
# not_required: nothing was claimed to change; unverified: a mutation claim that
# no successful receipt backs.
ACCEPTED = frozenset({"verified", "not_required"})
OPEN_STATES = ("missing", "unverified", "failed")
MAX_FINDINGS = 50
_KEY_CHARS, _TEXT_CHARS, _FIELDS = 80, 200, 20


def operation_key(tool: str, args: dict) -> str:
    # A corrected payload for the same operation recovers its earlier error; an
    # unrelated successful call to the same tool does not.
    identity = {key: args[key] for key in ("method", "path", "message_id", "draft_id",
                "reply_to_message_id", "inquiry_key", "mailbox_id", "schedule_id") if key in args}
    if not identity:
        identity = args
    return tool + ":" + hashlib.sha256(json.dumps(identity, sort_keys=True, default=str).encode()).hexdigest()


def communication_sources(events: list) -> list[tuple[str, str]]:
    return [(e.id, e.type) for e in events if e.type in COMMUNICATION_TYPES]


def source_note(events: list) -> str:
    """Turn trailer listing the source events the run must account for."""
    sources = communication_sources(events)
    if not sources:
        return ""
    listed = ", ".join(f"{event_id} ({kind})" for event_id, kind in sources)
    return f"Source events to account for with record_outcome before finishing: {listed}."


async def bind_run_task(store: Any, run: Any, events: list, thread: Any) -> None:
    if not hasattr(store, "bind_task_run"):
        return
    parents = set()
    continuation = bool(events)
    for event in events:
        obj = None
        if event.type == "approval.resolved":
            obj = await store.get_approval(event.payload.get("approval_id", ""))
        elif event.type == "question.answered":
            obj = await store.get_question(event.payload.get("question_id", ""))
        else:
            continuation = False
        parent = await store.task_outcome_for_run(obj.run_id) if obj else None
        if parent:
            parents.add(parent["id"])
        else:
            continuation = False
    # Stable over retries of the same event batch. New user turns/jobs start new
    # tasks; approval and answer continuations join the task that asked.
    task_id = next(iter(parents)) if continuation and len(parents) == 1 else (
        "task_" + hashlib.sha256("\n".join(sorted(e.id for e in events)).encode()).hexdigest()[:24])
    await store.bind_task_run(run.id, thread.key, task_id)
    sources = communication_sources(events)
    if sources and hasattr(store, "add_task_sources"):
        # One row per attempt: the event's retry history.
        await store.add_task_sources(task_id, run.id, sources)


async def capture_receipt(store: Any, ctx: RunContext, tool: str, args: dict, status: str) -> str | None:
    """Record a write tool's call result (tool, operation, status) for the status rule."""
    if not hasattr(store, "add_task_receipt"):
        return None
    return await store.add_task_receipt(ctx.run_id, ctx.thread_key, tool,
                                        operation_key(tool, args), status)


async def outcome_view(store: Any, run_id: str) -> dict | None:
    """Derived status of the task `run_id` belongs to; None for untracked runs."""
    task = await store.task_outcome_for_run(run_id)
    if task is None:
        return None
    run_status = await store.task_latest_run_status(task["id"])
    pending = [a["id"] for a in await store.task_approvals(task["run_ids"], pending_only=True)]
    pending += [q["id"] for q in await store.task_questions(task["run_ids"], pending_only=True)]
    latest: dict[str, dict] = {}
    for receipt in await store.task_receipts(task["id"]):
        latest[receipt["operation"]] = receipt
    failed = [r for r in latest.values() if r["status"] in ("error", "denied")]
    ids = [s["event_id"] for s in await store.task_source_ids(task["id"])] \
        if hasattr(store, "task_source_ids") else []
    sources = await sources_view(store, ids)
    open_sources = [s for s in sources if s["state"] in OPEN_STATES]
    if run_status == RunStatus.RUNNING:
        outcome, reason = "in_progress", "The run is still working"
    elif run_status in _STOPPED:
        outcome, reason = "blocked", f"The run {run_status}"
    elif pending:
        outcome, reason = "awaiting_approval", "Waiting for an approval or an answer"
    elif failed:
        names = sorted({r["tool"] for r in failed})
        outcome = "partial"
        reason = (f"{len(failed)} write call{'s' if len(failed) != 1 else ''} failed and "
                  f"{'were' if len(failed) != 1 else 'was'} not retried successfully: {', '.join(names)}")
    elif open_sources:
        count = len(open_sources)
        outcome = "partial"
        reason = (f"{count} source event{'s' if count != 1 else ''} "
                  f"{'have' if count != 1 else 'has'} no verified outcome")
    else:
        outcome, reason = "completed", "The run finished with no unresolved write errors"
    return {"version": OUTCOME_VERSION, "id": task["id"], "outcome": outcome, "reason": reason,
            "pending_work": _pending_work(sources),
            "pending_ids": pending, "failed_tools": [r["tool"] for r in failed],
            "run_ids": task["run_ids"], "updated_at": task["updated_at"], "sources": sources}


_OPEN_TEXT = {"missing": "no outcome recorded", "failed": "processing failed",
              "unverified": "a claimed change has no successful write receipt"}


def _pending_work(sources: list[dict]) -> list[str]:
    """Short lines for the badges' "Remaining" text; `sources` has the detail."""
    work = []
    for source in sources:
        if source["state"] in OPEN_STATES:
            work.append(f"{source['event_id']}: {_OPEN_TEXT[source['state']]}")
        for finding in source["findings"]:
            if finding["disposition"] == "review" or finding["unresolved_fields"]:
                fields = ", ".join(finding["unresolved_fields"])
                work.append(f"{source['event_id']} ({finding['key']}): needs review"
                            + (f" of {fields}" if fields else ""))
    return work


# ─── Per-source views ───────────────────────────────────────────────────────
def _clip_text(value: Any, limit: int) -> str | None:
    if value is None:
        return None
    text = " ".join(str(value).split())
    return text[:limit] or None


def _retry_state(event: dict | None, attempts: list[dict]) -> str:
    if attempts and attempts[-1].get("status") == RunStatus.RUNNING:
        return "running"
    if event is None:
        return "unknown"
    if event.get("consumed_by_run") is None:
        return "retry_pending" if event.get("status") == "routed" else "unknown"
    status = {a["run_id"]: a.get("status") for a in attempts}.get(event["consumed_by_run"])
    # A failed event is replayable with POST /api/runs/{consumed_by_run}/replay.
    return "completed" if status == RunStatus.COMPLETED else "failed"


def _source_state(findings: list[dict]) -> str:
    if any(f["disposition"] == "failed" for f in findings):
        return "failed"
    if any(f["verification"] == "unverified" for f in findings):
        return "unverified"
    if any(f["verification"] in ACCEPTED for f in findings):
        return "accounted"
    return "missing"


def _receipt(row: dict | None) -> dict | None:
    if row is None:
        return None
    return {"id": row["id"], "tool": row["tool"], "status": row["status"],
            "run_id": row["run_id"], "created_at": row["created_at"]}


async def sources_view(store: Any, event_ids: list[str]) -> list[dict]:
    """Per-source state, findings with linked receipts, and retry history.
    Event metadata only: payloads (mail bodies) are never read here."""
    if not event_ids or not hasattr(store, "source_attempts"):
        return []
    events = {e["id"]: e for e in await store.source_events(event_ids)}
    attempts: dict[str, list[dict]] = {}
    for row in await store.source_attempts(event_ids):
        attempts.setdefault(row["event_id"], []).append(
            {"run_id": row["run_id"], "task_id": row["task_id"], "status": row["status"],
             "started_at": row["started_at"], "finished_at": row["finished_at"]})
    findings: dict[str, list[dict]] = {}
    for row in await store.task_dispositions(event_ids):
        findings.setdefault(row["event_id"], []).append(row)
    out = []
    for event_id in event_ids:
        event = events.get(event_id) or {}
        rows = findings.get(event_id, [])
        tried = attempts.get(event_id, [])
        out.append({
            "event_id": event_id,
            "event_type": event.get("type"),
            "source": event.get("source"),
            "thread_key": event.get("thread_key"),
            "received_at": event.get("received_at"),
            "state": _source_state(rows),
            "retry_state": _retry_state(event or None, tried),
            "attempts": tried,
            "findings": [{
                "key": f["finding"], "disposition": f["disposition"],
                "verification": f["verification"], "tool": f["tool"], "entity": f["entity"],
                "unresolved_fields": f["unresolved"], "reason": f["reason"],
                "run_id": f["run_id"], "updated_at": f["updated_at"],
                "receipt": {"id": f["receipt_id"], "tool": f["tool"], "status": f["receipt_status"],
                            "run_id": f["receipt_run_id"], "created_at": f["receipt_created_at"]}
                if f["receipt_id"] else None,
            } for f in rows],
        })
    return out


async def record_findings(store: Any, ctx: RunContext, findings: list[dict]) -> dict:
    """Verify and store a run's findings; return verdicts and the sources still open.

    Never refuses the whole report: an unverified claim is stored as such and the
    source stays open, so the model is told once instead of looping on retries.
    """
    task = await store.task_outcome_for_run(ctx.run_id)
    allowed = [s["event_id"] for s in await store.task_source_ids(task["id"])] if task else []
    if not findings:
        sources = await sources_view(store, allowed)
        return {"sources": [{"event_id": s["event_id"], "findings": s["findings"]} for s in sources],
                "writes": {event_id: [_receipt(r) for r in await store.source_receipts(event_id)
                                      if r["status"] == "ok"] for event_id in allowed}}
    recorded = []
    for item in findings[:MAX_FINDINGS]:
        event_id = str(item.get("event_id") or "")
        key = _clip_text(item.get("key"), _KEY_CHARS) or "main"
        disposition = item.get("disposition")
        verdict: dict[str, Any] = {"event_id": event_id, "key": key, "disposition": disposition}
        if task is None or event_id not in allowed or disposition not in DISPOSITIONS:
            recorded.append({**verdict, "verification": "rejected",
                             "problem": "invalid disposition or source event for this run"})
            continue
        tool = _clip_text(item.get("tool"), _KEY_CHARS)
        receipt_id, verification, problem = None, "not_required", None
        if disposition in MUTATIONS:
            # Receipts of any task that processed this event: a retry after a
            # timeout that followed the commit reconciles with the earlier write.
            ok = [r for r in await store.source_receipts(event_id)
                  if r["status"] == "ok" and r["tool"] == tool
                  and r["id"] == item.get("receipt_id")
                  and (r["linked_event"] is None or
                       (r["linked_event"], r["linked_key"]) == (event_id, key))]
            if tool is None:
                verification, problem = "unverified", "name the write tool that made the change"
            elif not ok:
                verification = "unverified"
                problem = f"no matching successful {tool} receipt for this finding"
            else:
                verification, receipt_id = "verified", ok[-1]["id"]
        fields = item.get("unresolved_fields") or []
        await store.put_task_disposition({
            "event_id": event_id, "finding": key, "task_id": task["id"], "run_id": ctx.run_id,
            "disposition": disposition, "verification": verification, "tool": tool,
            "receipt_id": receipt_id, "entity": _clip_text(item.get("entity"), _TEXT_CHARS),
            "unresolved": [f for f in (_clip_text(x, _KEY_CHARS) for x in fields[:_FIELDS]) if f],
            "reason": _clip_text(item.get("reason"), _TEXT_CHARS)})
        recorded.append({**verdict, "verification": verification,
                         **({"problem": problem} if problem else {})})
    views = await sources_view(store, allowed)
    still_open = [v["event_id"] for v in views if v["state"] in OPEN_STATES]
    # Ids and counts only: entities and reasons may quote the message.
    log.info("task outcomes recorded", extra={
        "run_id": ctx.run_id, "findings": len(recorded),
        "unverified": sum(r["verification"] == "unverified" for r in recorded),
        "rejected": sum(r["verification"] == "rejected" for r in recorded),
        "open_sources": len(still_open)})
    return {"recorded": recorded, "open_sources": still_open}


async def missing_outcomes(store: Any, *, include_failed: bool = False,
                           limit: int = 100) -> dict:
    """Source events with no verified disposition: the recovery query."""
    ids = await store.unaccounted_sources(include_failed=include_failed, limit=limit)
    return {"version": OUTCOME_VERSION, "items": await sources_view(store, ids)}
