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

Mail rules are dormant until the corresponding switch is on. Managed mode
replaces legacy handling even with zero enabled matches. Only setting the
switch to false restores legacy handling for future deliveries. Existing
sender gates, mailbox wake settings and plan limits still apply. Each queued
action is metered like its source. Replaying an accepted input does not
reevaluate it against changed rules.

Ownerless inputs (including AI-only intake), agent outputs, schedules,
approval continuations and generated actions do not trigger rules. Matching
uses only the kind, source and owner. It cannot detect spam.
