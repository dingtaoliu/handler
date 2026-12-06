from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import signal
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator

from ..types import TokenUsage
from .base import HarnessError, McpServerSpec, RunEvent, RunEventKind, RunRequest

logger = logging.getLogger(__name__)
_STDERR_BYTES = 4096
_TOOL_TYPES = {"command_execution", "mcp_tool_call", "file_change", "web_search"}

SANDBOX_MODES = ("workspace-write", "read-only", "danger-full-access")

# The Codex process inherits only these variables from handler's environment.
# Everything else (DATABASE_URL, HANDLER_ADMIN_KEY, storage credentials, ...) is
# withheld, because commands the agent runs can read Codex's environment.
DEFAULT_ENV_ALLOWLIST = (
    "PATH", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "TMPDIR", "TERM",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE",
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY",
)
# Needed by the Codex process itself to call the model; hidden from the commands
# it runs by the shell environment policy below.
CODEX_CREDENTIAL_ENV = ("CODEX_API_KEY", "OPENAI_API_KEY")
# Glob patterns (case-insensitive in Codex) removed from every command's env.
SHELL_ENV_EXCLUDE = (
    "CODEX_API_KEY", "OPENAI_API_KEY", "*_KEY", "*KEY_*", "*TOKEN*", "*SECRET*",
    "*PASSWORD*", "*DATABASE_URL*", "AWS_*", "BUCKETEER_*",
)


def file_tools_note() -> str:
    """How Codex reads office files and PDFs: handler's own reader, so both
    harnesses see the same text (the documents package). Images: Codex's view_image."""
    import sys

    script = Path(sys.executable).parent / "handler-read"
    command = str(script) if script.exists() else "handler-read"
    return (
        "# Reading files\n"
        f"For Excel/CSV, Word, PDF, PowerPoint, .msg, EPUB or HTML files run `{command} FILE` "
        "(options: --sheet NAME, --cells A1:H200, --pages 2-5, --as-images, --offset N). "
        "Output is capped and ends with how to read the next part. Scanned PDFs (and "
        "--as-images) save page images and print their paths. Open images with "
        "view_image. Don't print binary files with cat."
    )


def codex_binary() -> str:
    binary = os.environ.get("HANDLER_CODEX_BIN") or shutil.which("codex")
    if binary:
        return binary
    raise FileNotFoundError("Codex executable not found; set HANDLER_CODEX_BIN or add codex to PATH")


def _toml_key(value: str) -> str:
    return value if re.fullmatch(r"[A-Za-z0-9_-]+", value) else json.dumps(value)


def _toml(value: str | list[str] | dict[str, str]) -> str:
    if isinstance(value, dict):
        return "{" + ", ".join(f"{_toml_key(k)}={_toml(v)}" for k, v in value.items()) + "}"
    return json.dumps(value, ensure_ascii=False)


def _mcp_args(servers: list[McpServerSpec]) -> list[str]:
    args: list[str] = []
    for server in servers:
        prefix = f"mcp_servers.{_toml_key(server.name)}"
        settings: dict[str, str | list[str] | dict[str, str]] = {}
        # Handler's gateway authorizes every MCP call (grants + approvals), so
        # Codex must not hold calls for a human prompt nobody can answer.
        settings["default_tools_approval_mode"] = "approve"
        if server.url is not None:
            settings["url"] = server.url
            if server.headers:
                settings["http_headers"] = server.headers
        elif server.command:
            settings["command"] = server.command[0]
            settings["args"] = server.command[1:]
            settings["env"] = server.env
        for key, value in settings.items():
            args.extend(["-c", f"{prefix}.{key}={_toml(value)}"])
    return args


def _tool_data(item: dict[str, Any], *, finished: bool) -> dict[str, Any]:
    kind = item["type"]
    tool = "shell" if kind == "command_execution" else kind
    if kind == "mcp_tool_call" and item.get("server") and item.get("tool"):
        tool = f"{item['server']}/{item['tool']}"
    data = {"id": item.get("id"), "tool": tool, "kind": kind, "input": tool_input(item)}
    if finished:
        data.update(
            output=item.get("aggregated_output", item.get("result")),
            status=item.get("status"),
            exit_code=item.get("exit_code"),
        )
        result = item.get("result")
        is_error = (bool(item.get("error")) or item.get("exit_code") not in (None, 0)
                    or isinstance(result, dict) and bool(result.get("isError") or result.get("is_error")))
        if is_error:
            data.update(status="error", is_error=True)
    return data


