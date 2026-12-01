# Telegram integration (`telegram`)

Talk to Handler from Telegram. Each Handler user who is mapped to a Telegram account
can message the instance's bot privately. The messages land in that user's ordinary
chat threads, so they also show in the web app, and approvals, questions and memory
work as they do there. Replies, and the user's notifications, go back to Telegram.

Inbound uses the Bot API's long polling (`getUpdates`), so no public URL or webhook
is needed: it works on the personal instance, which is reachable only over Tailscale.

Code: `src/handler/runtime/integrations/telegram/`. Tests:
`tests/runtime/integrations/telegram/` and `tests/runtime/store_pg/test_telegram_store.py`.

## Setup

The bot stays off until all three of these are done.

1. **Create a bot.** In Telegram, open @BotFather, send `/newbot`, and pick a name and
   a username. BotFather replies with a token such as `123456789:AAE...`. Optional:
   `/setprivacy` → Enable (the default; the bot ignores groups anyway), and
   `/setcommands` → `new - Start a new conversation`.
2. **Give the instance the token and enable the integration**, then restart:

   | Variable | Value |
   |---|---|
   | `HANDLER_TELEGRAM_BOT_TOKEN` | the BotFather token |
   | `HANDLER_INTEGRATIONS` | the instance's current list plus `telegram` |

   Setting `HANDLER_INTEGRATIONS` replaces the legacy wiring. Check the current list
   with `GET /api/ui/manifest`. If `configured` is `false` and the instance has no
   Crontal (`CRONTAL_URL` unset), use `HANDLER_INTEGRATIONS=telegram`. Otherwise
   keep what is there, for example `crontal,mailbox,telegram`.

   On a multi-instance host, use the scoped forms
   `HANDLER_I_<NAME>__HANDLER_TELEGRAM_BOT_TOKEN` and `HANDLER_I_<NAME>__INTEGRATIONS`.
   The token variable is private to one instance: other instances and registry
   tenants never inherit it. For a registry tenant, put it in the tenant's sealed
   secrets. The integration starts without a token, but it can't be enabled until one
   is set.
3. **Switch it on and map the users** (admin key):

   ```bash
   H=http://macbook-server:8100           # the instance's address
   K="Authorization: Bearer $HANDLER_ADMIN_KEY"

   # On with nobody mapped yet: the bot polls, and records whoever writes to it.
   curl -sX PUT $H/api/telegram -H "$K" -H 'Content-Type: application/json' \
        -d '{"enabled": true}'
   # Each person sends the bot any message, then read their Telegram user ids:
   curl -s $H/api/telegram -H "$K" | jq .unknown_senders
   # Map Telegram user id -> Handler user id (this replaces the whole mapping):
   curl -sX PUT $H/api/telegram -H "$K" -H 'Content-Type: application/json' \
        -d '{"users": {"<danny tg id>": "danny", "<zhijian tg id>": "zhijian"}}'
   ```

   Another way to find a Telegram user id is to message @userinfobot. After the
   mapping is saved, each person sends `/start` once. This tells the bot their chat,
   so notifications can reach them before they have asked anything.

**Personal instance (macbook-server).** Add both variables to the
`EnvironmentVariables` of the launchd job `com.handler.rt`. Don't add them to the
harness env file, because that file is passed to the harness. Then run
`launchctl kickstart -k gui/$(id -u)/com.handler.rt` and do step 3 with
`H=http://macbook-server:8100`. Users: `danny`, `zhijian`.

The legacy instance on :8000 may still poll a bot of its own (`TELEGRAM_BOT_TOKEN`
in `~/.handler/.env`). Telegram allows only one poller per bot. If both use the same
token, each gets 409 errors and the new runtime keeps backing off. Create a new bot
for the runtime, or remove the token from the legacy instance first.

### Settings (`PUT /api/telegram`; fields left out keep their value)

| Field | Default | Meaning |
|---|---|---|
| `enabled` | `false` | Poll and send. Refused (409) while the token isn't set. |
| `users` | `{}` | `{"<telegram user id>": "<handler user id>"}`. The ids must be numbers, and every Handler user must exist (422 otherwise). This is the allowlist. |
| `reply_unauthorized` | `false` | Answer an unmapped sender once with their Telegram user id. Off: they get no answer. |
| `web_url` | `""` | The base URL used in "approve / answer in the web app" pointers. Empty: `HANDLER_PUBLIC_URL` (plus the instance path) when that is set, else the text says "the Handler web app". |
| `typing` | `true` | Show "typing…" while the chat's run is in progress. |

