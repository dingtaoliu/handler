"""Harness adapter contract.

A harness is a vendor agent loop (Codex, Claude Code, ...). Handler never
implements the loop; an adapter starts or resumes the harness's session for a
thread, sends one turn, and streams normalized RunEvents back.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, AsyncIterator, Protocol

from ..types import TokenUsage, utcnow


class RunEventKind(StrEnum):
    SESSION = "session"  # data: {"session_id"}; emitted once the harness reports it
    TURN_STARTED = "turn_started"
    ASSISTANT_TEXT = "assistant_text"  # data: {"text"}
    REASONING = "reasoning"  # data: {"text"} (summary, may be empty)
    TOOL_STARTED = "tool_started"  # data: {"id", "tool", "kind", "input"}
    TOOL_FINISHED = "tool_finished"  # data: {"id", "tool", "kind", "input", "output", "status", "exit_code"?}
    # usage: TokenUsage for one turn or model call; data: {"model", "single_request"?}.
    # single_request=True means exactly one model request (enables per-request pricing).
    USAGE = "usage"
    ERROR = "error"  # data: {"message", "retryable": bool}
    # data: {"text", "session_id", "compacted"?}; always the last event on success.
    # USAGE data may also carry "request_id", "metering_quality" and (Codex)
    # "rate_limits": the subscription's plan and used percent per window.
    # compacted=True: the session's older items were compacted this turn.
    FINAL = "final"


@dataclass(frozen=True)
class RunEvent:
    kind: RunEventKind
    data: dict[str, Any] = field(default_factory=dict)
    usage: TokenUsage | None = None
    raw: dict[str, Any] | None = None  # harness-native event, kept verbatim
    at: datetime = field(default_factory=utcnow)


@dataclass(frozen=True)
class McpServerSpec:
    """An MCP server the harness should connect to (e.g. handler's gateway)."""

    name: str
    url: str | None = None  # streamable HTTP
    command: list[str] | None = None  # stdio
    headers: dict[str, str] = field(default_factory=dict)
    env: dict[str, str] = field(default_factory=dict)


RUN_LIMIT_NOTICE = ("I stopped here because this request reached the plan's limit for one "
                    "run. Send a follow-up to continue.")


@dataclass(frozen=True)
class RunLimits:
    timeout_seconds: float = 900.0
    max_turns: int | None = None
    max_tokens: int | None = None  # input + output, across the whole run


@dataclass(frozen=True)
class RunRequest:
    run_id: str
    thread_key: str
    workspace: Path  # working directory for the harness process
    home: Path  # isolated harness home (e.g. CODEX_HOME); holds session files
    prompt: str  # the rendered turn (new events only, never full history)
    instructions: str = ""  # system/developer instructions
    session_id: str | None = None  # resume this session if set
    model: str | None = None
    reasoning_effort: str | None = None
    mcp_servers: list[McpServerSpec] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)  # extra env for the process
    images: list[Path] = field(default_factory=list)  # image attachments for this turn
    limits: RunLimits = field(default_factory=RunLimits)
    # The thread's previous run never finished (worker died or lost its lease):
    # the harness should repair its session before sending this turn.
    repair_session: bool = False
    fresh_session: bool = False  # deliberate rotation; never replay old raw transcript
    bounded_task_models: dict[str, str] = field(default_factory=dict)
    # OpenAI prompt caching (openai_agents only; other harnesses ignore it).
    # None: the SDK derives its own key per conversation.
    prompt_cache_key: str | None = None
    # Per-run Handler context (<handler_context> block: memory index, linked
    # memory, speaker) to send this turn as a user-role input item before the
    # prompt (openai_agents: its own input item; Codex: prepended to the turn's
    # text). None when the session already holds the same block.
    context: str | None = None
    # Codex: model_auto_compact_token_limit (efficiency setting
    # codex_auto_compact_tokens). None/0: not passed. Other harnesses ignore it.
    auto_compact_tokens: int | None = None


class HarnessError(Exception):
    """A failed run. `retryable`: the run is attempted again after a backoff.

    `retry_after`: the least delay (seconds) before that attempt. `max_attempts`:
    a lower attempt limit for this kind of error than the run's own.
    """

    def __init__(self, message: str, retryable: bool = False, *,
                 retry_after: float | None = None, max_attempts: int | None = None):
        super().__init__(message)
        self.retryable = retryable
        self.retry_after = retry_after
        self.max_attempts = max_attempts


class Harness(Protocol):
    name: str

    def run(self, req: RunRequest) -> AsyncIterator[RunEvent]:
        """Run one turn. Yields events; the last event is FINAL on success.

        Raises HarnessError on failure (after yielding an ERROR event when
        possible). Must clean up the child process on cancellation.
        """
        ...

    async def interrupt(self, run_id: str) -> None:
        """Stop an in-flight run started with this run_id."""
        ...