_OUTPUT_KEYS = {"id", "type", "status", "aggregated_output", "result", "exit_code", "error"}


def tool_input(item: dict[str, Any]) -> Any:
    """The arguments of a Codex tool item (started or completed)."""
    if item.get("type") == "command_execution":
        return item.get("command", "")
    return {k: v for k, v in item.items() if k not in _OUTPUT_KEYS}


def _event(raw: dict[str, Any], model: str | None) -> RunEvent | None:
    event_type = raw.get("type")
    if not isinstance(event_type, str):
        logger.debug("Skipping Codex event with an unknown type: %r", raw)
        return None
    if event_type == "thread.started":
        return RunEvent(RunEventKind.SESSION, {"session_id": raw.get("thread_id")}, raw=raw)
    if event_type == "turn.started":
        return RunEvent(RunEventKind.TURN_STARTED, raw=raw)
    if event_type in {"item.started", "item.completed"}:
        item = raw.get("item")
        if not isinstance(item, dict):
            logger.debug("Skipping Codex event without an item: %r", raw)
            return None
        kind = item.get("type")
        finished = event_type == "item.completed"
        if isinstance(kind, str) and kind in _TOOL_TYPES:
            mapped = RunEventKind.TOOL_FINISHED if finished else RunEventKind.TOOL_STARTED
            return RunEvent(mapped, _tool_data(item, finished=finished), raw=raw)
        if finished and isinstance(kind, str) and kind in {"agent_message", "reasoning"}:
            mapped = RunEventKind.ASSISTANT_TEXT if kind == "agent_message" else RunEventKind.REASONING
            return RunEvent(mapped, {"text": item.get("text", "")}, raw=raw)
    elif event_type == "turn.completed":
        usage = raw.get("usage") or {}
        return RunEvent(
            RunEventKind.USAGE,
            {"model": raw.get("model") or model},
            usage=TokenUsage(
                input_tokens=usage.get("input_tokens", 0),
                cached_input_tokens=usage.get("cached_input_tokens", 0),
                cache_write_tokens=usage.get("cache_write_input_tokens", 0),
                output_tokens=usage.get("output_tokens", 0),
                reasoning_tokens=usage.get("reasoning_output_tokens", 0),
            ),
            raw=raw,
        )
    elif event_type in {"turn.failed", "error"}:
        error = raw.get("error") or raw
        if isinstance(error, str):
            error = {"message": error}
        return RunEvent(
            RunEventKind.ERROR,
            {
                "message": error.get("message", "Codex turn failed"),
                "retryable": bool(error.get("retryable", raw.get("retryable", False))),
            },
            raw=raw,
        )
    logger.debug("Skipping unknown Codex event: %r", raw)
    return None


# --- Session rollout files -------------------------------------------------
#
# `turn.completed.usage` on a resumed session is the session's cumulative total,
# not this run's. Codex's rollout file (<CODEX_HOME>/sessions/YYYY/MM/DD/
# rollout-<ts>-<session_id>.jsonl) records every model call: a top-level
# `token_usage_record` per response (with its response_id, including the
# compaction request) and `event_msg` `token_count` events (cumulative
# `total_token_usage`, per-call `last_token_usage`, `rate_limits`). A top-level
# `compacted` line marks an auto-compaction. A run's usage is what the files
# gained during the run.


def _usage_of(value: Any) -> TokenUsage | None:
    if not isinstance(value, dict):
        return None
    try:
        return TokenUsage(
            input_tokens=int(value.get("input_tokens") or 0),
            cached_input_tokens=int(value.get("cached_input_tokens") or 0),
            cache_write_tokens=int(value.get("cache_write_input_tokens") or 0),
            output_tokens=int(value.get("output_tokens") or 0),
            reasoning_tokens=int(value.get("reasoning_output_tokens") or 0),
        )
    except (TypeError, ValueError):
        return None


