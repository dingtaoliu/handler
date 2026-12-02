"""Inbound: polling, offsets, the allowlist, chat events, /new, files, backoff."""
import asyncio
import json
import logging

import pytest

from handler.runtime.integrations.telegram import service as service_module
from handler.runtime.run import event_attachments
from handler.runtime.types import Lane, ThreadType

from .conftest import DANNY_TG, ZHIJIAN_TG
from .fake_telegram import TOKEN


async def test_off_by_default_polls_nothing(env):
    assert await env.service.poll_due("bot") is None
    await env.service.backfill()
    assert await env.due_rows() == []
    assert env.fake.calls == []
    # A token alone is not enough: the settings must enable it.
    assert not env.service.active(await env.service.load_config())


async def test_no_token_stays_off_even_when_enabled(env):
    service = env.make_service(token=None)
    await env.enable(service)
    assert await env.due_rows() == []
    assert await service.poll_due("bot") is None
    assert env.fake.calls == []


async def test_enabling_schedules_the_poll_and_disabling_removes_it(env):
    await env.enable()
    assert [row["ref"] for row in await env.due_rows()] == ["bot"]
    await env.enable(enabled=False)
    assert await env.due_rows() == []


async def test_message_becomes_chat_event_on_a_stable_thread(env):
    await env.enable()
    env.fake.message("What's on today?", user=DANNY_TG)
    env.fake.message("And tomorrow?", user=DANNY_TG)
    next_due = await env.service.poll_due("bot")
    assert next_due is not None  # polls again at once
    events = await env.events()
    assert [json.loads(e["payload"])["text"] for e in events] == [
        "What's on today?", "And tomorrow?"]
    key = f"chat:danny:tg-{DANNY_TG}"
    assert {e["thread_key"] for e in events} == {key}
    assert {(e["type"], e["source"], e["user_id"]) for e in events} == {
        ("chat.message", "telegram", "danny")}
    thread = await env.store.get_thread(key)
    assert thread.type == ThreadType.CHAT and thread.lane == Lane.INTERACTIVE
    assert thread.owner_user_id == "danny" and thread.harness == "openai_agents"
    chat = await env.service.store.get_chat(str(DANNY_TG))
    assert chat.user_id == "danny" and chat.conversation_id == f"tg-{DANNY_TG}"


async def test_offset_is_persisted_so_a_restart_neither_replays_nor_loses(env):
    await env.enable()
    first = env.fake.message("one", user=DANNY_TG)
    await env.service.poll_due("bot")
    assert await env.service.store.get_offset() == first["update_id"] + 1
    # Restart: a new service on the same store asks from the stored offset.
    env.fake.message("two", user=DANNY_TG)
    restarted = env.make_service()
    await restarted.poll_due("bot")
    assert env.fake.methods("getUpdates")[-1]["offset"] == first["update_id"] + 1
    assert env.fake.methods("getUpdates")[-1]["allowed_updates"] == [
        "message", "callback_query"]
    assert [json.loads(e["payload"])["text"] for e in await env.events()] == ["one", "two"]
    # Telegram serving an update again (e.g. the offset write was lost) adds nothing.
    env.fake.ignore_offset = True
    env.fake.updates = [first]
    await restarted.poll_due("bot")
    assert len(await env.events()) == 2


async def test_unmapped_sender_is_ignored_logged_once_and_listed(env, caplog):
    await env.enable()
    env.fake.message("let me in", user=999, username="stranger")
    env.fake.message("please", user=999, username="stranger")
    with caplog.at_level(logging.WARNING, logger="handler.runtime.telegram"):
        await env.service.poll_due("bot")
    assert await env.events() == []
    assert env.fake.sent == []  # silent by default
    assert [r.getMessage() for r in caplog.records].count(
        "telegram message from an unmapped user ignored") == 1
    described = await env.service.describe()
    assert [s["id"] for s in described["unknown_senders"]] == ["999"]
    assert TOKEN not in json.dumps(described)


