"""Web API and run timeline for the handler runtime (phase 1, local only)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel

from .event_rules import event_rules_router
from ..auth import ACT_AS_HEADER, Authenticator, Principal, can_see_thread
from ..bus import BusMessage, RunEventBus
from ..store.base import Store
from ..store.run_failures import NOT_LATEST
from ..tenancy.limits import OverLimit
from ..images import MAX_IMAGES_PER_MESSAGE, VISION_TYPES
from ..memory import MAX_CONTEXT_LINKS, MAX_THREAD_CONTEXT_LINKS, normalize_context_link
from ..uploads import UploadStore
from ..run import fill_tool_inputs
from ..tasks import decode_cursor, encode_cursor
from ..settings import HarnessSource, ModelName, ReasoningEffort, resolve_harness
from ..types import Event, Lane, RunStatus, ThreadSpec, ThreadType
from .auth_api import auth_router
from .thread_import_api import thread_import_router

logger = logging.getLogger("handler.runtime.web")

HEARTBEAT_SECONDS = 15.0
MEMBER_SCAN_LIMIT = 1000  # threads scanned when filtering a member's list
TIMELINE_HTML = Path(__file__).resolve().parent / "static" / "timeline.html"
APP_DIR = Path(__file__).resolve().parent / "static" / "app"
BUILD_HEADER = "X-Handler-Build"


def _csv_values(values: list[str] | None) -> list[str] | None:
    """Flatten repeated and comma-separated query values; None when empty."""
    flat = [part.strip() for value in values or [] for part in value.split(",")]
    return [part for part in flat if part] or None


Name = str | Callable[[], str]  # an instance name, or a getter of the request's


def name_of(instance_name: Name) -> str:
    return instance_name if isinstance(instance_name, str) else instance_name()


def render_page(path: Path, request: Request, instance_name: Name, build: str) -> HTMLResponse:
    base = request.scope.get("root_path", "").rstrip("/")
    instance_name = name_of(instance_name)
    # Serialize trusted server config, keeping script contexts safe even under
    # an externally supplied ASGI root path.
    config = json.dumps({"base": base, "instance": instance_name, "build": build}).replace("<", "\\u003c")
    bootstrap = f"<script>window.HANDLER_CONFIG={config};</script>"
    content = path.read_text().replace("<script", bootstrap + "<script", 1)
    content = content.replace('href="/', f'href="{base}/').replace('src="/', f'src="{base}/')
    return HTMLResponse(content, headers={"Cache-Control": "no-store"})


def public_pages(instance_name: Name, build: str) -> APIRouter:
    """The sign-in page and app shell: no credentials, no store, no runtime needed."""
    router = APIRouter()

    @router.get("/")
    @router.get("/app")
    @router.get("/app/")
    async def app_shell(request: Request) -> HTMLResponse:
        # Unauthenticated shell: it redirects to /login without a token, and
        # every data call carries one.
        return render_page(APP_DIR / "index.html", request, instance_name, build)

    @router.get("/app/static/{name}")
    async def app_asset(name: str) -> FileResponse:
        path = APP_DIR / name
        if name != path.name or name == "index.html" or not path.is_file():
            raise HTTPException(404, "not found")
        return FileResponse(path, headers={"Cache-Control": "no-cache"})

    @router.get("/login")
    async def login(request: Request) -> HTMLResponse:
        return render_page(TIMELINE_HTML.with_name("login.html"), request, instance_name, build)

    return router


def ui_build() -> str:
    """Fingerprint of the shipped browser UI (the files under static/)."""
    digest = hashlib.sha256()
    for path in sorted(APP_DIR.parent.rglob("*")):
        if path.is_file():
            digest.update(path.relative_to(APP_DIR.parent).as_posix().encode())
            digest.update(path.read_bytes())
    return digest.hexdigest()[:16]


class BuildHeaderMiddleware:
    """Stamp every HTTP response with the UI build serving it.

    The web UI is a long-lived page: data is fetched on each tab open but its
    script only loads with the page. A tab left open across a deploy otherwise
    renders new server data with old code (e.g. settings selects labelled
    "(none)" instead of "Default (...)"). The page compares this header with
    the build it booted with and reloads itself when they differ.
    """

    def __init__(self, app, build: str) -> None:
        self.app, self.header = app, (BUILD_HEADER.lower().encode(), build.encode())

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def stamped(message) -> None:
            if message["type"] == "http.response.start":
                message = {**message, "headers": [*message.get("headers", []), self.header]}
            await send(message)

        await self.app(scope, receive, stamped)


class ChatRequest(BaseModel):
    # The user comes from the principal, never from the body.
    text: str
    attachments: list[str] = []  # ids of the caller's own uploads
    conversation_id: str | None = None
    client_message_id: str | None = None
    model: ModelName | None = None  # per-message override; validated against the enum
    reasoning_effort: ReasoningEffort | None = None
    # Records the user is looking at, e.g. ["crontal:rfq:123"]; they accumulate
    # on the thread and feed run-start memory (docs/rebuild/memory-kinds.md).
    context_links: list[str] = []


class ThreadTitleRequest(BaseModel):
    title: str


class ThreadReadRequest(BaseModel):
    last_message_at: datetime | None = None


def _json(obj: Any) -> Any:
    return jsonable_encoder(obj)


async def sse_stream(
    bus: RunEventBus,
    thread_key: str,
    request: Request | None = None,
    heartbeat_seconds: float = HEARTBEAT_SECONDS,
    visible: Callable[[str], bool] | None = None,
    authorized: Callable[[], Awaitable[bool]] | None = None,
    accept: Callable[[BusMessage], bool] | None = None,
) -> AsyncIterator[str]:
    """Yield SSE frames for bus messages, with comment heartbeats when idle.

    `visible` filters messages by thread key (used to hide other users' chats);
    `accept` filters by message (e.g. only task updates).
    """
    async with bus.subscribe(thread_key) as queue:
        yield ": connected\n\n"
        while True:
            try:
                msg: BusMessage = await asyncio.wait_for(
                    queue.get(), timeout=heartbeat_seconds
                )
            except asyncio.TimeoutError:
                if request is not None and await request.is_disconnected():
                    return
                if authorized is not None and not await authorized():
                    return
                yield ": heartbeat\n\n"
                continue
            if authorized is not None and not await authorized():
                return
            if (visible is None or visible(msg.thread_key)) and (accept is None or accept(msg)):
                yield f"data: {json.dumps(_json(msg))}\n\n"


def create_app(
    store: Store, bus: RunEventBus, auth: Authenticator, *, default_harness: HarnessSource = "codex",
    uploads: UploadStore | None = None,
    instance_name: Name = "",
    cancel_wake: Callable[[str], None] | None = None,
) -> FastAPI:
    # No interactive docs / OpenAPI: the API is authenticated, its schema needn't be public.
    app = FastAPI(title="handler runtime", docs_url=None, redoc_url=None, openapi_url=None)
    app.include_router(event_rules_router(store, auth))
    build = ui_build()
    app.add_middleware(BuildHeaderMiddleware, build=build)
    router = APIRouter()
    principal_dep = Depends(auth.require_principal)
    sse_dep = Depends(auth.require_sse_principal)

    @app.get("/healthz")
    async def healthz() -> dict[str, bool]:
        return {"ok": True}

    def visible_thread(principal: Principal, key: str) -> None:
        # 404 rather than 403 so other users' thread keys aren't confirmed.
        if not can_see_thread(principal, key):
            raise HTTPException(404, "thread not found")

    @router.get("/api/limits/inputs")
    async def input_limits(_principal: Principal = principal_dep) -> dict[str, Any]:
        """This month's input usage for the composer; `limited` is false with no quota."""
        reader = getattr(store, "input_usage", None)
        usage = await reader() if reader is not None else None
        return {"limited": False} if usage is None else {"limited": True, **usage}

    @router.post("/api/chat")
    async def chat(body: ChatRequest, request: Request,
                   principal: Principal = principal_dep) -> dict[str, Any]:
        user_id = principal.user_id
        if user_id is None:
            raise HTTPException(400, f"{ACT_AS_HEADER} is required for admin-key chat")
        payload: dict[str, Any] = {"text": body.text}
        if len(body.context_links) > MAX_CONTEXT_LINKS:
            raise HTTPException(422, f"At most {MAX_CONTEXT_LINKS} context_links per message")
        try:
            context_links = list(dict.fromkeys(
                normalize_context_link(link) for link in body.context_links))
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        if context_links:
            payload["context_links"] = context_links
        if body.model is not None:
            payload["model"] = body.model.value
        if body.reasoning_effort is not None:
            payload["reasoning_effort"] = body.reasoning_effort.value
        if body.attachments:
            if uploads is None:
                raise HTTPException(400, "attachments are not enabled")
            images = 0
            for file_id in body.attachments:
                meta = uploads.get(file_id)
                if meta is None or meta.user_id != user_id:
                    raise HTTPException(404, f"attachment not found: {file_id}")
                images += meta.content_type in VISION_TYPES
            if images > MAX_IMAGES_PER_MESSAGE:
                raise HTTPException(
                    422, f"At most {MAX_IMAGES_PER_MESSAGE} images per message")
            payload["attachments"] = list(body.attachments)
        conversation_id = body.conversation_id or uuid.uuid4().hex
        key = f"chat:{user_id}:{conversation_id}"
        event = Event(
            type="chat.message",
            source="web",
            payload=payload,
            idempotency_key=f"{user_id}:{body.client_message_id or uuid.uuid4().hex}",
            user_id=user_id,
            thread_key=key,
        )
        spec = ThreadSpec(
            key=key,
            type=ThreadType.CHAT,
            lane=Lane.INTERACTIVE,
            owner_user_id=user_id,
            harness=await resolve_harness(default_harness),
        )
        stored = await store.put(event, spec)
        if isinstance(stored, OverLimit):
            return JSONResponse(stored.payload(), status_code=429)
        if not stored:
            # A resend: report the thread the original went to, not this request's
            # (a new random conversation when the client sent none).
            original = await store.event_by_idempotency_key(event.idempotency_key)
            prefix = f"chat:{user_id}:"
            if original is not None and (original.thread_key or "").startswith(prefix):
                event, key = original, original.thread_key
                conversation_id = key.removeprefix(prefix)
        if context_links:
            # The message carries them too, so a run that starts first sees them.
            context_links = await store.add_thread_context_links(
                key, context_links, limit=MAX_THREAD_CONTEXT_LINKS)
        if stored:
            bus.publish(
                BusMessage(
                    thread_key=key,
                    run_id=None,
                    type="event_queued",
                    data={"event_id": event.id},
                )
            )
        return {
            "event_id": event.id,
            "thread_key": key,
            "conversation_id": conversation_id,
            "duplicate": not stored,
            **({"context_links": context_links} if context_links else {}),
        }

    @router.get("/api/threads")
    async def list_threads(user_id: str | None = None,
                           thread_types: list[str] | None = Query(None, alias="type"),
                           exclude_types: list[str] | None = Query(None, alias="exclude_type"),
                           key_prefix: str | None = None,
                           principal: Principal = principal_dep) -> Any:
        """Threads by latest activity. `type` / `exclude_type` (repeatable or
        comma-separated) filter by thread type and `key_prefix` by the start of
        the key, all before the list is capped."""
        if not principal.is_admin and user_id not in (None, principal.user_id):
            return []
        threads = await store.list_threads(
            owner_user_id=user_id, limit=MEMBER_SCAN_LIMIT,
            types=_csv_values(thread_types), exclude_types=_csv_values(exclude_types),
            key_prefix=key_prefix or None,
        )
        threads = [t for t in threads if can_see_thread(principal, t.key)]
        metadata = await store.thread_metadata([t.key for t in threads], principal.user_id)
        rows = [{**_json(t), **_json(metadata.get(t.key, {}))} for t in threads]
        rows.sort(key=lambda t: (t.get("last_message_at") or t["created_at"], t["key"]), reverse=True)
        return rows[:100]

    @router.get("/api/events")
    async def list_events(source: str | None = None, status: str | None = None,
                          limit: int = 50, principal: Principal = principal_dep) -> Any:
        """Recent events (e.g. ignored emails for Activity), newest first."""
        rows = await store.list_events(source=source, status=status,
                                       limit=max(1, min(limit, 200)))
        return _json([{**_json(event), "status": state} for event, state in rows
                      if not event.thread_key or can_see_thread(principal, event.thread_key)])

    # Before /api/runs/{run_id}. Admin only: the operator's debugging tools.
    @router.get("/api/runs/failed")
    async def failed_runs(limit: int = 50, before: str | None = None,
                          _: Principal = Depends(auth.require_admin)) -> Any:
        """Runs that failed for good, newest first, with their thread, error,
        attempts and events. `before` is the previous page's `next_cursor`."""
        try:
            cursor = decode_cursor(before) if before else None
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        limit = max(1, min(limit, 200))
        rows = await store.failed_runs(limit=limit, before=cursor)
        metadata = await store.thread_metadata(sorted({r["thread_key"] for r in rows}), None)
        items = [{**row, "title": (metadata.get(row["thread_key"]) or {}).get("title")}
                 for row in rows]
        last = rows[-1] if len(rows) == limit else None
        return _json({"items": items, "next_cursor": encode_cursor(
            last["failed_at"], last["run_id"]) if last else None})

    async def requeue_failed_run(run_id: str, by: str, *, latest_only: bool = False) -> dict:
        """Replay and retry: make a terminal failure's events pending again, once.

        Both set the failure's one `replayed_at` flag, so a run is re-run at most
        once whichever way. Nothing is charged against the plan's inputs: the
        events were counted when they were ingested (`put`), and this only
        un-consumes them. Open streams get the `event_queued` a new message gets.
        """
        result = await store.replay_failed_run(run_id, by=by, latest_only=latest_only)
        if result is None:
            if await store.get_run(run_id) is None:
                raise HTTPException(404, "run not found")
            raise HTTPException(409, "run is not a terminal failure")
        if not result["replayed"]:
            if result.get("reason") == NOT_LATEST:
                raise HTTPException(409, "run is not the latest on its thread")
            raise HTTPException(409, "run was already replayed or retried")
        key = result["thread_key"]
        logger.info("failed run requeued", extra={
            "run_id": run_id, "thread_key": key, "requeued": result["requeued"], "by": by})
        ids = result["event_ids"]
        bus.publish(BusMessage(key, None, "event_queued", {
            "event_id": ids[0] if ids else None, "event_ids": ids, "retry_of": run_id}))
        bus.publish(BusMessage(key, None, "thread_updated", {}))
        return result

    @router.post("/api/runs/{run_id}/replay")
    async def replay_run(run_id: str, principal: Principal = Depends(auth.require_admin)) -> Any:
        """Make a failed run's events pending again on its thread, so they run once more."""
        result = await requeue_failed_run(run_id, principal.identity)
        return _json({"run_id": run_id, "thread_key": result["thread_key"],
                      "requeued": result["requeued"], "replayed_at": result["replayed_at"]})

    @router.post("/api/runs/{run_id}/retry", status_code=202)
    async def retry_run(run_id: str, principal: Principal = principal_dep) -> Any:
        """The chat owner's Retry: re-run their thread's latest failed run, once.

        Same effect as replay (the failed message runs again; no new input, so
        nothing is charged and history is not duplicated), limited to the
        caller's own chat threads and to the thread's latest run.
        """
        user_id = principal.user_id
        if user_id is None:
            raise HTTPException(400, f"{ACT_AS_HEADER} is required for admin-key retry")
        run = await store.get_run(run_id)
        thread = await store.get_thread(run.thread_key) if run is not None else None
        if thread is None or not can_see_thread(principal, thread.key):
            raise HTTPException(404, "run not found")
        if thread.type != ThreadType.CHAT:
            # Shared threads are visible to every member, so this confirms nothing.
            raise HTTPException(409, "only chat runs can be retried")
        if thread.owner_user_id != user_id or not thread.key.startswith(f"chat:{user_id}:"):
            raise HTTPException(404, "run not found")  # another user's chat, even for admins
        await requeue_failed_run(run_id, f"retry:{user_id}", latest_only=True)
        return {"run_id": run_id, "thread_key": thread.key, "status": "queued"}

    @router.post("/api/runs/{run_id}/cancel", status_code=202)
    async def cancel_run(run_id: str, principal: Principal = principal_dep) -> Any:
        """Stop a running run. The flag is stored on the run; the run checks it
        between steps (at once in this process, through `cancel_wake`), ends as
        `cancelled` and consumes its events. Anyone who can see the thread may cancel."""
        run = await store.get_run(run_id)
        if run is None or not can_see_thread(principal, run.thread_key):
            raise HTTPException(404, "run not found")
        if not await store.request_run_cancel(run_id, principal.identity):
            raise HTTPException(409, f"run is {run.status.value}, not running")
        if cancel_wake is not None:
            cancel_wake(run_id)
        return {"run_id": run_id, "thread_key": run.thread_key, "status": "cancel_requested"}

    @router.get("/api/runs/{run_id}")
    async def get_run(run_id: str, principal: Principal = principal_dep) -> Any:
        run = await store.get_run(run_id)
        if run is None:
            raise HTTPException(404, "run not found")
        if not can_see_thread(principal, run.thread_key):
            raise HTTPException(404, "run not found")
        steps = await store.list_steps(run_id)
        return {"run": _json(run), "steps": _json(steps)}

    @router.get("/api/stream")
    async def stream_all(request: Request,
                         principal: Principal = sse_dep) -> StreamingResponse:
        return _sse_response(request, "*", principal)

    # Suffixed routes must precede the greedy bare {key:path} route.
    @router.put("/api/threads/{key:path}/title")
    async def rename_thread(key: str, body: ThreadTitleRequest,
                            principal: Principal = principal_dep) -> Any:
        visible_thread(principal, key)
        thread = await store.get_thread(key)
        if thread is None:
            raise HTTPException(404, "thread not found")
        if not principal.is_admin and (thread.type != ThreadType.CHAT or
                                      thread.owner_user_id != principal.user_id):
            raise HTTPException(403, "only the owner or an admin can rename this thread")
        try:
            await store.set_thread_title(key, body.title)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        bus.publish(BusMessage(key, None, "thread_updated", {}))
        return {**_json(thread), **_json((await store.thread_metadata([key], principal.user_id))[key])}

    @router.post("/api/threads/{key:path}/read")
    async def mark_read(key: str, body: ThreadReadRequest,
                        principal: Principal = principal_dep) -> Any:
        visible_thread(principal, key)
        if principal.user_id is None:
            raise HTTPException(400, f"{ACT_AS_HEADER} is required to mark a thread read")
        thread = await store.get_thread(key)
        if thread is None:
            raise HTTPException(404, "thread not found")
        try:
            await store.mark_thread_read(key, principal.user_id, body.last_message_at)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return {**_json(thread), **_json((await store.thread_metadata([key], principal.user_id))[key])}

    @router.get("/api/threads/{key:path}/stream")
    async def stream_thread(key: str, request: Request,
                            principal: Principal = sse_dep) -> StreamingResponse:
        visible_thread(principal, key)
        return _sse_response(request, key, principal)

    @router.get("/api/threads/{key:path}/messages")
    async def thread_messages(key: str, principal: Principal = principal_dep) -> Any:
        visible_thread(principal, key)
        return _json(await fill_tool_inputs(store, await store.list_messages(key, newest=True)))

    @router.get("/api/threads/{key:path}/runs")
    async def thread_runs(key: str, principal: Principal = principal_dep) -> Any:
        """Runs, newest first. `retryable` is true on a chat thread's latest run
        when it failed for good, was not replayed or retried yet, and nothing
        else is queued: its owner can POST /api/runs/{run_id}/retry."""
        visible_thread(principal, key)
        runs = await store.list_runs(key)
        retryable: str | None = None
        if runs and runs[0].status == RunStatus.FAILED:
            thread = await store.get_thread(key)
            failure = await store.get_run_failure(runs[0].id)
            if (thread is not None and thread.type == ThreadType.CHAT
                    and thread.pending_since is None
                    and failure is not None and failure["replayed_at"] is None):
                retryable = runs[0].id
        return [{**_json(run), "retryable": run.id == retryable} for run in runs]

    @router.get("/api/threads/{key:path}")
    async def get_thread(key: str, principal: Principal = principal_dep) -> Any:
        visible_thread(principal, key)
        thread = await store.get_thread(key)
        if thread is None:
            raise HTTPException(404, "thread not found")
        pending = await store.pending_events(key)
        return {"thread": _json(thread), "pending_events": _json(pending)}

    def _sse_response(request: Request, key: str, principal: Principal) -> StreamingResponse:
        async def authorized() -> bool:
            # Revocation, disabling and role changes apply to already open streams.
            try:
                return await auth.require_sse_principal(request) == principal
            except HTTPException:
                return False

        return StreamingResponse(
            sse_stream(bus, key, request, visible=lambda k: can_see_thread(principal, k),
                       authorized=authorized),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    def html(path: Path, request: Request) -> HTMLResponse:
        return render_page(path, request, instance_name, build)

    @router.get("/timeline")
    async def timeline(request: Request, _: Principal = principal_dep) -> HTMLResponse:
        return html(TIMELINE_HTML, request)

    # Before `router`: its greedy /api/threads/{key:path} routes must not shadow it.
    app.include_router(thread_import_router(store, bus, auth, default_harness=default_harness))
    app.include_router(router)
    app.include_router(public_pages(instance_name, build))
    app.include_router(auth_router(auth, instance_name))
    return app
