# Telegram integration (`telegram`)

Talk to Handler from Telegram. Each Handler user who is mapped to a Telegram account
can message the instance's bot privately. The messages land in that user's ordinary
chat threads, so they also show in the web app, and approvals, questions and memory
work as they do there. Replies, and the user's notifications, go back to Telegram.

Inbound uses the Bot API's long polling (`getUpdates`), so no public URL or webhook
is needed: it works on the personal instance, which is reachable only over Tailscale.

There are two modes:

- **A bot per instance** (this section through "Limits and not done yet"): the
  instance's own token, long polling, an admin-managed mapping. Used by the personal
  instance (macbook-server).
- **The shared Crontal bot** ([below](#shared-bot-crontal)): one Crontal-owned bot for
  every tenant on the registry host (crontal-agent), a webhook, and self-service
  linking per user from Crontal. Paid plans only.

Code: `src/handler/runtime/integrations/telegram/`. Tests:
`tests/runtime/integrations/telegram/`, `tests/runtime/store_pg/test_telegram_store.py`
and `tests/runtime/store_pg/test_telegram_shared.py`.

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
- **Approvals and questions.** If a run on a Telegram thread is left waiting on an
  approval or an `ask_user` question, each one is sent after the reply as its own
  message with buttons (`prompts.py`):
  - An approval shows its summary, the tool and up to 6 arguments (each cut to 120
    characters), with **Approve** and **Deny**. These are the web app's only two
    decisions; there is no "always allow". A Telegram denial has no reason, which is
    the same as the web app's deny with an empty reason.
  - A question has one button per option. If it takes free text, you answer by
    replying (Telegram's Reply) to the question's message. A reply to a question's
    message is always taken as an answer, never as a new chat message. If the
    question takes only its options, the reply is refused with the web app's own
    error and is not passed on either. Any message that is not a reply to a
    question's message is an ordinary chat message, even while a question waits.

  A press counts only if it comes from a mapped Telegram user, in the chat the
  message was sent to, on that message. The decision then goes through the web
  API's own functions (`gateway/api.py` `decide_approval` and `answer_question`) as
  the mapped Handler user, so the web app's rules apply unchanged. Whoever can see
  the thread may decide; in a chat thread that is only its owner, while shared
  threads are open to every user. The first decision wins, and an expired approval
  or question is refused.
  Each button carries `p:<token>:<choice>` (17 bytes). The token is random and is
  mapped in this tenant's `telegram_prompts` table to the approval or question and to
  the chat and message it was sent to, so it can't be turned into a decision on
  anything else.

  After a press, Telegram shows the outcome briefly. The message is edited to show
  it ("Approved by danny", "Denied by danny", "Answered by danny: Acme", "Expired",
  "Already denied by danny"), and its buttons are removed. Approval resolves the
  thread as in the web app: `approval.resolved` (or `question.answered`) resumes
  the run, and its reply comes back to Telegram.
  A decision made elsewhere (the web app, another chat, expiry) also resumes the
  thread. That run's `run.finished` makes the sink close the thread's open prompts
  in the same way. A press on a button that is already stale gets "Already … by …".
  Without a gateway (not the case on a real host), the reply falls back to naming
  the approvals and questions with a pointer to the web app.
- **Notifications.** `notify` notifications, automation results that notify, mailbox
  alerts and question notices go to each recipient's private chat with the bot (the
  chat they last wrote from). `all` means every mapped user. A recipient who has
  never written to the bot is skipped. A notification raised by a run in the
  recipient's own Telegram thread is skipped too, because the reply covers it.
  A question notice (`Question: …`) for someone who may answer it is sent as the
  question with its buttons instead of as plain text. Approvals raise no
  notification, so approvals on web chats and automations stay in the web app.
- **Formatting.** The agent's Markdown is converted to Telegram HTML with bold,
  italics, code, links, headings, and bullets. Table cells are separated by dots
  so long rows can wrap on mobile. If Telegram refuses the formatting, the bot
  sends readable text with the link destinations preserved. Long text is
  split at line breaks to fit Telegram's 4,096 characters, and a code block cut in
  two is closed and reopened.
- **Files.** Files the run shared (`write_file` with `visibility: "shared"`,
  `share_file`; see [generated-files.md](generated-files.md)) arrive in
  `run.finished`'s `attachments` and are sent with `sendDocument` after the reply
  text (50 MB limit), with the file's download link (#11) as the caption. A file that
  is too large or refused by Telegram gets a note with its link; one that is missing
  or belongs to another user (or has no link) gets a pointer to the web app. Each
  file is a `telegram_sent` part (`<chat>:file:<file id>`), so a retry sends it once.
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
  `telegram_chats`, `telegram_prompts`, `telegram_sent` in its own SQLite file or Postgres schema), due
  row and sink. Within one process, a bot token is polled by one tenant only. A second
  tenant configured with the same token is refused (`token_in_use`, logged as an
  ERROR). The token is redacted from httpx's request logs and from error messages.

## Limits and not done yet

- Approvals on threads that aren't Telegram threads (web chats, automations,
  mail) aren't offered in Telegram, because the gateway raises no notification for
  them. Questions on those threads are offered.
