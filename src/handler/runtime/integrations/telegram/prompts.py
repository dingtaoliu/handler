"""Approvals and `ask_user` questions in Telegram, with inline buttons.

A prompt is one Telegram message for one approval or question in one chat: the
approval (summary, tool, key arguments) with Approve / Deny, or the question with
a button per option. The buttons' callback data is `p:<token>:<choice>` (at most
17 bytes): the token is random and maps, in this tenant's own table, to the
approval/question and the chat and message it was sent to. A press is honoured
only from that chat and message, by a mapped Telegram user, and then goes through
the web API's own decision functions (gateway/api.py `decide_approval`,
`answer_question`) as the mapped Handler user, so the web app's rules apply
unchanged: who can see the thread may decide, the first decision wins, an expired
one is refused.

A question that takes free text is answered by *replying* (Telegram's reply) to its
message; a reply to a question message is always an answer attempt and never a new
chat message. Any other message is an ordinary chat message.

Once decided (here, in the web app, or by expiry) the message is edited to show the
outcome and loses its buttons: here at once; otherwise when the decision resumes the
thread and its `run.finished` reaches the sink (`refresh`).
"""

from __future__ import annotations

import html
import json
import logging
import re
import secrets
from typing import TYPE_CHECKING, Any

from ...auth import Principal, can_see_thread
from ...types import ApprovalStatus, QuestionStatus, utcnow
from .api import TelegramError
from .store import TelegramPrompt

if TYPE_CHECKING:  # pragma: no cover
    from .service import TelegramService

logger = logging.getLogger("handler.runtime.telegram")

CALLBACK = re.compile(r"^p:(?P<token>[0-9a-f]{12}):(?P<choice>y|n|\d{1,2})$")
MAX_ARGS_SHOWN = 6
MAX_ARG_CHARS = 120
MAX_LABEL_CHARS = 60
NOT_VALID = "This button is no longer valid."
NOT_ALLOWED = "You can't decide this one."


def _esc(text: Any) -> str:
    return html.escape(str(text), quote=False)


def _clip(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def approval_text(approval: Any) -> str:
    lines = ["<b>Approval needed</b>"]
    if approval.reason:
        lines.append(_esc(_clip(approval.reason, 500)))
    lines.append(f"Tool: <code>{_esc(approval.tool)}</code>")
    args = approval.args if isinstance(approval.args, dict) else {}
    for key, value in list(args.items())[:MAX_ARGS_SHOWN]:
        shown = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False,
                                                                default=str)
        lines.append(f"<code>{_esc(_clip(str(key), 40))}</code>: "
                     f"{_esc(_clip(shown, MAX_ARG_CHARS))}")
    if len(args) > MAX_ARGS_SHOWN:
        lines.append(f"<i>… and {len(args) - MAX_ARGS_SHOWN} more</i>")
    return "\n".join(lines)


def question_text(question: Any) -> str:
    lines = ["<b>Question</b>", _esc(_clip(question.question, 1500))]
    if question.untrusted:
        lines.append("<i>Asked while handling outside input: check before answering.</i>")
    if question.allow_text:
        lines.append("<i>Or reply to this message with your own answer.</i>")
    return "\n".join(lines)


def approval_outcome(approval: Any, *, already: bool = False) -> str:
    who = approval.decided_by or "someone"
    status = approval.status
    if status == ApprovalStatus.EXPIRED:
        return "Expired"
    if status == ApprovalStatus.DENIED:
        verb = "denied"
    elif status in (ApprovalStatus.APPROVED, ApprovalStatus.EXECUTED,
                    ApprovalStatus.FAILED):
        verb = "approved"
    else:
        return "Pending"
    text = (f"Already {verb} by {who}" if already else f"{verb.capitalize()} by {who}")
    if status == ApprovalStatus.FAILED:
        text += " (the action failed)"
    return text


def question_outcome(question: Any, *, already: bool = False) -> str:
    status = question.status
    if status == QuestionStatus.EXPIRED:
        return "Expired"
    if status == QuestionStatus.CANCELED:
        return "Canceled"
    if status != QuestionStatus.ANSWERED:
        return "Pending"
    answer = question.answer or {}
    said = answer.get("label") or ""
    if answer.get("text"):
        said = f"{said} ({answer['text']})" if said else answer["text"]
    who = question.answered_by or "someone"
    prefix = f"Already answered by {who}" if already else f"Answered by {who}"
    return f"{prefix}: {_clip(str(said), 200)}" if said else prefix