def _minus(a: TokenUsage, b: TokenUsage) -> TokenUsage | None:
    """a - b, or None when any field would go negative (not a cumulative pair)."""
    out = TokenUsage(a.input_tokens - b.input_tokens,
                     a.cached_input_tokens - b.cached_input_tokens,
                     a.cache_write_tokens - b.cache_write_tokens,
                     a.output_tokens - b.output_tokens,
                     a.reasoning_tokens - b.reasoning_tokens)
    return None if min(vars(out).values()) < 0 else out


def rollout_files(home: Path, session_id: str) -> list[Path]:
    root = home / "sessions"
    if not session_id or not root.is_dir():
        return []
    return sorted(p for p in root.rglob(f"rollout-*-{session_id}.jsonl") if p.is_file())


def _last_total(path: Path) -> TokenUsage | None:
    """The newest `token_count.info.total_token_usage` in a rollout file."""
    data = path.read_bytes()
    for line in reversed(data.splitlines()):
        if b'"token_count"' not in line:
            continue
        try:
            raw = json.loads(line)
        except ValueError:
            continue
        payload = raw.get("payload") if isinstance(raw, dict) else None
        info = payload.get("info") if isinstance(payload, dict) else None
        if isinstance(info, dict) and (total := _usage_of(info.get("total_token_usage"))):
            return total
    return None


@dataclass
class RolloutMark:
    """Where the session's rollout files ended before a run."""

    sizes: dict[Path, int] = field(default_factory=dict)
    total: TokenUsage | None = None  # cumulative session usage before the run


def rollout_mark(home: Path, session_id: str | None) -> RolloutMark:
    mark = RolloutMark()
    if not session_id:
        return mark
    for path in rollout_files(home, session_id):
        mark.sizes[path] = path.stat().st_size
        mark.total = _last_total(path) or mark.total
    return mark


@dataclass
class RolloutDelta:
    """What a run added to its session's rollout files."""

    calls: list[tuple[str, TokenUsage]] = field(default_factory=list)  # (call id, usage)
    compacted: bool = False
    rate_limits: dict[str, Any] | None = None
    context_window: int | None = None
    last_input_tokens: int | None = None


def _rate_limits(value: Any) -> dict[str, Any] | None:
    """The subscription quota summary: plan and used percent per window."""
    if not isinstance(value, dict):
        return None
    out: dict[str, Any] = {"plan_type": value.get("plan_type")}
    for window in ("primary", "secondary"):
        entry = value.get(window)
        if isinstance(entry, dict):
            out[window] = {k: entry.get(k) for k in ("used_percent", "window_minutes",
                                                      "resets_at")}
    if value.get("rate_limit_reached_type"):
        out["reached"] = value["rate_limit_reached_type"]
    return out


def rollout_delta(home: Path, session_id: str, mark: RolloutMark) -> RolloutDelta:
    """Read what the run appended (new files are read whole)."""
    delta = RolloutDelta()
    records: list[tuple[str, TokenUsage]] = []
    counts: list[tuple[str, TokenUsage]] = []
    seen: set[str] = set()
    previous = mark.total
    for path in rollout_files(home, session_id):
        start = mark.sizes.get(path, 0)
        with path.open("rb") as f:
            f.seek(start)
            data = f.read()
        offset = start
        for line in data.splitlines(keepends=True):
            at, offset = offset, offset + len(line)
            if b'"token_' not in line and b"compact" not in line:
                continue
            try:
                raw = json.loads(line)
            except ValueError:
                continue
            if not isinstance(raw, dict):
                continue
            payload = raw.get("payload")
            if not isinstance(payload, dict):
                payload = {}
            kind = raw.get("type")
            if kind == "compacted" or payload.get("type") == "context_compacted":
                delta.compacted = True
            elif kind == "token_usage_record":
                usage = _usage_of(payload.get("usage"))
                call_id = str(payload.get("response_id") or f"{path.name}:{at}")
                if usage is not None and call_id not in seen:
                    seen.add(call_id)
                    records.append((call_id, usage))
            elif payload.get("type") == "token_count":
                delta.rate_limits = _rate_limits(payload.get("rate_limits")) or delta.rate_limits
                info = payload.get("info")
                if not isinstance(info, dict):
                    continue
                if isinstance(info.get("model_context_window"), int):
                    delta.context_window = info["model_context_window"]
                total, last = (_usage_of(info.get("total_token_usage")),
                               _usage_of(info.get("last_token_usage")))
                # A repeated event (e.g. a rate-limit update) carries the same total.
                if total is not None and total != previous and last is not None:
                    counts.append((f"{path.name}:{at}", last))
                    delta.last_input_tokens = last.input_tokens
                previous = total or previous
    # token_usage_record covers every response, compaction requests included;
    # older Codex versions only write token_count.
    delta.calls = records or counts
    return delta


