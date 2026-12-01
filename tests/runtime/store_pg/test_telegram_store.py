"""TelegramStore on both backends: config, offset, chats, sent parts."""
from handler.runtime.integrations.telegram.store import TelegramConfig, TelegramStore


async def test_telegram_store_round_trip(domain_store):
    store = TelegramStore(domain_store)
    assert (await store.get_config()) == TelegramConfig()
    await store.put_config(TelegramConfig(enabled=True, users={"111": "danny"}))
    assert (await store.get_config()).users == {"111": "danny"}

    assert await store.get_offset() is None
    await store.set_offset(5)
    await store.set_offset(9)
    assert await store.get_offset() == 9

    chat = await store.remember_chat("111", "danny", "111", "d_tg", "tg-111")
    assert chat.conversation_id == "tg-111"
    await store.set_conversation("111", "tg-111-20261130")
    chat = await store.remember_chat("111", "danny", "111", "d_tg2", "tg-111")
    assert chat.conversation_id == "tg-111-20261130" and chat.username == "d_tg2"
    latest = await store.chat_for_user("danny")
    assert latest is not None and latest.chat_id == "111"
    assert await store.chat_for_user("zhijian") is None

    await store.note_unknown_sender({"id": "9", "username": "x"})
    await store.note_unknown_sender({"id": "9", "username": "x"})
    assert len(await store.get_state("unknown_senders")) == 1

    assert not await store.was_sent("run_1", "111:0")
    await store.mark_sent("run_1", "111:0")
    await store.mark_sent("run_1", "111:0")
    assert await store.was_sent("run_1", "111:0")
    assert await store.prune_sent(days=0) >= 0
