"""The Telegram sink: chat replies and notifications, through the tenant's outbox.

- `run.finished` on a Telegram chat thread (`chat:<user>:tg-<chat id>…`) goes back
  to that chat when the run answered something from Telegram: a trigger event came
  from Telegram, or the run continued the thread on its own (an approval resolved,
  a question answered). A message typed into the same thread in the web app is
  answered in the web app only. Approvals and questions the run left waiting are
  sent as their own messages with buttons (prompts.py). Files the run shared
  (`attachments`: write_file with visibility shared, share_file) follow the text
  as documents (sendDocument). Any run resumed by a
  decision (approval.resolved, question.answered) also closes the thread's open
  prompts, so a decision made in the web app shows in Telegram.
- Per-instance bots deliver `notification.created` (the `notify` tool, automations,
  question notices) to each recipient's private chat. A reply covers notifications
  from a recipient's own Telegram thread. The shared Crontal bot only
  delivers notifications back to their originating Telegram chat.
  A question notice comes with the question's buttons when the recipient may answer
  it (approvals raise no notification, so those on other threads stay in the web app).

Delivery retries follow the outbox (RetryPolicy); parts already sent are not sent
again (TelegramStore.telegram_sent). Telegram's refusals that never pass (a blocked
bot, a deleted chat, a bad request) dead-letter at once.
"""

from __future__ import annotations

import logging
from typing import Any

from ...sinks import NOTIFICATION_CREATED, RUN_FINISHED, DeliveryError, DomainEvent, RetryPolicy
from .api import TelegramError
from .service import THREAD_KEY, TelegramService

logger = logging.getLogger("handler.runtime.telegram")

MAX_ERROR_CHARS = 200
DECISION_EVENTS = ("approval.resolved", "question.answered")


def from_telegram(trigger: list[dict[str, Any]]) -> bool:
    """Whether a run on a Telegram thread answers Telegram (see the module doc)."""
    if any(item.get("source") == "telegram" for item in trigger):
        return True
    return not any(item.get("type") == "chat.message" for item in trigger)


def web_pointer(url: str, what: str, app_name: str = "the Handler web app") -> str:
    if url:
        return f"{what} in the web app: {url}/app#chat"
    return f"{what} in {app_name}."


def compose_reply(data: dict[str, Any], web_url: str, *, buttons: bool = False,
                  app_name: str = "the Handler web app") -> str:
    """The Markdown sent for a finished run ("" when there is nothing to say). With
    `buttons`, waiting approvals and questions are left out: each is sent as its
    own message with buttons (prompts.py)."""
    parts: list[str] = []
    if data.get("status") == "completed":
        if text := str(data.get("text") or "").strip():
            parts.append(text)
    else:
        error = " ".join(str(data.get("error") or "unknown error").split())
        if len(error) > MAX_ERROR_CHARS:
            error = error[:MAX_ERROR_CHARS - 1] + "…"
        parts.append(f"Sorry, that didn't work ({error}). "
                     + web_pointer(web_url, "You can retry it", app_name))
    if buttons:
        return "\n\n".join(parts)
    approvals = data.get("approvals") or []
    for approval in approvals:
        what = approval.get("summary") or approval.get("tool") or "an action"
        parts.append(f"**Waiting for your approval:** {what}")
    questions = data.get("questions") or []
    for question in questions:
        line = f"**Question:** {question.get('question') or ''}"
        options = [str(o) for o in question.get("options") or [] if o]
        if options:
            line += "\nOptions: " + " / ".join(options)
        parts.append(line)
    if approvals:
        parts.append(web_pointer(web_url, "Approve or decline it", app_name))
    elif questions:
        parts.append(web_pointer(web_url, "Answer it", app_name))
    return "\n\n".join(parts)


