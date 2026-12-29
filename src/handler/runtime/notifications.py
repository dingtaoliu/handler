"""Notifications: store per user, publish live, and emit `notification.created`.

`Notifier.send` is the one entry point for the `notify` tool and for automatic
notifications (quota and question notices). A failed run notifies nobody: its
signal is the operator's `run failed` log line (run.py). Delivery to integrations
(e.g. Crontal's bell) happens through the outbox's sinks, never here.

A notification from an automation created in a chat (`Schedule.parent_thread_key`)
also goes back to that chat: it is appended to the chat's transcript as an
assistant message (no run is started; the chat's next turn is told about it,
see `RunExecutor._stream`) and sinks get its key as `origin_thread_key`.
"""
from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import asdict
from typing import Any

from .bus import BusMessage, RunEventBus
from .sinks import NOTIFICATION_CREATED, DomainEvent, Outbox
from .store.sqlite_memory import Notification
from .types import Message, Role, new_id, utcnow

logger = logging.getLogger("handler.runtime.notifications")

ALL = "all"
AUTOMATION_PREFIX = "automation:"


class Notifier:
    def __init__(self, store: Any, bus: RunEventBus, *, outbox: Outbox | None = None,
                 users_provider: Callable[[], list[str]] | None = None,
                 instance: str = "") -> None:
        self.store = store
        self.bus = bus
        self.outbox = outbox
        self.users_provider = users_provider
        self.instance = instance or "main"

    async def send(self, thread_key: str, run_id: str | None, message: str,
                   recipients: list[str] | str) -> tuple[str, list[Notification]]:
        """Store and publish one notification. Returns (notification id, rows).

        `recipients` is a list of user ids or "all". "all" fans out locally to
        the configured users and is passed on to sinks as "all", so an
        integration can resolve it against its own user directory.
        """
        if recipients == ALL:
            if self.users_provider is None:
                raise ValueError("Broadcast needs a users_provider")
            local = list(self.users_provider())
        elif isinstance(recipients, list) and all(isinstance(u, str) for u in recipients):
            local = recipients
            recipients = list(dict.fromkeys(recipients))
        else:
            raise ValueError("to must be a list of user ids or 'all'")
        notification_id = new_id("ntf")
        created_at = utcnow()
        origin = await self._deliver_to_origin(thread_key, run_id, message, notification_id)
        rows = []
        for user in dict.fromkeys(local):
            row = await self.store.add_notification(user, thread_key, run_id, message)
            data = asdict(row)
            data["created_at"] = row.created_at.isoformat()
            data["origin_thread_key"] = origin
            self.bus.publish(BusMessage(thread_key, run_id, "notification", data))
            rows.append(row)
        if self.outbox is not None and self.outbox.sinks:
            thread_type, thread_title = await self._thread_info(thread_key)
            await self.outbox.emit(DomainEvent(NOTIFICATION_CREATED, notification_id, {
                "id": notification_id, "instance": self.instance,
                "recipients": recipients, "message": message,
                "thread_key": thread_key, "run_id": run_id,
                "thread_type": thread_type, "thread_title": thread_title,
                "created_at": created_at.isoformat(),
                "notification_ids": [row.id for row in rows],
                "origin_thread_key": origin,
            }, occurred_at=created_at))
        return notification_id, rows

    async def _deliver_to_origin(self, thread_key: str, run_id: str | None, message: str,
                                 notification_id: str) -> str | None:
        """Add an automation's notification to the chat that created it.

        Returns that chat's thread key, or None (not an automation, created
        outside a chat, or the chat is gone). A failure here never stops the
        notification itself.
        """
        if not thread_key.startswith(AUTOMATION_PREFIX) or not hasattr(self.store, "get_schedule"):
            return None
        schedule_id = thread_key[len(AUTOMATION_PREFIX):]
        try:
            schedule = await self.store.get_schedule(schedule_id)
            origin = schedule.parent_thread_key if schedule is not None else None
            if not origin or await self.store.get_thread(origin) is None:
                return None
            await self.store.append_message(Message(
                origin, Role.ASSISTANT, [{"type": "text", "text": f"{schedule.name}: {message}"}],
                raw={"automation_result": {
                    "schedule_id": schedule.id, "name": schedule.name, "run_id": run_id,
                    "notification_id": notification_id, "thread_key": thread_key}}))
        except Exception:
            logger.warning("automation result not delivered to its chat", exc_info=True,
                           extra={"thread_key": thread_key})
            return None
        # Any message on the chat's thread makes an open web chat reload.
        self.bus.publish(BusMessage(origin, None, "message_added",
                                    {"schedule_id": schedule_id, "run_id": run_id}))
        return origin

    async def _thread_info(self, thread_key: str) -> tuple[str | None, str | None]:
        try:
            thread = await self.store.get_thread(thread_key)
            if thread is None:
                return None, None
            meta = (await self.store.thread_metadata([thread_key], None)).get(thread_key, {})
            return str(thread.type), meta.get("title")
        except Exception:
            logger.warning("thread info unavailable for notification", exc_info=True,
                           extra={"thread_key": thread_key})
            return None, None
