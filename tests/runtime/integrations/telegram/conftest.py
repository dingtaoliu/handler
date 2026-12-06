from typing import Any

import pytest

from handler.runtime.bus import RunEventBus
from handler.runtime.integrations.telegram.service import TelegramService
from handler.runtime.integrations.telegram.store import TelegramConfig
from handler.runtime.store.sqlite import SQLiteStore
from handler.runtime.uploads import UploadStore

from .fake_telegram import TOKEN, FakeTelegram

DANNY_TG = 111
ZHIJIAN_TG = 222


class Env:
    def __init__(self, tmp_path, store):
        self.tmp_path = tmp_path
        self.store = store
        self.fake = FakeTelegram()
        self.bus = RunEventBus()
        self.uploads = UploadStore(tmp_path / "uploads")
        self.service = self.make_service()

    harness_name = "openai_agents"

    def make_service(self, *, tenant="main", token=TOKEN, store=None,
                     **kwargs) -> TelegramService:
        async def harness():
            return self.harness_name
        return TelegramService(
            store=store or self.store, bus=self.bus.for_tenant(tenant), token=token,
            tenant=tenant, harness=harness, uploads=self.uploads,
            public_url="https://handler.example", transport=self.fake.transport(),
            long_poll_seconds=0, **kwargs)

    async def enable(self, service=None, **overrides) -> None:
        values: dict[str, Any] = dict(
            enabled=True, users={str(DANNY_TG): "danny", str(ZHIJIAN_TG): "zhijian"},
            typing=False)
        values.update(overrides)
        await (service or self.service).save_config(TelegramConfig(**values))

    async def events(self):
        return await self.store._call(lambda db: [dict(r) for r in db.execute(
            "SELECT * FROM events ORDER BY received_at, id")])

    async def due_rows(self, kind="telegram.poll"):
        return await self.store._call(lambda db: [dict(r) for r in db.execute(
            "SELECT * FROM due_work WHERE kind = ?", (kind,))])


@pytest.fixture
async def env(tmp_path):
    store = SQLiteStore(tmp_path / "handler.db")
    environment = Env(tmp_path, store)
    try:
        yield environment
    finally:
        environment.service.stop_typing()
        environment.service.release_token()
        await store.close()
