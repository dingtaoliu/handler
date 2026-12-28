"""The shared Crontal bot: one Telegram bot for every tenant on the registry host.

See docs/rebuild/telegram.md, "Shared bot (Crontal)".

- **Setup (host env, never tenant config):** `HANDLER_TELEGRAM_SHARED_BOT_TOKEN` and
  `HANDLER_TELEGRAM_SHARED_WEBHOOK_SECRET` (both host-only: no tenant, harness or
  API ever sees them), optionally `HANDLER_TELEGRAM_SHARED_BOT_USERNAME`. Off
  unless both are set and the host runs the tenant registry.
- **Inbound:** Telegram POSTs each update to the host route `/telegram/webhook`,
  checked against the secret (`X-Telegram-Bot-Api-Secret-Token`). Nothing polls:
  the host has no task for the bot. Register the webhook once with
  `python -m handler.runtime.integrations.telegram.webhook set --url ...`.
- **Linking:** the user asks Crontal for a link (`POST /api/connections/telegram/start`,
  connections_api.py); the code in it comes back as `/start <code>`, which links the
  sender's Telegram account to that tenant and user (links.py).
- **Routing:** every other update is routed by the sender (`from.id`) through the
  link table to its tenant's context and user, then handled by that tenant's
  TelegramService (service.py) exactly as on a per-instance bot: threads, files,
  /new, buttons and replies. Button tokens live in the tenant's own tables, so a
  token is only ever looked up in the tenant of the person pressing it.
- **Plan:** Telegram is a paid feature (`telegram` plan limit). Linking needs it; a
  linked user of a tenant without it gets a short reply and nothing is stored.
"""

from __future__ import annotations

import hmac
import logging
import re
from collections import OrderedDict
from collections.abc import Mapping
from time import monotonic
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from ...context import reset_current_tenant, set_current_tenant
from .api import BotApi, TelegramError
from .links import SHARED_BOT, TelegramLinks
from .service import conversation_for
from .store import TelegramConfig

logger = logging.getLogger("handler.runtime.telegram")

TOKEN_ENV = "HANDLER_TELEGRAM_SHARED_BOT_TOKEN"
SECRET_ENV = "HANDLER_TELEGRAM_SHARED_WEBHOOK_SECRET"
USERNAME_ENV = "HANDLER_TELEGRAM_SHARED_BOT_USERNAME"
HOST_ENV = frozenset({TOKEN_ENV, SECRET_ENV, USERNAME_ENV})
WEBHOOK_PATH = "/telegram/webhook"
SECRET_HEADER = "x-telegram-bot-api-secret-token"
_SECRET_FORMAT = re.compile(r"^[A-Za-z0-9_-]{16,256}$")

NOTICE_SECONDS = 600.0  # one "connect first" / "paid plan" reply per sender per this
MAX_NOTICE_SENDERS = 10_000
MAX_UPDATE_ATTEMPTS = 3  # an update that keeps failing is answered 200 and skipped
USERNAME_RETRY_SECONDS = 60.0

SETTINGS_PATH = "Crontal → Settings → Email → Telegram"
UNLINKED_TEXT = ("This is Crontal's assistant. To use it here, connect your Telegram "
                 f"account in {SETTINGS_PATH}.")
BAD_CODE_TEXT = ("This connect link has expired or was already used. Open "
                 f"{SETTINGS_PATH} and connect again.")
PLAN_TEXT = ("Telegram needs a paid Crontal plan. Your Telegram account stays "
             "connected and works again once your company upgrades.")
UNAVAILABLE_TEXT = "Your Crontal workspace isn't available right now. Please try again later."
USER_GONE_TEXT = ("Your Crontal user can't use the assistant any more. Send /disconnect "
                  "to unlink this Telegram account.")
DISCONNECTED_TEXT = ("Disconnected from Crontal. To connect again, open "
                     f"{SETTINGS_PATH}.")
