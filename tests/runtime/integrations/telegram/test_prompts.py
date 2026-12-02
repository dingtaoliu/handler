"""Approvals and questions answered with Telegram buttons and replies."""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from handler.runtime.gateway import Gateway, GrantPolicy
from handler.runtime.gateway.api import decide_approval
from handler.runtime.gateway.questions import QuestionService
from handler.runtime.integrations.telegram.sink import TelegramSink
from handler.runtime.integrations.telegram.store import TelegramPrompt
from handler.runtime.auth import Principal
from handler.runtime.context import RunContext
from handler.runtime.server import thread_router
from handler.runtime.sinks import NOTIFICATION_CREATED, RUN_FINISHED, DomainEvent, Outbox
from handler.runtime.store.sqlite_users import User
from handler.runtime.gateway.questions import QuestionTools
from handler.runtime.types import (
    ApprovalStatus, Event, Lane, QuestionStatus, ThreadSpec, ThreadType,
)

from ...gateway.conftest import Tools
from ...workspaces.test_executor import FakeHarness, executor
from .conftest import DANNY_TG, ZHIJIAN_TG

KEY = f"chat:danny:tg-{DANNY_TG}"
AUTOMATION = "automation:daily"


@dataclass
class Clock:
    now: datetime = datetime.now(timezone.utc)

    def __call__(self) -> datetime:
        return self.now


@dataclass
class World:
    env: Any
    service: Any
    gateway: Gateway
    questions: QuestionService
    tools: Tools
    clock: Clock
    sink: TelegramSink

    @property
    def fake(self):
        return self.env.fake

    @property
    def store(self):
        return self.env.store

    async def poll(self):
        await self.service.poll_due("bot")

    async def say(self, text="please send it", user=DANNY_TG, **extra):
        self.fake.message(text, user=user, **extra)
        await self.poll()

    async def approval(self, thread_key=KEY, acting_as="danny"):
        result = await self.gateway.call(
            RunContext(run_id="run_1", thread_key=thread_key, user_id=acting_as,
                       acting_as=acting_as), "send_it", {"text": "quote to buyer@x.cn"})
        content: Any = result.content
        assert content["status"] == "pending_approval", content
        return content["approval_id"]

    async def question(self, thread_key=KEY, **args):
        args = {"question": "Which supplier?", "options": ["Acme", "Beta Steel"], **args}
        result = await self.gateway.call(
            RunContext(run_id="run_1", thread_key=thread_key, user_id="danny",
                       acting_as="danny"), "ask_user", args)
        content: Any = result.content
        return content["question_id"]

    async def finished(self, *, approvals=(), questions=(), trigger="telegram",
                       trigger_type="chat.message", thread_key=KEY, run_id="run_1"):
        event = DomainEvent(RUN_FINISHED, run_id, {
            "thread_key": thread_key, "thread_type": "chat", "owner_user_id": "danny",
            "run_id": run_id, "status": "completed", "text": "I need your OK first.",
            "error": None,
            "trigger": [{"id": "e1", "type": trigger_type, "source": trigger}],
            "approvals": [{"id": a} for a in approvals],
            "questions": [{"id": q} for q in questions]})
        if self.sink.accepts(event):
            await self.sink.deliver(event.payload())

    def press(self, prompt, choice, *, user=DANNY_TG, chat=None, token=None):
        token = token or prompt["reply_markup"]["inline_keyboard"][0][0][
            "callback_data"].split(":")[1]
        return self.fake.callback(f"p:{token}:{choice}", message_id=prompt["message_id"],
                                  user=user, chat=chat)

    def answers(self):
        return [c["text"] for c in self.fake.methods("answerCallbackQuery")]

    def edits(self):
        return self.fake.methods("editMessageText")


@pytest.fixture
async def world(env):
    store = env.store
    for user_id, role in (("danny", "member"), ("zhijian", "member"), ("root", "admin")):
        await store.create_user(User(user_id, user_id.title(), role))
    clock = Clock()
    emit = thread_router(store)
    questions = QuestionService(store, emit_event=emit, clock=clock)
    gateway = Gateway(store, GrantPolicy(), emit_event=emit, clock=clock)
    tools = Tools()
    gateway.register(tools)
    gateway.register(QuestionTools(questions))
    env.harness_name = "fake"
    service = env.make_service(users=store, gateway=gateway, questions=questions)
    env.service = service
    await env.enable(service)
    world = World(env, service, gateway, questions, tools, clock, TelegramSink(service))
    await world.say("/start")  # danny's chat is known
    await world.say("/start", user=ZHIJIAN_TG)
    env.fake.calls.clear()
    return world


def thread_events(world_, key=KEY):
    return world_.store.pending_events(key)


# ── approvals ───────────────────────────────────────────────────────────────

