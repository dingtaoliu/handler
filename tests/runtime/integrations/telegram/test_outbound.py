"""Outbound: replies to Telegram chats, splitting, formatting, notifications."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from handler.runtime.harness.base import HarnessError
from handler.runtime.integrations.telegram.format import chunks, to_html, utf16_len
from handler.runtime.integrations.telegram.sink import TelegramSink, compose_reply
from handler.runtime.sinks import (
    NOTIFICATION_CREATED, RUN_FINISHED, DeliveryError, DomainEvent, Outbox,
)
from handler.runtime.types import Event, Lane, ThreadSpec, ThreadType

from ...workspaces.test_executor import FakeHarness, executor
from .conftest import DANNY_TG, ZHIJIAN_TG

KEY = f"chat:danny:tg-{DANNY_TG}"


def finished(text="Done.", *, key=KEY, trigger_source="telegram", status="completed",
             **data) -> DomainEvent:
    return DomainEvent(RUN_FINISHED, data.pop("run_id", "run_1"), {
        "thread_key": key, "thread_type": "chat", "owner_user_id": "danny",
        "run_id": "run_1", "status": status, "text": text, "error": data.pop("error", None),
        "trigger": [{"id": "evt_1", "type": "chat.message", "source": trigger_source}],
        "approvals": data.pop("approvals", []), "questions": data.pop("questions", []),
        **data})


def notification(message="Report ready", recipients=("danny",), thread_key="automation:x",
                 run_id="run_9", key="ntf_1") -> DomainEvent:
    return DomainEvent(NOTIFICATION_CREATED, key, {
        "id": key, "instance": "main", "recipients": recipients if recipients == "all"
        else list(recipients), "message": message, "thread_key": thread_key,
        "run_id": run_id, "thread_type": "automation", "thread_title": "Daily report"})


async def known_chat(env, user=DANNY_TG, text="/start"):
    env.fake.message(text, user=user)
    await env.service.poll_due("bot")
    env.fake.calls.clear()


@pytest.fixture
async def ready(env):
    await env.enable()
    await known_chat(env)
    return env


# ── formatting ──────────────────────────────────────────────────────────────

def test_markdown_becomes_telegram_html():
    html = to_html("## Plan\n**Ship** it *today* with `a<b` & [docs](https://x.io/?a=1&b=2)\n"
                   "- one\n```python\nif a < b:\n    pass\n```")
    assert html == ("<b>Plan</b>\n<b>Ship</b> it <i>today</i> with <code>a&lt;b</code> &amp; "
                    '<a href="https://x.io/?a=1&amp;b=2">docs</a>\n• one\n'
                    '<pre><code class="language-python">if a &lt; b:\n    pass</code></pre>')
    assert to_html("snake_case 2*3*4") == "snake_case 2*3*4"


def test_long_text_is_split_within_the_limit_and_fences_reopened():
    text = "intro\n```\n" + "\n".join(f"line {i}" for i in range(2000)) + "\n```\nend"
    parts = chunks(text)
    assert len(parts) > 3
    for source, html in parts:
        assert utf16_len(html) <= 4096 and utf16_len(source) <= 4096
        assert source.count("```") % 2 == 0  # every piece's code block is closed
    joined = "\n".join(source for source, _ in parts)
    assert "line 0" in joined and "line 1999" in joined and joined.endswith("end")
    assert len(chunks("y" * 9000)) == 3  # one long line is cut hard
    assert all(utf16_len(h) <= 4096 for _, h in chunks("😀" * 5000))


def test_table_rows_wrap_and_keep_inline_formatting():
    assert to_html(
        "| Supplier | Quote |\n| :--- | ---: |\n| A \\| B | **$10** |"
    ) == "Supplier · Quote\nA | B · <b>$10</b>"


# ── replies ─────────────────────────────────────────────────────────────────

async def test_reply_goes_back_to_the_chat_as_html(ready):
    sink = TelegramSink(ready.service)
    event = finished("**Done.** See `notes.txt`.")
    assert sink.accepts(event)
    await sink.deliver(event.payload())
    sent, = ready.fake.sent
    sent.pop("message_id")
    assert sent == {"chat_id": str(DANNY_TG), "parse_mode": "HTML",
                    "text": "<b>Done.</b> See <code>notes.txt</code>.",
                    "link_preview_options": {"is_disabled": True}}


async def test_formatting_refused_falls_back_to_plain_text(ready):
    ready.fake.reject_html = True
    await TelegramSink(ready.service).deliver(
        finished("**Done** <weird> · [Quote](https://x.io/?a=1&b=2)").payload()
    )
    html, plain = ready.fake.sent
    assert html["parse_mode"] == "HTML"
    assert "parse_mode" not in plain
    assert plain["text"] == "Done <weird> · Quote (https://x.io/?a=1&b=2)"


async def test_long_reply_is_split_and_a_retry_sends_only_what_is_missing(ready):
    sink = TelegramSink(ready.service)
    text = "\n".join(f"paragraph {i} " + "x" * 80 for i in range(120))
    payload = finished(text).payload()
    parts = len(chunks(text))
    assert parts >= 3
    original = ready.fake.handle
    count = {"n": 0}

    def flaky(request):  # Telegram fails the second part once
        if request.url.path.endswith("/sendMessage"):
            count["n"] += 1
            if count["n"] == 2:
                return ready.fake._error(502, "Bad Gateway")
        return original(request)

    ready.service.transport = httpx.MockTransport(flaky)
    with pytest.raises(DeliveryError) as raised:
        await sink.deliver(payload)
    assert raised.value.retryable
    await sink.deliver(payload)  # the retry sends only the parts still missing
    texts = [params["text"] for params in ready.fake.sent]
    assert len(texts) == len(set(texts)) == parts  # each part delivered once
    assert count["n"] == parts + 1  # the one failed attempt was retried
    assert texts[0].startswith("paragraph 0") and "paragraph 119" in texts[-1]


async def test_shared_files_follow_the_reply_once_even_on_retry(ready):
    from handler.runtime.artifacts import ArtifactStore
    from handler.runtime.files import LocalFileStore

    artifacts = ArtifactStore(LocalFileStore(ready.tmp_path / "durable"))
    ready.service.artifacts = artifacts
    pdf = await artifacts.save("danny", "报价单.pdf", b"%PDF-1.4 test", "application/pdf")
    other = await artifacts.save("zhijian", "secret.pdf", b"%PDF-1.4 other", "application/pdf")
    attachments = [{"file_id": m.id, "filename": m.filename, "content_type": m.content_type,
                    "size": m.size} for m in (pdf, other)]
    payload = finished("Here is the PDF.", attachments=attachments).payload()
    sink = TelegramSink(ready.service)
    ready.fake.fail("sendDocument", 502, "Bad Gateway")  # the first upload fails once
    with pytest.raises(DeliveryError) as raised:
        await sink.deliver(payload)
    assert raised.value.retryable
    await sink.deliver(payload)
    await sink.deliver(payload)  # a redelivery sends nothing again
    texts = [params["text"] for params in ready.fake.sent]
    assert texts[0] == "Here is the PDF."
    # Another user's file is never uploaded here: a note points to the web app.
    assert len(texts) == 2 and texts[1].startswith("secret.pdf could not be attached.")
    attempts = ready.fake.methods("sendDocument")
    assert len(attempts) == 2  # one failure, one success
    document = attempts[-1]["document"]
    assert document == {"filename": "报价单.pdf", "content_type": "application/pdf",
                        "data": b"%PDF-1.4 test"}
    assert attempts[-1]["chat_id"] == str(DANNY_TG)


async def test_only_telegram_originated_runs_are_answered_there(ready):
    sink = TelegramSink(ready.service)
    assert sink.accepts(finished())
    assert not sink.accepts(finished(trigger_source="web"))  # typed in the web app
    continuation = finished()
    continuation.data["trigger"] = [{"id": "e", "type": "approval.resolved",
                                     "source": "gateway"}]
    assert sink.accepts(continuation)  # the run resumed after an approval
    assert not sink.accepts(finished(key="chat:danny:abc123"))  # a web chat
    await ready.enable(enabled=False)
    assert not sink.accepts(finished())


async def test_reply_is_dropped_when_the_chat_is_no_longer_the_users(ready):
    await ready.enable(users={str(DANNY_TG): "zhijian"})
    await TelegramSink(ready.service).deliver(finished().payload())
    assert ready.fake.sent == []


async def test_failed_run_and_waiting_approvals_and_questions_are_announced(ready):
    text = compose_reply(finished(status="failed", error="HarnessError: model overloaded",
                                  text="").data, "https://handler.example")
    assert "didn't work (HarnessError: model overloaded)" in text
    assert "https://handler.example/app#chat" in text
    data = finished("I need your OK first.", approvals=[
        {"id": "apr_1", "tool": "mail_send", "summary": "Send the quote to buyer@x.cn"}],
        questions=[{"id": "q_1", "question": "Which supplier?", "options": ["A", "B"]}]).data
    await TelegramSink(ready.service).deliver(finished(**{
        k: v for k, v in data.items() if k in ("approvals", "questions")},
        text="I need your OK first.").payload())
    sent, = ready.fake.sent
    assert "I need your OK first." in sent["text"]
    assert "Waiting for your approval:</b> Send the quote to buyer@x.cn" in sent["text"]
    assert "Which supplier?" in sent["text"] and "Options: A / B" in sent["text"]
    assert "Approve or decline it in the web app: https://handler.example/app#chat" in sent["text"]


async def test_blocked_bot_dead_letters_at_once(ready):
    ready.fake.fail("sendMessage", 403, "Forbidden: bot was blocked by the user")
    with pytest.raises(DeliveryError) as raised:
        await TelegramSink(ready.service).deliver(finished().payload())
    assert not raised.value.retryable


# ── notifications ───────────────────────────────────────────────────────────

async def test_shared_bot_delivers_only_to_linked_telegram_origin_once(ready):
    links = [SimpleNamespace(telegram_user_id=DANNY_TG, user_id="danny")]
    ready.service.shared = SimpleNamespace(
        bot_key="bot", links=SimpleNamespace(for_tenant=AsyncMock(return_value=links)))
    sink = TelegramSink(ready.service)
    await ready.service.load_config()
    for origin in (None, "chat:danny:wecom-123", "chat:other:tg-111"):
        skipped = notification(key="ntf_skip")
        if origin:
            skipped.data["origin_thread_key"] = origin
        assert not sink.accepts(skipped)
        await sink.deliver(skipped.payload())
    assert not ready.fake.sent

    event = notification(recipients="all")
    event.data["origin_thread_key"] = KEY
    assert sink.accepts(event)
    await sink.deliver(event.payload())
    await sink.deliver(event.payload())
    sent, = ready.fake.sent
    assert sent["chat_id"] == str(DANNY_TG)
    assert sent["text"] == "Report ready"

    queued = notification(key="ntf_2")
    queued.data["origin_thread_key"] = KEY
    assert sink.accepts(queued)
    links.clear()
    await sink.deliver(queued.payload())
    assert ready.fake.sent == [sent]


async def test_notifications_reach_mapped_users_with_a_known_chat(ready):
    sink = TelegramSink(ready.service)
    event = notification(recipients=("danny", "zhijian", "nobody"))
    assert sink.accepts(event)
    await sink.deliver(event.payload())
    sent, = ready.fake.sent  # zhijian never wrote to the bot; nobody isn't mapped
    assert sent["chat_id"] == str(DANNY_TG)
    assert sent["text"] == "<b>Notification</b> (Daily report)\n\nReport ready"
    await known_chat(ready, user=ZHIJIAN_TG)
    await sink.deliver(notification(recipients="all", key="ntf_2").payload())
    assert {s["chat_id"] for s in ready.fake.sent} == {str(DANNY_TG), str(ZHIJIAN_TG)}


async def test_notification_from_the_users_own_telegram_thread_is_left_to_the_reply(ready):
    await TelegramSink(ready.service).deliver(
        notification(thread_key=KEY, message="Question: which one?").payload())
    assert ready.fake.sent == []


async def test_outbox_delivers_with_retries(ready):
    outbox = Outbox(ready.store, [TelegramSink(ready.service)])
    ready.fake.fail("sendMessage", 429, "Too Many Requests", retry_after=1)
    assert await outbox.emit(notification()) == ["telegram"]
    assert await outbox.deliver_once() == 0  # rate limited: kept for a retry
    rows = await ready.store._call(lambda db: [dict(r) for r in db.execute(
        "SELECT * FROM deliveries")])
    assert rows[0]["attempts"] == 1 and rows[0]["status"] == "pending"


# ── the executor emits run.finished ─────────────────────────────────────────

class _Outbox:
    def __init__(self):
        self.sinks = {"telegram": object()}
        self.events = []

    async def emit(self, event):
        self.events.append(event)
        return ["telegram"]


async def _claimed(store, key=KEY):
    await store.put(Event("chat.message", "telegram", {"text": "hi"}, "tg-1",
                          thread_key=key, user_id="danny"),
                    ThreadSpec(key, ThreadType.CHAT, Lane.INTERACTIVE, owner_user_id="danny",
                               harness="fake"))
    lease, = await store.claim("worker", Lane.INTERACTIVE, 1, 60)
    return lease


async def test_completed_run_emits_run_finished(env, tmp_path):
    runner = executor(env.store, FakeHarness(), tmp_path)
    runner.outbox = _Outbox()
    run_finished, = await _run(runner, env.store)
    data = run_finished.data
    assert run_finished.type == RUN_FINISHED and run_finished.key == data["run_id"]
    assert data["thread_key"] == KEY and data["status"] == "completed"
    assert data["text"] == "recovered reply"
    assert data["trigger"][0]["source"] == "telegram"


async def test_finally_failed_run_emits_run_finished(env, tmp_path):
    runner = executor(env.store, FakeHarness(fresh_error=HarnessError("boom")), tmp_path)
    runner.outbox = _Outbox()
    run_finished, = await _run(runner, env.store)
    assert run_finished.data["status"] == "failed" and "boom" in run_finished.data["error"]


async def test_no_outbox_sinks_no_emission(env, tmp_path):
    runner = executor(env.store, FakeHarness(), tmp_path)
    outbox = _Outbox()
    outbox.sinks = {}
    runner.outbox = outbox
    assert await _run(runner, env.store) == []


async def _run(runner, store):
    await runner.execute(await _claimed(store))
    return runner.outbox.events