NOT_LINKED_TEXT = "This Telegram account isn't connected to Crontal."
REPLACED_TEXT = ("Your Crontal user was connected to another Telegram account, so this "
                 "one is no longer connected.")
SHARED_HELP_TEXT = ("Send me a message and Crontal's assistant answers here; the "
                    "conversation also shows in Crontal. Photos and documents are attached "
                    "to your message. /new starts a new conversation, /disconnect unlinks "
                    "this Telegram account.")


def _command(text: Any) -> tuple[str, str]:
    if not isinstance(text, str) or not text.startswith("/"):
        return "", ""
    command, _, rest = text.partition(" ")
    return command.split("@", 1)[0].lower(), rest.strip()


class SharedBot:
    """The host's one Crontal bot: link table, inbound routing and the bot's API.

    Holds no task: Telegram calls the webhook, and each update is handled in that
    request. `tenants` is the host's HostTenants (contexts are built on demand)."""

    bot_key = SHARED_BOT

    def __init__(self, token: str, webhook_secret: str, links: TelegramLinks, tenants: Any,
                 *, username: str | None = None, transport: Any = None) -> None:
        self._token = token
        self._secret = webhook_secret.encode()
        self.links = links
        self.tenants = tenants
        self.transport = transport  # tests inject a fake Bot API
        self._username = (username or "").lstrip("@") or None
        self._username_failed_at: float | None = None
        self._noticed: OrderedDict[int, float] = OrderedDict()
        self._update_failures: OrderedDict[int, int] = OrderedDict()

    @property
    def token(self) -> str:
        return self._token

    def __repr__(self) -> str:  # never the token
        return f"<SharedBot {self._username or '?'}>"

    @classmethod
    def from_env(cls, env: Mapping[str, str], hub: Any, tenants: Any) -> SharedBot | None:
        token = (env.get(TOKEN_ENV) or "").strip()
        secret = (env.get(SECRET_ENV) or "").strip()
        if not token:
            return None
        if not _SECRET_FORMAT.fullmatch(secret):
            logger.error("shared Telegram bot off: set %s (16-256 characters of "
                         "A-Z, a-z, 0-9, _ and -)", SECRET_ENV)
            return None
        return cls(token, secret, TelegramLinks(hub), tenants,
                   username=env.get(USERNAME_ENV))

    def api(self) -> BotApi:
        return BotApi(self._token, transport=self.transport)

    def verify(self, header: str | None) -> bool:
        return bool(header) and hmac.compare_digest(header.encode(), self._secret)

    async def bot_username(self) -> str | None:
        """The bot's @username (getMe, cached); None while Telegram can't say."""
        if self._username:
            return self._username
        if (self._username_failed_at is not None
                and monotonic() - self._username_failed_at < USERNAME_RETRY_SECONDS):
            return None
        try:
            me = await self.api().get_me()
        except TelegramError as exc:
            self._username_failed_at = monotonic()
            logger.warning("shared Telegram bot: getMe failed", extra={"error": str(exc)})
            return None
        self._username = str(me.get("username") or "") or None
        return self._username

    def start_url(self, username: str, code: str) -> str:
        return f"https://t.me/{username}?start={code}"

    # ── sending (service replies; tenant replies go through the tenant's sink) ──

    async def say(self, chat_id: Any, text: str) -> None:
        try:
            await self.api().send_message(chat_id, text)
        except TelegramError as exc:
            logger.warning("shared Telegram bot: reply failed", extra={"error": str(exc)})

    async def answer(self, query_id: str, text: str) -> None:
        try:
            await self.api().answer_callback_query(query_id, text)
        except TelegramError as exc:
            logger.warning("shared Telegram bot: answerCallbackQuery failed",
                           extra={"error": str(exc)})

    def _may_notice(self, telegram_user_id: int) -> bool:
        """One notice per sender per NOTICE_SECONDS (unlinked, paid plan)."""
        now = monotonic()
        last = self._noticed.get(telegram_user_id)
        if last is not None and now - last < NOTICE_SECONDS:
            return False
        self._noticed[telegram_user_id] = now
        self._noticed.move_to_end(telegram_user_id)
        while len(self._noticed) > MAX_NOTICE_SENDERS:
            self._noticed.popitem(last=False)
        return True

    async def notice(self, telegram_user_id: int, chat_id: Any, text: str) -> None:
        if self._may_notice(telegram_user_id):
            await self.say(chat_id, text)

    # ── the webhook ────────────────────────────────────────────────────────

    async def receive(self, update: dict[str, Any]) -> None:
        """Handle one webhook update. A failure raises (Telegram retries the update),
        except that one failing MAX_UPDATE_ATTEMPTS times is logged and dropped."""
        update_id = int(update.get("update_id") or 0)
        try:
            await self.handle(update)
        except Exception:
            failures = self._update_failures.get(update_id, 0) + 1
            self._update_failures[update_id] = failures
            while len(self._update_failures) > 1000:
                self._update_failures.popitem(last=False)
            if failures < MAX_UPDATE_ATTEMPTS:
                raise
            logger.exception("shared Telegram update skipped after repeated failures",
                             extra={"update_id": update_id})
        else:
            self._update_failures.pop(update_id, None)

    async def handle(self, update: dict[str, Any]) -> None:
        query = update.get("callback_query")
        if isinstance(query, dict):
            await self._callback(update, query)
            return
        message = update.get("message")
        if not isinstance(message, dict):
            return  # edits, channel posts, ...: not asked for
        chat = message.get("chat") or {}
        sender = message.get("from") or {}
        if chat.get("type") != "private" or sender.get("is_bot"):
            return  # groups and channels are ignored
        telegram_user_id = int(sender.get("id") or 0)
        chat_id = chat.get("id")
        if not telegram_user_id or chat_id is None:
            return
        command, rest = _command(message.get("text"))
        if command == "/start" and rest:
            await self._link(message, sender, rest)
            return
        if command == "/disconnect":
            removed = await self.links.unlink_telegram(telegram_user_id)
            if removed is not None:
                await self._forget(removed.tenant)
                logger.info("shared Telegram account unlinked from Telegram",
                            extra={"tenant": removed.tenant, "user": removed.user_id})
            await self.say(chat_id, DISCONNECTED_TEXT if removed else NOT_LINKED_TEXT)
            return
        link = await self.links.get(telegram_user_id)
        if link is None:
            if command == "/start":
                await self.say(chat_id, UNLINKED_TEXT)
            else:
                await self.notice(telegram_user_id, chat_id, UNLINKED_TEXT)
            return
        await self._route(link, update, chat_id=chat_id, sender=sender)

    async def _callback(self, update: dict[str, Any], query: dict[str, Any]) -> None:
        sender = query.get("from") or {}
        chat = (query.get("message") or {}).get("chat") or {}
        query_id = str(query.get("id", ""))
        telegram_user_id = int(sender.get("id") or 0)
        link = await self.links.get(telegram_user_id) if telegram_user_id else None
        if link is None or chat.get("type", "private") != "private":
            await self.answer(query_id, NOT_LINKED_TEXT)
            return
        await self._route(link, update, chat_id=chat.get("id"), sender=sender,
                          query_id=query_id)

    async def _route(self, link: Any, update: dict[str, Any], *, chat_id: Any,
                     sender: dict[str, Any], query_id: str | None = None) -> None:
        """Hand the update to the linked tenant's service, as the linked user."""

        async def refuse(text: str) -> None:
            if query_id is not None:
                await self.answer(query_id, text)
            else:
                await self.notice(link.telegram_user_id, chat_id, text)

        async with self.tenants.use(link.tenant) as context:
            service = _service_of(context)
            if service is None or service.shared is not self:
                await refuse(UNAVAILABLE_TEXT)
                return
            token = set_current_tenant(context.name)
            try:
                if not service.plan_allows():
                    await refuse(PLAN_TEXT)  # nothing stored, nothing held
                    return
                user = await service.users.get_user(link.user_id) if service.users else None
                if service.users is not None and (user is None or user.disabled):
                    await refuse(USER_GONE_TEXT)
                    return
                if query_id is None:
                    await self.links.touch(link.telegram_user_id, chat_id=chat_id,
                                           username=sender.get("username"),
                                           first_name=sender.get("first_name"))
                # Only the sender is mapped: the update can act for no one else.
                config = TelegramConfig(enabled=True,
                                        users={str(link.telegram_user_id): link.user_id})
                await service.handle_update(update, config)
            finally:
                reset_current_tenant(token)

    async def _link(self, message: dict[str, Any], sender: dict[str, Any], code: str) -> None:
        chat_id = message["chat"]["id"]
        telegram_user_id = int(sender["id"])
        pending = await self.links.find_code(code)
        if pending is None:
            await self.say(chat_id, BAD_CODE_TEXT)
            return
        async with self.tenants.use(pending.tenant) as context:
            service = _service_of(context)
            if service is None or service.shared is not self:
                await self.links.discard_code(pending)
                await self.say(chat_id, UNAVAILABLE_TEXT)
                return
            token = set_current_tenant(context.name)
            try:
                if not service.plan_allows():
                    await self.links.discard_code(pending)
                    await self.say(chat_id, PLAN_TEXT)
                    return
                user = (await service.users.get_user(pending.user_id)
                        if service.users is not None else None)
                if service.users is not None and (user is None or user.disabled):
                    await self.links.discard_code(pending)
                    await self.say(chat_id, UNAVAILABLE_TEXT)
                    return
                result = await self.links.redeem(
                    pending, telegram_user_id, chat_id,
                    sender.get("username"), sender.get("first_name"))
                if result is None:
                    await self.say(chat_id, BAD_CODE_TEXT)
                    return
                link, replaced = result
                # The chat is known at once, so notifications reach it before any message.
                await service.store.remember_chat(
                    str(chat_id), pending.user_id, str(telegram_user_id),
                    sender.get("username"), conversation_for(chat_id))
                await service.load_config()
                name = getattr(user, "display_name", None) or pending.user_id
                company = await service.company_name()
            finally:
                reset_current_tenant(token)
        for old in replaced:
            if old.tenant != link.tenant:
                await self._forget(old.tenant)
            if old.telegram_user_id != telegram_user_id:
                await self.say(old.chat_id, REPLACED_TEXT)
        logger.info("shared Telegram account linked", extra={
            "tenant": link.tenant, "user": link.user_id, "replaced": len(replaced)})
        who = f"{name} ({company})" if company else name
        await self.say(chat_id, f"Connected to Crontal as {who}. Send me a message to "
                                "start. /disconnect unlinks this Telegram account.")

    async def _forget(self, tenant: str) -> None:
        """A tenant's links changed elsewhere: refresh its cached mapping if built."""
        context = self.tenants.cache.cached(tenant) if hasattr(self.tenants, "cache") else None
        service = _service_of(context)
        if service is not None:
            token = set_current_tenant(context.name)
            try:
                await service.load_config()
            except Exception:  # noqa: BLE001 - only a cache; the next delivery reloads it
                logger.debug("telegram mapping refresh failed", exc_info=True)
            finally:
                reset_current_tenant(token)


def _service_of(context: Any) -> Any:
    if context is None:
        return None
    return getattr(context.parts, "telegram", None)


def shared_webhook_router(bot: SharedBot) -> APIRouter:
    """`POST /telegram/webhook`: the host-level route Telegram calls."""
    router = APIRouter()

    @router.post(WEBHOOK_PATH)
    async def webhook(request: Request):
        if not bot.verify(request.headers.get(SECRET_HEADER)):
            return JSONResponse({"detail": "forbidden"}, 401)
        try:
            update = await request.json()
        except ValueError:
            return {"ok": True}  # nothing to retry
        if isinstance(update, dict):
            await bot.receive(update)
        return {"ok": True}

    return router
