"""Derived task status: computed from what the runtime records, with no model call.

A finished run is not automatically a finished task, but the deterministic part of
that answer needs no model report. See docs/rebuild/task-outcomes.md.
"""
from __future__ import annotations

import hashlib
import json
from typing import Any

from .context import RunContext
from .types import RunStatus

# Names shared with the badges in Handler's console and Crontal's task panel.
OUTCOMES = ["in_progress", "awaiting_approval", "blocked", "partial", "completed"]
_STOPPED = (RunStatus.FAILED, RunStatus.ABANDONED, RunStatus.CANCELLED)


def operation_key(tool: str, args: dict) -> str:
    # A corrected payload for the same operation recovers its earlier error; an
    # unrelated successful call to the same tool does not.
    identity = {key: args[key] for key in ("method", "path", "message_id", "draft_id",
                "reply_to_message_id", "inquiry_key", "mailbox_id", "schedule_id") if key in args}
    if not identity:
        identity = args
    return tool + ":" + hashlib.sha256(json.dumps(identity, sort_keys=True, default=str).encode()).hexdigest()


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
    else:
        outcome, reason = "completed", "The run finished with no unresolved write errors"
    return {"id": task["id"], "outcome": outcome, "reason": reason, "pending_work": [],
            "pending_ids": pending, "failed_tools": [r["tool"] for r in failed],
            "run_ids": task["run_ids"], "updated_at": task["updated_at"]}
