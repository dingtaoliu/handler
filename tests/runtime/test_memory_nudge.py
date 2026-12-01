"""The hidden memory save reminder after a run that did work, and Codex context blocks."""

import logging

import pytest

from handler.runtime.bus import RunEventBus
from handler.runtime.harness.base import HarnessError, RunEvent, RunEventKind, RunRequest
from handler.runtime.memory import MemoryTools
from handler.runtime.observability.pricing import PriceTable
from handler.runtime.run import MEMORY_NUDGE_PROMPT, RunConfig, RunExecutor, _needs_memory_nudge
from handler.runtime.settings import SettingsService
from handler.runtime.store.sqlite import SQLiteStore
from handler.runtime.types import (
    Event, Lane, Message, Role, RunStatus, ThreadSpec, ThreadType, TokenUsage,
)

KEY = "chat:alice:c1"


class Memory(MemoryTools):
    index = "people/alice: Alice"

    async def index_text(self):
        return self.index

    async def relevant_text(self, thread_key, events=None):
        return ""


def tool(call_id, name, status="completed"):
    data = {"id": call_id, "tool": name, "kind": "mcp_tool_call", "input": {}}
    return [RunEvent(RunEventKind.TOOL_STARTED, data),
            RunEvent(RunEventKind.TOOL_FINISHED, {**data, "output": "ok", "status": status})]


class ScriptedHarness:
    """Answers each turn from a script: (tool names, reply, compacted)."""

    def __init__(self, name="codex"):
        self.name = name
        self.requests: list[RunRequest] = []
        self.script: list[tuple[list[str], str, bool]] = []
        self.fail_nudge: Exception | None = None

    async def run(self, req):
        self.requests.append(req)
        sid = req.session_id or f"sess_{len(self.requests)}"
        rollout = req.home / "sessions" / f"rollout-2026-11-30-{sid}.jsonl"
        rollout.parent.mkdir(parents=True, exist_ok=True)
        rollout.touch()  # what the run checks before resuming a Codex session
        yield RunEvent(RunEventKind.SESSION, {"session_id": sid})
        if req.prompt == MEMORY_NUDGE_PROMPT and self.fail_nudge is not None:
            raise self.fail_nudge
        tools, reply, compacted = self.script.pop(0) if self.script else ([], "ok", False)
        for i, name in enumerate(tools):
            for ev in tool(f"{len(self.requests)}-{i}", name):
                yield ev
        yield RunEvent(RunEventKind.ASSISTANT_TEXT, {"text": reply})
        yield RunEvent(RunEventKind.USAGE, {"model": "m"},
                       usage=TokenUsage(input_tokens=100, output_tokens=10))
        final = {"text": reply, "session_id": sid}
        if compacted:
            final["compacted"] = True
        yield RunEvent(RunEventKind.FINAL, final)

    async def interrupt(self, run_id):
        pass


@pytest.fixture
async def store(tmp_path):
    instance = SQLiteStore(tmp_path / "store.db")
    try:
        yield instance
    finally:
        await instance.close()


@pytest.fixture
def setup(store, tmp_path):
    settings = SettingsService(store)
    harness = ScriptedHarness()
    bus = RunEventBus()
    executor = RunExecutor(store, {harness.name: harness}, bus,
                           RunConfig(data_dir=tmp_path / "data", heartbeat_seconds=0.01,
                                     max_attempts=1),
                           PriceTable([]), settings=settings,
                           memory_tools=Memory(store, settings))
    return executor, harness, settings


async def turn(store, executor, text, *, key=KEY, type_=ThreadType.CHAT, harness="codex"):
    await store.put(Event("chat.message", "test", {"text": text}, f"{key}:{text}",
                          thread_key=key, user_id="alice"),
                    ThreadSpec(key, type_, Lane.INTERACTIVE, owner_user_id="alice",
                               harness=harness))
    lease, = await store.claim("worker", Lane.INTERACTIVE, 1, 60)
    await executor.execute(lease)


async def test_work_without_saving_gets_one_hidden_reminder(store, setup, caplog):
    executor, harness, _ = setup
    harness.script = [(["shell", "handler/crontal_api_get"], "Here is the answer", False),
                      (["handler/memory_save"], "DONE", False)]
    with caplog.at_level(logging.INFO, logger="handler.runtime.run"):
        await turn(store, executor, "do the work")
    first, nudge = harness.requests
    assert nudge.prompt == MEMORY_NUDGE_PROMPT
    assert nudge.session_id == "sess_1" and nudge.run_id == first.run_id
    assert nudge.context is None and nudge.images == []
    # The reminder's reply is nowhere in the chat; its tool call and usage are on the run.
    messages = await store.list_messages(KEY)
    texts = [b.get("text") for m in messages for b in m.blocks if b.get("type") == "text"]
    assert "Here is the answer" in texts and "DONE" not in texts
    assert not any(b.get("name") == "handler/memory_save"
                   for m in messages for b in m.blocks)
    run, = await store.list_runs(KEY)
    assert run.status == RunStatus.COMPLETED
    assert run.usage.input_tokens == 200 and run.usage.output_tokens == 20
    steps = await store.list_steps(run.id)
    assert any(s.name == "handler/memory_save" for s in steps)
    assert not any(s.data.get("text") == "DONE" for s in steps)
    record, = [r for r in caplog.records if r.getMessage() == "memory nudge"]
    assert record.saved is True and record.tools == ["memory_save"]


