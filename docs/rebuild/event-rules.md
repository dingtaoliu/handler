# Event rules

Use the tenant's authenticated API with a user bearer token. An admin key
also requires `X-Handler-User` for an enabled user. Only that user's rules
and switches are accessible. Unknown and other owners' IDs return 404.

## Example setup

For signed email intake, set the existing email `act_as` to the intended
enabled user first. Authenticate as that user. With `API` set to the tenant
base URL and `TOKEN` to the user's token, create a rule and opt in.

```sh
curl -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"source":"email","kind":"email.received","enabled":true,"action":{"type":"session","prompt":"Summarize the inquiry."}}' \
  "$API/api/event-rules"
curl -X PUT -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"enabled":true}' "$API/api/event-rules/managed-email/email"
```

POST returns 201 with the submitted rule plus a generated `id`. Repeat POST
with a second prompt to run both independently. Send one accepted email.
Each enabled match starts a separate background thread with the original
harness and permission policy. The intake response still names the source
thread. Each child event's `_action` records the source thread, source event
ID and idempotency key, rule ID and prompt. Thread visibility follows the
source type, so avoid secrets in prompts for shared threads.

## API under /api/event-rules

| Method and path | Request and result |
| --- | --- |
| GET collection | Array of rules including IDs |
| GET /{id} | One rule |
| PUT /{id} | Full POST body, returns updated rule with same ID |
| PATCH /{id} | `{"enabled":false}` or true, returns updated rule |
| DELETE /{id} | Returns removed rule |
| GET /managed-email/{source} | `{"enabled":false}` by default |
| PUT /managed-email/{source} | Send and receive `{"enabled":true}` or false |

## Selectors

| Kind | Source | Routing |
| --- | --- | --- |
| chat.message | web, telegram | Additional runs alongside normal replies |
| crontal.notification | crontal | Additional runs for recipient-specific notifications |
| email.received | email | Managed switch for signed intake |
| mail.received | mailbox, crontal | Separate switch for each producer across that owner's mailboxes |
| mail.sent | mailbox | Same `mailbox` switch; observations of mail a person sent |
| automation.fired | scheduler, web | A matching rule replaces that schedule's own prompt run |

Mail rules are dormant until the corresponding switch is on. Managed mode
replaces legacy handling even with zero enabled matches. Only setting the
switch to false restores legacy handling for future deliveries. Existing
sender gates, mailbox wake settings and plan limits still apply. Each queued
action is metered like its source. Replaying an accepted input does not
reevaluate it against changed rules.

## One dispatch path for live and scheduled inputs (#19)

Incoming mail, outgoing mail, intake mail and schedules are planned by the same
code (`event_rules.plan`), inside the transaction that accepts the input: both
stores' `put` and `fire_schedule` call it. So the same rule action, typically a
catalog skill, runs whether the input was live or scheduled.

- **Actions.** `{"type":"session","prompt":...}` as before, or
  `{"type":"skill","skill":"<name>","prompt":"<optional extra guidance>"}`. The
  skill comes from the tenant's catalog (skills.md). The rule is the owner's
  explicit choice, so the skill's `default_enabled` doesn't apply, but the
  tenant's `skills` override still pins its version, can turn it off
  (`enabled: false`) or narrow its thread types. The manifest's thread types
  and tools apply as usual. If the skill can't run (unknown, turned off, wrong
  thread type, missing tools), the run fails at once with
  `event rule skill unavailable: <why>` and no retries. It never runs without
  the skill. The run's `skills` step lists it with `source: "rule"`.
- **Scope.** `"scope": {"mailbox_id": "..."}` (mail kinds) or
  `{"schedule_id": "..."}` (`automation.fired`) limits a rule to one account or
  schedule. Other fields are refused (422).
- **Cutover, never both.** Mail kinds switch per producer (`managed-email`).
  For `automation.fired`, a schedule with a matching rule no longer runs its own
  prompt; a schedule with none runs as before (the legacy fallback during
  rollout). `mail.sent` without the switch behaves as before: it starts a run
  only on an existing conversation thread.
- **One run per claim.** The mailbox claims each logical message once per
  direction (mailbox-integration.md), so copies in other accounts put no event,
  and each rule's child is keyed `action:<rule>:<input key>`.
- **Dispatch record.** Each child event's `_action` holds `rule_id`, `prompt`,
  `skill`, `kind`, `source`, `event_id`, `source_key`, `thread_key` (source),
  `owner`, `trust` (`external` for mail, intake and Crontal inputs, `internal`
  for schedules), `direction` (`in` / `out` for mail) and `mailbox_id` or
  `schedule_id`. Continuations read it from the thread's first event.
- **Trust on retry.** The action thread keeps the source thread type's prefix
  (`mail:`, `email:`, `automation:`), so every attempt, retry and continuation
  gets the same untrusted-input floor (gateway/policy.py). Runs use the usual
  bounded retries (`limits.max_attempts`).
- **Sent mail never replies.** `mail.sent` action threads are keyed
  `mail:<owner>:observe_<id>`. The gateway denies `mail_send`,
  `mail_draft_reply`, `mail_update_draft`, `notify`, Gmail send and draft calls,
  and anything `write_external` there, whatever the grants say. The turn says
  so too.

Ownerless inputs (including AI-only intake), agent outputs, approval
continuations and generated actions do not trigger rules. Matching
uses only the kind, source and owner. It cannot detect spam.