async def test_approve_from_telegram_and_the_run_continues_back_to_telegram(world, tmp_path):
    await world.say("please send the quote")
    approval_id = await world.approval()
    await world.finished(approvals=[approval_id])
    reply, prompt = world.fake.sent
    assert reply["text"] == "I need your OK first."  # no web-app pointer: buttons instead
    assert "Approval needed" in prompt["text"] and "<code>send_it</code>" in prompt["text"]
    assert "quote to buyer@x.cn" in prompt["text"]
    buttons = prompt["reply_markup"]["inline_keyboard"][0]
    assert [b["text"] for b in buttons] == ["Approve", "Deny"]
    assert all(len(b["callback_data"].encode()) <= 64 for b in buttons)
    assert approval_id not in buttons[0]["callback_data"]  # a token, not the id

    world.press(prompt, "y")
    await world.poll()
    approval = await world.store.get_approval(approval_id)
    assert approval.status == ApprovalStatus.EXECUTED and approval.decided_by == "danny"
    assert world.tools.calls == [{"text": "quote to buyer@x.cn"}]
    assert world.answers() == ["Approved by danny"]
    edit, = world.edits()
    assert edit["message_id"] == prompt["message_id"] and "reply_markup" not in edit
    assert edit["text"].endswith("<b>Approved by danny</b>")

    # approval.resolved is queued on the thread; the continued run answers in Telegram.
    pending = await world.store.pending_events(KEY)
    assert "approval.resolved" in [e.type for e in pending]
    world.fake.calls.clear()
    runner = executor(world.store, FakeHarness(), tmp_path)
    runner.outbox = Outbox(world.store, [world.sink])
    lease, = await world.store.claim("worker", Lane.INTERACTIVE, 1, 60)
    await runner.execute(lease)
    assert await runner.outbox.deliver_once() == 1
    assert [s["text"] for s in world.fake.sent] == ["recovered reply"]


async def test_deny(world):
    approval_id = await world.approval()
    await world.finished(approvals=[approval_id])
    world.press(world.fake.prompts()[0], "n")
    await world.poll()
    approval = await world.store.get_approval(approval_id)
    assert approval.status == ApprovalStatus.DENIED and approval.decided_by == "danny"
    assert world.tools.calls == []
    assert world.answers() == ["Denied by danny"]


async def test_presses_that_are_not_allowed_change_nothing(world):
    approval_id = await world.approval()
    await world.finished(approvals=[approval_id])
    prompt = world.fake.prompts()[0]
    world.press(prompt, "y", user=999)  # an unmapped Telegram user
    world.press(prompt, "y", user=ZHIJIAN_TG, chat=ZHIJIAN_TG)  # from another chat
    world.press(prompt, "y", token="0123456789ab")  # a made-up token
    world.fake.callback("p:../../apr_x:y", message_id=prompt["message_id"])  # garbage
    world.fake.callback(prompt["reply_markup"]["inline_keyboard"][0][0]["callback_data"],
                        message_id=prompt["message_id"] + 1)  # on another message
    await world.poll()
    assert (await world.store.get_approval(approval_id)).status == ApprovalStatus.PENDING
    assert world.answers() == ["You're not allowed to use this bot."] + [
        "This button is no longer valid."] * 4
    assert world.edits() == []


async def test_a_forged_prompt_still_needs_the_web_apps_permission(world):
    # zhijian can't see danny's chat thread, so the web app would refuse him: so
    # does Telegram, even with a prompt row pointing at danny's approval in his chat.
    approval_id = await world.approval()
    prompt = await world.service.store.add_prompt(TelegramPrompt(
        token="abcdefabcdef", kind="approval", ref_id=approval_id,
        chat_id=str(ZHIJIAN_TG), message_id=77, thread_key=KEY, text="x"))
    world.fake.callback(f"p:{prompt.token}:y", message_id=77, user=ZHIJIAN_TG)
    await world.poll()
    assert (await world.store.get_approval(approval_id)).status == ApprovalStatus.PENDING
    assert world.answers() == ["You can't decide this one."]
    # Nor is anyone offered an approval they couldn't decide.
    assert not await world.service.prompts.offer_approval(str(ZHIJIAN_TG), "zhijian",
                                                          approval_id)


async def test_expired_approval(world):
    approval_id = await world.approval()
    await world.finished(approvals=[approval_id])
    world.clock.now += timedelta(days=30)
    world.press(world.fake.prompts()[0], "y")
    await world.poll()
    assert (await world.store.get_approval(approval_id)).status == ApprovalStatus.EXPIRED
    assert world.answers() == ["Expired"] and world.tools.calls == []
    assert world.edits()[0]["text"].endswith("<b>Expired</b>")


async def test_already_decided_in_the_web_app(world):
    approval_id = await world.approval()
    await world.finished(approvals=[approval_id])
    await decide_approval(world.gateway, world.store, approval_id,
                          Principal("danny", "member", "user_token"), approve=False)
    world.press(world.fake.prompts()[0], "y")
    await world.poll()
    assert world.answers() == ["Already denied by danny"]
    assert world.tools.calls == []
    assert world.edits()[0]["text"].endswith("<b>Already denied by danny</b>")


