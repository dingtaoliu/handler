"""Mailbox tables on the instance's own store (SQLite or Postgres).

The tables live next to the core tables of the instance (same SQLite file,
or the instance's Postgres schema), so two instances never see each other's
mailboxes. They are created on first use (`CREATE TABLE IF NOT EXISTS`), so
an instance without the integration has none of them.

Timestamps are ISO-8601 UTC strings on both backends, so ordering and range
filters compare as text. JSON columns are TEXT.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

from ...types import new_id, utcnow
from .config import Mailbox, mailbox_from_row
from .identity import REVISION_MARK

POLL_KIND = "mailbox.poll"  # the host timer kind (one row per enabled mailbox)

# Columns added to mail tables after they shipped: (table, column, declaration).
ADDED_COLUMNS = [("mail_accounts", "error_notified_at", "TEXT"),
                 ("mail_folders", "checked_at", "TEXT"),
                 ("mail_folders", "last_error", "TEXT"),
                 ("mail_folders", "last_error_at", "TEXT"),
                 ("mail_messages", "origin", "TEXT"),
                 ("mail_messages", "logical_id", "TEXT"),
                 ("mail_messages", "content_sha256", "TEXT"),
                 ("mail_messages", "disposition", "TEXT"),
                 ("mail_messages", "original_id", "TEXT"),
                 ("mail_messages", "revision_of", "TEXT")]
# Indexes on added columns (created after the columns exist).
ADDED_INDEXES = """
CREATE INDEX IF NOT EXISTS mail_messages_logical ON mail_messages (logical_id);
CREATE INDEX IF NOT EXISTS mail_messages_content ON mail_messages (content_sha256);
"""
PG_ADDED = "\n".join(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {column} {declaration};"
                     for table, column, declaration in ADDED_COLUMNS) + ADDED_INDEXES

SCHEMA = """
CREATE TABLE IF NOT EXISTS mail_accounts (
    id TEXT PRIMARY KEY,
    config TEXT NOT NULL,
    secret_ref TEXT,
    status TEXT NOT NULL DEFAULT 'active',
    last_sync_at TEXT,
    last_error TEXT,
    last_error_at TEXT,
    error_notified_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS mail_replays (
    id TEXT PRIMARY KEY, account_id TEXT NOT NULL, actor TEXT NOT NULL,
    mode TEXT NOT NULL, since_date TEXT NOT NULL, until_date TEXT NOT NULL,
    skill TEXT NOT NULL, version TEXT NOT NULL, settings_version INTEGER,
    sources TEXT NOT NULL, cursor INTEGER NOT NULL DEFAULT 0,
    cancelled INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS mail_replays_account ON mail_replays (account_id);
CREATE TABLE IF NOT EXISTS mail_replay_results (
    job_id TEXT NOT NULL REFERENCES mail_replays(id) ON DELETE CASCADE,
    position INTEGER NOT NULL, source_id TEXT NOT NULL, event_key TEXT NOT NULL,
    outcome TEXT NOT NULL, PRIMARY KEY (job_id, position)
);
CREATE TABLE IF NOT EXISTS mail_folders (
    account_id TEXT NOT NULL,
    folder TEXT NOT NULL,
    uidvalidity BIGINT,
    last_uid BIGINT NOT NULL DEFAULT 0,
    backfill_until_uid BIGINT NOT NULL DEFAULT 0,
    backfill_since TEXT,
    wake_after TEXT,
    synced_at TEXT,
    checked_at TEXT,
    last_error TEXT,
    last_error_at TEXT,
    PRIMARY KEY (account_id, folder)
);
CREATE TABLE IF NOT EXISTS mail_conversations (
    account_id TEXT NOT NULL,
    id TEXT NOT NULL,
    subject TEXT,
    norm_subject TEXT,
    participants TEXT,
    message_count INTEGER NOT NULL DEFAULT 0,
    last_message_at TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY (account_id, id)
);
CREATE INDEX IF NOT EXISTS mail_conversations_subject
    ON mail_conversations (account_id, norm_subject);
CREATE TABLE IF NOT EXISTS mail_messages (
    id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL,
    conversation_id TEXT NOT NULL,
    folder TEXT,
    uidvalidity BIGINT,
    uid BIGINT,
    message_id TEXT NOT NULL,
    subject TEXT,
    from_addr TEXT,
    from_name TEXT,
    to_addrs TEXT,
    cc_addrs TEXT,
    reply_to TEXT,
    in_reply_to TEXT,
    refs TEXT,
    date TEXT,
    direction TEXT NOT NULL,
    origin TEXT,
    body_text TEXT,
    body_truncated INTEGER NOT NULL DEFAULT 0,
    attachments TEXT,
    size BIGINT,
    saved_dir TEXT,
    woke INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    UNIQUE (account_id, message_id)
);
CREATE INDEX IF NOT EXISTS mail_messages_conversation
    ON mail_messages (account_id, conversation_id, date);
CREATE INDEX IF NOT EXISTS mail_messages_date ON mail_messages (account_id, date);
CREATE TABLE IF NOT EXISTS mail_refs (
    account_id TEXT NOT NULL,
    ref_id TEXT NOT NULL,
    conversation_id TEXT NOT NULL,
    PRIMARY KEY (account_id, ref_id)
);
CREATE TABLE IF NOT EXISTS mail_drafts (
    id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL,
    conversation_id TEXT,
    fields TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'draft',
    thread_key TEXT,
    created_by TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
-- One processing claim per logical message and direction in this tenant (see
-- identity.py). The winner emits the event; other copies are stored as
-- duplicates. A claim left 'claimed' by an interrupted ingest is taken over.
CREATE TABLE IF NOT EXISTS mail_claims (
    logical_id TEXT NOT NULL,
    direction TEXT NOT NULL,
    account_id TEXT NOT NULL,
    row_id TEXT NOT NULL,
    status TEXT NOT NULL,
    token TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 1,
    claimed_at TEXT NOT NULL,
    done_at TEXT,
    PRIMARY KEY (logical_id, direction)
);
CREATE TABLE IF NOT EXISTS mail_body_reads (
    thread_key TEXT NOT NULL,
    run_id TEXT NOT NULL,
    message_id TEXT NOT NULL,
    body_sha256 TEXT NOT NULL,
    start_char INTEGER NOT NULL,
    end_char INTEGER NOT NULL,
    PRIMARY KEY (thread_key, run_id, message_id, body_sha256, start_char, end_char)
);
CREATE TABLE IF NOT EXISTS mail_body_summaries (
    thread_key TEXT NOT NULL,
    message_id TEXT NOT NULL,
    body_sha256 TEXT NOT NULL,
    summary TEXT NOT NULL,
    source_run_id TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (thread_key, message_id)
);
CREATE TABLE IF NOT EXISTS mail_full_read_receipts (
    thread_key TEXT NOT NULL,
    run_id TEXT NOT NULL,
    message_id TEXT NOT NULL,
    body_sha256 TEXT NOT NULL,
    receipt TEXT NOT NULL,
    PRIMARY KEY (thread_key, run_id, message_id, body_sha256)
);
"""

MESSAGE_COLUMNS = (
    "id", "account_id", "conversation_id", "folder", "uidvalidity", "uid", "message_id",
    "subject", "from_addr", "from_name", "to_addrs", "cc_addrs", "reply_to", "in_reply_to",
    "refs", "date", "direction", "origin", "body_text", "body_truncated", "attachments", "size",
    "saved_dir", "woke", "created_at", "logical_id", "content_sha256", "disposition",
    "original_id", "revision_of")
JSON_COLUMNS = {"to_addrs", "cc_addrs", "reply_to", "in_reply_to", "refs", "attachments",
                "participants", "fields"}
SUMMARY_COLUMNS = tuple(c for c in MESSAGE_COLUMNS if c != "body_text")


def _now() -> str:
    return utcnow().isoformat()


def _decode(row: dict[str, Any]) -> dict[str, Any]:
    out = dict(row)
    for key in JSON_COLUMNS & out.keys():
        if isinstance(out[key], str):
            try:
                out[key] = json.loads(out[key])
            except ValueError:
                pass
    if "body_truncated" in out:
        out["body_truncated"] = bool(out["body_truncated"])
    if "woke" in out:
        out["woke"] = bool(out["woke"])
    return out


def _encode(values: dict[str, Any]) -> dict[str, Any]:
    return {k: (json.dumps(v, ensure_ascii=False) if k in JSON_COLUMNS and v is not None
                and not isinstance(v, str) else v) for k, v in values.items()}


def _like(text: str) -> str:
    escaped = text.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


class MailStore:
    """Async access to the mail_* tables through the instance store's connection."""

    def __init__(self, store: Any) -> None:
        self._store = store
        if hasattr(store, "_call"):
            self._kind = "sqlite"
        elif hasattr(store, "_conn"):
            self._kind = "postgres"
        else:
            raise TypeError("MailStore needs a SQLiteStore or PostgresStore")
        self._ready = False
        self._lock = asyncio.Lock()

    # ── plumbing ───────────────────────────────────────────────────────────

    async def _ensure(self) -> None:
        if self._ready:
            return
        async with self._lock:
            if self._ready:
                return
            if self._kind == "sqlite":
                await self._store._call(_sqlite_schema)
            else:
                await self._store._apply_schema("mailbox", [SCHEMA, PG_ADDED])
            self._ready = True

    async def _query(self, query: str, params: tuple = ()) -> list[dict[str, Any]]:
        await self._ensure()
        if self._kind == "sqlite":
            def run(db):
                cursor = db.execute(query, params)
                return [dict(row) for row in cursor.fetchall()] if cursor.description else []
            return await self._store._call(run)
        async with self._store._conn() as conn:
            cursor = await conn.execute(query.replace("?", "%s"), params)
            return list(await cursor.fetchall()) if cursor.description else []

    async def _execute(self, query: str, params: tuple = ()) -> int:
        await self._ensure()
        if self._kind == "sqlite":
            return await self._store._call(lambda db: db.execute(query, params).rowcount)
        async with self._store._conn() as conn:
            cursor = await conn.execute(query.replace("?", "%s"), params)
            return cursor.rowcount

    async def _script(self, statements: list[tuple[str, tuple]], *,
                      require_first_write: bool = False) -> bool:
        """Several writes in one transaction."""
        await self._ensure()
        if self._kind == "sqlite":
            def run(db):
                db.execute("BEGIN IMMEDIATE")
                try:
                    for index, (query, params) in enumerate(statements):
                        cursor = db.execute(query, params)
                        if index == 0 and require_first_write and not cursor.rowcount:
                            db.commit()
                            return False
                    db.commit()
                except BaseException:
                    db.rollback()
                    raise
                return True
            return await self._store._call(run)
        async with self._store._conn() as conn:
            async with conn.transaction():
                for index, (query, params) in enumerate(statements):
                    cursor = await conn.execute(query.replace("?", "%s"), params)
                    if index == 0 and require_first_write and not cursor.rowcount:
                        return False
        return True

    async def record_body_read(self, thread_key: str, run_id: str, message_id: str,
                               digest: str, start: int, end: int) -> None:
        await self._execute(
            "INSERT INTO mail_body_reads VALUES (?,?,?,?,?,?) ON CONFLICT DO NOTHING",
            (thread_key, run_id, message_id, digest, start, end))

    async def body_read_in_full(self, thread_key: str, run_id: str, message_id: str,
                                digest: str, length: int) -> bool:
        rows = await self._query(
            "SELECT start_char,end_char FROM mail_body_reads WHERE thread_key=? AND "
            "run_id=? AND message_id=? AND body_sha256=? ORDER BY start_char,end_char",
            (thread_key, run_id, message_id, digest))
        covered = 0
        for row in rows:
            if row["start_char"] > covered:
                return False
            covered = max(covered, row["end_char"])
        return bool(rows) and covered >= length

    async def save_body_summary(self, thread_key: str, message_id: str, digest: str,
                                summary: str, run_id: str) -> None:
        await self._execute(
            "INSERT INTO mail_body_summaries VALUES (?,?,?,?,?,?) ON CONFLICT "
            "(thread_key,message_id) DO UPDATE SET body_sha256=excluded.body_sha256, "
            "summary=excluded.summary,source_run_id=excluded.source_run_id, "
            "updated_at=excluded.updated_at",
            (thread_key, message_id, digest, summary, run_id, _now()))

    async def full_read_receipt(self, thread_key: str, run_id: str, message_id: str,
                                digest: str, *, create: bool = False) -> str | None:
        if create:
            await self._execute(
                "INSERT INTO mail_full_read_receipts VALUES (?,?,?,?,?) "
                "ON CONFLICT DO NOTHING",
                (thread_key, run_id, message_id, digest, new_id("mailread")))
        rows = await self._query(
            "SELECT receipt FROM mail_full_read_receipts WHERE thread_key=? AND "
            "run_id=? AND message_id=? AND body_sha256=?",
            (thread_key, run_id, message_id, digest))
        return rows[0]["receipt"] if rows else None

    async def get_body_summary(self, thread_key: str, message_id: str,
                               digest: str) -> dict[str, Any] | None:
        rows = await self._query(
            "SELECT summary,source_run_id FROM mail_body_summaries WHERE thread_key=? "
            "AND message_id=? AND body_sha256=?", (thread_key, message_id, digest))
        return rows[0] if rows else None

    # ── accounts ───────────────────────────────────────────────────────────

    def _poll_due(self, mailbox: Mailbox) -> list[tuple[str, tuple]]:
        """The mailbox's `mailbox.poll` row, in the same transaction as the account:
        an enabled mailbox keeps its due time (a new one is due now), a disabled one
        has none. `MailboxPoller.poll_soon` moves it to now."""
        writer = getattr(self._store, "due_statements", None)
        if writer is None:
            return []
        due = utcnow() if mailbox.enabled else None
        return writer(POLL_KIND, mailbox.id, due, keep_existing=True)

    def _due_written(self) -> None:
        written = getattr(self._store, "_due_written", None)
        if written is not None:
            written()

    async def put_mailbox(self, mailbox: Mailbox) -> None:
        mailbox.updated_at = _now()
        await self._script([(
            "INSERT INTO mail_accounts (id, config, secret_ref, status, last_sync_at, "
            "last_error, last_error_at, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT (id) DO UPDATE SET config=excluded.config, "
            "secret_ref=excluded.secret_ref, status=excluded.status, "
            "last_sync_at=excluded.last_sync_at, last_error=excluded.last_error, "
            "last_error_at=excluded.last_error_at, updated_at=excluded.updated_at",
            (mailbox.id, json.dumps(mailbox.config(), ensure_ascii=False), mailbox.secret_ref,
             mailbox.status, mailbox.last_sync_at, mailbox.last_error, mailbox.last_error_at,
             mailbox.created_at, mailbox.updated_at))] + self._poll_due(mailbox))
        self._due_written()

    async def get_mailbox(self, mailbox_id: str) -> Mailbox | None:
        rows = await self._query("SELECT * FROM mail_accounts WHERE id = ?", (mailbox_id,))
        return mailbox_from_row(rows[0], json.loads(rows[0]["config"])) if rows else None

    async def list_mailboxes(self) -> list[Mailbox]:
        rows = await self._query("SELECT * FROM mail_accounts ORDER BY created_at, id")
        return [mailbox_from_row(row, json.loads(row["config"])) for row in rows]

    async def record_sync(self, mailbox_id: str, *, status: str, error: str | None,
                          synced: bool) -> None:
        now = _now()
        if error:
            await self._execute(
                "UPDATE mail_accounts SET status=?, last_error=?, last_error_at=? WHERE id=?",
                (status, error[:1000], now, mailbox_id))
        else:
            await self._execute(
                "UPDATE mail_accounts SET status=?, last_error=NULL, error_notified_at=NULL, "
                "last_sync_at=CASE WHEN ? THEN ? ELSE last_sync_at END WHERE id=?",
                (status, 1 if synced else 0, now, mailbox_id) if self._kind == "sqlite"
                else (status, synced, now, mailbox_id))

    async def claim_error_notice(self, mailbox_id: str) -> bool:
        """Mark this error episode as notified; False if it already was (one notice
        per episode, across restarts). A successful sync clears the mark."""
        return bool(await self._execute(
            "UPDATE mail_accounts SET error_notified_at=? "
            "WHERE id=? AND error_notified_at IS NULL", (_now(), mailbox_id)))

    async def delete_mailbox(self, mailbox_id: str) -> None:
        await self._script([(f"DELETE FROM {table} WHERE message_id IN "
                             "(SELECT id FROM mail_messages WHERE account_id=?)", (mailbox_id,))
                            for table in ("mail_body_reads", "mail_body_summaries",
                                          "mail_full_read_receipts")]
                           + [(f"DELETE FROM {table} WHERE account_id = ?", (mailbox_id,))
                            for table in ("mail_replays", "mail_messages", "mail_refs", "mail_conversations",
                                          "mail_folders", "mail_drafts", "mail_claims")]
                           + [("DELETE FROM mail_accounts WHERE id = ?", (mailbox_id,))]
                           + (self._store.due_statements(POLL_KIND, mailbox_id, None)
                              if hasattr(self._store, "due_statements") else []))
        self._due_written()

    # ── folder sync state ──────────────────────────────────────────────────

    async def get_folder(self, mailbox_id: str, folder: str) -> dict[str, Any] | None:
        rows = await self._query(
            "SELECT * FROM mail_folders WHERE account_id = ? AND folder = ?",
            (mailbox_id, folder))
        return rows[0] if rows else None

    async def list_folders(self, mailbox_id: str) -> list[dict[str, Any]]:
        return await self._query(
            "SELECT * FROM mail_folders WHERE account_id = ? ORDER BY folder", (mailbox_id,))

    async def put_folder(self, mailbox_id: str, folder: str, *, uidvalidity: int,
                         last_uid: int, backfill_until_uid: int, backfill_since: str | None,
                         wake_after: str | None) -> None:
        await self._execute(
            "INSERT INTO mail_folders (account_id, folder, uidvalidity, last_uid, "
            "backfill_until_uid, backfill_since, wake_after, synced_at) "
            "VALUES (?,?,?,?,?,?,?,?) ON CONFLICT (account_id, folder) DO UPDATE SET "
            "uidvalidity=excluded.uidvalidity, last_uid=excluded.last_uid, "
            "backfill_until_uid=excluded.backfill_until_uid, "
            "backfill_since=excluded.backfill_since, wake_after=excluded.wake_after, "
            "synced_at=excluded.synced_at",
            (mailbox_id, folder, uidvalidity, last_uid, backfill_until_uid, backfill_since,
             wake_after, _now()))

    async def advance_folder(self, mailbox_id: str, folder: str, last_uid: int) -> None:
        await self._execute(
            "UPDATE mail_folders SET last_uid = ?, synced_at = ? "
            "WHERE account_id = ? AND folder = ? AND last_uid < ?",
            (last_uid, _now(), mailbox_id, folder, last_uid))

    async def folder_checked(self, mailbox_id: str, folder: str) -> None:
        """One successful sync of the folder (whether or not it found mail)."""
        await self._execute(
            "UPDATE mail_folders SET checked_at = ? WHERE account_id = ? AND folder = ?",
            (_now(), mailbox_id, folder))

    async def folder_failed(self, mailbox_id: str, folder: str, error: str) -> None:
        """A folder that could not be synced (the row is created if it never was)."""
        now = _now()
        await self._execute(
            "INSERT INTO mail_folders (account_id, folder, last_error, last_error_at) "
            "VALUES (?,?,?,?) ON CONFLICT (account_id, folder) DO UPDATE SET "
            "last_error = excluded.last_error, last_error_at = excluded.last_error_at",
            (mailbox_id, folder, error[:500], now))

    # ── conversations ──────────────────────────────────────────────────────

    async def conversation_for_refs(self, mailbox_id: str, ids: list[str]) -> str | None:
        """The conversation of the first id (in order) already known, if any."""
        if not ids:
            return None
        marks = ",".join("?" for _ in ids)
        rows = await self._query(
            f"SELECT ref_id, conversation_id FROM mail_refs WHERE account_id = ? "
            f"AND ref_id IN ({marks})", (mailbox_id, *ids))
        found = {row["ref_id"]: row["conversation_id"] for row in rows}
        return next((found[i] for i in ids if i in found), None)

    async def conversations_by_subject(self, mailbox_id: str, norm_subject: str,
                                       since: str) -> list[dict[str, Any]]:
        rows = await self._query(
            "SELECT * FROM mail_conversations WHERE account_id = ? AND norm_subject = ? "
            "AND last_message_at >= ? ORDER BY last_message_at DESC LIMIT 20",
            (mailbox_id, norm_subject, since))
        return [_decode(r) for r in rows]

    async def get_conversation(self, mailbox_id: str, conversation_id: str) -> dict | None:
        rows = await self._query(
            "SELECT * FROM mail_conversations WHERE account_id = ? AND id = ?",
            (mailbox_id, conversation_id))
        return _decode(rows[0]) if rows else None

    async def list_conversations(self, mailbox_ids: list[str], *,
                                 search: str = "") -> list[dict[str, Any]]:
        if not mailbox_ids:
            return []
        placeholders = ",".join("?" for _ in mailbox_ids)
        search_params: list[str] = []
        match = "1"
        if search:
            like = "LIKE ? ESCAPE '\\'"
            match = (
                f"(lower(c.subject) {like} OR lower(c.participants) {like} OR EXISTS ("
                "SELECT 1 FROM mail_messages s WHERE s.account_id = c.account_id "
                "AND s.conversation_id = c.id "
                f"AND (lower(s.subject) {like} OR lower(s.from_name) {like} "
                f"OR lower(s.to_addrs) {like} OR lower(s.cc_addrs) {like})))"
            )
            search_params = [_like(search)] * 6
        rows = await self._query(
            "SELECT c.account_id, c.id, c.subject, c.participants, c.message_count, "
            f"c.last_message_at, {match} AS matches_search "
            f"FROM mail_conversations c WHERE c.account_id IN ({placeholders}) "
            "ORDER BY c.last_message_at DESC, c.account_id, c.id",
            (*search_params, *mailbox_ids))
        return [_decode(row) for row in rows]

    async def conversation_snippets(self, threads: list[tuple[str, str]]) -> dict:
        if not threads:
            return {}
        values = ",".join("(?,?)" for _ in threads)
        rows = await self._query(
            f"WITH selected(account_id, conversation_id) AS (VALUES {values}) "
            "SELECT s.account_id, s.conversation_id, "
            "(SELECT substr(m.body_text, 1, 2000) FROM mail_messages m "
            "WHERE m.account_id = s.account_id AND m.conversation_id = s.conversation_id "
            "ORDER BY m.date DESC, m.id DESC LIMIT 1) AS snippet FROM selected s",
            tuple(value for thread in threads for value in thread))
        return {(row["account_id"], row["conversation_id"]): row["snippet"] for row in rows}

    async def conversation_links(self, mailbox_ids: list[str]) -> list[dict[str, Any]]:
        if len(mailbox_ids) < 2:
            return []
        marks = ",".join("?" for _ in mailbox_ids)
        return await self._query(
            "SELECT DISTINCT a.account_id AS a_account, a.conversation_id AS a_id, "
            "b.account_id AS b_account, b.conversation_id AS b_id "
            "FROM mail_refs a JOIN mail_refs b ON b.ref_id = a.ref_id "
            "AND a.account_id < b.account_id "
            f"WHERE a.account_id IN ({marks}) AND b.account_id IN ({marks})",
            (*mailbox_ids, *mailbox_ids))

    async def grouped_message_counts(self, groups: list[list[tuple[str, str]]]) -> dict[int, int]:
        members = [(index, account, thread) for index, group in enumerate(groups)
                   if len(group) > 1 for account, thread in group]
        if not members:
            return {}
        values = ",".join("(CAST(? AS INTEGER),?,?)" for _ in members)
        rows = await self._query(
            f"WITH selected(group_number, account_id, conversation_id) AS (VALUES {values}) "
            "SELECT s.group_number, COUNT(DISTINCT m.message_id) AS total FROM selected s "
            "JOIN mail_messages m ON m.account_id = s.account_id "
            "AND m.conversation_id = s.conversation_id GROUP BY s.group_number",
            tuple(value for row in members for value in row))
        return {row["group_number"]: row["total"] for row in rows}

    async def page_conversation_messages(self, members: list[tuple[str, str]],
                                         *, limit: int, offset: int) -> list[dict[str, Any]]:
        values = ",".join("(?,?)" for _ in members)
        rows = await self._query(
            "WITH ranked AS (SELECT m.*, ROW_NUMBER() OVER (PARTITION BY message_id "
            "ORDER BY CASE WHEN COALESCE(body_text, '') = '' THEN 1 ELSE 0 END, "
            "body_truncated, CASE WHEN uid IS NULL THEN 1 ELSE 0 END, account_id, id) AS rank "
            f"FROM mail_messages m WHERE (account_id, conversation_id) IN (VALUES {values})) "
            "SELECT * FROM ranked WHERE rank = 1 ORDER BY date DESC, id DESC LIMIT ? OFFSET ?",
            (*[value for member in members for value in member], limit, offset))
        return [_decode(row) for row in rows]

    # ── messages ───────────────────────────────────────────────────────────

    async def archive_page(self, mailbox_id: str, after: str, limit: int) -> list[dict[str, Any]]:
        rows = await self._query(
            "SELECT * FROM mail_messages WHERE account_id = ? AND id > ? "
            "ORDER BY id LIMIT ?", (mailbox_id, after, limit))
        return [_decode(row) for row in rows]

    async def find_message(self, mailbox_id: str, message_id: str) -> dict[str, Any] | None:
        rows = await self._query(
            f"SELECT {', '.join(SUMMARY_COLUMNS)} FROM mail_messages "
            "WHERE account_id = ? AND message_id = ?", (mailbox_id, message_id))
        return _decode(rows[0]) if rows else None

    async def relocate_message(self, row_id: str, folder: str, uidvalidity: int,
                               uid: int) -> None:
        await self._execute(
            "UPDATE mail_messages SET folder = ?, uidvalidity = ?, uid = ? WHERE id = ?",
            (folder, uidvalidity, uid, row_id))

    async def add_message(self, row: dict[str, Any], *, conversation: dict[str, Any],
                          refs: list[str]) -> bool:
        """Insert the message, its refs and the conversation summary atomically."""
        values = _encode({**row, "created_at": row.get("created_at") or _now()})
        values["body_truncated"] = 1 if values.get("body_truncated") else 0
        values["woke"] = 1 if values.get("woke") else 0
        columns = [c for c in MESSAGE_COLUMNS if c in values]
        statements: list[tuple[str, tuple]] = [(
            f"INSERT INTO mail_messages ({', '.join(columns)}) VALUES "
            f"({', '.join('?' for _ in columns)}) ON CONFLICT (account_id, message_id) "
            "DO NOTHING", tuple(values[c] for c in columns))]
        for ref in dict.fromkeys(refs):
            statements.append((
                "INSERT INTO mail_refs (account_id, ref_id, conversation_id) VALUES (?,?,?) "
                "ON CONFLICT (account_id, ref_id) DO NOTHING",
                (row["account_id"], ref, row["conversation_id"])))
        conv = _encode(conversation)
        statements.append((
            "INSERT INTO mail_conversations (account_id, id, subject, norm_subject, "
            "participants, message_count, last_message_at, created_at) "
            "VALUES (?,?,?,?,?,1,?,?) ON CONFLICT (account_id, id) DO UPDATE SET "
            "participants = excluded.participants, "
            "message_count = mail_conversations.message_count + 1, "
            "last_message_at = CASE WHEN excluded.last_message_at > "
            "COALESCE(mail_conversations.last_message_at, '') "
            "THEN excluded.last_message_at ELSE mail_conversations.last_message_at END",
            (row["account_id"], row["conversation_id"], conv.get("subject"),
             conv.get("norm_subject"), conv.get("participants"), conv.get("last_message_at"),
             _now())))
        return await self._script(statements, require_first_write=True)

    # ── logical identity and processing claims (identity.py) ───────────────

    async def logical_exists(self, logical_id: str) -> bool:
        return bool(await self._query(
            "SELECT 1 FROM mail_messages WHERE logical_id = ? LIMIT 1", (logical_id,)))

    async def logical_by_content(self, content: str, *,
                                 exclude_account: str) -> dict[str, Any] | None:
        """The earliest copy in another account with exactly this content."""
        rows = await self._query(
            "SELECT logical_id, message_id, account_id FROM mail_messages "
            "WHERE content_sha256 = ? AND account_id <> ? AND logical_id IS NOT NULL "
            "ORDER BY created_at, id LIMIT 1", (content, exclude_account))
        return rows[0] if rows else None

    async def logical_ids_for_message(self, message_id: str) -> list[str]:
        """Logical ids already stored under this Message-ID, newest first."""
        prefix = message_id + REVISION_MARK
        rows = await self._query(
            "SELECT logical_id, MAX(created_at) AS latest FROM mail_messages "
            "WHERE (message_id = ? OR substr(message_id, 1, ?) = ?) "
            "AND logical_id IS NOT NULL GROUP BY logical_id ORDER BY latest DESC",
            (message_id, len(prefix), prefix))
        return [row["logical_id"] for row in rows]

    async def get_claim(self, logical_id: str, direction: str) -> dict[str, Any] | None:
        rows = await self._query(
            "SELECT * FROM mail_claims WHERE logical_id = ? AND direction = ?",
            (logical_id, direction))
        return rows[0] if rows else None

    async def claim(self, logical_id: str, direction: str, *, account_id: str, row_id: str,
                    now: str, stale_before: str) -> dict[str, Any] | None:
        """Claim the processing of one logical message. Returns the claim (with
        `token` and `previous_row_id` when taken over) or None if another copy
        holds it (fresh, or already done).

        Atomic on both backends: an insert that only one copy wins, or a
        compare-and-swap on the token of a claim that is still 'claimed' and
        either ours (this very row, retried) or older than the lease."""
        token = new_id("mclaim")
        if await self._execute(
                "INSERT INTO mail_claims (logical_id, direction, account_id, row_id, status, "
                "token, claimed_at) VALUES (?,?,?,?,'claimed',?,?) "
                "ON CONFLICT (logical_id, direction) DO NOTHING",
                (logical_id, direction, account_id, row_id, token, now)):
            return {"token": token, "previous_row_id": None}
        current = await self.get_claim(logical_id, direction)
        if current is None or current["status"] != "claimed" or not (
                current["row_id"] == row_id or current["claimed_at"] < stale_before):
            return None
        if not await self._execute(
                "UPDATE mail_claims SET account_id = ?, row_id = ?, token = ?, claimed_at = ?, "
                "attempts = attempts + 1 WHERE logical_id = ? AND direction = ? "
                "AND token = ? AND status = 'claimed'",
                (account_id, row_id, token, now, logical_id, direction, current["token"])):
            return None
        previous = current["row_id"] if current["row_id"] != row_id else None
        if previous:
            await self._execute(
                "UPDATE mail_messages SET disposition = 'duplicate', original_id = ?, "
                "woke = 0 WHERE id = ?", (row_id, previous))
        return {"token": token, "previous_row_id": previous}

    async def set_disposition(self, row_id: str, disposition: str,
                              original_id: str | None) -> None:
        await self._execute(
            "UPDATE mail_messages SET disposition = ?, original_id = ? WHERE id = ?",
            (disposition, original_id, row_id))

    async def finish_claim(self, logical_id: str, direction: str, token: str) -> None:
        await self._execute(
            "UPDATE mail_claims SET status = 'done', done_at = ? WHERE logical_id = ? "
            "AND direction = ? AND token = ?", (_now(), logical_id, direction, token))

    async def release_claim(self, logical_id: str, direction: str, token: str) -> None:
        """Give a claim up (the copy will not be processed), so another copy may."""
        await self._execute(
            "DELETE FROM mail_claims WHERE logical_id = ? AND direction = ? AND token = ?",
            (logical_id, direction, token))

    async def set_saved_dir(self, row_id: str, saved_dir: str) -> None:
        await self._execute("UPDATE mail_messages SET saved_dir = ? WHERE id = ?",
                            (saved_dir, row_id))

    async def message_by_saved_dir(self, mailbox_id: str,
                                   saved_dir: str) -> dict[str, Any] | None:
        """The message whose files were saved under *saved_dir* at ingest."""
        rows = await self._query(
            "SELECT * FROM mail_messages WHERE account_id = ? AND saved_dir = ? LIMIT 1",
            (mailbox_id, saved_dir))
        return _decode(rows[0]) if rows else None

    async def get_message(self, row_id: str) -> dict[str, Any] | None:
        rows = await self._query("SELECT * FROM mail_messages WHERE id = ?", (row_id,))
        return _decode(rows[0]) if rows else None

    async def conversation_messages(self, mailbox_id: str, conversation_id: str,
                                    limit: int = 50) -> list[dict[str, Any]]:
        rows = await self._query(
            f"SELECT {', '.join(SUMMARY_COLUMNS)} FROM mail_messages "
            "WHERE account_id = ? AND conversation_id = ? ORDER BY date DESC, id LIMIT ?",
            (mailbox_id, conversation_id, limit))
        return [_decode(r) for r in reversed(rows)]

    async def search(self, mailbox_ids: list[str], *, folder: str | None = None,
                     sender: str | None = None, recipient: str | None = None,
                     subject: str | None = None, text: str | None = None,
                     since: str | None = None, until: str | None = None,
                     direction: str | None = None, conversation_id: str | None = None,
                     limit: int = 20, offset: int = 0) -> list[dict[str, Any]]:
        if not mailbox_ids:
            return []
        where = [f"account_id IN ({','.join('?' for _ in mailbox_ids)})"]
        params: list[Any] = list(mailbox_ids)
        like = " LIKE ? ESCAPE '\\'"
        if folder:
            where.append("folder = ?")
            params.append(folder)
        if sender:
            where.append(f"(lower(from_addr){like} OR lower(from_name){like})")
            params += [_like(sender)] * 2
        if recipient:
            where.append(f"(lower(to_addrs){like} OR lower(cc_addrs){like})")
            params += [_like(recipient)] * 2
        if subject:
            where.append(f"lower(subject){like}")
            params.append(_like(subject))
        if text:
            where.append(f"(lower(subject){like} OR lower(body_text){like} "
                         f"OR lower(attachments){like})")
            params += [_like(text)] * 3
        if since:
            where.append("date >= ?")
            params.append(since)
        if until:
            where.append("date < ?")
            params.append(until)
        if direction:
            where.append("direction = ?")
            params.append(direction)
        if conversation_id:
            where.append("conversation_id = ?")
            params.append(conversation_id)
        rows = await self._query(
            f"SELECT {', '.join(SUMMARY_COLUMNS)}, substr(body_text, 1, 240) AS snippet "
            f"FROM mail_messages WHERE {' AND '.join(where)} "
            "ORDER BY date DESC, id LIMIT ? OFFSET ?", (*params, limit, offset))
        return [_decode(r) for r in rows]

    async def counts(self, mailbox_id: str) -> dict[str, int]:
        rows = await self._query(
            "SELECT direction, COUNT(*) AS n FROM mail_messages WHERE account_id = ? "
            "GROUP BY direction", (mailbox_id,))
        return {row["direction"]: int(row["n"]) for row in rows}

    # ── drafts ─────────────────────────────────────────────────────────────

    async def put_draft(self, draft: dict[str, Any]) -> None:
        now = _now()
        await self._execute(
            "INSERT INTO mail_drafts (id, account_id, conversation_id, fields, status, "
            "thread_key, created_by, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT (id) DO UPDATE SET fields=excluded.fields, status=excluded.status, "
            "updated_at=excluded.updated_at",
            (draft["id"], draft["account_id"], draft.get("conversation_id"),
             json.dumps(draft["fields"], ensure_ascii=False), draft.get("status", "draft"),
             draft.get("thread_key"), draft.get("created_by"),
             draft.get("created_at") or now, now))

    async def get_draft(self, draft_id: str) -> dict[str, Any] | None:
        rows = await self._query("SELECT * FROM mail_drafts WHERE id = ?", (draft_id,))
        return _decode(rows[0]) if rows else None

    async def reserve_draft(self, draft: dict[str, Any]) -> bool:
        """Reserve an inquiry's identity before contacting IMAP; concurrent copies cannot append twice."""
        now = _now()
        count = await self._execute(
            "INSERT INTO mail_drafts (id, account_id, conversation_id, fields, status, "
            "thread_key, created_by, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT (id) DO NOTHING",
            (draft["id"], draft["account_id"], draft.get("conversation_id"),
             json.dumps(draft["fields"], ensure_ascii=False), "creating", draft.get("thread_key"),
             draft.get("created_by"), now, now))
        return count == 1

    async def list_drafts(self, mailbox_id: str | None = None, *, limit: int = 50,
                          offset: int = 0) -> list[dict[str, Any]]:
        clause = " AND account_id=?" if mailbox_id else ""
        params = (mailbox_id,) if mailbox_id else ()
        rows = await self._query(
            "SELECT * FROM mail_drafts WHERE status IN ('draft','creating','updating','reconcile')" + clause
            + " ORDER BY updated_at DESC,id LIMIT ? OFFSET ?", (*params, limit, offset))
        return [_decode(row) for row in rows]

    async def claim_draft_update(self, draft: dict[str, Any], replacement_message_id: str) -> bool:
        return await self._execute(
            "UPDATE mail_drafts SET status='updating',updated_at=?,fields=? "
            "WHERE id=? AND status='draft' AND fields=?",
            (_now(), json.dumps({**draft["fields"], "_pending_server_message_id": replacement_message_id},
                               ensure_ascii=False),
             draft["id"], json.dumps(draft["fields"], ensure_ascii=False))) == 1


def _sqlite_schema(db) -> None:
    db.executescript(SCHEMA)
    for table, column, declaration in ADDED_COLUMNS:
        existing = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
        if column not in existing:
            db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {declaration}")
    db.executescript(ADDED_INDEXES)
