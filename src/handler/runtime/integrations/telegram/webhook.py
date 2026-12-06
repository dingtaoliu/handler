"""Register the shared Crontal bot's webhook with Telegram (run once per URL change).

    python -m handler.runtime.integrations.telegram.webhook set --url https://<host>/telegram/webhook
    python -m handler.runtime.integrations.telegram.webhook info
    python -m handler.runtime.integrations.telegram.webhook delete

Reads HANDLER_TELEGRAM_SHARED_BOT_TOKEN and HANDLER_TELEGRAM_SHARED_WEBHOOK_SECRET
from the environment (on Heroku: `heroku run -a crontal-agent -- python -m ...`,
or deploy/telegram-webhook.sh), so neither is typed on a command line. Prints
Telegram's answer; never the token or the secret.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from typing import Any

from .api import BotApi, TelegramError
from .shared import _SECRET_FORMAT, SECRET_ENV, TOKEN_ENV, WEBHOOK_PATH

ALLOWED_UPDATES = ["message", "callback_query"]
MAX_CONNECTIONS = 10


async def run(command: str, url: str | None, env: dict[str, str]) -> dict[str, Any]:
    token = (env.get(TOKEN_ENV) or "").strip()
    if not token:
        raise SystemExit(f"{TOKEN_ENV} is not set")
    api = BotApi(token)
    if command == "set":
        secret = (env.get(SECRET_ENV) or "").strip()
        if not _SECRET_FORMAT.fullmatch(secret):
            raise SystemExit(f"{SECRET_ENV} must be 16-256 characters of A-Z, a-z, 0-9, _ "
                             "and -")
        if not url or not url.startswith("https://") or not url.endswith(WEBHOOK_PATH):
            raise SystemExit(f"--url must be the host's https URL ending in {WEBHOOK_PATH}")
        await api.call("setWebhook", {"url": url, "secret_token": secret,
                                      "allowed_updates": ALLOWED_UPDATES,
                                      "max_connections": MAX_CONNECTIONS})
        await api.call("setMyCommands", {"commands": [
            {"command": "new", "description": "Start a new conversation"},
            {"command": "disconnect", "description": "Unlink this Telegram account"}]})
    elif command == "delete":
        await api.call("deleteWebhook", {"drop_pending_updates": False})
    me = await api.get_me()
    info = await api.call("getWebhookInfo")
    return {"bot": me.get("username"), "webhook": info}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="telegram-webhook", description=__doc__.split("\n")[0])
    parser.add_argument("command", choices=("set", "info", "delete"))
    parser.add_argument("--url", help=f"https://<host>{WEBHOOK_PATH} (for set)")
    args = parser.parse_args(argv)
    try:
        result = asyncio.run(run(args.command, args.url, dict(os.environ)))
    except TelegramError as exc:
        print(f"Telegram refused: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