async def test_web_decision_updates_the_telegram_message(world):
    approval_id = await world.approval()
    await world.finished(approvals=[approval_id])
    await decide_approval(world.gateway, world.store, approval_id,
                          Principal("root", "admin", "user_token"), approve=True)
    # The decision resumes the thread; its run.finished closes the prompt.
    await world.finished(trigger="gateway", trigger_type="approval.resolved", run_id="run_2")
    edit, = world.edits()
    assert edit["text"].endswith("<b>Approved by root</b>")
    world.press(world.fake.prompts()[0], "n")  # a stale press afterwards
    await world.poll()
    assert world.answers() == ["Already approved by root"]
    assert len(world.edits()) == 1  # closed once


async def test_a_retried_reply_does_not_send_the_prompt_twice(world):
    approval_id = await world.approval()
    await world.finished(approvals=[approval_id])
    await world.finished(approvals=[approval_id])
    assert len(world.fake.prompts()) == 1


# ── questions ───────────────────────────────────────────────────────────────

async def test_question_options_as_buttons(world):
    await world.say("order the bars")  # the thread exists, as when a run asks
    question_id = await world.question()
    await world.finished(questions=[question_id])
    prompt, = world.fake.prompts()
    assert "Which supplier?" in prompt["text"]
    assert [row[0]["text"] for row in prompt["reply_markup"]["inline_keyboard"]] == [
        "Acme", "Beta Steel"]
    world.press(prompt, "1")
    await world.poll()
    question = await world.store.get_question(question_id)
    assert question.status == QuestionStatus.ANSWERED
    assert question.answer["option_id"] == "o2" and question.answered_by == "danny"
    assert world.answers() == ["Answered by danny: Beta Steel"]
    assert "question.answered" in [e.type for e in await world.store.pending_events(KEY)]
    world.press(prompt, "9")  # no such option
    await world.poll()
    assert world.answers()[-1] == "This button is no longer valid."


async def test_typed_answer_is_a_reply_to_the_question(world):
    question_id = await world.question(allow_text=True)
    await world.finished(questions=[question_id])
    prompt, = world.fake.prompts()
    assert "reply to this message" in prompt["text"]
    before = len(await world.store.pending_events(KEY))
    # A plain message while the question waits is an ordinary chat message.
    await world.say("unrelated: what's the weather?")
    assert len(await world.store.pending_events(KEY)) == before + 1
    assert (await world.store.get_question(question_id)).status == QuestionStatus.PENDING
    # A reply to the question's message answers it.
    await world.say("Gamma, they are cheaper",
                    reply_to_message={"message_id": prompt["message_id"]})
    question = await world.store.get_question(question_id)
    assert question.answer["text"] == "Gamma, they are cheaper"
    assert world.fake.sent[-1]["text"] == "Answered by danny: Gamma, they are cheaper"
    events = [e for e in await world.store.pending_events(KEY) if e.type == "chat.message"]
    assert "Gamma, they are cheaper" not in [e.payload["text"] for e in events]
    # Replying again: already answered, still not a chat message.
    await world.say("Delta", reply_to_message={"message_id": prompt["message_id"]})
    assert world.fake.sent[-1]["text"].startswith("Already answered by danny")


async def test_reply_to_an_options_only_question_is_refused_not_forwarded(world):
    question_id = await world.question()
    await world.finished(questions=[question_id])
    prompt, = world.fake.prompts()
    before = len(await world.store.pending_events(KEY))
    await world.say("Gamma", reply_to_message={"message_id": prompt["message_id"]})
    assert (await world.store.get_question(question_id)).status == QuestionStatus.PENDING
    assert "not free text" in world.fake.sent[-1]["text"]
    assert len(await world.store.pending_events(KEY)) == before


async def test_question_on_a_shared_thread_comes_with_buttons(world):
    await world.store.put(Event("automation.fired", "scheduler", {"prompt": "x"}, "seed",
                                thread_key=AUTOMATION),
                          ThreadSpec(AUTOMATION, ThreadType.AUTOMATION, Lane.BACKGROUND,
                                     harness="fake"))
    question_id = await world.question(thread_key=AUTOMATION)
    await world.sink.deliver(DomainEvent(NOTIFICATION_CREATED, "ntf_q", {
        "recipients": ["danny", "zhijian"], "message": "Question: Which supplier?",
        "thread_key": AUTOMATION, "run_id": "run_1", "thread_title": "Daily"}).payload())
    prompts = world.fake.prompts()
    assert {p["chat_id"] for p in prompts} == {str(DANNY_TG), str(ZHIJIAN_TG)}
    assert not [s for s in world.fake.sent if "Notification" in s["text"]]
    # zhijian answers; danny's copy is closed when the automation resumes.
    zhijian = next(p for p in prompts if p["chat_id"] == str(ZHIJIAN_TG))
    world.press(zhijian, "0", user=ZHIJIAN_TG, chat=ZHIJIAN_TG)
    await world.poll()
    assert (await world.store.get_question(question_id)).answered_by == "zhijian"
    await world.finished(trigger="gateway", trigger_type="question.answered",
                         thread_key=AUTOMATION, run_id="run_3")
    assert {e["chat_id"] for e in world.edits()} == {str(DANNY_TG), str(ZHIJIAN_TG)}
    assert all(e["text"].endswith("<b>Answered by zhijian: Acme</b>") for e in world.edits())
