"""The derived task status (no model report) is identical on SQLite and Postgres."""
from types import SimpleNamespace

import pytest

from handler.runtime.context import RunContext
from handler.runtime.gateway import Gateway, GrantPolicy
from handler.runtime.gateway.base import ToolResult, ToolSpec
from handler.runtime.settings import GrantsSettings
from handler.runtime.task_outcomes import bind_run_task, outcome_view
from handler.runtime.types import Event, Risk, RunStatus, ThreadType

from .test_tasks import _complete, _start


class Tools:
    """A write tool that fails until fixed, a read tool that fails, one that asks."""

    def __init__(self):
        self.fixed = False

    async def upload(self, ctx, args):
        return ToolResult({"id": 7}) if self.fixed else ToolResult("upload failed", is_error=True)

    async def lookup(self, ctx, args):
        return ToolResult("not found", is_error=True)

    async def send(self, ctx, args):
        return ToolResult({"status": "sent"})

    def tools(self):
        obj = {"type": "object", "properties": {"path": {"type": "string"}},
               "required": ["path"], "additionalProperties": False}
        return [ToolSpec("upload_file", "file.upload", Risk.WRITE_INTERNAL, "t", obj, self.upload),
                ToolSpec("lookup", "file.read", Risk.READ, "t", obj, self.lookup),
                ToolSpec("send_mail", "mail.send", Risk.WRITE_EXTERNAL, "t", obj, self.send)]


@pytest.fixture
def harness(domain_store, clock):
    async def emit(event):
        pass
    tools = Tools()
    gateway = Gateway(domain_store, GrantPolicy(GrantsSettings().model_dump(mode="json")), emit_event=emit)
    gateway.register(tools)

    async def start(key):
        lease, run = await _start(domain_store, clock, key, ThreadType.AUTOMATION, {"name": key})
        await bind_run_task(domain_store, run, [Event(type="automation.fired", source="test",
                            payload={}, idempotency_key=key)], SimpleNamespace(key=key))
        return lease, run, RunContext(run.id, key, user_id="owner", acting_as="owner")

    async def outcome(run):
        return (await outcome_view(domain_store, run.id))["outcome"]
    return SimpleNamespace(store=domain_store, clock=clock, gateway=gateway, tools=tools,
                           start=start, outcome=outcome)


async def test_clean_run_is_completed_and_untracked_runs_have_none(harness):
    assert await outcome_view(harness.store, "historical") is None
    lease, run, _ = await harness.start("automation:clean")
    assert await harness.outcome(run) == "in_progress"
    await _complete(harness.store, harness.clock, lease, run, "done")
    view = await outcome_view(harness.store, run.id)
    assert (view["outcome"], view["pending_work"]) == ("completed", [])


async def test_failed_read_and_invalid_call_do_not_affect_the_status(harness):
    lease, run, ctx = await harness.start("automation:read")
    assert (await harness.gateway.call(ctx, "lookup", {"path": "/x"})).is_error
    assert (await harness.gateway.call(ctx, "upload_file", {"bogus": 1})).is_error  # schema-invalid
    await _complete(harness.store, harness.clock, lease, run, "done")
    assert await harness.outcome(run) == "completed"


async def test_failed_write_never_retried_is_partial(harness):
    lease, run, ctx = await harness.start("automation:write")
    result = await harness.gateway.call(ctx, "upload_file", {"path": "/a"})
    assert result.is_error and "handler_receipt_id" not in str(result.content)
    await harness.gateway.call(ctx, "upload_file", {"path": "/b"})
    harness.tools.fixed = True
    await harness.gateway.call(ctx, "upload_file", {"path": "/c"})  # unrelated success
    await _complete(harness.store, harness.clock, lease, run, "done")
    view = await outcome_view(harness.store, run.id)
    assert view["outcome"] == "partial" and "upload_file" in view["reason"]
    assert view["failed_tools"] == ["upload_file", "upload_file"]


async def test_failed_write_later_retried_successfully_is_completed(harness):
    lease, run, ctx = await harness.start("automation:retry")
    await harness.gateway.call(ctx, "upload_file", {"path": "/a"})
    harness.tools.fixed = True
    result = await harness.gateway.call(ctx, "upload_file", {"path": "/a"})
    assert result.content == {"id": 7}  # no handler_receipt_id in tool results
    await _complete(harness.store, harness.clock, lease, run, "done")
    assert await harness.outcome(run) == "completed"


async def test_pending_approval_then_denial(harness):
    lease, run, ctx = await harness.start("automation:approve")
    waiting = await harness.gateway.call(ctx, "send_mail", {"path": "/m"})
    assert waiting.content["status"] == "pending_approval"
    await _complete(harness.store, harness.clock, lease, run, "asked")
    assert await harness.outcome(run) == "awaiting_approval"
    await harness.gateway.deny(waiting.content["approval_id"], "owner", "no")
    assert await harness.outcome(run) == "partial"  # a denied write is unresolved


async def test_failed_run_is_blocked(harness):
    lease, run, _ = await harness.start("automation:dead")
    run.status, run.error, run.finished_at = RunStatus.FAILED, "boom", harness.clock()
    await harness.store.finish_run(lease, run)
    assert await harness.outcome(run) == "blocked"
