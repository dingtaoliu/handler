"""The shared bot's link table, in the host's control schema (not per tenant).

A link says which Crontal user a Telegram account talks as: Telegram user id ->
(tenant, Handler user id, private chat id). One Telegram account is linked to one
user at a time and one user has at most one linked Telegram account, per bot.
Linking again replaces whatever either side had.

A link is made with a one-time code: the user asks for one (the Connections API),
opens `https://t.me/<bot>?start=<code>`, and Telegram sends the bot `/start <code>`.
Codes are random (192 bits), single use and expire after CODE_TTL_SECONDS. A user
has at most one pending code: a new one replaces it.

Every row carries `bot`: "shared" for the one Crontal bot. A per-merchant bot
added later gets its own key (for example the tenant name), so the same Telegram
account can be linked once per bot without the rows meeting.

Schema changes follow the control schema's convention (store/postgres_hub.py):
idempotent DDL (`CREATE ... IF NOT EXISTS`, `ADD COLUMN IF NOT EXISTS`), applied
at start under the schema advisory lock, so older releases run over it unchanged.
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from ...store.postgres_hub import CONTROL_SCHEMA, SCHEMA_LOCK
from ...types import utcnow

SHARED_BOT = "shared"
CODE_TTL_SECONDS = 600
CODE_BYTES = 24  # 192 bits; token_urlsafe -> 32 characters of [A-Za-z0-9_-]
LINK_REDEMPTION_LOCK = 7_283_003

_C = CONTROL_SCHEMA
LINKS_DDL = f"""
CREATE SCHEMA IF NOT EXISTS {_C};
CREATE TABLE IF NOT EXISTS {_C}.telegram_links (
    bot TEXT NOT NULL,
    telegram_user_id BIGINT NOT NULL,
    tenant TEXT NOT NULL,
    user_id TEXT NOT NULL,
    chat_id BIGINT NOT NULL,
    username TEXT,
    first_name TEXT,
    linked_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_message_at TIMESTAMPTZ,
    PRIMARY KEY (bot, telegram_user_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS telegram_links_user
    ON {_C}.telegram_links (bot, tenant, user_id);
CREATE TABLE IF NOT EXISTS {_C}.telegram_link_codes (
    code TEXT PRIMARY KEY,
    bot TEXT NOT NULL,
    tenant TEXT NOT NULL,
    user_id TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at TIMESTAMPTZ NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS telegram_link_codes_user
    ON {_C}.telegram_link_codes (bot, tenant, user_id);
CREATE INDEX IF NOT EXISTS telegram_link_codes_expiry
    ON {_C}.telegram_link_codes (expires_at);
"""


@dataclass(frozen=True)
class Link:
    bot: str
    telegram_user_id: int
    tenant: str
    user_id: str
    chat_id: int
    username: str | None
    first_name: str | None
    linked_at: datetime
    last_message_at: datetime | None

    def describe(self) -> dict[str, Any]:
        """The Connections API's `link` (no tenant: the caller is in it)."""
        return {"telegram_user_id": self.telegram_user_id, "username": self.username,
                "first_name": self.first_name, "linked_at": self.linked_at.isoformat(),
                "last_message_at": (self.last_message_at.isoformat()
                                    if self.last_message_at else None)}


@dataclass(frozen=True)
class PendingCode:
    code: str
    tenant: str
    user_id: str
    expires_at: datetime


def _link(row: dict[str, Any]) -> Link:
    return Link(**{key: row[key] for key in Link.__dataclass_fields__})


class TelegramLinks:
    """The link and code tables, on the host's shared pool (PostgresHub)."""

    def __init__(self, hub: Any, *, wall=utcnow) -> None:
        self.hub = hub
        self.wall = wall
        self._ready = False

    async def setup(self) -> None:
        if self._ready:
            return
        await self.hub.start()
        async with self.hub.pool.connection() as conn:
            await conn.execute("SELECT pg_advisory_xact_lock(%s)", (SCHEMA_LOCK,))
            await conn.execute(LINKS_DDL)
        self._ready = True

    async def _rows(self, query: str, params: tuple = ()) -> list[dict[str, Any]]:
        await self.setup()
        async with self.hub.pool.connection() as conn:
            cursor = await conn.execute(query, params)
            return list(await cursor.fetchall()) if cursor.description else []

    # ── links ──────────────────────────────────────────────────────────────

    async def get(self, telegram_user_id: int, bot: str = SHARED_BOT) -> Link | None:
        rows = await self._rows(
            f"SELECT * FROM {_C}.telegram_links WHERE bot = %s AND telegram_user_id = %s",
            (bot, int(telegram_user_id)))
        return _link(rows[0]) if rows else None

    async def for_user(self, tenant: str, user_id: str, bot: str = SHARED_BOT) -> Link | None:
        rows = await self._rows(
            f"SELECT * FROM {_C}.telegram_links WHERE bot = %s AND tenant = %s "
            "AND user_id = %s", (bot, tenant, user_id))
        return _link(rows[0]) if rows else None

    async def for_tenant(self, tenant: str, bot: str = SHARED_BOT) -> list[Link]:
        rows = await self._rows(
            f"SELECT * FROM {_C}.telegram_links WHERE bot = %s AND tenant = %s "
            "ORDER BY linked_at", (bot, tenant))
        return [_link(row) for row in rows]

    async def redeem(self, pending: PendingCode, telegram_user_id: int, chat_id: int,
                     username: str | None, first_name: str | None,
                     bot: str = SHARED_BOT) -> tuple[Link, list[Link]] | None:
        """Spend a valid code and replace either side's old link in one transaction."""
        await self.setup()
        async with self.hub.pool.connection() as conn:
            # Concurrent link requests can replace the same account or user.
            await conn.execute("SELECT pg_advisory_xact_lock(%s)", (LINK_REDEMPTION_LOCK,))
            cursor = await conn.execute(
                f"DELETE FROM {_C}.telegram_link_codes WHERE code = %s AND bot = %s "
                "AND expires_at > %s RETURNING tenant, user_id",
                (pending.code, bot, self.wall()))
            owner = await cursor.fetchone()
            if owner is None:
                return None
            tenant, user_id = owner["tenant"], owner["user_id"]
            cursor = await conn.execute(
                f"DELETE FROM {_C}.telegram_links WHERE bot = %s AND "
                "(telegram_user_id = %s OR (tenant = %s AND user_id = %s)) RETURNING *",
                (bot, int(telegram_user_id), tenant, user_id))
            replaced = [_link(row) for row in await cursor.fetchall()]
            cursor = await conn.execute(
                f"INSERT INTO {_C}.telegram_links (bot, telegram_user_id, tenant, user_id, "
                "chat_id, username, first_name, linked_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s) "
                "RETURNING *",
                (bot, int(telegram_user_id), tenant, user_id, int(chat_id), username,
                 first_name, self.wall()))
            created = _link(await cursor.fetchone())
        return created, [old for old in replaced
                         if (old.telegram_user_id, old.tenant, old.user_id)
                         != (created.telegram_user_id, created.tenant, created.user_id)]

    async def unlink_user(self, tenant: str, user_id: str,
                          bot: str = SHARED_BOT) -> Link | None:
        """Remove the user's link and pending code; the link removed, if any."""
        await self.setup()
        async with self.hub.pool.connection() as conn:
            await conn.execute(
                f"DELETE FROM {_C}.telegram_link_codes WHERE bot = %s AND tenant = %s "
                "AND user_id = %s", (bot, tenant, user_id))
            cursor = await conn.execute(
                f"DELETE FROM {_C}.telegram_links WHERE bot = %s AND tenant = %s "
                "AND user_id = %s RETURNING *", (bot, tenant, user_id))
            row = await cursor.fetchone()
        return _link(row) if row else None

    async def unlink_telegram(self, telegram_user_id: int,
                              bot: str = SHARED_BOT) -> Link | None:
        rows = await self._rows(
            f"DELETE FROM {_C}.telegram_links WHERE bot = %s AND telegram_user_id = %s "
            "RETURNING *", (bot, int(telegram_user_id)))
        return _link(rows[0]) if rows else None

    async def touch(self, telegram_user_id: int, *, chat_id: int | None = None,
                    username: str | None = None, first_name: str | None = None,
                    bot: str = SHARED_BOT) -> None:
        """A message came in: its time, and the sender's current names and chat."""
        await self._rows(
            f"UPDATE {_C}.telegram_links SET last_message_at = %s, "
            "chat_id = COALESCE(%s, chat_id), username = COALESCE(%s, username), "
            "first_name = COALESCE(%s, first_name) "
            "WHERE bot = %s AND telegram_user_id = %s",
            (self.wall(), chat_id, username, first_name, bot, int(telegram_user_id)))

    # ── one-time codes ─────────────────────────────────────────────────────

    async def new_code(self, tenant: str, user_id: str, *, bot: str = SHARED_BOT,
                       ttl_seconds: float = CODE_TTL_SECONDS) -> PendingCode:
        """A fresh code for the user, replacing any pending one."""
        code = secrets.token_urlsafe(CODE_BYTES)
        now = self.wall()
        expires = now + timedelta(seconds=ttl_seconds)
        await self.setup()
        async with self.hub.pool.connection() as conn:
            await conn.execute(f"DELETE FROM {_C}.telegram_link_codes WHERE expires_at <= %s",
                               (now,))
            await conn.execute(
                f"INSERT INTO {_C}.telegram_link_codes (code, bot, tenant, user_id, "
                "created_at, expires_at) VALUES (%s,%s,%s,%s,%s,%s) "
                "ON CONFLICT (bot, tenant, user_id) DO UPDATE SET code = excluded.code, "
                "created_at = excluded.created_at, expires_at = excluded.expires_at",
                (code, bot, tenant, user_id, now, expires))
        return PendingCode(code, tenant, user_id, expires)

    async def pending(self, tenant: str, user_id: str,
                      bot: str = SHARED_BOT) -> PendingCode | None:
        rows = await self._rows(
            f"SELECT * FROM {_C}.telegram_link_codes WHERE bot = %s AND tenant = %s "
            "AND user_id = %s AND expires_at > %s", (bot, tenant, user_id, self.wall()))
        return (PendingCode(rows[0]["code"], tenant, user_id, rows[0]["expires_at"])
                if rows else None)

    async def find_code(self, code: str, bot: str = SHARED_BOT) -> PendingCode | None:
        """Look up a code's owner so the webhook can check their eligibility."""
        if not code or len(code) > 64:
            return None
        rows = await self._rows(
            f"SELECT * FROM {_C}.telegram_link_codes WHERE code = %s AND bot = %s",
            (code, bot))
        if not rows or rows[0]["expires_at"] <= self.wall():
            return None
        row = rows[0]
        return PendingCode(row["code"], row["tenant"], row["user_id"], row["expires_at"])

    async def discard_code(self, pending: PendingCode, bot: str = SHARED_BOT) -> None:
        await self._rows(
            f"DELETE FROM {_C}.telegram_link_codes WHERE code = %s AND bot = %s",
            (pending.code, bot))