async def test_unmapped_sender_gets_one_reply_when_configured(env):
    await env.enable(reply_unauthorized=True)
    env.fake.message("hi", user=999)
    env.fake.message("hi again", user=999)
    await env.service.poll_due("bot")
    assert len(env.fake.sent) == 1 and "999" in env.fake.sent[0]["text"]


async def test_group_chats_are_ignored(env):
    await env.enable()
    env.fake.message("hi all", user=DANNY_TG, chat=-100123, chat_type="supergroup")
    await env.service.poll_due("bot")
    assert await env.events() == [] and env.fake.sent == []


async def test_new_starts_a_fresh_thread(env):
    await env.enable()
    env.fake.message("first", user=DANNY_TG)
    env.fake.message("/new", user=DANNY_TG)
    env.fake.message("second", user=DANNY_TG)
    env.fake.message("/new@handler_test_bot third", user=DANNY_TG)
    await env.service.poll_due("bot")
    events = await env.events()
    keys = [e["thread_key"] for e in events]
    assert len(keys) == 3 and keys[0] == f"chat:danny:tg-{DANNY_TG}"
    assert keys[1] != keys[0] and keys[1].startswith(f"chat:danny:tg-{DANNY_TG}-")
    assert keys[2].startswith(f"chat:danny:tg-{DANNY_TG}-")
    assert json.loads(events[2]["payload"])["text"] == "third"
    assert env.fake.sent[0]["text"] == "Started a new conversation."


async def test_start_and_help_reply_without_an_event(env):
    await env.enable()
    env.fake.message("/start", user=ZHIJIAN_TG)
    await env.service.poll_due("bot")
    assert await env.events() == []
    assert "/new" in env.fake.sent[0]["text"]
    # The chat is known from then on (notifications can reach it).
    assert (await env.service.store.chat_for_user("zhijian")).chat_id == str(ZHIJIAN_TG)


async def test_photo_is_downloaded_into_the_users_uploads(env):
    await env.enable()
    image = b"\xff\xd8\xff\xe0" + b"jpeg" * 100
    env.fake.add_file("big", image)
    env.fake.message(None, user=DANNY_TG, caption="the invoice",
                     photo=[{"file_id": "small", "file_size": 10},
                            {"file_id": "big", "file_size": len(image)}])
    await env.service.poll_due("bot")
    event, = await env.store.pending_events(f"chat:danny:tg-{DANNY_TG}")
    assert event.payload["text"] == "the invoice"
    meta, = event_attachments(env.uploads, event)
    assert meta.user_id == "danny" and meta.content_type == "image/jpeg"
    assert env.uploads.path(meta).read_bytes() == image
    assert env.uploads.path(meta).is_relative_to(env.tmp_path / "uploads" / "danny")


async def test_document_keeps_its_name(env):
    await env.enable()
    env.fake.add_file("doc", b"a,b\n1,2\n", path="documents/file_3.csv")
    env.fake.message(None, user=DANNY_TG,
                     document={"file_id": "doc", "file_name": "prices.csv",
                               "mime_type": "text/csv", "file_size": 8})
    await env.service.poll_due("bot")
    event, = await env.store.pending_events(f"chat:danny:tg-{DANNY_TG}")
    meta, = event_attachments(env.uploads, event)
    assert meta.filename == "prices.csv" and event.payload["text"] == ""


async def test_oversized_file_is_refused_with_a_reply(env):
    await env.enable()
    env.fake.message(None, user=DANNY_TG,
                     document={"file_id": "huge", "file_name": "scan.pdf",
                               "file_size": 30 * 1024 * 1024})
    await env.service.poll_due("bot")
    assert await env.events() == []
    assert "larger than 20 MB" in env.fake.sent[0]["text"]
    assert env.fake.methods("getFile") == []


async def test_download_capped_even_when_the_size_is_not_announced(env):
    await env.enable()
    env.service.max_file_bytes = 1000
    env.fake.add_file("doc", b"x" * 5000, path="documents/big.bin")
    env.fake.message(None, user=DANNY_TG, document={"file_id": "doc", "file_name": "big.bin"})
    await env.service.poll_due("bot")
    assert await env.events() == [] and "larger than" in env.fake.sent[0]["text"]