- An approval decided in the web app updates the Telegram message only when its
  thread resumes. It always does, but only once a run slot is free.
- No voice transcription. Albums arrive as one message per photo.
- Typing indicators and the `token_in_use` check work within one process. On a
  host with several processes, Telegram itself refuses a second concurrent poller
  with 409, which backs off.
- A run that ends between its commit and the `run.finished` emit (a crash in that
  instant) loses its Telegram reply. The reply is still in the web app.
- There's no Settings UI for the integration yet: use the API.

## Shared bot (Crontal)

One Telegram bot owned by Crontal serves every tenant on the registry host. Each
Crontal user links their own Telegram account from Crontal; their messages then go to
their own tenant as that user. Conversations are per user, as in web chat. Telegram is
a paid feature.

Code: `shared.py` (webhook, linking, routing), `links.py` (the link table),
`connections_api.py` (the user API), `webhook.py` (webhook registration). The tenant
side is the same `TelegramService` and sink as a per-instance bot, built in
`server.py` `_build_tenant_context` with the shared token.

### Setup (owner, once)

1. **Create the bot.** In Telegram, open @BotFather and send `/newbot`. Name it (for
   example "Crontal") and pick a username ending in `bot` (for example
   `crontal_ai_bot`). Copy the token BotFather replies with. Optional:
   `/setdescription`, `/setuserpic`, and `/setprivacy` → Enable (the default; groups are
   ignored anyway). The bot's commands (`/new`, `/disconnect`) are set by step 3.
2. **Set the host's config vars** on crontal-agent (host-level only; never in a
   tenant's config or secrets):

   | Variable | Value |
   |---|---|
   | `HANDLER_TELEGRAM_SHARED_BOT_TOKEN` | the BotFather token |
   | `HANDLER_TELEGRAM_SHARED_WEBHOOK_SECRET` | 16-256 random characters of `A-Z a-z 0-9 _ -`, e.g. `python -c "import secrets; print(secrets.token_urlsafe(32))"` |
   | `HANDLER_TELEGRAM_SHARED_BOT_USERNAME` | optional: the bot's username without `@`. Unset, it is read once with `getMe` |

   Set these in the Heroku Dashboard under crontal-agent → Settings → Config Vars.
   If the BotFather token was shared in chat, revoke it in BotFather and use the
   replacement.

   Both are host-only (`_HOST_ONLY_ENV` in `server.py`): no tenant, harness or API is
   given them, and the token is redacted from request logs and errors. The bot is on
   only when both are set and the host runs the tenant registry
   (`HANDLER_TENANT_REGISTRY=1`); a weak or missing secret leaves it off with an
   ERROR in the log. On any other host they are ignored with a warning.
