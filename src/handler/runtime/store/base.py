"""Storage contracts. Implementations: SQLite (default), Postgres (later).

All methods are async. Implementations must be safe to call concurrently from
many asyncio tasks in one process. Writes made on behalf of a run are fenced
on the thread's lease version: if the caller no longer holds the lease, the
write is rejected (returns False) and nothing is changed.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, Protocol

from ..observability.ledger import RunAttribution, ToolCallUsage, UsageRecord

from ..types import (
    Approval,
    ApprovalStatus,
    AuditEntry,
    Connection,
    Event,
    MemoryTopic,
    Question,
    QuestionStatus,
    Schedule,
    SettingsVersion,
    Lane,
    Lease,
    Message,
    Run,
    RunStep,
    Thread,
    ThreadSpec,
)

if TYPE_CHECKING:
    from .thread_imports import ImportOutcome, ThreadImport


def like_prefix(prefix: str) -> str:
    """A LIKE pattern (with `ESCAPE '\\'`) matching keys that start with `prefix`
    literally: `%`, `_` and `\\` in it are escaped."""
    return prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


class WorkSignal(asyncio.Event):
    """A store's in-process "work may be waiting" signal.

    Setting it also tells `listener` (the host's claim loop, step 3), so one loop can
    hear every tenant's store without a task per store.
    """

    def __init__(self) -> None:
        super().__init__()
        self.listener: Callable[[], None] | None = None

    def set(self) -> None:
        super().set()
        if self.listener is not None:
            self.listener()


@dataclass(frozen=True)
class WorkState:
    """What `claim` would find in one tenant: lanes claimable now, and the earliest
    time a pending thread that isn't claimable now becomes so (a retry's
    `available_at`, or a live lease's `lease_until`, which a crash lets expire)."""

    lanes: frozenset[Lane] = frozenset()
    next_at: datetime | None = None


class EventQueue(Protocol):
    async def put(self, event: Event, thread: ThreadSpec | None) -> bool:
        """Durably store an event and, if `thread` is given, route it.

        In one transaction: insert the event (no-op returning False if its
        idempotency_key already exists); if `thread` is given, create the
        thread from the spec when missing and mark it pending
        (pending_since = COALESCE(pending_since, now)); otherwise store the
        event with status 'ignored'. Then wake waiting readers.
        Returns True if the event was newly stored.
        """
        ...

    async def claim(
        self, owner: str, lane: Lane, limit: int, lease_seconds: float
    ) -> list[Lease]:
        """Lease up to `limit` threads in `lane` that have pending work.

        Eligible: pending_since set, not dead, available_at <= now (or null),
        and no live lease (lease_until null or < now). Ordered by priority,
        then pending_since. Each claim increments lease_version.
        """
        ...

    async def has_claimable(self, lane: Lane) -> bool:
        """Whether `claim` would find a thread in `lane` now (the run gate queues on it)."""
        ...

    async def work_state(self) -> WorkState:
        """Claimable lanes now and the next time more becomes claimable (one query)."""
        ...

    async def heartbeat(self, lease: Lease, lease_seconds: float) -> Lease | None:
        """Extend a lease. Returns the new lease, or None if it was lost."""
        ...

    async def pending_events(self, thread_key: str) -> list[Event]:
        """Routed events on the thread not yet consumed by a run, oldest first."""
        ...

    async def event_by_idempotency_key(self, key: str) -> Event | None:
        """The stored event with this idempotency key, whatever its status."""
        ...

    async def complete(self, lease: Lease, run_id: str, event_ids: list[str]) -> bool:
        """Mark events consumed by run_id and release the lease.

        The thread stays pending if unconsumed events remain (new arrivals
        during the run); otherwise pending_since is cleared. Resets attempts.
        Fenced on lease.version.
        """
        ...

    async def fail(
        self, lease: Lease, error: str, retry_in_seconds: float | None, *,
        run_id: str = "", event_ids: Sequence[str] | None = None,
    ) -> bool:
        """Release the lease after a failed run. Fenced on lease.version.

        With retry_in_seconds: attempts += 1, last_error = error, available_at =
        now + retry_in_seconds, and the events stay unconsumed for the retry.
        With None (no retry left, or never retryable) the failure is accepted:
        `event_ids` (default: every unconsumed event) are marked consumed by
        `run_id`, so they never run again by themselves; attempts and backoff
        reset, last_error is kept, and the thread stays claimable (pending only
        if other events are queued). A run_id also records a run_failures row
        (failed_runs / replay_failed_run). Never marks the thread dead.
        """
        ...

    async def wait_for_work(self, timeout: float) -> None:
        """Return when new work may be available, or after `timeout` seconds."""
        ...

    async def list_events(
        self, *, source: str | None = None, status: str | None = None, limit: int = 100,
    ) -> list[tuple[Event, str]]:
        """Recent events with their status (routed|ignored), newest first."""
        ...


class Store(EventQueue, Protocol):
    # --- threads ---
    async def get_thread(self, key: str) -> Thread | None: ...

    async def get_threads(self, keys: Sequence[str]) -> list[Thread]:
        """Threads with these keys, in no particular order; unknown keys are skipped."""
        ...

    async def thread_metadata(self, keys: list[str], user_id: str | None) -> dict[str, dict]: ...

    async def set_thread_title(self, key: str, title: str, *, manual: bool = True) -> bool: ...

    async def thread_context_links(self, key: str) -> list[str]: ...

    async def add_thread_context_links(self, key: str, links: list[str], *,
                                       limit: int = 20) -> list[str]:
        """Merge into the thread's context links (newest last, capped); returns them."""
        ...

    async def mark_thread_read(self, key: str, user_id: str, last_message_at: datetime | None): ...

    async def list_threads(
        self, owner_user_id: str | None = None, limit: int = 100,
        types: Sequence[str] | None = None, exclude_types: Sequence[str] | None = None,
        key_prefix: str | None = None,
    ) -> list[Thread]:
        """Threads by latest activity. `types` keeps only those thread types,
        `exclude_types` drops them, and `key_prefix` keeps keys starting with it
        (matched literally and case-sensitively); all apply before `limit`."""
        ...

    async def import_thread(self, spec: "ThreadImport") -> "ImportOutcome":
        """Create a chat thread holding another system's finished conversation.

        One transaction, no event, no lease: thread (not pending, no session),
        messages, title, the owner's read mark and the (source, source_id)
        record. A repeat of the same import is "existing"; the same source chat
        with other content, or a key already taken, is "conflict"
        (store/thread_imports.py)."""
        ...

    async def set_session(self, lease: Lease, session_id: str) -> bool:
        """Record the harness session id for the thread and clear its
        context_hash (a new session holds no context block). Fenced."""
        ...

    async def set_context_hash(self, lease: Lease, context_hash: str | None) -> bool:
        """Record which Handler context block the thread's session holds. Fenced."""
        ...

    # --- runs ---
    async def create_run(self, lease: Lease, run: Run) -> bool:
        """Insert a run row (status running). Fenced."""
        ...

    async def finish_run(self, lease: Lease, run: Run) -> bool:
        """Update status, finished_at, error, usage, cost_usd. Fenced."""
        ...

    async def abandon_run(self, run_id: str, error: str) -> bool:
        """Mark a still-running run abandoned (its worker gave up or lost the
        lease). Not fenced: it only changes a row that is still 'running'."""
        ...

    async def sweep_abandoned_runs(self, thread_key: str | None = None) -> list[str]:
        """Mark abandoned every 'running' run (of one thread, or all) whose
        lease is no longer live. Returns their ids."""
        ...

    async def revive_thread(self, key: str, *, reset_session: bool = False,
                            discard_pending: bool = False) -> bool:
        """Clear dead/attempts/backoff so the thread is claimable again.

        reset_session clears session_id (the next turn starts a fresh harness
        session from a transcript recap); discard_pending marks unconsumed
        events consumed so they are not run again. False if no such thread.
        """
        ...

    async def sweep_dead_threads(self) -> list[dict]:
        """Clear `dead` on threads an older release parked; their queued events
        are consumed by FAILED_BEFORE_UPGRADE and recorded for replay. Idempotent."""
        ...

    async def failed_runs(self, *, limit: int = 50,
                          before: tuple[datetime, str] | None = None) -> list[dict]:
        """Terminal failures (run_failures rows), newest first."""
        ...

    async def get_run_failure(self, run_id: str) -> dict | None: ...

    async def replay_failed_run(self, run_id: str, *, by: str | None = None,
                                latest_only: bool = False) -> dict | None:
        """Make a terminal failure's events pending again, once. None if unknown;
        `replayed` is False when it did not, with `reason` "already_replayed",
        or "not_latest" when `latest_only` and the run is not its thread's newest
        or other work is queued or running there (checked in the same transaction)."""
        ...

    async def get_run(self, run_id: str) -> Run | None: ...

    async def list_runs(self, thread_key: str, limit: int = 50) -> list[Run]: ...

    async def list_runs_since(self, since: datetime, limit: int = 100000) -> list[Run]:
        """Runs of every thread started at or after `since`, oldest first."""
        ...

    # --- cost ledger (observability; not fenced) ---
    async def save_run_attribution(self, attribution: RunAttribution) -> None: ...
    async def get_run_attribution(self, run_id: str) -> RunAttribution | None: ...
    async def list_run_attributions(self, run_ids: list[str]) -> list[RunAttribution]: ...
    async def add_usage_record(self, record: UsageRecord) -> bool: ...
    async def upsert_tool_call_usage(self, call: ToolCallUsage) -> None: ...
    async def get_tool_call_usage(self, run_id: str, tool_call_id: str) -> ToolCallUsage | None: ...
    async def automation_metrics(self, since: datetime | None = None, *, event_owner: str | None = None) -> list[dict[str, Any]]: ...

    async def list_usage_records(
        self, since: datetime, until: datetime | None = None, *,
        thread_key: str | None = None, attributed_user_id: str | None = None,
        model: str | None = None, tool_name: str | None = None,
        run_id: str | None = None, limit: int = 200, offset: int = 0,
    ) -> list[UsageRecord]: ...
    async def list_tool_call_usage(
        self, since: datetime, until: datetime | None = None, *,
        thread_key: str | None = None, attributed_user_id: str | None = None,
        tool_name: str | None = None, run_id: str | None = None,
        limit: int = 200, offset: int = 0,
    ) -> list[ToolCallUsage]: ...

    # --- messages (the thread's official record) ---
    async def add_messages(self, lease: Lease, messages: list[Message]) -> bool:
        """Append messages atomically. Fenced."""
        ...

    async def append_message(self, message: Message) -> None:
        """Append one message without a lease and without starting a run (an
        automation's result delivered to the chat that created it)."""
        ...

    async def list_messages(
        self, thread_key: str, limit: int = 200, before: datetime | None = None,
        *, newest: bool = False,
    ) -> list[Message]:
        """Messages in chronological order; newest selects the most recent window."""
        ...

    # --- run steps (observability; append-only, not fenced) ---
    async def add_step(self, step: RunStep) -> None: ...

    async def update_step(self, step: RunStep) -> None:
        """Update ended_at/status/usage/cost/data of an existing (run_id, seq)."""
        ...

    async def list_steps(self, run_id: str) -> list[RunStep]: ...
    async def list_llm_steps(self, run_ids: list[str]) -> list[RunStep]: ...

    async def close(self) -> None: ...


# --------------------------------------------------------------------------
# Phase 2 domain stores. Each is implemented as a mixin on SQLiteCore
# (store/sqlite_<domain>.py) and later on the Postgres store.
# --------------------------------------------------------------------------


class ScheduleStore(Protocol):
    async def create_schedule(self, schedule: Schedule) -> None: ...
    async def get_schedule(self, schedule_id: str) -> Schedule | None: ...
    async def list_schedules(self, include_disabled: bool = False) -> list[Schedule]: ...
    async def update_schedule(self, schedule: Schedule) -> None: ...
    async def delete_schedule(self, schedule_id: str) -> bool: ...

    async def next_due_at(self) -> datetime | None:
        """Earliest next_run_at among enabled schedules (None if none)."""
        ...

    async def due_schedules(self, now: datetime, limit: int = 50) -> list[Schedule]:
        """Enabled schedules with next_run_at <= now, oldest first."""
        ...

    async def fire_schedule(
        self,
        schedule: Schedule,
        expected_next_run_at: datetime,
        next_run_at: datetime | None,
        event: Event,
        thread: ThreadSpec,
    ) -> bool:
        """Atomically emit the schedule's event and advance it.

        In one transaction: only if the stored next_run_at still equals
        expected_next_run_at (another worker hasn't fired it), put the event
        exactly like EventQueue.put (idempotent on its key, routes the
        thread), set last_run_at = expected_next_run_at and next_run_at; if
        next_run_at is None, set enabled = False. Returns True if this call
        fired it. Wakes waiting readers.
        """
        ...


class ApprovalStore(Protocol):
    async def create_approval(self, approval: Approval) -> None: ...
    async def get_approval(self, approval_id: str) -> Approval | None: ...
    async def list_approvals(
        self,
        status: ApprovalStatus | None = None,
        limit: int = 100,
        thread_key: str | None = None,
    ) -> list[Approval]: ...

    async def transition_approval(
        self,
        approval_id: str,
        expected: ApprovalStatus,
        new: ApprovalStatus,
        *,
        decided_by: str | None = None,
        result: dict | None = None,
    ) -> bool:
        """Compare-and-set the status. Sets decided_by/decided_at when given a
        decider, and result when given. Returns False if the status wasn't
        `expected` (e.g. already decided)."""
        ...


class QuestionStore(Protocol):
    """Questions the agent asked people (`ask_user`); see docs/rebuild/ask-user.md."""

    async def create_question(self, question: Question) -> None: ...
    async def get_question(self, question_id: str) -> Question | None: ...
    async def list_questions(
        self,
        status: QuestionStatus | None = None,
        limit: int = 100,
        thread_key: str | None = None,
        run_ids: list[str] | None = None,
    ) -> list[Question]:
        """Newest first."""
        ...

    async def transition_question(
        self,
        question_id: str,
        expected: QuestionStatus,
        new: QuestionStatus,
        *,
        answer: dict | None = None,
        answered_by: str | None = None,
    ) -> bool:
        """Compare-and-set the status. With `answer`, also sets answer,
        answered_by and answered_at. Returns False if the status wasn't
        `expected` (e.g. someone else answered first)."""
        ...


class AuditStore(Protocol):
    async def add_audit(self, entry: AuditEntry) -> None: ...
    async def list_audit(
        self, run_id: str | None = None, limit: int = 200
    ) -> list[AuditEntry]:
        """Newest first."""
        ...


class MemoryStore(Protocol):
    async def list_topics(self) -> list[MemoryTopic]:
        """All topics, by name (content included)."""
        ...

    async def get_topic(self, name: str) -> MemoryTopic | None: ...

    async def put_topic(self, topic: MemoryTopic, expected_version: int | None) -> MemoryTopic | None:
        """Create (expected_version None: must not exist) or replace
        (expected_version must equal the stored version). Stores
        version = expected_version + 1 (or 1). Returns the stored topic, or
        None on a version conflict."""
        ...

    async def delete_topic(self, name: str) -> bool: ...

    async def search_topics(
        self, *, prefix: str | None = None, kind: str | None = None,
        kindless: bool = False, links: list[str] | None = None, text: str | None = None,
        order: str = "name", limit: int = 50, offset: int = 0,
    ) -> list[MemoryTopic]:
        """Topics matching every filter given: name starts with `prefix`; `kind`
        equals; `kindless` (no kind); has any of `links`; `text` in name,
        description or content (case-insensitive). `order` is "name" or
        "recent" (newest update first)."""
        ...

    async def count_topics(self) -> int: ...


class SettingsStore(Protocol):
    async def get_settings(self, section: str) -> SettingsVersion | None:
        """Latest version of a section."""
        ...

    async def put_settings(
        self, section: str, value: dict, *, updated_by: str | None,
        expected_version: int | None, schema_version: int = 1,
    ) -> SettingsVersion | None:
        """Append a new version (expected_version None: section must not
        exist yet; otherwise must equal the latest). Returns the new version,
        or None on conflict. History is never overwritten."""
        ...

    async def settings_history(self, section: str, limit: int = 50) -> list[SettingsVersion]:
        """Newest first."""
        ...


class ConnectionStore(Protocol):
    async def put_connection(self, connection: Connection) -> None:
        """Insert or replace by id."""
        ...

    async def get_connection(self, connection_id: str) -> Connection | None: ...

    async def find_connection(self, connector: str, owner: str) -> Connection | None:
        """The active connection for (connector, owner), if any."""
        ...

    async def list_connections(self, owner: str | None = None) -> list[Connection]: ...

    async def delete_connection(self, connection_id: str) -> bool:
        """Remove a connection record; False when it did not exist."""
        ...


class SecretStore(Protocol):
    """Opaque secret values by key (connections point at them via secret_ref).

    The store keeps whatever string it is given; callers encrypt first
    (gateway/secret_box.py) so the database never holds plaintext tokens.
    """

    async def put_secret(self, key: str, value: str) -> None: ...

    async def get_secret(self, key: str) -> str | None: ...

    async def delete_secret(self, key: str) -> bool: ...
