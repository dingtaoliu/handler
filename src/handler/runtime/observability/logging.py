"""JSON-lines logging that tags records with the current run context."""

from __future__ import annotations

import hashlib
import json
import logging
import logging.handlers
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import IO

from ..context import current_run, current_tenant

# Attributes every LogRecord has; anything else came from `extra=` and is logged.
_STANDARD_ATTRS = set(vars(logging.makeLogRecord({}))) | {"message", "asctime", "taskName"}


_FIELDS = {"run_id", "event_ids", "event_id", "thread_type", "attempts", "retry_in",
           "failed_before_upgrade", "sink", "mailbox", "status", "since"}


def _opaque(value: object) -> str:
    return hashlib.sha256(str(value).encode()).hexdigest()[:24]


def worker_event(logger: logging.Logger, level: int, event: str, message: str, *,
                 tenant: str | None = None, **fields: object) -> None:
    """Keep legacy alert messages. Only worker-owned metadata reaches the log."""
    component = event.split(".")[0]
    scope = tenant or current_tenant() or "main"
    safe = {k: v for k, v in fields.items() if k in _FIELDS}
    for key in ("thread_key", "key", "merchant_id"):
        if key in fields:
            safe[key] = _opaque(fields[key])
    if level >= logging.WARNING:
        safe["error"] = "[redacted]"
    identity = [scope, component, safe.get("mailbox"), safe.get("merchant_id"),
                safe.get("sink"), safe.get("key"), safe.get("event_id"), safe.get("run_id")]
    logger.log(level, message, extra={
        "event": event, "severity": logging.getLevelName(level), "component": component,
        "tenant": scope, "correlation_id": _opaque(json.dumps(identity)), **safe})


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        out = {
            "ts": datetime.fromtimestamp(record.created, timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        ctx = current_run()
        if ctx is not None and not hasattr(record, "correlation_id"):
            out["run_id"] = ctx.run_id
            out["thread_key"] = ctx.thread_key
        for key, value in vars(record).items():
            if key not in _STANDARD_ATTRS and key not in out:
                out[key] = value
        if record.exc_info:
            out["exc_info"] = self.formatException(record.exc_info)
        return json.dumps(out, ensure_ascii=False, default=str)


def configure_json_logging(
    level: str = "INFO", stream: IO[str] | None = None, file: Path | None = None
) -> None:
    """Log JSON lines to `stream`, and also to a rotating `file` (10 MB x 5)."""
    handlers: list[logging.Handler] = [logging.StreamHandler(stream or sys.stderr)]
    if file is not None:
        file = Path(file)
        file.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(logging.handlers.RotatingFileHandler(
            file, maxBytes=10 * 1024 * 1024, backupCount=5, encoding="utf-8"))
    root = logging.getLogger()
    for h in list(root.handlers):
        if isinstance(h.formatter, JsonFormatter):
            root.removeHandler(h)
            h.close()
    for handler in handlers:
        handler.setFormatter(JsonFormatter())
        root.addHandler(handler)
    root.setLevel(level.upper())