3. **Register the webhook** once the release with this code is running (and again
   whenever the host's public URL or the secret changes):

   ```bash
   HANDLER_URL=https://crontal-agent-940cc88dda66.herokuapp.com deploy/telegram-webhook.sh set
   deploy/telegram-webhook.sh info     # url, pending_update_count, last_error_message
   ```

   This runs `python -m handler.runtime.integrations.telegram.webhook set --url
   <HANDLER_URL>/telegram/webhook` in a one-off dyno, which already has the token and
   secret in its environment. It calls `setWebhook` (with the secret,
   `allowed_updates: message, callback_query`, `max_connections: 10`) and
   `setMyCommands`. Registration is a separate step rather than a start-up call so
   that restarts and extra dynos never touch the bot's settings.
4. **Check:** `GET /api/connections/telegram` for a paid tenant's user (Crontal calls it
   with the tenant's admin key and `X-Handler-User`) answers `"available": true` with
   the bot's username.

A bot with a webhook can't be polled (Telegram answers `getUpdates` with 409), so
don't reuse the shared bot's token for a per-instance bot.

### Why a webhook, not polling

The registry host has no per-tenant tasks, and a host-level poller would be the one
free-running loop doing network I/O for a feature most tenants don't use. A webhook
needs no task at all: Telegram calls `POST /telegram/webhook` on the host, the request
is checked and handled, and the answer tells Telegram whether to retry. Heroku has
the public HTTPS URL a webhook needs. (The personal instance is reachable only over
Tailscale, so it keeps polling its own bot.)

### Inbound: the webhook

`POST /telegram/webhook` is a host-level route, outside every tenant (like
`/platform`). It answers 401 unless `X-Telegram-Bot-Api-Secret-Token` equals the
secret (constant-time compare). Each update is handled in the request:

- Groups, channels and messages from bots are ignored. Edits and other update kinds
  aren't requested.
- `/start <code>` links (below). `/disconnect` unlinks the sender. Neither needs a
  tenant to be loaded first.
- Anything else is routed by the sender, `from.id`, through the link table: the
  linked tenant's context is loaded (built on demand, like a request with a valid
  credential) and the update is handed to that tenant's `TelegramService` with a
  mapping that contains **only the sender**, so it can act as nobody else. From
  there it is the per-instance behaviour described above: threads
  `chat:<user>:tg-<chat id>`, `/new`, `/help`, files into the user's uploads,
  approval and question buttons, typed answers by reply, and the reply to Telegram
  when the run ends.
- Button presses are routed the same way. A button token is looked up in the
  presser's tenant's own `telegram_prompts` table, and must match the chat and
  message it was sent to, so a token from another tenant, chat or user is "no longer
  valid".
- An unlinked sender gets one reply pointing to Crontal → Settings → Email → Telegram, at
  most once per 10 minutes per sender (`/start` without a code is always answered).
  An unlinked button press is answered with a toast.
- A failure answers 500, so Telegram retries the update. Repeats are harmless: a
  message's event has an idempotency key (`<user>:telegram:<chat>:<message id>`). An
  update that fails 3 times is answered 200 and logged, so it can't block the bot.

### Linking

1. Crontal calls `POST /api/connections/telegram/start` for the signed-in user and
   gets `{"url": "https://t.me/<bot>?start=<code>", "expires_at"}`. The code is
   random (192 bits), single use, and expires after 10 minutes. A new start replaces
   the user's pending code.
2. The user opens the link; Telegram opens the bot and sends `/start <code>`.
3. The bot checks that the code is valid, the tenant still has a paid plan, and the
   user still exists. It spends the code and writes the link in one transaction, records
   the chat (so notifications reach it before the first message) and replies
   "Connected to Crontal as <name> (<company>)". The company is the merchant name
   from Crontal's identity, when known.

One Telegram account is linked to one Crontal user at a time, and one user to one
Telegram account. Linking again replaces whichever link either side had; a user
whose old account was replaced is told so in that chat.