`GET /api/telegram` (admin) returns these settings plus `token_configured`, `active`,
the bot's username, the polling `status` (`polling`, `error`, `unauthorized`,
`token_in_use`), known chats with their thread keys, and the last 20 unmapped
senders. Neither endpoint ever returns or accepts the token.

## Behaviour

- **Threads.** A private message from a mapped user becomes a `chat.message` event
  (source `telegram`) on `chat:<user>:tg-<chat id>`. `/new` moves that chat to a new
  thread, `chat:<user>:tg-<chat id>-<UTC timestamp>`. `/new <text>` also sends
  `<text>` there. `/start` and `/help` get a short help text and create no event.
  The thread's harness is the instance's chat harness, the same as a new web chat.
- **Allowlist.** Messages from unmapped users are ignored. Each such sender is logged
  once per process (`telegram message from an unmapped user ignored`) and listed in
  `unknown_senders`. Groups and channels are ignored.
- **Files.** A photo (the largest size) or a document is downloaded into the user's
  uploads, the same store as web chat uploads, and attached to the message. Its
  caption is the message text. The cap is 20 MB, the same as web uploads and the
  Bot API's download limit; larger files get a reply and no event. Plan storage
  limits apply. Voice, video, stickers and locations get a short "can't read this"
  reply.
- **Replies.** When a run on a Telegram thread ends, a `run.finished` domain event
  goes through the tenant's outbox to the `telegram` sink. The sink sends the reply
  to the chat if a trigger event came from Telegram, or if the run continued on its
  own (an approval resolved, a question answered). A message typed into the same
  thread in the web app is answered in the web app only. A failed run (no retries
  left) sends a short apology with the error. A cancelled run sends nothing.
- **Approvals and questions.** If a run is left waiting on an approval or on an
  `ask_user` question, the reply says so and points to the web app, where it is
  answered. Telegram can't answer them yet.
- **Notifications.** `notify` notifications, automation results that notify, mailbox
  alerts and question notices go to each recipient's private chat with the bot (the
  chat they last wrote from). `all` means every mapped user. A recipient who has
  never written to the bot is skipped. A notification raised by a run in the
  recipient's own Telegram thread is skipped too, because the reply covers it.
- **Formatting.** The agent's Markdown is converted to Telegram HTML (bold, italics,
  code, code blocks, links, headings as bold, bullets, tables as preformatted text).
  If Telegram refuses the formatting, that part is sent as plain text. Long text is
  split at line breaks to fit Telegram's 4,096 characters, and a code block cut in
  two is closed and reopened.
- **Delivery.** Delivery uses the outbox's retries and backoff. The parts of a
  message that were already sent are not sent again on a retry (`telegram_sent`, kept
  7 days). Errors that will never succeed (a blocked bot, a deleted chat, a 400)
  dead-letter at once. Dead deliveries can be redelivered like any other.
- **Polling.** The host timer runs kind `telegram.poll`. There is one due row per
  instance while the bot is on, and none while it is off, so an instance with the bot
  off has no row and makes no API calls. Each firing long-polls for up to 25 s,
  handles the updates and saves the offset after each one, then is due again at
  once. A restart resumes from the saved offset. If an update is seen twice, its
  event's idempotency key (`<user>:telegram:<chat>:<message id>`) keeps it to one
  event. Errors back off from 5 s, doubling up to 5 minutes. A refused token (401)
  retries after an hour, and a 409 (another poller, or a webhook set on the bot)
  waits at least 30 s. If handling an update fails (for example, the store is
  down), the offset stays where it is and the timer retries with its backoff. An
  update that fails 3 times in a row is skipped, so it can't block the bot. Polling
  stops cleanly with the timer at shutdown.
- **Isolation.** Each instance has its own bot token, tables (`telegram_state`,
  `telegram_chats`, `telegram_sent` in its own SQLite file or Postgres schema), due
  row and sink. Within one process, a bot token is polled by one tenant only. A second
  tenant configured with the same token is refused (`token_in_use`, logged as an
  ERROR). The token is redacted from httpx's request logs and from error messages.

## Limits and not done yet

- No inline buttons. Approvals and questions are answered in the web app.
- No voice transcription. Albums arrive as one message per photo.
- Typing indicators and the `token_in_use` check work within one process. On a
  host with several processes, Telegram itself refuses a second concurrent poller
  with 409, which backs off.
- A run that ends between its commit and the `run.finished` emit (a crash in that
  instant) loses its Telegram reply. The reply is still in the web app.
- There's no Settings UI for the integration yet: use the API.
