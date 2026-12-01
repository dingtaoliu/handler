"""Admin API for the Telegram bot (the token is never accepted or returned here).

- GET /api/telegram   status: whether the token is set, the settings, the bot,
                      polling state, known chats and unmapped senders (admin)
- PUT /api/telegram   change settings; fields left out keep their value (admin)

Body of PUT: `enabled` (bool), `users` ({"<telegram user id>": "<handler user id>"},
replaces the whole mapping), `reply_unauthorized` (bool), `web_url` (str),
`typing` (bool). Every mapped Handler user must exist.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict

from ...auth import Principal
from .service import TOKEN_ENV
from .store import TelegramConfig


class TelegramSettingsUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool | None = None
    users: dict[str, str] | None = None
    reply_unauthorized: bool | None = None
    web_url: str | None = None
    typing: bool | None = None


def telegram_router(service: Any, auth: Any) -> APIRouter:
    router = APIRouter()
    admin = Depends(auth.require_admin)

    @router.get("/api/telegram")
    async def status(_: Principal = admin) -> dict[str, Any]:
        return await service.describe()

    @router.put("/api/telegram")
    async def update(body: TelegramSettingsUpdate, _: Principal = admin) -> dict[str, Any]:
        current = await service.load_config()
        values = current.to_dict()
        values.update(body.model_dump(exclude_none=True))
        config = TelegramConfig.from_dict(values)
        for telegram_id, user_id in config.users.items():
            if not telegram_id.isdigit():
                raise HTTPException(422, f"users: {telegram_id!r} is not a Telegram user id "
                                    "(a number)")
            if service.users is not None and await service.users.get_user(user_id) is None:
                raise HTTPException(422, f"users: no Handler user {user_id!r}")
        if config.web_url and not config.web_url.startswith(("https://", "http://")):
            raise HTTPException(422, "web_url must start with https:// or http://")
        if config.enabled and not service.token:
            raise HTTPException(409, f"set {TOKEN_ENV} on this instance first")
        await service.save_config(config)
        return await service.describe()

    return router

