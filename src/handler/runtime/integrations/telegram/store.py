"""Telegram tables on the instance's own store (SQLite file or Postgres schema).

Created on first use, so an instance without the integration has none of them,
and two instances never see each other's rows.

- `telegram_state`: small JSON values by key: `config` (TelegramConfig), `offset`
  (the next getUpdates offset), `bot` (getMe), `unknown_senders`;
- `telegram_chats`: each private chat a mapped user wrote from, with the user and
  the chat's current conversation (`/new` starts another);
- `telegram_prompts`: approval and question messages sent with buttons: a short
  random token (the buttons' callback data) mapped to the approval/question, the
  chat and message it was sent to, so a button press can only act on what was sent
  to that chat, and the message can be edited once it is decided;
- `telegram_sent`: message parts already sent per delivery, so a retried delivery
  sends only what is missing.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import asdict, dataclass, field
from datetime import timedelta
from typing import Any

from ...types import utcnow

SCHEMA = """
CREATE TABLE IF NOT EXISTS telegram_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS telegram_chats (
    chat_id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    telegram_user_id TEXT NOT NULL,
    username TEXT,
    conversation_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS telegram_chats_user ON telegram_chats (user_id, updated_at);
CREATE TABLE IF NOT EXISTS telegram_prompts (
    token TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    ref_id TEXT NOT NULL,
    chat_id TEXT NOT NULL,
    message_id BIGINT,
    thread_key TEXT NOT NULL,
    text TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (chat_id, ref_id)
);
CREATE INDEX IF NOT EXISTS telegram_prompts_thread ON telegram_prompts (thread_key, status);
CREATE TABLE IF NOT EXISTS telegram_sent (
    delivery_key TEXT NOT NULL,
    part TEXT NOT NULL,
    sent_at TEXT NOT NULL,
    PRIMARY KEY (delivery_key, part)
);
"""

MAX_UNKNOWN_SENDERS = 20


@dataclass
class TelegramConfig:
    enabled: bool = False
    # Telegram user id (as a string) -> Handler user id. Anyone else is ignored.
    users: dict[str, str] = field(default_factory=dict)
    # Answer an unmapped sender once with their Telegram user id (else silent).
    reply_unauthorized: bool = False
    # The web app's address for "approve / answer in the web app" pointers;
    # empty: HANDLER_PUBLIC_URL when set.
    web_url: str = ""
    typing: bool = True  # "typing…" while the chat's run is in progress

    @classmethod
    def from_dict(cls, value: dict[str, Any] | None) -> TelegramConfig:
        value = value or {}
        return cls(enabled=bool(value.get("enabled", False)),
                   users={str(k): str(v) for k, v in (value.get("users") or {}).items()},
                   reply_unauthorized=bool(value.get("reply_unauthorized", False)),
                   web_url=str(value.get("web_url") or ""),
                   typing=bool(value.get("typing", True)))

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class TelegramChat:
    chat_id: str
    user_id: str
    telegram_user_id: str
    username: str | None
    conversation_id: str
    created_at: str
    updated_at: str


@dataclass
class TelegramPrompt:
    token: str
    kind: str  # "approval" | "question"
    ref_id: str  # the approval or question id
    chat_id: str
    message_id: int | None
    thread_key: str
    text: str  # the message's HTML, to append the outcome to
    status: str = "open"
    created_at: str = ""
    updated_at: str = ""


def _now() -> str:
    return utcnow().isoformat()


class TelegramStore:
    def __init__(self, store: Any) -> None:
        self._store = store
        if hasattr(store, "_call"):
            self._kind = "sqlite"
        elif hasattr(store, "_conn"):
            self._kind = "postgres"
        else:
            raise TypeError("TelegramStore needs a SQLiteStore or PostgresStore")
        self._ready = False
        self._lock = asyncio.Lock()

    async def _ensure(self) -> None:
        if self._ready:
            return
        async with self._lock:
            if self._ready:
                return
            if self._kind == "sqlite":
                await self._store._call(lambda db: db.executescript(SCHEMA))
            else:
                await self._store._apply_schema("telegram", [SCHEMA])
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

    # ── state ──────────────────────────────────────────────────────────────

    async def get_state(self, key: str) -> Any:
        rows = await self._query("SELECT value FROM telegram_state WHERE key = ?", (key,))
        return json.loads(rows[0]["value"]) if rows else None

    async def put_state(self, key: str, value: Any) -> None:
        await self._execute(
            "INSERT INTO telegram_state (key, value, updated_at) VALUES (?,?,?) "
            "ON CONFLICT (key) DO UPDATE SET value=excluded.value, "
            "updated_at=excluded.updated_at",
            (key, json.dumps(value, ensure_ascii=False), _now()))

    async def get_config(self) -> TelegramConfig:
        return TelegramConfig.from_dict(await self.get_state("config"))

    async def put_config(self, config: TelegramConfig) -> None:
        await self.put_state("config", config.to_dict())

    async def get_offset(self) -> int | None:
        value = await self.get_state("offset")
        return int(value) if value is not None else None

    async def set_offset(self, offset: int) -> None:
        await self.put_state("offset", offset)

    async def note_unknown_sender(self, sender: dict[str, Any]) -> None:
        senders = [s for s in await self.get_state("unknown_senders") or []
                   if s.get("id") != sender["id"]]
        senders.insert(0, sender)
        await self.put_state("unknown_senders", senders[:MAX_UNKNOWN_SENDERS])

    # ── chats ──────────────────────────────────────────────────────────────

    async def get_chat(self, chat_id: str) -> TelegramChat | None:
        rows = await self._query("SELECT * FROM telegram_chats WHERE chat_id = ?",
                                 (str(chat_id),))
        return TelegramChat(**rows[0]) if rows else None

    async def chat_for_user(self, user_id: str) -> TelegramChat | None:
        """The private chat the user wrote from most recently."""
        rows = await self._query(
            "SELECT * FROM telegram_chats WHERE user_id = ? ORDER BY updated_at DESC LIMIT 1",
            (user_id,))
        return TelegramChat(**rows[0]) if rows else None

    async def list_chats(self) -> list[TelegramChat]:
        rows = await self._query("SELECT * FROM telegram_chats ORDER BY updated_at DESC")
        return [TelegramChat(**row) for row in rows]

    async def remember_chat(self, chat_id: str, user_id: str, telegram_user_id: str,
                            username: str | None, default_conversation: str) -> TelegramChat:
        """The chat's row, created on its first message (and its user kept current)."""
        now = _now()
        await self._execute(
            "INSERT INTO telegram_chats (chat_id, user_id, telegram_user_id, username, "
            "conversation_id, created_at, updated_at) VALUES (?,?,?,?,?,?,?) "
            "ON CONFLICT (chat_id) DO UPDATE SET user_id=excluded.user_id, "
            "telegram_user_id=excluded.telegram_user_id, username=excluded.username, "
            "updated_at=excluded.updated_at",
            (str(chat_id), user_id, telegram_user_id, username, default_conversation, now, now))
        chat = await self.get_chat(chat_id)
        assert chat is not None
        return chat

    async def set_conversation(self, chat_id: str, conversation_id: str) -> None:
        await self._execute(
            "UPDATE telegram_chats SET conversation_id = ?, updated_at = ? WHERE chat_id = ?",
            (conversation_id, _now(), str(chat_id)))

    # ── prompts ────────────────────────────────────────────────────────────

    async def get_prompt(self, token: str) -> TelegramPrompt | None:
        rows = await self._query("SELECT * FROM telegram_prompts WHERE token = ?", (token,))
        return TelegramPrompt(**rows[0]) if rows else None

    async def prompt_for(self, chat_id: str, ref_id: str) -> TelegramPrompt | None:
        rows = await self._query(
            "SELECT * FROM telegram_prompts WHERE chat_id = ? AND ref_id = ?",
            (str(chat_id), ref_id))
        return TelegramPrompt(**rows[0]) if rows else None

    async def prompt_by_message(self, chat_id: str, message_id: int) -> TelegramPrompt | None:
        rows = await self._query(
            "SELECT * FROM telegram_prompts WHERE chat_id = ? AND message_id = ?",
            (str(chat_id), int(message_id)))
        return TelegramPrompt(**rows[0]) if rows else None

    async def open_prompts(self, thread_key: str) -> list[TelegramPrompt]:
        rows = await self._query(
            "SELECT * FROM telegram_prompts WHERE thread_key = ? AND status = 'open' "
            "AND message_id IS NOT NULL", (thread_key,))
        return [TelegramPrompt(**row) for row in rows]

    async def add_prompt(self, prompt: TelegramPrompt) -> TelegramPrompt:
        """The (chat, ref) prompt: this one, or the one already there."""
        await self._execute(
            "INSERT INTO telegram_prompts (token, kind, ref_id, chat_id, message_id, "
            "thread_key, text, status, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT (chat_id, ref_id) DO NOTHING",
            (prompt.token, prompt.kind, prompt.ref_id, prompt.chat_id, prompt.message_id,
             prompt.thread_key, prompt.text, prompt.status, prompt.created_at,
             prompt.updated_at))
        stored = await self.prompt_for(prompt.chat_id, prompt.ref_id)
        assert stored is not None
        return stored

    async def set_prompt_message(self, token: str, message_id: int) -> None:
        await self._execute(
            "UPDATE telegram_prompts SET message_id = ?, updated_at = ? WHERE token = ?",
            (int(message_id), _now(), token))

    async def close_prompt(self, token: str) -> bool:
        """Mark it decided; False when it already was (someone else closed it)."""
        return bool(await self._execute(
            "UPDATE telegram_prompts SET status = 'closed', updated_at = ? "
            "WHERE token = ? AND status = 'open'", (_now(), token)))

    # ── sent parts ─────────────────────────────────────────────────────────

    async def was_sent(self, delivery_key: str, part: str) -> bool:
        return bool(await self._query(
            "SELECT 1 FROM telegram_sent WHERE delivery_key = ? AND part = ?",
            (delivery_key, part)))

    async def mark_sent(self, delivery_key: str, part: str) -> None:
        await self._execute(
            "INSERT INTO telegram_sent (delivery_key, part, sent_at) VALUES (?,?,?) "
            "ON CONFLICT DO NOTHING", (delivery_key, part, _now()))

    async def prune_sent(self, days: int = 7) -> int:
        cutoff = (utcnow() - timedelta(days=days)).isoformat()
        return await self._execute("DELETE FROM telegram_sent WHERE sent_at < ?", (cutoff,))
