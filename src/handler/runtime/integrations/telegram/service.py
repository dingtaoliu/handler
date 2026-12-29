"""One tenant's Telegram bot: inbound polling, chat events, and sending.

Inbound (`poll_due`, one `telegram.poll` firing of the host timer): a long-poll
`getUpdates` from the stored offset; each update is handled and the offset saved
after it, so a restart neither replays nor loses updates (a message handled twice
anyway is one event: its idempotency key is the Telegram message). Bot API failures
back off (5 s doubling to 5 min; an hour for a refused token) and never raise; an
update whose handling fails is tried again on the next firing (the timer backs
off), and skipped after MAX_UPDATE_ATTEMPTS.

A private-chat message from a mapped Telegram user becomes a `chat.message` event
(source `telegram`) for that Handler user on `chat:<user>:tg-<chat_id>` (after
`/new`: `chat:<user>:tg-<chat_id>-<timestamp>`), so it is an ordinary chat: it
shows in the web app, and approvals, questions and memory work as there. Anyone
else is ignored (logged once per process, listed in the status).

Outbound (`send_markdown`) is used by the sink (sink.py) for replies and
notifications.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import Any

from ...types import Event, Lane, ThreadSpec, ThreadType, utcnow
from . import format as fmt
from .api import BotApi, FileTooLarge, TelegramError
from .store import TelegramChat, TelegramConfig, TelegramStore

logger = logging.getLogger("handler.runtime.telegram")

TOKEN_ENV = "HANDLER_TELEGRAM_BOT_TOKEN"
POLL_KIND = "telegram.poll"
POLL_REF = "bot"
LONG_POLL_SECONDS = 25
MAX_BACKOFF_SECONDS = 300.0
UNAUTHORIZED_RETRY_SECONDS = 3600.0
TOKEN_IN_USE_RETRY_SECONDS = 600.0
MAX_UPDATE_ATTEMPTS = 3  # an update that fails this often is skipped
TYPING_REFRESH_SECONDS = 4.5  # Telegram shows "typing…" for about 5 s
TYPING_MAX_SECONDS = 600.0
CONVERSATION_PREFIX = "tg-"
# chat:<user>:tg-<chat id>[-<n>]
THREAD_KEY = re.compile(r"^chat:(?P<user>[^:]+):tg-(?P<chat>-?\d+)(?:-\d+)?$")

HELP_TEXT = ("Send me a message and Handler answers here; the conversation also "
             "shows in the Handler web app. Photos and documents are attached to your "
             "message. /new starts a new conversation.")
UNSUPPORTED_TEXT = ("I can't read this kind of message yet. Please send text, a photo "
                    "or a document.")

# One poller per bot token in this process: the first tenant to poll a token keeps
# it; another tenant configured with the same token is refused (logged).
_TOKEN_OWNERS: dict[str, str] = {}


def _token_key(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def conversation_for(chat_id: int | str) -> str:
    return f"{CONVERSATION_PREFIX}{chat_id}"


def thread_key_for(user_id: str, conversation_id: str) -> str:
    return f"chat:{user_id}:{conversation_id}"


class TelegramService:
    def __init__(self, *, store: Any, bus: Any, token: str | None, tenant: str,
                 harness: Callable[[], Awaitable[str]] | None = None,
                 uploads: Any = None, users: Any = None, public_url: str = "",
                 gateway: Any = None, questions: Any = None,
                 transport: Any = None, wall: Callable[[], datetime] = utcnow,
                 long_poll_seconds: int = LONG_POLL_SECONDS, shared: Any = None,
                 limits: Any = None,
                 crontal_identity: Any = None, artifacts: Any = None) -> None:
        from ...uploads import MAX_FILE_BYTES

        self.core = store
        self.store = TelegramStore(store)
        self.bus = bus
        self.token = token
        self.tenant = tenant or "main"
        self.harness = harness
        self.uploads = uploads
        self.artifacts = artifacts  # ArtifactStore: files a run shared (send_attachments)
        self.users = users  # the tenant's UsersStore (mapping, button presses)
        self.gateway = gateway  # approvals decided from Telegram buttons
        self.questions = questions  # QuestionService: questions answered from Telegram
        self.public_url = public_url
        self.transport = transport
        self.wall = wall
        self.long_poll_seconds = long_poll_seconds
        self.max_file_bytes = MAX_FILE_BYTES
        # The shared Crontal bot (shared.py) when this tenant talks through it: the
        # user mapping is then its link table, not this tenant's config, and the
        # bot never polls (Telegram calls the host's webhook).
        self.shared = shared
        self.limits = limits  # LiveLimits on registry tenants (the plan's `telegram`)
        self.crontal_identity = crontal_identity
        self.help_text = HELP_TEXT
        self.app_name = "the Handler web app"
        if shared is not None:
            from .shared import SHARED_HELP_TEXT

            self.help_text = SHARED_HELP_TEXT
            self.app_name = "Crontal"
        self.config: TelegramConfig | None = None  # last read (the sink's accepts)
        self.status: dict[str, Any] = {"state": "idle"}
        self._failures = 0
        self._logged_unknown: set[str] = set()
        self._logged_groups: set[str] = set()
        self._typing: dict[str, asyncio.Task] = {}
        self._pruned_at = 0.0
        self._bot_checked = False
        self._update_failures: dict[int, int] = {}
        from .prompts import Prompts

        self.prompts = Prompts(self)

    # ── config ─────────────────────────────────────────────────────────────

    def api(self) -> BotApi:
        if not self.token:
            raise RuntimeError(f"{TOKEN_ENV} is not set")
        return BotApi(self.token, transport=self.transport)

    async def load_config(self) -> TelegramConfig:
        if self.shared is not None:
            links = await self.shared.links.for_tenant(self.tenant, self.shared.bot_key)
            self.config = TelegramConfig(
                enabled=self.plan_allows(),
                users={str(link.telegram_user_id): link.user_id for link in links})
            return self.config
        self.config = await self.store.get_config()
        return self.config

    def plan_allows(self) -> bool:
        """Whether the tenant's plan includes Telegram (always, off the registry)."""
        return self.limits is None or bool(getattr(self.limits.current, "telegram", True))

    async def company_name(self) -> str | None:
        """The merchant's name from Crontal, if known (best effort, a few seconds)."""
        identity = self.crontal_identity
        if identity is None:
            return None
        cached = getattr(identity, "cached", None)
        if cached is None:
            try:
                cached = await asyncio.wait_for(identity.get(), 5.0)
            except Exception:  # noqa: BLE001 - the confirmation just leaves it out
                return None
        return getattr(cached, "merchant_name", None) or None

    async def save_config(self, config: TelegramConfig) -> TelegramConfig:
        if self.shared is not None:
            raise RuntimeError("the shared bot's mapping is its link table")
        await self.store.put_config(config)
        self.config = config
        if config.enabled and self.token:
            await self.core.set_due(POLL_KIND, POLL_REF, self.wall())
        else:
            await self.core.set_due(POLL_KIND, POLL_REF, None)
            self.release_token()
        self._failures = 0
        return config

    def active(self, config: TelegramConfig | None = None) -> bool:
        config = config or self.config
        return bool(self.token and config is not None and config.enabled)

    def web_url(self, config: TelegramConfig | None = None) -> str:
        config = config or self.config
        url = (config.web_url if config is not None else "") or self.public_url
        return url.rstrip("/")

    def release_token(self) -> None:
        if self.token and _TOKEN_OWNERS.get(_token_key(self.token)) == self.tenant:
            _TOKEN_OWNERS.pop(_token_key(self.token), None)

    async def describe(self) -> dict[str, Any]:
        """The status API's body. Never includes the token."""
        config = await self.load_config()
        return {
            "token_configured": bool(self.token),
            "token_env": TOKEN_ENV,
            "active": self.active(config),
            **config.to_dict(),
            "bot": await self.store.get_state("bot"),
            "status": self.status,
            "chats": [{"chat_id": c.chat_id, "user_id": c.user_id,
                       "telegram_user_id": c.telegram_user_id, "username": c.username,
                       "conversation_id": c.conversation_id,
                       "thread_key": thread_key_for(c.user_id, c.conversation_id),
                       "updated_at": c.updated_at}
                      for c in await self.store.list_chats()],
            "unknown_senders": await self.store.get_state("unknown_senders") or [],
        }

    # ── the timer's side ───────────────────────────────────────────────────

    async def backfill(self) -> None:
        """At start: a poll row while the bot is on (kept if it has one), else none."""
        config = await self.load_config()
        if self.active(config):
            await self.core.set_due(POLL_KIND, POLL_REF, self.wall(), keep_existing=True)
        else:
            await self.core.set_due(POLL_KIND, POLL_REF, None)

    async def poll_due(self, ref: str) -> datetime | None:
        """One `telegram.poll` firing: the next due time, or None when off."""
        config = await self.load_config()
        if ref != POLL_REF or not self.active(config):
            self.release_token()
            return None
        assert self.token is not None
        owner = _TOKEN_OWNERS.setdefault(_token_key(self.token), self.tenant)
        if owner != self.tenant:
            self._set_status("token_in_use", "this bot token is polled by another instance")
            logger.error("telegram bot token already used by another tenant",
                         extra={"tenant": self.tenant, "owner": owner})
            return self.wall() + timedelta(seconds=TOKEN_IN_USE_RETRY_SECONDS)
        api = self.api()
        try:
            if not self._bot_checked:
                bot = await api.get_me()
                await self.store.put_state("bot", {"id": bot.get("id"),
                                                   "username": bot.get("username")})
                self._bot_checked = True
                logger.info("telegram bot polling", extra={
                    "tenant": self.tenant, "bot": bot.get("username")})
            updates = await api.get_updates(await self.store.get_offset(),
                                            self.long_poll_seconds)
        except TelegramError as exc:
            return self.wall() + timedelta(seconds=self._failed(exc))
        for update in updates:
            update_id = int(update.get("update_id", 0))
            try:
                await self.handle_update(update, config)
            except Exception:
                # Kept for the next poll (e.g. the store is down), unless this one
                # update keeps failing: then it is skipped so it can't block the bot.
                failures = self._update_failures.get(update_id, 0) + 1
                self._update_failures = {update_id: failures}
                if failures < MAX_UPDATE_ATTEMPTS:
                    raise
                logger.exception("telegram update skipped after repeated failures",
                                 extra={"tenant": self.tenant, "update_id": update_id})
            await self.store.set_offset(update_id + 1)
        self._failures = 0
        self._set_status("polling", None)
        if time.monotonic() - self._pruned_at > 3600:
            self._pruned_at = time.monotonic()
            await self.store.prune_sent()
        return self.wall()

    def _failed(self, exc: TelegramError) -> float:
        self._failures += 1
        delay = min(5.0 * 2 ** (self._failures - 1), MAX_BACKOFF_SECONDS)
        if exc.unauthorized:
            delay = UNAUTHORIZED_RETRY_SECONDS
        if exc.retry_after:
            delay = max(delay, float(exc.retry_after))
        if exc.status == 409:  # another getUpdates or a webhook on the same bot
            delay = max(delay, 30.0)
        self._set_status("unauthorized" if exc.unauthorized else "error", str(exc))
        logger.warning("telegram poll failed", extra={
            "tenant": self.tenant, "error": str(exc), "retry_in": delay})
        return delay

    def _set_status(self, state: str, error: str | None) -> None:
        self.status = {"state": state, "error": error, "at": self.wall().isoformat()}

    # ── inbound ────────────────────────────────────────────────────────────

    async def handle_update(self, update: dict[str, Any],
                            config: TelegramConfig | None = None) -> None:
        config = config or await self.load_config()
        query = update.get("callback_query")
        if isinstance(query, dict):
            await self.prompts.handle_callback(query, config)  # a button was pressed
            return
        message = update.get("message")
        if not isinstance(message, dict):
            return  # edits, channel posts, ...: not asked for, ignored
        chat = message.get("chat") or {}
        chat_id = str(chat.get("id", ""))
        if chat.get("type") != "private":
            if chat_id not in self._logged_groups:
                self._logged_groups.add(chat_id)
                logger.info("telegram message outside a private chat ignored",
                            extra={"tenant": self.tenant, "chat_type": chat.get("type")})
            return
        sender = message.get("from") or {}
        telegram_user = str(sender.get("id", ""))
        user_id = config.users.get(telegram_user)
        if not user_id:
            await self._unknown_sender(chat_id, sender, config)
            return
        conversation = conversation_for(chat_id)
        record = await self.store.remember_chat(chat_id, user_id, telegram_user,
                                                sender.get("username"), conversation)
        if record.user_id != user_id:  # pragma: no cover - remember_chat keeps it current
            return
        text = message.get("text")
        replied = message.get("reply_to_message")
        if isinstance(replied, dict) and replied.get("message_id") is not None:
            prompt = await self.store.prompt_by_message(chat_id, replied["message_id"])
            if prompt is not None and prompt.kind == "question":
                # A reply to a question's message is its typed answer, never a new
                # chat message (prompts.py).
                await self.prompts.handle_reply(prompt, user_id, chat_id, text)
                return
        if isinstance(text, str) and text.startswith("/"):
            command, _, rest = text.partition(" ")
            command = command.split("@", 1)[0].lower()
            if command == "/new":
                record = await self._new_conversation(record)
                if not rest.strip():
                    await self._reply(chat_id, "Started a new conversation.")
                    return
                text = rest
            elif command in ("/start", "/help"):
                await self._reply(chat_id, self.help_text)
                return
        attachments: list[str] = []
        file_ref = _file_of(message)
        if file_ref is not None:
            saved = await self._save_file(chat_id, user_id, message, *file_ref)
            if saved is None:
                return
            attachments.append(saved)
        elif not isinstance(text, str):
            await self._reply(chat_id, UNSUPPORTED_TEXT)  # voice, stickers, locations...
            return
        body = text if isinstance(text, str) else str(message.get("caption") or "")
        if not body.strip() and not attachments:
            return
        await self._queue(record, user_id, message, body, attachments)

    async def _unknown_sender(self, chat_id: str, sender: dict[str, Any],
                              config: TelegramConfig) -> None:
        telegram_user = str(sender.get("id", ""))
        if telegram_user in self._logged_unknown:
            return
        self._logged_unknown.add(telegram_user)
        logger.warning("telegram message from an unmapped user ignored", extra={
            "tenant": self.tenant, "telegram_user_id": telegram_user,
            "username": sender.get("username")})
        await self.store.note_unknown_sender({
            "id": telegram_user, "username": sender.get("username"),
            "first_name": sender.get("first_name"), "at": self.wall().isoformat()})
        if config.reply_unauthorized:
            await self._reply(chat_id, "This bot is private. Your Telegram user id is "
                              f"{telegram_user}; ask the Handler admin to add it.")

    async def _new_conversation(self, record: TelegramChat) -> TelegramChat:
        conversation = f"{conversation_for(record.chat_id)}-{self.wall():%Y%m%d%H%M%S}"
        await self.store.set_conversation(record.chat_id, conversation)
        record.conversation_id = conversation
        return record

    async def _save_file(self, chat_id: str, user_id: str, message: dict[str, Any],
                         file_id: str, filename: str, content_type: str | None,
                         size: int | None) -> str | None:
        """Download a photo/document into the user's uploads; its upload id, or None
        when it could not be kept (the sender is told why)."""
        from ...storage import StorageLimitReached
        from ...uploads import UploadTooLarge

        if self.uploads is None:
            await self._reply(chat_id, "Files can't be received here; please send text.")
            return None
        limit_mb = self.max_file_bytes // (1024 * 1024)
        if size is not None and size > self.max_file_bytes:
            await self._reply(chat_id, f"{filename} is larger than {limit_mb} MB, so I "
                              "can't take it. Upload it in the web app instead.")
            return None
        api = self.api()
        try:
            info = await api.get_file(file_id)
            data = await api.download(str(info.get("file_path") or ""), self.max_file_bytes)
        except FileTooLarge:
            await self._reply(chat_id, f"{filename} is larger than {limit_mb} MB, so I "
                              "can't take it. Upload it in the web app instead.")
            return None
        except TelegramError as exc:
            if exc.retryable:
                raise  # the update is handled again on the next poll
            logger.warning("telegram file download failed", extra={
                "tenant": self.tenant, "error": str(exc)})
            await self._reply(chat_id, f"I couldn't download {filename}. Please try again.")
            return None
        try:
            meta = await asyncio.to_thread(self.uploads.save, user_id, filename, content_type,
                                           [data], max_bytes=self.max_file_bytes)
        except UploadTooLarge:
            await self._reply(chat_id, f"{filename} is larger than {limit_mb} MB.")
            return None
        except StorageLimitReached:
            await self._reply(chat_id, "This workspace's file storage is full, so "
                              f"{filename} wasn't saved.")
            return None
        return meta.id

    async def _queue(self, record: TelegramChat, user_id: str, message: dict[str, Any],
                     text: str, attachments: list[str]) -> None:
        from ...bus import BusMessage
        from ...tenancy.limits import OverLimit

        key = thread_key_for(user_id, record.conversation_id)
        payload: dict[str, Any] = {"text": text, "telegram": {
            "chat_id": record.chat_id, "message_id": message.get("message_id")}}
        if attachments:
            payload["attachments"] = attachments
        event = Event(type="chat.message", source="telegram", payload=payload,
                      idempotency_key=(f"{user_id}:telegram:{record.chat_id}:"
                                       f"{message.get('message_id')}"),
                      user_id=user_id, thread_key=key)
        harness = await self.harness() if self.harness is not None else "openai_agents"
        spec = ThreadSpec(key=key, type=ThreadType.CHAT, lane=Lane.INTERACTIVE,
                          owner_user_id=user_id, harness=harness)
        stored = await self.core.put(event, spec)
        if isinstance(stored, OverLimit):
            note = ("it will run after " + stored.resets_at.date().isoformat()
                    if stored else "it was not sent to the agent")
            await self._reply(record.chat_id, f"This workspace has used all {stored.limit} "
                              f"inputs in its plan this month, so {note}.")
            if not stored:
                return
        if not stored:
            return  # this message was already queued (handled twice)
        if self.bus is not None:
            self.bus.publish(BusMessage(thread_key=key, run_id=None, type="event_queued",
                                        data={"event_id": event.id}))
        logger.info("telegram message queued", extra={
            "tenant": self.tenant, "thread_key": key, "attachments": len(attachments)})
        if (self.config or TelegramConfig()).typing:
            self.start_typing(record.chat_id, key)

    # ── typing ─────────────────────────────────────────────────────────────

    def start_typing(self, chat_id: str, thread_key: str) -> None:
        self.stop_typing(chat_id)
        task = asyncio.create_task(self._typing_loop(chat_id, thread_key),
                                   name=f"telegram-typing:{self.tenant}")
        self._typing[chat_id] = task

        def done(finished: asyncio.Task, chat_id: str = chat_id) -> None:
            if self._typing.get(chat_id) is finished:
                self._typing.pop(chat_id, None)

        task.add_done_callback(done)

    def stop_typing(self, chat_id: str | None = None) -> None:
        for key in [chat_id] if chat_id is not None else list(self._typing):
            task = self._typing.pop(str(key), None)
            if task is not None:
                task.cancel()

    async def _busy(self, thread_key: str) -> bool:
        thread = await self.core.get_thread(thread_key)
        if thread is None:
            return False
        now = utcnow()
        leased = thread.lease_owner is not None and (thread.lease_until is None
                                                     or thread.lease_until > now)
        waiting = thread.pending_since is not None and (thread.available_at is None
                                                        or thread.available_at <= now)
        return leased or waiting

    async def _typing_loop(self, chat_id: str, thread_key: str) -> None:
        """"typing…" until the thread's run finishes (bus) or it is idle (store),
        at most TYPING_MAX_SECONDS. Best effort: any error just stops it."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + TYPING_MAX_SECONDS
        try:
            api = self.api()
            async with self.bus.subscribe(thread_key) as queue:
                while loop.time() < deadline and await self._busy(thread_key):
                    await api.send_chat_action(chat_id, "typing")
                    until = loop.time() + TYPING_REFRESH_SECONDS
                    while (left := until - loop.time()) > 0:
                        try:
                            message = await asyncio.wait_for(queue.get(), left)
                        except TimeoutError:
                            break
                        if message.type == "run_finished":
                            return
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            logger.debug("telegram typing stopped", exc_info=True)

    # ── outbound ───────────────────────────────────────────────────────────

    async def _reply(self, chat_id: str, text: str) -> None:
        """A short service reply (plain text). Failures are logged, never raised."""
        try:
            await self.api().send_message(chat_id, text)
        except TelegramError as exc:
            logger.warning("telegram reply failed", extra={
                "tenant": self.tenant, "error": str(exc)})

    async def send_markdown(self, chat_id: str, text: str, *,
                            delivery_key: str | None = None) -> int:
        """Send agent Markdown as Telegram messages (HTML, or plain when Telegram
        refuses the formatting). With a delivery key, parts already sent are skipped
        on a retry. Returns the parts sent; raises TelegramError."""
        api = self.api()
        sent = 0
        for index, (source, html) in enumerate(fmt.chunks(text)):
            part = f"{chat_id}:{index}"
            if delivery_key and await self.store.was_sent(delivery_key, part):
                continue
            try:
                await api.send_message(chat_id, html, parse_mode="HTML")
            except TelegramError as exc:
                if not exc.parse_error:
                    raise
                logger.info("telegram formatting refused; sending plain text",
                            extra={"tenant": self.tenant, "error": exc.description[:200]})
                plain = fmt.plain_text(html)
                if not plain.strip() or fmt.utf16_len(plain) > fmt.MAX_MESSAGE:
                    plain = source
                await api.send_message(chat_id, plain)
            if delivery_key:
                await self.store.mark_sent(delivery_key, part)
            sent += 1
        return sent


    async def send_attachments(self, chat_id: str, user_id: str,
                               attachments: list[dict[str, Any]], *,
                               delivery_key: str | None = None) -> int:
        """Send a run's shared files as documents, after its reply text, each with
        its download link as the caption. A file that is too large or refused by
        Telegram gets its link instead (a missing one: a pointer to the web app). Retryable failures raise TelegramError;
        files already sent (or noted) are skipped on the retry."""
        from .api import FileTooLarge
        from .sink import web_pointer

        api = self.api()
        sent = 0
        for attachment in attachments:
            file_id = str(attachment.get("file_id") or "")
            if not file_id:
                continue
            part = f"{chat_id}:file:{file_id}"
            if delivery_key and await self.store.was_sent(delivery_key, part):
                continue
            filename = str(attachment.get("filename") or "file")
            url = str(attachment.get("url") or "")  # a one-click link (file_links.py)
            meta = data = None
            if self.artifacts is not None:
                meta = await self.artifacts.get(file_id)
                if meta is not None and meta.user_id == user_id:
                    data = await self.artifacts.data(file_id)
            problem = None
            if data is None:
                problem = "could not be attached"
            else:
                try:
                    await api.send_document(chat_id, meta.filename, data, meta.content_type,
                                            caption=f"Download link: {url}" if url else "")
                except FileTooLarge:
                    problem = "is too large for Telegram"
                except TelegramError as exc:
                    if exc.retryable:
                        raise
                    problem = "could not be sent here"
                    logger.warning("telegram refused a document", extra={
                        "tenant": self.tenant, "error": exc.description[:200]})
            if problem:
                note = f"{filename} {problem}. " + (
                    f"Download it here: {url}" if url and data is not None else web_pointer(
                        self.web_url(), "Download it", self.app_name))
                await api.send_message(chat_id, note)
            if delivery_key:
                await self.store.mark_sent(delivery_key, part)
            sent += 1
        return sent


def _file_of(message: dict[str, Any]) -> tuple[str, str, str | None, int | None] | None:
    """(file id, file name, content type, size) of a photo or document."""
    photos = message.get("photo")
    if isinstance(photos, list) and photos:
        best = photos[-1]  # the largest size
        return (str(best.get("file_id")), f"telegram-photo-{message.get('message_id')}.jpg",
                "image/jpeg", best.get("file_size"))
    document = message.get("document")
    if isinstance(document, dict):
        return (str(document.get("file_id")),
                document.get("file_name") or f"telegram-file-{message.get('message_id')}",
                document.get("mime_type"), document.get("file_size"))
    return None
