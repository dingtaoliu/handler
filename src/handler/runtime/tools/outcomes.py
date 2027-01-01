"""The `record_outcome` tool: one disposition per finding of each source event.

Offered on non-chat threads only. The runtime verifies mutation claims against
the task's write receipts (task_outcomes.record_findings); an unverified claim is
stored as such rather than refused, so a run reports once. See
docs/rebuild/task-outcomes.md.
"""

from typing import Any

from ..context import RunContext
from ..gateway.base import ToolResult, ToolSpec
from ..task_outcomes import DISPOSITIONS, MAX_FINDINGS, record_findings
from ..types import Risk

TOOL = "record_outcome"


class OutcomeTools:
    def __init__(self, store: Any) -> None:
        self.store = store

    async def available_tool_names(self, ctx: RunContext) -> set[str]:
        return set() if ctx.thread_key.startswith("chat:") else {TOOL}

    async def _record(self, ctx: RunContext, args: dict) -> ToolResult:
        if not hasattr(self.store, "put_task_disposition"):
            return ToolResult("Outcomes are not recorded on this store", is_error=True)
        return ToolResult(await record_findings(self.store, ctx, args["findings"]))

    def tools(self) -> list[ToolSpec]:
        finding = {"type": "object", "properties": {
            "event_id": {"type": "string", "description": "A listed source event id."},
            "disposition": {"type": "string", "enum": list(DISPOSITIONS), "description": (
                "created/updated: a write tool changed a record (name it in `tool`); "
                "matched: it belongs to an existing record, nothing changed; duplicate: "
                "already handled; review: a person must decide; irrelevant: nothing to do; "
                "failed: you could not process it.")},
            "key": {"type": "string", "description": (
                "Distinguishes several findings of one event (e.g. one per line item). "
                "Reuse the same key when reporting again.")},
            "tool": {"type": "string", "description": "The write tool that made the change."},
            "receipt_id": {"type": "string", "description": "Successful write receipt id for this finding."},
            "entity": {"type": "string", "description": "Short reference, e.g. rfq:1042."},
            "unresolved_fields": {"type": "array", "items": {"type": "string"},
                                  "description": "Names of fields you could not determine."},
            "reason": {"type": "string", "description": "One short phrase; never quote the message."},
        }, "required": ["event_id", "disposition"], "additionalProperties": False}
        return [ToolSpec(
            TOOL, "task.report", Risk.READ,
            "Pass empty findings to inspect previous findings and successful writes by event "
            "in chronological order. Check before retrying a write. Report each event before finishing. "
            "For created or updated give tool and receipt_id, one receipt per finding. "
            "Returns each finding's verification and the sources still open.",
            {"type": "object", "properties": {
                "findings": {"type": "array", "items": finding, "minItems": 0,
                             "maxItems": MAX_FINDINGS},
            }, "required": ["findings"], "additionalProperties": False}, self._record,
        )]