def _mentions_compaction(raw: dict[str, Any]) -> bool:
    """A --json event reporting a context compaction (if Codex ever emits one)."""
    kinds = [raw.get("type")]
    if isinstance(raw.get("item"), dict):
        kinds.append(raw["item"].get("type"))
    return any(isinstance(k, str) and "compact" in k for k in kinds)


async def _drain_stderr(stream: asyncio.StreamReader, tail: bytearray) -> None:
    while chunk := await stream.read(_STDERR_BYTES):
        tail.extend(chunk)
        del tail[:-_STDERR_BYTES]


async def _stdout_lines(stream: asyncio.StreamReader) -> AsyncIterator[bytes]:
    # Tool output can exceed StreamReader.readline's line size limit.
    pending: list[bytes] = []
    while chunk := await stream.read(64 * 1024):
        lines = chunk.split(b"\n")
        pending.append(lines[0])
        if len(lines) == 1:
            continue
        yield b"".join(pending)
        for line in lines[1:-1]:
            yield line
        pending = [lines[-1]]
    if pending and any(pending):
        yield b"".join(pending)


async def _terminate(process: asyncio.subprocess.Process) -> None:
    # The new session makes the child PID its process group ID, including tools.
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        # macOS reports EPERM once the group leader has exited.
        await process.wait()
        return
    try:
        await asyncio.wait_for(process.wait(), timeout=5)
    except TimeoutError:
        pass
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    await process.wait()