The link table lives in the control schema, not in a tenant:
`handler_control.telegram_links` (bot, telegram_user_id → tenant, user_id, chat_id,
username, first_name, linked_at, last_message_at) and
`handler_control.telegram_link_codes`. Like the rest of the control schema, the DDL is
idempotent and applied at start (`links.py` `LINKS_DDL`). Each tenant's own telegram
tables (`telegram_chats`, `telegram_prompts`, `telegram_sent`) hold its chats,
buttons and sent parts as for a per-instance bot.

### The user API (Crontal → Handler)

Served to every tenant, for the acting user: the signed-in user, or the user an admin
key names with `X-Handler-User` (a bare admin key gets 400). Not admin-only.

| Call | Answer |
|---|---|
| `GET /api/connections/telegram` | `{"available": bool, "reason": null \| "not_configured" \| "plan", "bot_username": str \| null, "link": null \| {"telegram_user_id", "username", "first_name", "linked_at", "last_message_at"}, "pending": null \| {"url", "expires_at"}}` |
| `POST /api/connections/telegram/start` | `{"url", "expires_at"}`. 503 when the shared bot isn't configured (or Telegram can't name the bot), 403 `plan_requires_upgrade` with `feature: "telegram"` on a plan without it, 409 `{"detail"}` when already linked |
| `DELETE /api/connections/telegram` | `{"ok": true}`. Removes the link and any pending code and tells the chat "Disconnected". Allowed on every plan |

`reason` is `not_configured` when the host has no shared bot (or the tenant runs a
bot of its own), and `plan` when the plan lacks `telegram`. These routes are open
on plans without the console (plan_guard.py).

### Plans and limits

- `telegram` is a plan limit: true on paid, false on free (plan-limits.md).
- Linking needs it. A linked user whose tenant is (now) without it gets "Telegram
  needs a paid Crontal plan" (once per 10 minutes) and **no event is created**:
  nothing is held or processed later. Replies and notifications stop too. The link is
  kept, so it works again after an upgrade. Disconnecting works on every plan.
- A Telegram message is a `chat.message` and counts against the monthly inputs like a
  web chat message. Over the limit, the sender is told and the message isn't run.
- File size (20 MB) and storage limits are those of web uploads.

### Notifications and replies

The shared bot sends replies, approval prompts, and questions for Telegram
conversations. Automation results return to the Telegram chat that requested them
while it remains linked to the same user. Other workspace notifications stay in
Crontal. The sink uses the tenant's
links to find the recipient, and refreshes the mapping on link, unlink, and delivery.

### Disconnecting

- From Crontal: `DELETE /api/connections/telegram`.
- From Telegram: `/disconnect`.

Either removes the link at once; the user's threads stay in Crontal.

### Per-merchant bots later

Every link and code row has a `bot` key; the shared bot's is `shared`. A merchant's
own bot would:

- keep its token in the tenant's sealed secrets (as `HANDLER_TELEGRAM_BOT_TOKEN`
  already is) and get its own webhook route (for example
  `/telegram/webhook/<tenant>`, with its own secret) instead of polling;
- use `bot = <tenant>` in the same tables, so a Telegram account can be linked to the
  shared bot and a merchant bot independently, and the same API (with a bot
  parameter) and routing (by `bot`, then `from.id`).

Until then, a tenant that enables the per-instance `telegram` integration uses only
its own bot; the shared bot answers it as unavailable, so the two never handle the
same thread keys.

### Limits and open points (shared bot)

- One host process: the link-change refresh of a tenant's cached mapping is in
  process. With several processes, another process picks it up on its next
  delivery or context rebuild (the sink's delivery always reloads it).
- Typing indicators and the per-sender notice limit are per process.
- Telegram may deliver updates for one chat concurrently (up to `max_connections`);
  two messages sent within moments can be queued in either order.
- A tenant disabled in the registry answers "isn't available right now".
- Users manage their link under Crontal → Settings → Email → Telegram.
