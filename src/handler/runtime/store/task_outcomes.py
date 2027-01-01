"""Task identity (runs linked into one task) and write-call receipts.

The derived status (runtime/task_outcomes.py) reads these. Uses the stores' shared
named-parameter adapter. The `report` and `facts` columns and `task_job_links` are
no longer written; a later cleanup drops them.
"""
from __future__ import annotations

import json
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

    # ---- per-source outcomes (#20) ------------------------------------------

    async def add_task_sources(self, task_id: str, run_id: str,
                               sources: list[tuple[str, str]]) -> None:
        """Record that `run_id` (of `task_id`) processed these (event id, type) pairs."""
        now = utcnow().isoformat()
        for event_id, event_type in sources:
            await self._usage_query(
                "INSERT INTO task_sources(event_id,run_id,task_id,event_type,created_at) "
                "VALUES(:event,:run,:task,:type,:now) ON CONFLICT(event_id,run_id) DO NOTHING",
                {"event": event_id, "run": run_id, "task": task_id, "type": event_type,
                 "now": now})

    async def task_source_ids(self, task_id: str) -> list[dict]:
        rows = await self._usage_query(
            "SELECT event_id, MIN(event_type) AS event_type, MIN(created_at) AS created_at "
            "FROM task_sources WHERE task_id=:task GROUP BY event_id ORDER BY 3, event_id",
            {"task": task_id}, fetch=True)
        return [dict(row) for row in rows]

    async def source_attempts(self, event_ids: list[str]) -> list[dict]:
        """Every run that processed these events (any task), with its status."""
        if not event_ids:
            return []
        names, params = _in(event_ids)
        rows = await self._usage_query(
            "SELECT s.event_id, s.run_id, s.task_id, r.status, r.started_at, r.finished_at "
            "FROM task_sources s LEFT JOIN runs r ON r.id=s.run_id "
            f"WHERE s.event_id IN ({names}) ORDER BY s.created_at, s.run_id", params, fetch=True)
        return [dict(row) for row in rows]

    async def source_events(self, event_ids: list[str]) -> list[dict]:
        """Event metadata only (never the payload)."""
        if not event_ids:
            return []
        names, params = _in(event_ids)
        rows = await self._usage_query(
            "SELECT id, type, source, thread_key, status, consumed_by_run, received_at "
            f"FROM events WHERE id IN ({names})", params, fetch=True)
        return [dict(row) for row in rows]

    async def source_receipts(self, event_id: str) -> list[dict]:
        """Write receipts of every task that processed `event_id`, oldest first."""
        rows = await self._usage_query(
            "SELECT r.id,r.run_id,r.tool,r.status,r.created_at,d.event_id AS linked_event,"
            "d.finding AS linked_key FROM task_receipts r "
            "LEFT JOIN task_dispositions d ON d.receipt_id=r.id "
            "WHERE r.facts=:marker AND r.task_id IN "
            "(SELECT task_id FROM task_sources WHERE event_id=:event) ORDER BY r.created_at,r.id",
            {"marker": WRITE_MARKER, "event": event_id}, fetch=True)
        return [dict(row) for row in rows]

    async def put_task_disposition(self, finding: dict) -> str:
        """Upsert one finding by (event, finding key): the latest report wins."""
        now = utcnow().isoformat()
        values = {"id": new_id("finding"), "now": now, **finding,
                  "unresolved": json.dumps(finding.get("unresolved") or [])}
        await self._usage_query(
            "INSERT INTO task_dispositions(id,event_id,finding,task_id,run_id,disposition,"
            "verification,tool,receipt_id,entity,unresolved,reason,created_at,updated_at) "
            "VALUES(:id,:event_id,:finding,:task_id,:run_id,:disposition,:verification,:tool,"
            ":receipt_id,:entity,:unresolved,:reason,:now,:now) "
            "ON CONFLICT(event_id,finding) DO UPDATE SET task_id=excluded.task_id,"
            "run_id=excluded.run_id,disposition=excluded.disposition,"
            "verification=excluded.verification,tool=excluded.tool,"
            "receipt_id=excluded.receipt_id,entity=excluded.entity,"
            "unresolved=excluded.unresolved,reason=excluded.reason,updated_at=excluded.updated_at",
            values)
        rows = await self._usage_query(
            "SELECT id FROM task_dispositions WHERE event_id=:event_id AND finding=:finding",
            {"event_id": finding["event_id"], "finding": finding["finding"]}, fetch=True)
        return rows[0]["id"]

    async def task_dispositions(self, event_ids: list[str]) -> list[dict]:
        if not event_ids:
            return []
        names, params = _in(event_ids)
        rows = await self._usage_query(
            "SELECT d.*, r.status AS receipt_status, r.created_at AS receipt_created_at, "
            "r.run_id AS receipt_run_id FROM task_dispositions d "
            "LEFT JOIN task_receipts r ON r.id=d.receipt_id "
            f"WHERE d.event_id IN ({names}) ORDER BY d.event_id, d.finding", params, fetch=True)
        out = []
        for row in rows:
            row = dict(row)
            row["unresolved"] = json.loads(row["unresolved"] or "[]")
            out.append(row)
        return out

    async def unaccounted_sources(self, *, include_failed: bool = False,
                                  limit: int = 100) -> list[str]:
        """Source events with no verified disposition, most recently processed first:
        no accepted finding, or a mutation claim no successful write receipt backs
        (and, with include_failed, a finding reported as failed)."""
        failed = (" OR EXISTS (SELECT 1 FROM task_dispositions f WHERE f.event_id=s.event_id "
                  "AND f.disposition='failed')") if include_failed else ""
        rows = await self._usage_query(
            "SELECT s.event_id, MAX(s.created_at) AS last_seen FROM task_sources s "
            "WHERE NOT EXISTS (SELECT 1 FROM task_dispositions d WHERE d.event_id=s.event_id "
            "AND d.verification IN ('verified','not_required')) "
            "OR EXISTS (SELECT 1 FROM task_dispositions u WHERE u.event_id=s.event_id "
            f"AND u.verification='unverified'){failed} "
            "GROUP BY s.event_id ORDER BY last_seen DESC, s.event_id LIMIT :limit",
            {"limit": int(limit)}, fetch=True)
        return [row["event_id"] for row in rows]


def _in(values: list[str]) -> tuple[str, dict]:
    params = {f"v{i}": value for i, value in enumerate(values)}
    return ",".join(":" + name for name in params), params
