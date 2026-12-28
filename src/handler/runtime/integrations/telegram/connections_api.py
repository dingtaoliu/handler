"""Each user's own Telegram connection to the shared Crontal bot (shared.py).

Served to every tenant (not admin-only); the acting user is the authenticated user,
or the one an admin key names with X-Handler-User (how Crontal calls).

- GET    /api/connections/telegram
         {"available", "reason": null|"not_configured"|"plan", "bot_username",
          "link": null|{telegram_user_id, username, first_name, linked_at,
          last_message_at}, "pending": null|{"url", "expires_at"}}
- POST   /api/connections/telegram/start
         {"url": "https://t.me/<bot>?start=<code>", "expires_at"}; replaces the user's
         pending code. 503 when the shared bot isn't configured, 403
         `plan_requires_upgrade` (feature `telegram`) when the plan lacks it, 409 when
         the user is already linked (disconnect first).
- DELETE /api/connections/telegram
         {"ok": true}: removes the link and any pending code, and tells the chat
         (best effort). Allowed on every plan, so a downgraded user can still unlink.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse

from ...auth import Principal
from ...tenancy.limits import upgrade_required
from .shared import DISCONNECTED_TEXT


def _user(principal: Principal) -> str:
    if not principal.user_id:
        raise HTTPException(400, "X-Handler-User is required: a Telegram connection "
                                 "belongs to a user")
    return principal.user_id


def telegram_connections_router(binding: Callable[[], Any], auth: Any) -> APIRouter:
    """`binding()` is the request tenant's TelegramService on the shared bot, or None
    when this host has no shared bot (or the tenant runs a bot of its own)."""
    router = APIRouter()
    user = Depends(auth.require_principal)

    def service_or_none() -> Any:
        service = binding()
        return service if service is not None and service.shared is not None else None

    @router.get("/api/connections/telegram")
    async def status(principal: Principal = user) -> dict[str, Any]:
        user_id = _user(principal)
        service = service_or_none()
        body: dict[str, Any] = {"available": False, "reason": "not_configured",
                                "bot_username": None, "link": None, "pending": None}
        if service is None:
            return body
        bot = service.shared
        username = await bot.bot_username()
        link = await bot.links.for_user(service.tenant, user_id, bot.bot_key)
        pending = (await bot.links.pending(service.tenant, user_id, bot.bot_key)
                   if link is None else None)
        plan_ok = service.plan_allows()
        body.update(
            available=bool(username) and plan_ok,
            reason=None if username and plan_ok else ("not_configured" if not username
                                                      else "plan"),
            bot_username=username,
            link=link.describe() if link is not None else None,
            pending=({"url": bot.start_url(username, pending.code),
                      "expires_at": pending.expires_at.isoformat()}
                     if pending is not None and username else None))
        return body

    @router.post("/api/connections/telegram/start")
    async def start(principal: Principal = user):
        user_id = _user(principal)
        service = service_or_none()
        if service is None:
            raise HTTPException(503, "Telegram is not configured on this host")
        if not service.plan_allows():
            return JSONResponse(upgrade_required("telegram", service.limits.current),
                                status_code=403)
        bot = service.shared
        if await bot.links.for_user(service.tenant, user_id, bot.bot_key) is not None:
            return JSONResponse({"detail": "Telegram is already connected for this user; "
                                           "disconnect it first."}, status_code=409)
        username = await bot.bot_username()
        if not username:
            raise HTTPException(503, "The Telegram bot can't be reached right now")
        pending = await bot.links.new_code(service.tenant, user_id, bot=bot.bot_key)
        return {"url": bot.start_url(username, pending.code),
                "expires_at": pending.expires_at.isoformat()}

    @router.delete("/api/connections/telegram")
    async def disconnect(principal: Principal = user) -> dict[str, Any]:
        user_id = _user(principal)
        service = service_or_none()
        if service is None:
            return {"ok": True}
        bot = service.shared
        removed = await bot.links.unlink_user(service.tenant, user_id, bot.bot_key)
        if removed is not None:
            await service.load_config()
            await bot.say(removed.chat_id, DISCONNECTED_TEXT)
        return {"ok": True}

    return router
