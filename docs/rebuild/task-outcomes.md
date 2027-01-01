# Task outcomes: derived status

A finished model run (`run.status=completed`) is not the same as a finished
task. Each `/api/tasks` item carries `execution_status` and a `task_outcome`
(`outcome`, `reason`, `pending_work`). Since #13 the outcome is **derived by the
runtime from facts it already records, with no model call**. For processed mail the agent also reports findings through
`record_outcome` during the same turn.

Code: `runtime/task_outcomes.py` (`outcome_view`, `bind_run_task`,
`capture_receipt`), `runtime/store/task_outcomes.py`, the gateway's `_capture`
(`runtime/gateway/gateway.py`), and `runtime/tasks.py` (`task_outcome`).

## Rules

Evaluated in order over the task's latest linked run:

| Condition | `outcome` |
|---|---|
| run still running | `in_progress` |
| run failed, abandoned or cancelled | `blocked` |
| an approval or question of the task is pending | `awaiting_approval` |
| a **write** tool's latest call for an operation ended in error or was denied (or its approval was denied or expired) | `partial`, the reason names the failed tools |
| any processed mail source is missing, unverified or failed | `partial` |
| otherwise | `completed` |

`pending_work` lists open sources, reviews and unresolved fields. Read-tool errors, unknown tools and schema-invalid
calls never affect the status. Historical runs without a linked task show
`unknown`. The names are the ones the badges already map (Handler
`web/static/app/app.js` `outcomeBadge`, Crontal `HandlerTasks.tsx`
`TaskOutcomeBadge`).

## Task identity

`bind_run_task` links each run to a task. Task identity is derived from the
trigger event batch, so retries share a task. Approval and question continuations
join the task that asked when all their events belong to the same one; new user
turns and scheduled firings start new tasks. A pending approval on any linked run
holds the task at `awaiting_approval`.

## Write receipts

For each call to a non-read tool the gateway records one receipt row:
tool, operation key and `ok`/`error` status. Calls parked for approval are not
recorded; the approved execution is, and a denial or expiry is recorded as an
error. The operation key is the tool plus its identifying arguments (method/path,
message, draft, mailbox, inquiry or schedule ID; otherwise all arguments), so a
corrected retry of the same operation clears its error, while an unrelated success
of the same tool does not. A recording failure is logged and never turns into a
tool error. Tool results no longer carry `handler_receipt_id`, and no result facts
are stored.

## Per-source contract (#20)

See the [versioned event response](task-outcomes-sample.json). Use an instance
admin bearer token for either GET endpoint.

- `/api/outcomes/events/{event_id}` returns the latest findings and all run
  attempts for a processed source. Unknown or untracked events return 404.
- `/api/outcomes/missing?limit=100` returns `version` and `items`, newest
  attempts first (limit 1–500). It includes events with no report or any
  unverified change. Add `&include_failed=true` for explicit failures too.

The runtime binds each processed `mail.received`, `mail.sent` or `email.received`
event before execution. Each attempt adds a row to `task_sources`. The
`retry_state` describes execution (running, retry_pending, failed, completed
or unknown), independently of whether the event is accounted for.

Call `record_outcome` with empty `findings` to inspect earlier reports and
successful writes from tasks containing the event, including previous batches.
Reconcile committed writes before repeating an action. Report up to 50 findings
per call. Reuse the event ID and finding key (default `main`) to correct a
finding in `task_dispositions`. A created or updated finding requires a
matching tool and successful write receipt ID, unique to that finding.
A receipt proves the tool succeeded. Mapping a batch write to a particular
entity still relies on the reporting agent. When a remote commit has no
local receipt, check the remote record before retrying and report matched
if it already exists.

Matched, duplicate, review, irrelevant and failed require no write evidence.
Review and unresolved field names surface in pending work. Keep reasons short
and omit message text. Outcome logs contain counts and run IDs, and gateway
audit previews omit the report. Historical runs are not backfilled.

## Storage

`task_outcomes`, `task_run_links` and `task_receipts` remain (SQLite and
PostgreSQL, created at startup). New receipts are marked by
`facts='{"write": true}'`; older receipts (any tool, with facts) are ignored, so
historical read errors cannot mark old tasks `partial`. The `report` column and
the `task_job_links` table are no longer written; a later cleanup drops them. No
destructive migration in this release.

## History

Introduced 2026-11-09 (Handler v58) with model-reported outcomes
(`task_report_outcome` / `task_get_outcome`) checked against stored receipt
facts and RFQ job links. Removed 2026-12-29 (#13): reports were often rejected
for finished work (37% of reporting runs needed more than one call in one
pilot tenant), a deleted RFQ held its job open forever, and nothing but the badge
read the result. Each run lost one or two model turns to it.