class TelegramSink:
    name = "telegram"

    def __init__(self, service: TelegramService, *, retry: RetryPolicy | None = None) -> None:
        self.service = service
        self.retry = retry or RetryPolicy()

    def accepts(self, event: DomainEvent) -> bool:
        config = self.service.config
        if not self.service.token or (config is not None and not config.enabled):
            return False
        if self.service.shared is not None and config is not None and not config.users:
            return False  # shared bot: nobody in this tenant is linked
        if event.type == RUN_FINISHED:
            trigger = event.data.get("trigger") or []
            if (THREAD_KEY.match(str(event.data.get("thread_key") or ""))
                    and from_telegram(trigger)):
                return True
            # A decision resumed a thread: its Telegram prompts may need closing.
            return any(item.get("type") in DECISION_EVENTS for item in trigger)
        if event.type != NOTIFICATION_CREATED:
            return False
        if self.service.shared is None:
            return True
        origin = THREAD_KEY.match(str(event.data.get("origin_thread_key") or ""))
        return origin is not None and (config is None or origin["user"] in config.users.values())

    async def deliver(self, payload: dict[str, Any]) -> None:
        config = await self.service.load_config()
        if not self.service.active(config):
            return  # switched off since it was queued: nothing to send
        try:
            if payload.get("type") == RUN_FINISHED:
                await self.service.prompts.refresh(str(payload["data"].get("thread_key")))
                await self._reply(payload, config)
            elif payload.get("type") == NOTIFICATION_CREATED:
                await self._notification(payload, config)
        except TelegramError as exc:
            raise DeliveryError(str(exc), retryable=exc.retryable) from None

    def _buttons(self) -> bool:
        return self.service.gateway is not None and self.service.questions is not None

    async def _linked_chat(self, chat_id: str, user_id: str, config: Any) -> bool:
        chat = await self.service.store.get_chat(chat_id)
        return (chat is not None and chat.user_id == user_id
                and config.users.get(chat.telegram_user_id) == user_id)

    async def _reply(self, payload: dict[str, Any], config: Any) -> None:
        data = payload["data"]
        match = THREAD_KEY.match(str(data.get("thread_key") or ""))
        if match is None or not from_telegram(data.get("trigger") or []):
            return
        user_id, chat_id = match["user"], match["chat"]
        if not await self._linked_chat(chat_id, user_id, config):
            return  # the chat is no longer this user's (mapping changed)
        self.service.stop_typing(chat_id)
        buttons = self._buttons()
        text = compose_reply(data, self.service.web_url(config), buttons=buttons,
                             app_name=self.service.app_name)
        if text:
            await self.service.send_markdown(chat_id, text, delivery_key=payload["key"])
        if data.get("status") == "completed" and data.get("attachments"):
            await self.service.send_attachments(chat_id, user_id, data["attachments"],
                                                delivery_key=payload["key"])
        if buttons:
            prompts = self.service.prompts
            for approval in data.get("approvals") or []:
                if approval.get("id"):
                    await prompts.offer_approval(chat_id, user_id, approval["id"])
            for question in data.get("questions") or []:
                if question.get("id"):
                    await prompts.offer_question(chat_id, user_id, question["id"])

    async def _pending_questions(self, data: dict[str, Any]) -> list[Any]:
        """The questions a notification announces: pending ones its run asked."""
        thread_key, run_id = data.get("thread_key"), data.get("run_id")
        if not (self._buttons() and thread_key and run_id):
            return []
        from ...types import QuestionStatus

        lister = getattr(self.service.core, "list_questions", None)
        if lister is None:
            return []
        return [q for q in await lister(QuestionStatus.PENDING, 20, thread_key)
                if q.run_id == run_id]

    async def _notification(self, payload: dict[str, Any], config: Any) -> None:
        data = payload["data"]
        message = str(data.get("message") or "")
        if self.service.shared is not None:
            origin = THREAD_KEY.match(str(data.get("origin_thread_key") or ""))
            if origin and await self._linked_chat(origin["chat"], origin["user"], config):
                await self.service.send_markdown(origin["chat"], message, delivery_key=payload["key"])
            return

        recipients = data.get("recipients")
        mapped = list(dict.fromkeys(config.users.values()))
        users = mapped if recipients == "all" else [
            u for u in dict.fromkeys(recipients or []) if u in mapped]
        own = THREAD_KEY.match(str(data.get("thread_key") or ""))
        title = data.get("thread_title")
        text = "**Notification**" + (f" ({title})" if title else "") + "\n\n" + message
        questions = await self._pending_questions(data)
        for user_id in users:
            if own is not None and own["user"] == user_id and data.get("run_id"):
                continue  # from the user's own Telegram chat: the run's reply covers it
            chat = await self.service.store.chat_for_user(user_id)
            if chat is None or config.users.get(chat.telegram_user_id) != user_id:
                continue  # they haven't written to the bot yet
            offered = False
            for question in questions:  # with buttons, where they may answer it
                offered |= await self.service.prompts.offer_question(
                    chat.chat_id, user_id, question.id)
                offered |= (await self.service.store.prompt_for(
                    chat.chat_id, question.id)) is not None
            if offered and message.startswith("Question:"):
                continue  # the question's own message says it all
            await self.service.send_markdown(chat.chat_id, text, delivery_key=payload["key"])