class Prompts:
    def __init__(self, service: TelegramService) -> None:
        self.service = service

    @property
    def core(self) -> Any:
        return self.service.core

    async def principal(self, user_id: str) -> Principal | None:
        """The mapped Handler user as the web API would see them signed in."""
        users = self.service.users
        if users is None:
            return Principal(user_id, "member", "telegram")
        user = await users.get_user(user_id)
        if user is None or getattr(user, "disabled", False):
            return None
        return Principal(user.id, user.role, "telegram")

    # ── sending ────────────────────────────────────────────────────────────

    async def offer_approval(self, chat_id: str, user_id: str, approval_id: str) -> bool:
        """Send the approval with buttons if it is pending, the user may decide it,
        and it wasn't sent to this chat yet. Returns whether a message was sent."""
        approval = await self.core.get_approval(approval_id)
        if approval is None or approval.status != ApprovalStatus.PENDING:
            return False
        if not await self._may_see(user_id, approval.thread_key):
            return False
        return await self._send(chat_id, "approval", approval.id, approval.thread_key,
                                approval_text(approval), lambda token: [[
                                    {"text": "Approve", "callback_data": f"p:{token}:y"},
                                    {"text": "Deny", "callback_data": f"p:{token}:n"}]])

    async def offer_question(self, chat_id: str, user_id: str, question_id: str) -> bool:
        question = await self.core.get_question(question_id)
        if question is None or question.status != QuestionStatus.PENDING:
            return False
        if not await self._may_see(user_id, question.thread_key):
            return False
        return await self._send(
            chat_id, "question", question.id, question.thread_key, question_text(question),
            lambda token: [[{"text": _clip(str(o.get("label") or o.get("id")),
                                           MAX_LABEL_CHARS),
                             "callback_data": f"p:{token}:{index}"}]
                           for index, o in enumerate(question.options[:20])])

    async def _may_see(self, user_id: str, thread_key: str) -> bool:
        principal = await self.principal(user_id)
        return principal is not None and can_see_thread(principal, thread_key)

    async def _send(self, chat_id: str, kind: str, ref_id: str, thread_key: str, text: str,
                    buttons) -> bool:
        now = utcnow().isoformat()
        prompt = await self.service.store.add_prompt(TelegramPrompt(
            token=secrets.token_hex(6), kind=kind, ref_id=ref_id, chat_id=str(chat_id),
            message_id=None, thread_key=thread_key, text=text, created_at=now,
            updated_at=now))
        if prompt.message_id is not None:
            return False  # already sent to this chat
        sent = await self.service.api().send_message(chat_id, prompt.text, "HTML",
                                                     buttons(prompt.token))
        await self.service.store.set_prompt_message(prompt.token, sent["message_id"])
        return True

    # ── deciding ───────────────────────────────────────────────────────────

    async def handle_callback(self, query: dict[str, Any], config: Any) -> None:
        query_id = str(query.get("id", ""))
        sender = query.get("from") or {}
        message = query.get("message") or {}
        chat_id = str((message.get("chat") or {}).get("id", ""))
        user_id = config.users.get(str(sender.get("id", "")))
        if not user_id:
            await self._answer(query_id, "You're not allowed to use this bot.")
            return
        match = CALLBACK.match(str(query.get("data") or ""))
        prompt = await self.service.store.get_prompt(match["token"]) if match else None
        if (match is None or prompt is None or prompt.chat_id != chat_id
                or prompt.message_id != message.get("message_id")):
            await self._answer(query_id, NOT_VALID)
            return
        principal = await self.principal(user_id)
        if principal is None:
            await self._answer(query_id, NOT_ALLOWED)
            return
        choice = match["choice"]
        if prompt.kind == "approval" and choice in ("y", "n"):
            outcome = await self._decide_approval(prompt, principal, choice == "y")
        elif prompt.kind == "question" and choice.isdigit():
            outcome = await self._answer_question(prompt, principal, option=int(choice))
        else:
            outcome = None
        if outcome is None:
            await self._answer(query_id, NOT_VALID)
            return
        text, final = outcome
        await self._answer(query_id, text)
        if final:
            await self.close(prompt, text)

    async def handle_reply(self, prompt: TelegramPrompt, user_id: str, chat_id: str,
                           text: str | None) -> None:
        """A reply to a question's message: its free-text answer."""
        principal = await self.principal(user_id)
        if principal is None:
            await self.service._reply(chat_id, NOT_ALLOWED)
            return
        if not (text or "").strip():
            await self.service._reply(chat_id, "Reply with text to answer the question.")
            return
        outcome = await self._answer_question(prompt, principal, text=text)
        if outcome is None:
            await self.service._reply(chat_id, NOT_VALID)
            return
        message, final = outcome
        if final:
            await self.close(prompt, message)
        await self.service._reply(chat_id, message)

    async def _decide_approval(self, prompt: TelegramPrompt, principal: Principal,
                               approve: bool) -> tuple[str, bool] | None:
        from ...gateway.api import DecisionRefused, decide_approval

        gateway = self.service.gateway
        if gateway is None:
            return None
        try:
            decided = await decide_approval(gateway, self.core, prompt.ref_id, principal,
                                            approve=approve)
        except DecisionRefused as exc:
            if exc.status == 404:
                return (NOT_ALLOWED, False)
            current = await self.core.get_approval(prompt.ref_id)
            if current is None:
                return None
            return (approval_outcome(current, already=True), True)
        return (approval_outcome(decided), True)

    async def _answer_question(self, prompt: TelegramPrompt, principal: Principal, *,
                               option: int | None = None,
                               text: str | None = None) -> tuple[str, bool] | None:
        from ...gateway.api import DecisionRefused, answer_question

        questions = self.service.questions
        question = await self.core.get_question(prompt.ref_id)
        if questions is None or question is None:
            return None
        option_id = None
        if option is not None:
            if option >= len(question.options):
                return None
            option_id = question.options[option].get("id")
        try:
            answered = await answer_question(questions, self.core, prompt.ref_id, principal,
                                             option_id=option_id, text=text)
        except DecisionRefused as exc:
            if exc.status == 404:
                return (NOT_ALLOWED, False)
            if exc.status == 422:
                return (exc.detail[:1].upper() + exc.detail[1:] + ".", False)
            current = await self.core.get_question(prompt.ref_id)
            return (question_outcome(current or question, already=True), True)
        return (question_outcome(answered), True)

    async def _answer(self, query_id: str, text: str) -> None:
        try:
            await self.service.api().answer_callback_query(query_id, text)
        except TelegramError as exc:  # e.g. "query is too old" after a slow action
            logger.info("telegram callback answer failed", extra={
                "tenant": self.service.tenant, "error": str(exc)})

    async def close(self, prompt: TelegramPrompt, outcome: str) -> None:
        """Show the outcome on the prompt's message and drop its buttons (once)."""
        if not await self.service.store.close_prompt(prompt.token):
            return
        if prompt.message_id is None:
            return
        try:
            await self.service.api().edit_message_text(
                prompt.chat_id, prompt.message_id,
                f"{prompt.text}\n\n<b>{_esc(outcome)}</b>", "HTML")
        except TelegramError as exc:  # deleted, too old to edit, ...: the record stands
            logger.info("telegram prompt edit failed", extra={
                "tenant": self.service.tenant, "error": str(exc)})

    async def refresh(self, thread_key: str) -> int:
        """Close this thread's prompts whose approval/question was decided elsewhere
        (the web app, another chat, expiry). Returns how many were closed."""
        closed = 0
        for prompt in await self.service.store.open_prompts(thread_key):
            if prompt.kind == "approval":
                approval = await self.core.get_approval(prompt.ref_id)
                if approval is None or approval.status == ApprovalStatus.PENDING:
                    continue
                outcome = approval_outcome(approval)
            else:
                question = await self.core.get_question(prompt.ref_id)
                if question is None or question.status == QuestionStatus.PENDING:
                    continue
                outcome = question_outcome(question)
            await self.close(prompt, outcome)
            closed += 1
        return closed
