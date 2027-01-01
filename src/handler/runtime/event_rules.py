"""Plan fan-out within the transaction accepting the original input.

One dispatch path for every input an owner's rules (automation policies) can
act on: live mail in and out (`mail.received`, `mail.sent`), legacy intake mail
(`email.received`), schedules and manual runs (`automation.fired`), plus the
additive chat and Crontal notification rules. A rule's action is a prompt, a
catalog skill (skills.py) or both; each match is one background run whose event
carries the dispatch record (`_action`), see docs/rebuild/event-rules.md.

Cutover is per input, never both: for mail kinds the owner's managed switch
replaces the legacy handling (even with zero rules); for `automation.fired` a
matching rule replaces the schedule's own prompt run. Without either, the
legacy handling runs exactly as before.
"""
import json
import re
from dataclasses import replace

from .types import Event, Lane, ThreadSpec, new_id

# Kinds whose rules run only under the owner's managed switch for the source.
EMAIL = {"email.received": {"email"}, "mail.received": {"mailbox", "crontal"},
         "mail.sent": {"mailbox"}}
SCHEDULED = {"automation.fired": {"scheduler", "web"}}
SOURCES = {**EMAIL, **SCHEDULED, "chat.message": {"web", "telegram"},
           "crontal.notification": {"crontal"}}
# Payload fields a rule's scope may pin, per kind (equality on the payload).
SCOPE_FIELDS = {"mail.received": {"mailbox_id"}, "mail.sent": {"mailbox_id"},
                "automation.fired": {"schedule_id"}}
# Inputs written by people outside the merchant; a run on them stays untrusted.
EXTERNAL = {"email.received", "mail.received", "mail.sent", "crontal.notification"}
# An observation: mail a person already sent. Its action threads can't reply.
OBSERVATIONS = {"mail.sent"}
# Shown by `mail.sent` events whose conversation thread doesn't exist yet: with
# no managed switch, the legacy observation is stored without a run.
ROUTE_IF_THREAD_EXISTS = {"mail.sent"}

# Action thread keys: <source thread type>:<owner>:<action|observe>_<16 hex>.
ACTION_KEY = re.compile(r"[^:]+:[^:]+:(action|observe)_[0-9a-f]{16}")


def is_action_key(key: str | None) -> bool:
    return bool(ACTION_KEY.fullmatch(key or ""))


def is_observation_key(key: str | None) -> bool:
    match = ACTION_KEY.fullmatch(key or "")
    return bool(match and match.group(1) == "observe")


def selector(event: Event, spec: ThreadSpec | None):
    if (not spec or not spec.owner_user_id or event.user_id != spec.owner_user_id
            or event.source not in SOURCES.get(event.type, ())):
        return None
    return spec.owner_user_id, event.source, event.type


# One snapshot, including the managed-with-zero-rules case.
MATCH = """
    SELECT id, prompt, skill, scope FROM event_rules
    WHERE owner_id=? AND source=? AND kind=? AND enabled=1
    UNION ALL SELECT NULL, NULL, NULL, NULL FROM managed_email WHERE owner_id=? AND source=?
"""


def _scope(row) -> dict:
    value = row["scope"]
    if isinstance(value, str):
        value = json.loads(value) if value else None
    return value or {}


def _matches(event: Event, row) -> bool:
    return all(str(event.payload.get(field)) == str(want)
               for field, want in _scope(row).items())


def dispatch_record(event: Event, spec: ThreadSpec, row) -> dict:
    """The `_action` record: which rule ran what, on whose input, at what trust."""
    direction = event.payload.get("direction")
    if event.type in ("mail.received", "email.received") and direction is None:
        direction = "in"
    record = {"rule_id": row["id"], "prompt": row["prompt"] or "",
              "source": event.source, "kind": event.type, "event_id": event.id,
              "thread_key": spec.key, "source_key": event.idempotency_key,
              "owner": spec.owner_user_id,
              "trust": "external" if event.type in EXTERNAL else "internal",
              "direction": direction}
    if row["skill"]:
        record["skill"] = row["skill"]
    for field in ("mailbox_id", "schedule_id"):
        if event.payload.get(field):
            record[field] = event.payload[field]
    return record


def plan(event: Event, spec: ThreadSpec | None, rows, *, thread_exists: bool = True):
    """(original, launches): the input's own (event, spec) and one per matched rule.

    `thread_exists` says whether the original thread is already there; only read
    for ROUTE_IF_THREAD_EXISTS kinds, whose legacy handling needs it.
    """
    legacy = spec if (event.type not in ROUTE_IF_THREAD_EXISTS or thread_exists) else None
    if not spec or not rows:
        return (event, legacy), []
    if event.type in EMAIL:
        if not any(row["id"] is None for row in rows):
            return (event, legacy), []
        original = (event, None)
    else:
        original = (event, legacy)

    launches = []
    for row in rows:
        if row["id"] is None or not _matches(event, row):
            continue
        # Keep the source thread's type prefix: it carries the untrusted-input
        # policy floor (gateway/policy.py) for every attempt and continuation.
        marker = "observe" if event.type in OBSERVATIONS else "action"
        key = f"{spec.type}:{spec.owner_user_id}:{new_id(marker)}"
        child = replace(event, id=new_id("evt"), source="automation", thread_key=key,
                        idempotency_key=f"action:{row['id']}:{event.idempotency_key}",
                        payload={**event.payload,
                                 "_action": dispatch_record(event, spec, row)})
        launches.append((child, replace(spec, key=key, lane=Lane.BACKGROUND)))
    if event.type in SCHEDULED and launches:
        original = (event, None)  # the rule replaces the schedule's own prompt run
    return original, launches