@pytest.mark.parametrize("tools", [
    [],  # no work
    ["handler/thread_set_title", "handler/memory_read"],  # housekeeping only
    ["shell", "handler/memory_save"],  # saved already
    ["shell", "memory_rewrite"],
])
async def test_no_reminder(store, setup, tools):
    executor, harness, _ = setup
    harness.script = [(tools, "answer", False)]
    await turn(store, executor, "hello")
    assert len(harness.requests) == 1


async def test_reminder_only_on_configured_thread_types_and_when_on(store, setup):
    executor, harness, settings = setup
    harness.script = [(["shell"], "a", False)]
    await turn(store, executor, "x", key="crontal:rfq:1", type_=ThreadType.CRONTAL)
    assert len(harness.requests) == 1
    memory, version = await settings.get("memory")
    await settings.put("memory", {**memory, "save_nudge": False}, None, version)
    harness.script = [(["shell"], "a", False)]
    await turn(store, executor, "y")
    assert len(harness.requests) == 2  # off: no reminder on chat either
    memory, version = await settings.get("memory")
    await settings.put("memory", {**memory, "save_nudge": True,
                                  "save_nudge_thread_types": ["crontal"]}, None, version)
    harness.script = [(["shell"], "a", False), ([], "DONE", False)]
    await turn(store, executor, "z", key="crontal:rfq:1", type_=ThreadType.CRONTAL)
    assert harness.requests[-1].prompt == MEMORY_NUDGE_PROMPT


async def test_failed_reminder_keeps_the_run_completed(store, setup, caplog):
    executor, harness, _ = setup
    harness.script = [(["shell"], "the answer", False)]
    harness.fail_nudge = HarnessError("boom")
    with caplog.at_level(logging.INFO, logger="handler.runtime.run"):
        await turn(store, executor, "go")
    run, = await store.list_runs(KEY)
    assert run.status == RunStatus.COMPLETED
    texts = [b.get("text") for m in await store.list_messages(KEY) for b in m.blocks]
    assert "the answer" in texts
    record, = [r for r in caplog.records if r.getMessage() == "memory nudge"]
    assert record.saved is False and "boom" in record.error
    assert (await store.get_thread(KEY)).pending_since is None


async def test_failed_run_gets_no_reminder(store, setup):
    executor, harness, _ = setup
    original = harness.run

    async def failing(req):
        async for ev in original(req):
            if ev.kind is RunEventKind.TOOL_FINISHED:
                yield ev
                raise HarnessError("died")
            yield ev

    harness.run = failing
    harness.script = [(["shell"], "x", False)]
    await turn(store, executor, "go")
    assert len(harness.requests) == 1


async def test_reminder_compaction_clears_the_context_hash(store, setup):
    executor, harness, _ = setup
    harness.script = [(["shell"], "a", False), (["memory_save"], "DONE", True)]
    await turn(store, executor, "one")
    assert (await store.get_thread(KEY)).context_hash is None
    harness.script = [([], "b", False)]
    await turn(store, executor, "two")
    assert harness.requests[-1].context.startswith("<handler_context>")


def test_pending_approval_or_question_means_no_reminder():
    def msg(*blocks):
        return Message(KEY, Role.TOOL, list(blocks))
    work = msg({"type": "tool_call", "name": "shell"})
    assert _needs_memory_nudge([work])
    assert not _needs_memory_nudge([work, Message(KEY, Role.EVENT,
                                                  [{"type": "approval_request"}])])
    assert not _needs_memory_nudge([work, Message(KEY, Role.EVENT,
                                                  [{"type": "question_request"}])])
    assert _needs_memory_nudge([msg({"type": "tool_call", "name": "handler__write_spreadsheet"})])


# --- Codex gets the <handler_context> block on the turn, like openai_agents ---


async def test_codex_context_block_first_turn_change_and_compaction(store, setup):
    executor, harness, _ = setup
    memory = executor.memory_tools
    await turn(store, executor, "one")
    await turn(store, executor, "two")
    memory.index = "people/alice: Alice\nrfq/7: Acme"
    await turn(store, executor, "three")
    harness.script = [([], "four", True)]  # Codex compacted the session
    await turn(store, executor, "four")
    await turn(store, executor, "five")
    one, two, three, four, five = harness.requests
    assert one.session_id is None and one.context.startswith("<handler_context>")
    assert "You are talking with alice" in one.context
    assert "people/alice" not in one.instructions
    assert "not from the person" in one.instructions
    assert two.session_id == "sess_1" and two.context is None
    assert "rfq/7: Acme" in three.context
    assert four.context is None
    assert five.context == three.context  # re-sent after the compaction
    assert one.instructions == five.instructions
    assert one.auto_compact_tokens == 150_000
