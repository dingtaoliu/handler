"""Plan fan-out within the transaction accepting the original input."""
from dataclasses import replace

from .types import Event, Lane, ThreadSpec, new_id

EMAIL = {"email.received": {"email"}, "mail.received": {"mailbox", "crontal"}}
SOURCES = {**EMAIL, "chat.message": {"web", "telegram"},
           "crontal.notification": {"crontal"}}


def selector(event: Event, spec: ThreadSpec | None):
    if (not spec or not spec.owner_user_id or event.user_id != spec.owner_user_id
            or event.source not in SOURCES.get(event.type, ())):
        return None
    return spec.owner_user_id, event.source, event.type


# One snapshot, including the managed-with-zero-rules case.
MATCH = """
    SELECT id, prompt FROM event_rules
    WHERE owner_id=? AND source=? AND kind=? AND enabled=1
    UNION ALL SELECT NULL, NULL FROM managed_email WHERE owner_id=? AND source=?
"""


def plan(event: Event, spec: ThreadSpec | None, rows):
    if not spec or not rows:
        return (event, spec), []
    if event.type in EMAIL:
        if not any(row["id"] is None for row in rows):
            return (event, spec), []
        original = (event, None)
    else:
        original = (event, spec)

    launches = []
    for row in rows:
        if row["id"] is None:
            continue
        # Keep the source thread's visibility prefix and untrusted-mail policy.
        key = f"{spec.type}:{spec.owner_user_id}:{new_id('action')}"
        metadata = {"rule_id": row["id"], "prompt": row["prompt"],
                    "source": event.source, "event_id": event.id,
                    "thread_key": spec.key, "source_key": event.idempotency_key}
        child = replace(event, id=new_id("evt"), source="automation", thread_key=key,
                        idempotency_key=f"action:{row['id']}:{event.idempotency_key}",
                        payload={**event.payload, "_action": metadata})
        launches.append((child, replace(spec, key=key, lane=Lane.BACKGROUND)))
    return original, launches
