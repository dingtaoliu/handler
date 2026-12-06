#!/usr/bin/env bash
# Register, inspect or remove the shared Crontal Telegram bot's webhook.
#
#   HANDLER_URL=https://crontal-agent-940cc88dda66.herokuapp.com deploy/telegram-webhook.sh set
#   deploy/telegram-webhook.sh info
#   deploy/telegram-webhook.sh delete
#
# HANDLER_APP (default crontal-agent) is the Heroku app; HANDLER_URL its public origin
# (needed for `set`). Runs in a one-off dyno, which already has the bot token and the
# webhook secret in its environment, so neither is read, typed or printed here.
# Run `set` again whenever the public URL or the secret changes.
set -euo pipefail

APP="${HANDLER_APP:-crontal-agent}"
COMMAND="${1:?usage: telegram-webhook.sh set|info|delete}"
MODULE=handler.runtime.integrations.telegram.webhook

case "$COMMAND" in
  set)
    URL="${HANDLER_URL:?set HANDLER_URL to the public origin shown by heroku apps:info}"
    exec heroku run --no-tty -a "$APP" -- python -m "$MODULE" set --url "${URL%/}/telegram/webhook" ;;
  info|delete)
    exec heroku run --no-tty -a "$APP" -- python -m "$MODULE" "$COMMAND" ;;
  *)
    echo "usage: telegram-webhook.sh set|info|delete" >&2; exit 2 ;;
esac
