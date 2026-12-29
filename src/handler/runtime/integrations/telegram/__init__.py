"""Telegram bot integration (`telegram`). See docs/rebuild/telegram.md.

One bot per instance, off until all three are set:
1. `telegram` in the instance's integrations (`HANDLER_INTEGRATIONS`);
2. the bot token in `HANDLER_TELEGRAM_BOT_TOKEN` (instance-private: never
   inherited by other instances or tenants);
3. `enabled: true` and a user mapping saved with `PUT /api/telegram`.

- input: the host timer long-polls the Bot API (timer kind `telegram.poll`, one
  due row per instance while on; no public URL needed). A mapped user's private
  message becomes a `chat.message` on `chat:<user>:tg-<chat id>` (service.py);
- output: the `telegram` sink sends chat replies and notifications (sink.py);
- HTTP: `/api/telegram` admin API (routes.py), served to instances that enable it;
- UI: a Connections entry.

The shared Crontal bot (one bot for every registry tenant, webhook, self-service
linking) is not this integration: see shared.py. It reuses TelegramService and the
sink for each tenant.
"""

from __future__ import annotations

from typing import Any

from ..base import Integration, IntegrationConfig, IntegrationContext, TimerKind, UIManifestEntry
from .service import LONG_POLL_SECONDS, POLL_KIND, TOKEN_ENV, TelegramService


class TelegramIntegration(Integration):
    name = "telegram"
    label = "Telegram"

    def configure(self, config: IntegrationConfig) -> None:
        super().configure(config)
        self.token = (config.env.get(TOKEN_ENV) or "").strip() or None
        self.transport: Any = None  # tests inject a fake Bot API (httpx transport)
        self._built: dict[int, TelegramService] = {}

    def service(self, ctx: IntegrationContext) -> TelegramService:
        """This tenant's bot (built once per context)."""
        built = self._built.get(id(ctx))
        if built is None:
            settings = ctx.settings
            public_url = (ctx.env.get("HANDLER_PUBLIC_URL") or "").rstrip("/")
            built = self._built[id(ctx)] = TelegramService(
                store=ctx.store, bus=ctx.bus, token=self.token,
                tenant=ctx.instance_name or "main",
                harness=settings.harness_source("chat") if settings is not None else None,
                uploads=ctx.extra.get("uploads"),
                users=getattr(ctx.auth, "users", None),
                public_url=public_url + (ctx.base_path or "") if public_url else "",
                gateway=ctx.gateway, questions=ctx.extra.get("questions"),
                artifacts=ctx.extra.get("artifacts"),
                transport=self.transport)
        return built

    def ui_entries(self) -> list[UIManifestEntry]:
        return [UIManifestEntry("connection", "telegram", "Telegram", path="/api/telegram")]

    def routers(self, tenant) -> list[Any]:
        from .routes import telegram_router

        service = tenant.local(lambda integration, ctx: integration.service(ctx), "telegram")
        return [telegram_router(service, tenant.auth)]

    def sinks(self, ctx: IntegrationContext) -> list[Any]:
        from .sink import TelegramSink

        return [TelegramSink(self.service(ctx))]

    async def load(self, ctx: IntegrationContext) -> bool:
        await self.service(ctx).load_config()  # what the sink's accepts() reads
        return True

    def timer_kinds(self) -> list[TimerKind]:
        return [TimerKind(POLL_KIND, self._poll_due, backfill=self._backfill,
                          timeout_seconds=LONG_POLL_SECONDS + 90.0)]

    async def _poll_due(self, ctx: IntegrationContext, item: Any):
        return await self.service(ctx).poll_due(item.ref)

    async def _backfill(self, ctx: IntegrationContext) -> None:
        await self.service(ctx).backfill()
