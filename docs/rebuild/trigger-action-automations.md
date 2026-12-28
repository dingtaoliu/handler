# Trigger → action automations (design, draft)

Status: proposal, 2026-11-23. Nothing here is built yet.

## Why

Today "what the agent does when something happens" is spread over five places,
each with its own shape:

| Something happens | What decides the agent's behaviour today |
|---|---|
| A schedule fires | `Schedule.prompt` (the only user-defined automation) |
| Mail reaches a Crontal-polled mailbox | Hard-coded `MAIL_GUIDANCE` (`integrations/crontal/email.py`) and event text |
| Mail reaches a Handler IMAP mailbox | Per-mailbox `wake_mode` (`off`/`triage`/`full`), fixed `MODE_TEXT` |
| Mail reaches the intake address | `settings.email.instructions` |
| A Crontal notification arrives (quote received, quote agreed, …) | Hard-coded `_GUIDANCE[CRONTAL]` |

Users can't say "when a quote comes in on one of my RFQs, compare it with the
others and tell me if it's the cheapest", and changing email handling means a
code deploy (as on 2026-11-23, when inquiry emails were allowed to create
received RFQs).

## The model

An **automation** is a **trigger** plus an **action**, owned by a user or the
workspace.

```
Automation
  id, name, enabled, owner (user id or workspace), created_by
  trigger:  { kind, filter }
  action:   { instructions, tools?, notify, model?, harness? }
```

### Trigger

`kind` comes from a **trigger catalogue** that integrations register (data, not
enums). Each kind declares the event types it listens to, a filter schema (for
the builder UI and validation), a one-line summary of an event (task list, run
history), and whether it carries outside input.

| Kind | Fires on | Filter fields | Outside input |
|---|---|---|---|
| `schedule` | timer | `every` / `cron` / `at`, timezone | no |
| `email.received` | `mail.received` (Crontal poller and IMAP), `email.received` (intake) | mailbox(es), from (address/domain), to, subject contains, has attachments | yes |
| `crontal.quote_received` | Crontal `bid_submitted`, `bid_resubmitted` | RFQ (any / one), supplier partner | yes |
| `crontal.quote_decided` | `bid_agreed`, `bid_declined` | RFQ, my bid | yes |
| `crontal.rfq_shared` | `rfq_shared` | — | yes |
| `crontal.message_received` | `message_received` | from merchant | yes |
| `manual` | "Run now" in the UI or chat | — | no |

Later kinds need Crontal to emit events it doesn't today (received RFQ created,
order confirmed, RFQ deadline approaching). Each is a new event type plus a
catalogue row, with no change to the engine.

Filters are **deterministic** and checked by the dispatcher, never by the model,
so a non-matching event costs nothing. Anything fuzzy ("only if it's a real
inquiry") goes in the action's instructions, with a rule to end quietly when it
doesn't apply.

### Action

The action is a **mini skill**: what to do, written by the user (or drafted by
the agent from a sentence), plus a few settings.

```markdown
---
name: Record new inquiries
tools: [crontal_create_received_rfq, crontal_api_get, notify]   # optional allowlist
notify: [owner]
---
If this email is a buyer asking us for a quotation, record it as a received
RFQ … Otherwise end without doing anything.
```

- `instructions`: Markdown, stored as text, versioned with the automation.
- `tools`: an optional **allowlist that can only narrow**. Grants, approvals and
  the outside-input safety rules still apply on top; an action can never widen
  them.
- `notify`: who hears about the result (owner, specific users, nobody).
- `model` / `harness`: optional override, else the thread-type default.

## How it runs

```
event arrives (webhook / poller / timer)
  → stored once, as today
  → dispatcher: automations whose trigger kind lists this event type,
                enabled, visible to the event's owner, filter matches
  → for each match: queue a run   (idempotency key = automation id + event id)
       thread key  = auto:<automation id>:<subject>
       subject     = email conversation / RFQ id / bid id / fire time
       prompt      = trigger summary + event content + action instructions
  → no match      → the trigger kind's default (see Migration)
```

- **One run per matching automation**, in a thread keyed by automation and
  subject. Follow-up emails in the same conversation reach the same thread with
  its history, and two automations never share context or step on each other's
  notifications.
- **Outside input** comes from the trigger kind: runs of `email.*` and
  `crontal.*` triggers are untrusted threads (the policy floor in
  `gateway/policy.py`), so text in an email can't publish, send or delete
  anything without approval, whatever the action says.
- **Loops**: an event caused by an automation run carries that run id. The
  dispatcher never fires an automation from its own effects, and stops a chain
  after 3 hops.
- **Limits**: each queued run counts as one input against the plan (as schedule
  firings do now); a skipped run is recorded with the reason.
- **Visibility**: an automation on a private mailbox is private to its owner;
  workspace automations are visible to admins and members.

## Migration (existing behaviour becomes data)

Nothing changes for users on day one. Each hard-coded behaviour becomes a
seeded, editable automation:

| Today | Becomes |
|---|---|
| `Schedule` rows | automations with a `schedule` trigger (same ids, so run history and cost stay) |
| `MAIL_GUIDANCE` (Crontal mail) | "Triage incoming email" + "Record new inquiries" on `email.received` for the Crontal mailboxes |
| IMAP `wake_mode: triage/full` | "Triage email" / "Handle email fully" on that mailbox; `off` = none |
| `settings.email.instructions` | "Handle forwarded email" on `email.received` for the intake address |
| `_GUIDANCE[CRONTAL]` | "Review Crontal updates" on the `crontal.*` kinds |

Once these exist, "no matching automation" means **store the event, run
nothing**. The table above keeps current behaviour until users change it.

## Surfaces

- **Crontal → Automations page** (today a read-only schedule dashboard) becomes
  the builder: list with last run, cost and failures; create/edit with a
  trigger picker (kind + filter form generated from the catalogue schema), an
  instructions editor, tool allowlist, notify targets; "Test on a past event"
  (dry run against a stored event, no writes); "Run now".
- **Chat**: `automation_create` / `automation_update` take a trigger and action,
  so "when a quote comes in, compare it with the other bids" in chat drafts an
  automation for the user to confirm.
- **Run history** per automation reuses the tasks view (`thread_key` prefix
  `auto:<id>:`).

## Phases

1. **Engine**: `automations` table, trigger catalogue, dispatcher on event
   ingest, `schedule` and `email.received` kinds; migrate schedules and the
   email behaviours; admin API. Behaviour unchanged for users.
2. **Crontal triggers**: map `crontal.notification` types to the
   `crontal.*` kinds; seed "Review Crontal updates".
3. **Builder UI** in Crontal, dry-run on a past event.
4. **Chat tools** for creating and editing automations.
5. **New Crontal events** (received RFQ created, order confirmed, deadlines).

## Open questions

1. **One run per automation, or one combined run per event?** Proposed: one per
   automation (isolation, clean history, per-action tools). Combined is cheaper
   when several automations match the same email (the email is read once).
2. **Who can create automations?** Proposed: any member for their own
   mailboxes and personal triggers; workspace-wide triggers (all Crontal
   events) for admins.
3. **Reusable actions?** Proposed: actions live inside the automation for now,
   with "duplicate" in the UI; a shared action library later if people repeat
   themselves.
4. **Unmatched events after migration:** store-and-ignore (proposed) or a
   built-in triage fallback that can't be deleted.