async def test_voice_gets_a_short_reply(env):
    await env.enable()
    env.fake.message(None, user=DANNY_TG, voice={"file_id": "v", "duration": 3})
    await env.service.poll_due("bot")
    assert await env.events() == []
    assert "can't read this kind of message" in env.fake.sent[0]["text"]


async def test_errors_back_off_and_recover(env):
    await env.enable()
    service = env.service
    env.fake.fail("getUpdates", 502, "Bad Gateway")
    env.fake.fail("getUpdates", 502, "Bad Gateway")
    first = await service.poll_due("bot")
    second = await service.poll_due("bot")
    now = service.wall()
    assert 3 < (first - now).total_seconds() <= 5
    assert 8 < (second - now).total_seconds() <= 10
    assert service.status["state"] == "error"
    assert (await service.poll_due("bot") - service.wall()).total_seconds() <= 1
    assert service.status["state"] == "polling"


async def test_refused_token_waits_an_hour_and_never_logs_it(env, caplog):
    await env.enable()
    service = env.make_service(token="999:WRONG-token")
    with caplog.at_level(logging.DEBUG):
        due = await service.poll_due("bot")
    assert (due - service.wall()).total_seconds() > 3500
    assert service.status["state"] == "unauthorized"
    assert "WRONG-token" not in caplog.text and "WRONG-token" not in json.dumps(service.status)
    service.release_token()


async def test_one_poller_per_token_in_the_process(env, tmp_path):
    from handler.runtime.store.sqlite import SQLiteStore

    await env.enable()
    other_store = SQLiteStore(tmp_path / "other.db")
    try:
        other = env.make_service(tenant="bss", store=other_store)
        await env.enable(other)
        await env.service.poll_due("bot")
        calls = len(env.fake.calls)
        due = await other.poll_due("bot")
        assert len(env.fake.calls) == calls  # bss never polls main's bot
        assert other.status["state"] == "token_in_use"
        assert (due - other.wall()).total_seconds() > 500
        # Once main turns its bot off, the token is free for bss.
        await env.enable(enabled=False)
        await other.poll_due("bot")
        assert len(env.fake.methods("getUpdates")) == 2
        other.release_token()
    finally:
        await other_store.close()


async def test_typing_while_the_thread_is_busy(env, monkeypatch):
    monkeypatch.setattr(service_module, "TYPING_REFRESH_SECONDS", 0.01)
    await env.enable(typing=True)
    env.fake.message("think hard", user=DANNY_TG)
    await env.service.poll_due("bot")
    for _ in range(100):
        if len(env.fake.methods("sendChatAction")) >= 2:
            break
        await asyncio.sleep(0.01)
    assert env.fake.methods("sendChatAction")[0] == {"chat_id": str(DANNY_TG),
                                                     "action": "typing"}
    # The run finishing (here: the pending event consumed) stops it.
    key = f"chat:danny:tg-{DANNY_TG}"
    lease, = await env.store.claim("worker", Lane.INTERACTIVE, 1, 60)
    await env.store.complete(lease, "run_x", [e.id for e in await env.store.pending_events(key)])
    for _ in range(100):
        if not env.service._typing:
            break
        await asyncio.sleep(0.01)
    assert not env.service._typing


async def test_failing_update_is_retried_then_skipped(env, monkeypatch):
    await env.enable()
    bad = env.fake.message("poison", user=DANNY_TG)
    env.fake.message("fine", user=DANNY_TG)
    original = env.service.handle_update

    async def flaky(update, config=None):
        if update["update_id"] == bad["update_id"]:
            raise RuntimeError("store down")
        await original(update, config)

    monkeypatch.setattr(env.service, "handle_update", flaky)
    for _ in range(2):  # kept: the timer records the failure and fires again later
        with pytest.raises(RuntimeError):
            await env.service.poll_due("bot")
        assert await env.service.store.get_offset() is None
    await env.service.poll_due("bot")  # third time: skipped, the rest goes on
    assert [json.loads(e["payload"])["text"] for e in await env.events()] == ["fine"]