class CodexHarness:
    name = "codex"

    def __init__(
        self,
        binary: str | Path,
        default_model: str | None = None,
        default_reasoning_effort: str | None = None,
        sandbox: str = "workspace-write",
        approval_policy: str = "never",
        auth_json: Path | None = None,
        auth_json_link: bool = False,
        extra_args: list[str] | None = None,
        env_allowlist: tuple[str, ...] | list[str] = DEFAULT_ENV_ALLOWLIST,
        environment: dict[str, str] | None = None,
        auto_compact_tokens: int | None = None,
    ) -> None:
        if sandbox not in SANDBOX_MODES:
            raise ValueError(f"sandbox must be one of {SANDBOX_MODES}, got {sandbox!r}")
        if sandbox == "danger-full-access":
            logger.warning(
                "Codex sandbox disabled (danger-full-access): agent commands run with the "
                "container's full permissions; only the environment allowlist protects secrets"
            )
        self.binary = str(binary)
        self.default_model = default_model
        self.default_reasoning_effort = default_reasoning_effort
        self.sandbox = sandbox
        self.approval_policy = approval_policy
        self.auth_json = auth_json
        # Link instead of copy: every run shares one login file, so token
        # refreshes by one Codex process are seen by all (copies would drift
        # and rotated refresh tokens would invalidate each other).
        self.auth_json_link = auth_json_link
        self.extra_args = list(extra_args or [])
        self.environment = dict(os.environ if environment is None else environment)
        self.env_allowlist = tuple(env_allowlist)
        # HANDLER_CODEX_AUTO_COMPACT_TOKENS: overrides the run's setting when set
        # (0: never pass a limit; Codex then compacts near its own default).
        self.auto_compact_tokens = auto_compact_tokens
        self._processes: dict[str, asyncio.subprocess.Process] = {}
        self._catalog: list[dict] | None = None
        self._catalog_retry_at = 0.0
        self._catalog_lock = asyncio.Lock()

    async def defaults(self) -> dict[str, str | None]:
        """Model and effort a run uses when the request sets neither.

        Codex runs with --ignore-user-config, so without -m it takes the first
        listed model of its catalog (lowest priority), and without an effort
        that model's default reasoning level.
        """
        model, effort = self.default_model, self.default_reasoning_effort
        if model is None or effort is None:
            catalog = await self.model_catalog()
            if model is None:
                listed = sorted((m for m in catalog if m.get("visibility") == "list"),
                                key=lambda m: m.get("priority", 1 << 30))
                model = listed[0].get("slug") if listed else None
            if effort is None:
                entry = next((m for m in catalog if m.get("slug") == model), None)
                effort = entry.get("default_reasoning_level") if entry else None
        return {"model": model, "reasoning_effort": effort}

    async def model_catalog(self) -> list[dict]:
        """Codex's model catalog (`codex debug models`), cached; [] if unavailable."""
        async with self._catalog_lock:
            if self._catalog is None and time.monotonic() >= self._catalog_retry_at:
                self._catalog = await self._load_catalog()
                if self._catalog is None:
                    self._catalog_retry_at = time.monotonic() + 300
            return self._catalog or []

    async def _load_catalog(self) -> list[dict] | None:
        with tempfile.TemporaryDirectory(prefix="handler-codex-catalog-") as home:
            if self.auth_json is not None and self.auth_json.exists():
                os.symlink(self.auth_json.resolve(), Path(home) / "auth.json")
            env = {k: self.environment[k] for k in (*self.env_allowlist, *CODEX_CREDENTIAL_ENV)
                   if k in self.environment}
            env.update({"CODEX_HOME": home, "HOME": home})
            # The refreshed catalog is what runs see; the bundled one is the fallback.
            for extra in ([], ["--bundled"]):
                try:
                    process = await asyncio.create_subprocess_exec(
                        self.binary, "debug", "models", *extra, env=env,
                        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.DEVNULL)
                    try:
                        out, _ = await asyncio.wait_for(process.communicate(), 30)
                    except TimeoutError:
                        process.kill()
                        await process.wait()
                        continue
                    if process.returncode == 0:
                        models = json.loads(out).get("models")
                        if isinstance(models, list):
                            return [m for m in models if isinstance(m, dict)]
                except (OSError, ValueError) as exc:
                    logger.warning("codex model catalog unavailable: %s", exc)
        return None

    def _argv(self, req: RunRequest) -> list[str]:
        argv = [
            self.binary, "exec", "--json", "--ignore-user-config", "--skip-git-repo-check",
            "-s", self.sandbox, "-C", str(req.workspace),
            # -i takes several values; the "-c" that follows always ends the list
            *[arg for image in req.images for arg in ("-i", str(image))],
            "-c", f'approval_policy="{self.approval_policy}"',
            "-c", 'shell_environment_policy.inherit="core"',
            "-c", "shell_environment_policy.exclude=" + _toml(list(SHELL_ENV_EXCLUDE)),
        ]
        if model := req.model or self.default_model:
            argv.extend(["-m", model])
        if effort := req.reasoning_effort or self.default_reasoning_effort:
            argv.extend(["-c", f"model_reasoning_effort={effort}"])
        compact = (self.auto_compact_tokens if self.auto_compact_tokens is not None
                   else req.auto_compact_tokens)
        if compact:
            argv.extend(["-c", f"model_auto_compact_token_limit={int(compact)}"])
        argv.extend(_mcp_args(req.mcp_servers))
        argv.extend(self.extra_args)
        if req.session_id:
            argv.extend(["resume", req.session_id])
        # The <handler_context> block (memory index, linked memory, speaker) rides
        # on the turn: Codex reads AGENTS.md only when a session starts.
        argv.append(f"{req.context}\n\n{req.prompt}" if req.context else req.prompt)
        return argv

    def _prepare(self, req: RunRequest) -> dict[str, str]:
        req.home.mkdir(parents=True, exist_ok=True)
        req.workspace.mkdir(parents=True, exist_ok=True)
        if self.auth_json is not None and self.auth_json_link:
            target, source = req.home / "auth.json", self.auth_json.resolve()
            if not (target.is_symlink() and target.resolve() == source):
                target.unlink(missing_ok=True)
                os.symlink(source, target)
        elif self.auth_json is not None:
            try:
                fd = os.open(req.home / "auth.json", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                pass
            else:
                with os.fdopen(fd, "wb") as target:
                    try:
                        os.fchmod(target.fileno(), 0o600)
                        with self.auth_json.open("rb") as source:
                            shutil.copyfileobj(source, target)
                    except BaseException:
                        (req.home / "auth.json").unlink()
                        raise
        if req.instructions:
            (req.workspace / "AGENTS.md").write_text(
                req.instructions + "\n\n" + file_tools_note(), encoding="utf-8")
        env = {k: self.environment[k] for k in (*self.env_allowlist, *CODEX_CREDENTIAL_ENV)
               if k in self.environment}
        env.update({"CODEX_HOME": str(req.home), "HOME": str(req.home)})
        env.update(req.env)
        return env

    async def run(self, req: RunRequest) -> AsyncIterator[RunEvent]:
        process = None
        stderr_task = None
        tail = bytearray()
        session_id = req.session_id
        text = ""
        completed = None
        usage_event: RunEvent | None = None
        mark: RolloutMark | None = None
        stream_compacted = False
        error_emitted = False
        try:
            async with asyncio.timeout(req.limits.timeout_seconds):
                env = self._prepare(req)
                mark = await self._mark(req)
                process = await asyncio.create_subprocess_exec(
                    *self._argv(req), env=env, start_new_session=True,
                    # Codex reads stdin when it isn't a TTY; an inherited open pipe
                    # can stall it indefinitely, so stdin is always closed.
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                )
                self._processes[req.run_id] = process
                assert process.stdout is not None and process.stderr is not None
                stderr_task = asyncio.create_task(_drain_stderr(process.stderr, tail))
                async for line in _stdout_lines(process.stdout):
                    try:
                        raw = json.loads(line)
                    except (ValueError, UnicodeDecodeError):
                        logger.debug("Skipping malformed Codex JSON line: %r", line)
                        continue
                    if not isinstance(raw, dict):
                        logger.debug("Skipping non-object Codex JSON line: %r", raw)
                        continue
                    if _mentions_compaction(raw):
                        stream_compacted = True
                    ev = _event(raw, req.model or self.default_model)
                    if ev is None:
                        continue
                    if ev.kind == RunEventKind.SESSION:
                        session_id = ev.data["session_id"]
                    elif ev.kind == RunEventKind.ASSISTANT_TEXT:
                        text = ev.data["text"]
                    elif ev.kind == RunEventKind.USAGE:
                        # Held until the process exits: on a resumed session it is
                        # the session's cumulative total (see _run_usage).
                        completed, usage_event = raw, ev
                        continue
                    elif ev.kind == RunEventKind.ERROR:
                        error_emitted = True
                    yield ev
                    if ev.kind == RunEventKind.ERROR:
                        raise HarnessError(ev.data["message"], retryable=ev.data["retryable"])
                await process.wait()
                await stderr_task
                if process.returncode != 0 or completed is None:
                    reason = (
                        f"Codex exited with status {process.returncode}"
                        if process.returncode != 0 else "Codex exited without turn.completed"
                    )
                    raise HarnessError(f"{reason}: {tail.decode('utf-8', errors='replace')}")
        except (TimeoutError, OSError, HarnessError) as exc:
            if isinstance(exc, TimeoutError):
                error = HarnessError(
                    f"Codex timed out after {req.limits.timeout_seconds}s: "
                    f"{tail.decode('utf-8', errors='replace')}", retryable=True,
                )
            elif isinstance(exc, OSError):
                error = HarnessError(f"Could not start Codex: {exc}")
            else:
                error = exc
            if process is not None:
                await _terminate(process)
            if not error_emitted:
                yield RunEvent(RunEventKind.ERROR, {"message": str(error), "retryable": error.retryable})
            raise error
        finally:
            if process is not None:
                await _terminate(process)
                self._processes.pop(req.run_id, None)
            if stderr_task is not None:
                await asyncio.gather(stderr_task, return_exceptions=True)
        compacted = stream_compacted
        if usage_event is not None:
            events, rollout_compacted = await self._run_usage(req, session_id, mark, usage_event)
            compacted = compacted or rollout_compacted
            for ev in events:
                yield ev
        final = {"text": text, "session_id": session_id}
        if compacted:
            final["compacted"] = True
        yield RunEvent(RunEventKind.FINAL, final, raw=completed)

    async def _mark(self, req: RunRequest) -> RolloutMark | None:
        """The resumed session's rollout position; None if it can't be read."""
        try:
            return await asyncio.to_thread(rollout_mark, req.home, req.session_id)
        except OSError as exc:
            logger.warning("codex rollout unreadable before the run: %s", exc)
            return None

    async def _run_usage(self, req: RunRequest, session_id: str | None,
                         mark: RolloutMark | None, reported: RunEvent
                         ) -> tuple[list[RunEvent], bool]:
        """This run's USAGE events, and whether Codex compacted the session.

        From the rollout: one event per model call (single_request, so a call
        past the long-context threshold is priced as one). Failing that, the
        reported cumulative total minus the total before the run. Failing that
        (rollout missing or unreadable), the reported usage as it is, with a
        warning when the session was resumed (it then overcounts).
        """
        resumed = bool(req.session_id)
        delta = None
        if mark is not None and session_id:
            try:
                delta = await asyncio.to_thread(rollout_delta, req.home, session_id, mark)
            except OSError as exc:
                logger.warning("codex rollout unreadable after the run: %s", exc)
        model = reported.data.get("model")
        assert reported.usage is not None
        log: dict[str, Any] = {"run_id": req.run_id, "session_id": session_id,
                               "resumed": resumed,
                               "reported_input_tokens": reported.usage.input_tokens}
        if delta is not None and delta.calls:
            events = []
            for i, (call_id, usage) in enumerate(delta.calls):
                data: dict[str, Any] = {"model": model, "single_request": True,
                                        "request_id": f"codex:{call_id}",
                                        "metering_quality": "codex_rollout"}
                if i == len(delta.calls) - 1 and delta.rate_limits:
                    data["rate_limits"] = delta.rate_limits
                events.append(RunEvent(RunEventKind.USAGE, data, usage=usage))
            total = sum((u for _, u in delta.calls), TokenUsage())
            log.update(source="rollout", model_calls=len(delta.calls),
                       input_tokens=total.input_tokens, output_tokens=total.output_tokens)
        elif (resumed and mark is not None and mark.total is not None
              and (usage := _minus(reported.usage, mark.total)) is not None):
            data = {"model": model, "metering_quality": "codex_cumulative_delta"}
            if delta is not None and delta.rate_limits:
                data["rate_limits"] = delta.rate_limits
            events = [RunEvent(RunEventKind.USAGE, data, usage=usage, raw=reported.raw)]
            log.update(source="cumulative_delta", input_tokens=usage.input_tokens,
                       output_tokens=usage.output_tokens)
        else:
            events = [reported]
            log.update(source="reported", input_tokens=reported.usage.input_tokens,
                       output_tokens=reported.usage.output_tokens)
            if resumed:
                logger.warning("codex usage: no rollout for the resumed session; recording "
                               "the reported usage, which is the session's cumulative total",
                               extra=log)
        compacted = bool(delta and delta.compacted)
        if delta is not None:
            log.update(rate_limits=delta.rate_limits, context_window=delta.context_window,
                       last_input_tokens=delta.last_input_tokens, compacted=compacted)
        logger.info("codex usage", extra=log)
        return events, compacted

    async def interrupt(self, run_id: str) -> None:
        if process := self._processes.get(run_id):
            await _terminate(process)
