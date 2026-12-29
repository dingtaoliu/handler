"""Task identity (runs linked into one task) and write-call receipts.

The derived status (runtime/task_outcomes.py) reads these. Uses the stores' shared
named-parameter adapter. The `report` and `facts` columns and `task_job_links` are
no longer written; a later cleanup drops them.
"""
from __future__ import annotations

from typing import Any, Awaitable, Callable

from ..types import new_id, utcnow

# Stored in the legacy `facts` column of receipts the derived status reads.
WRITE_MARKER = '{"write": true}'


class TaskOutcomeStore:
    _usage_query: Callable[..., Awaitable[Any]]

    async def bind_task_run(self, run_id: str, thread_key: str, task_id: str) -> str:
        now = utcnow().isoformat()
        await self._usage_query(
            "INSERT INTO task_outcomes(id,thread_key,updated_at) VALUES(:id,:thread,:now) "
            "ON CONFLICT(id) DO NOTHING", {"id": task_id, "thread": thread_key, "now": now})
        await self._usage_query(
            "INSERT INTO task_run_links(run_id,task_id) VALUES(:run,:task) "
            "ON CONFLICT(run_id) DO NOTHING", {"run": run_id, "task": task_id})
        task = await self.task_outcome_for_run(run_id)
        assert task is not None
        return task["id"]

    async def task_outcome_for_run(self, run_id: str) -> dict | None:
        rows = await self._usage_query(
            "SELECT t.* FROM task_outcomes t JOIN task_run_links l ON l.task_id=t.id "
            "WHERE l.run_id=:run", {"run": run_id}, fetch=True)
        if not rows:
            return None
        row = dict(rows[0])
        links = await self._usage_query("SELECT run_id FROM task_run_links WHERE task_id=:id "
                                        "ORDER BY run_id", {"id": row["id"]}, fetch=True)
        row["run_ids"] = [link["run_id"] for link in links]
        return row

    async def task_receipts(self, task_id: str) -> list[dict]:
        """Write-call receipts, oldest first. Receipts written before the derived
        status (any tool, with facts) lack the marker and are ignored."""
        rows = await self._usage_query(
            "SELECT id,run_id,tool,operation,status,created_at FROM task_receipts "
            "WHERE task_id=:id AND facts=:marker ORDER BY created_at,id",
            {"id": task_id, "marker": WRITE_MARKER}, fetch=True)
        return [dict(row) for row in rows]

    async def add_task_receipt(self, run_id: str, thread_key: str, tool: str,
                               operation: str, status: str) -> str:
        task = await self.task_outcome_for_run(run_id)
        if task is None:
            await self.bind_task_run(run_id, thread_key, run_id)
            task = await self.task_outcome_for_run(run_id)
        receipt_id = new_id("receipt")
        assert task is not None
        await self._usage_query(
            "INSERT INTO task_receipts(id,task_id,run_id,tool,operation,status,facts,created_at) "
            "VALUES(:id,:task,:run,:tool,:operation,:status,:facts,:now)",
            {"id": receipt_id, "task": task["id"], "run": run_id, "tool": tool,
             "operation": operation, "status": status,
             "facts": WRITE_MARKER,
             "now": utcnow().isoformat()})
        await self._usage_query("UPDATE task_outcomes SET updated_at=:now WHERE id=:id",
                                {"id": task["id"], "now": utcnow().isoformat()})
        return receipt_id

    async def task_latest_run_status(self, task_id: str) -> str | None:
        rows = await self._usage_query(
            "SELECT r.status FROM runs r JOIN task_run_links l ON l.run_id=r.id "
            "WHERE l.task_id=:task ORDER BY r.started_at DESC,r.id DESC LIMIT 1",
            {"task": task_id}, fetch=True)
        return rows[0]["status"] if rows else None
