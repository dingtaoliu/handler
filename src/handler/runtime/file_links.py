"""One-click download links for shared files (dingtaoliu/handler#11).

A shared file (`write_file` with visibility shared, `share_file`) gets a link
`<base>/f/<token>` that anyone holding it can open, without signing in, until it
expires (default 7 days, `HANDLER_FILE_LINK_DAYS`, never past the 90-day
retention) or is revoked. `<base>` is the tenant's Crontal origin (Crontal proxies
`/f/<token>` to the Handler host, dingtaoliu/hephaestus#73), or
`HANDLER_FILE_LINK_BASE` / `HANDLER_PUBLIC_URL`. No base: no link.

The token is `<tenant>.<43 url-safe characters>` (32 random bytes): the prefix lets
the host front route an unauthenticated request to its tenant (tenancy/host.py);
only the SHA-256 of the whole token is stored, in the tenant's own `file_links`
table (created on first use, SQLite file or Postgres schema).

- `GET /f/<token>`: a small page (name, size, expiry, a Download button). Chat apps
  fetch links to build previews; the page keeps a preview from being a download.
- `GET /f/<token>/download`: the bytes, always as an attachment, never cached.
- Expired, revoked and unknown tokens get the same 404 page.
- Each download is counted on the row and written to the audit log (IP, user
  agent); downloads are rate-limited per client IP in this process.
"""

from __future__ import annotations

import asyncio
import hashlib
import html
import logging
import re
import secrets
import time
from collections import OrderedDict, deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, Response

from .auth import Authenticator, Principal
from .retention import RETENTION_DAYS
from .types import AuditEntry, Decision, utcnow

logger = logging.getLogger("handler.runtime.file_links")

DEFAULT_DAYS = 7
DAYS_ENV = "HANDLER_FILE_LINK_DAYS"
BASE_ENV = "HANDLER_FILE_LINK_BASE"
_TENANT = r"[a-z][a-z0-9_]{0,31}"
TOKEN_PATTERN = rf"({_TENANT})\.[A-Za-z0-9_-]{{43}}"
_TOKEN = re.compile(TOKEN_PATTERN)
# `/f/<token>` and `/f/<token>/download` at the host root (tenancy/host.py).
LINK_PATH = re.compile(rf"^/f/({TOKEN_PATTERN})(/download)?$")
RATE_LIMIT = 30  # downloads (and page views) per client IP per window
RATE_WINDOW_SECONDS = 60.0

SCHEMA = """
CREATE TABLE IF NOT EXISTS file_links (
    token_hash TEXT PRIMARY KEY,
    id TEXT NOT NULL UNIQUE,
    file_id TEXT NOT NULL,
    filename TEXT NOT NULL DEFAULT '',
    created_by TEXT NOT NULL,
    thread_key TEXT,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    revoked_at TEXT,
    download_count INTEGER NOT NULL DEFAULT 0,
    last_downloaded_at TEXT
);
CREATE INDEX IF NOT EXISTS file_links_created_by ON file_links (created_by, created_at);
"""


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def token_tenant(token: str) -> str | None:
    """The tenant a well-formed token names, else None."""
    match = _TOKEN.fullmatch(token or "")
    return match.group(1) if match else None


def link_days(env: Any) -> int:
    try:
        days = int(str((env or {}).get(DAYS_ENV) or DEFAULT_DAYS))
    except ValueError:
        days = DEFAULT_DAYS
    return max(1, min(days, RETENTION_DAYS))


def link_base(env: Any, crontal_url: str | None) -> str | None:
    """Where links point: the explicit base, the Crontal origin, the public URL."""
    from .gateway.crontal_api import crontal_base_url

    explicit = str((env or {}).get(BASE_ENV) or "").strip().rstrip("/")
    if explicit:
        return explicit
    if crontal_url:
        return crontal_base_url(crontal_url)
    public = str((env or {}).get("HANDLER_PUBLIC_URL") or "").strip().rstrip("/")
    return public or None


@dataclass
class FileLink:
    id: str
    file_id: str
    filename: str
    created_by: str
    thread_key: str | None
    created_at: str
    expires_at: str
    revoked_at: str | None
    download_count: int
    last_downloaded_at: str | None

    def active(self, now: datetime | None = None) -> bool:
        return (self.revoked_at is None
                and datetime.fromisoformat(self.expires_at) > (now or utcnow()))

    def public(self) -> dict[str, Any]:
        return {"id": self.id, "file_id": self.file_id, "filename": self.filename,
                "created_by": self.created_by, "thread_key": self.thread_key,
                "created_at": self.created_at, "expires_at": self.expires_at,
                "revoked_at": self.revoked_at, "download_count": self.download_count,
                "last_downloaded_at": self.last_downloaded_at,
                "active": self.active()}


_COLUMNS = ("id, file_id, filename, created_by, thread_key, created_at, expires_at, "
            "revoked_at, download_count, last_downloaded_at")


class FileLinkStore:
    """The tenant's `file_links` table on its own store (SQLite or Postgres)."""

    def __init__(self, store: Any) -> None:
        self._store = store
        if hasattr(store, "_call"):
            self._kind = "sqlite"
        elif hasattr(store, "_conn"):
            self._kind = "postgres"
        else:
            raise TypeError("FileLinkStore needs a SQLiteStore or PostgresStore")
        self._ready = False
        self._lock = asyncio.Lock()

    async def _ensure(self) -> None:
        if self._ready:
            return
        async with self._lock:
            if self._ready:
                return
            if self._kind == "sqlite":
                await self._store._call(lambda db: db.executescript(SCHEMA))
            else:
                await self._store._apply_schema("file_links", [SCHEMA])
            self._ready = True

    async def _query(self, query: str, params: tuple = ()) -> list[dict[str, Any]]:
        await self._ensure()
        if self._kind == "sqlite":
            def run(db):
                cursor = db.execute(query, params)
                return [dict(row) for row in cursor.fetchall()] if cursor.description else []
            return await self._store._call(run)
        async with self._store._conn() as conn:
            cursor = await conn.execute(query.replace("?", "%s"), params)
            return list(await cursor.fetchall()) if cursor.description else []

    async def _execute(self, query: str, params: tuple = ()) -> int:
        await self._ensure()
        if self._kind == "sqlite":
            return await self._store._call(lambda db: db.execute(query, params).rowcount)
        async with self._store._conn() as conn:
            cursor = await conn.execute(query.replace("?", "%s"), params)
            return cursor.rowcount

    async def add(self, digest: str, link: FileLink) -> None:
        await self._execute(
            f"INSERT INTO file_links (token_hash, {_COLUMNS}) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (digest, link.id, link.file_id, link.filename, link.created_by, link.thread_key,
             link.created_at, link.expires_at, link.revoked_at, link.download_count,
             link.last_downloaded_at))

    async def by_hash(self, digest: str) -> FileLink | None:
        rows = await self._query(f"SELECT {_COLUMNS} FROM file_links WHERE token_hash = ?",
                                 (digest,))
        return FileLink(**rows[0]) if rows else None

    async def by_id(self, link_id: str) -> FileLink | None:
        rows = await self._query(f"SELECT {_COLUMNS} FROM file_links WHERE id = ?", (link_id,))
        return FileLink(**rows[0]) if rows else None

    async def list(self, user_id: str | None = None, limit: int = 200) -> list[FileLink]:
        if user_id is None:
            rows = await self._query(
                f"SELECT {_COLUMNS} FROM file_links ORDER BY created_at DESC LIMIT ?", (limit,))
        else:
            rows = await self._query(
                f"SELECT {_COLUMNS} FROM file_links WHERE created_by = ? "
                "ORDER BY created_at DESC LIMIT ?", (user_id, limit))
        return [FileLink(**row) for row in rows]

    async def revoke(self, link_id: str, at: str) -> bool:
        return bool(await self._execute(
            "UPDATE file_links SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL",
            (at, link_id)))

    async def count_download(self, digest: str, at: str) -> None:
        await self._execute(
            "UPDATE file_links SET download_count = download_count + 1, "
            "last_downloaded_at = ? WHERE token_hash = ?", (at, digest))


class FileLinks:
    """Creates and resolves one tenant's download links."""

    def __init__(self, store: Any, artifacts: Any, *, tenant: str, base_url: str | None,
                 days: int = DEFAULT_DAYS) -> None:
        self.core = store  # the tenant store (audit log)
        self.store = FileLinkStore(store)
        self.artifacts = artifacts
        self.tenant = tenant or "main"
        self.base_url = (base_url or "").rstrip("/") or None
        self.days = max(1, min(days, RETENTION_DAYS))

    async def create(self, file_id: str, filename: str, created_by: str,
                     thread_key: str | None = None) -> dict[str, str] | None:
        """A new link to an artifact: `{"url", "expires_at"}`, or None with no base."""
        if self.base_url is None:
            return None
        token = f"{self.tenant}.{secrets.token_urlsafe(32)}"
        now = utcnow()
        link = FileLink(id=secrets.token_hex(8), file_id=file_id, filename=filename,
                        created_by=created_by, thread_key=thread_key,
                        created_at=now.isoformat(),
                        expires_at=(now + timedelta(days=self.days)).isoformat(),
                        revoked_at=None, download_count=0, last_downloaded_at=None)
        await self.store.add(token_hash(token), link)
        return {"url": f"{self.base_url}/f/{token}", "expires_at": link.expires_at}

    async def resolve(self, token: str) -> tuple[FileLink, Any] | None:
        """(link, artifact meta) for an active link to a file that still exists."""
        if token_tenant(token) != self.tenant:
            return None
        link = await self.store.by_hash(token_hash(token))
        if link is None or not link.active():
            return None
        meta = await self.artifacts.get(link.file_id)
        if meta is None:
            return None
        return link, meta

    async def downloaded(self, token: str, link: FileLink, ip: str, user_agent: str) -> None:
        now = utcnow()
        await self.store.count_download(token_hash(token), now.isoformat())
        try:
            await self.core.add_audit(AuditEntry(
                run_id=None, thread_key=link.thread_key, actor=None, tool="file_link",
                action="file.download", decision=Decision.ALLOW, status="ok",
                args_preview=f"link={link.id} file={link.file_id} ip={ip} "
                             f"ua={user_agent[:200]}"))
        except Exception:  # the download itself succeeded
            logger.exception("could not audit a file link download")
        logger.info("file link download", extra={"tenant": self.tenant, "link": link.id,
                                                  "file_id": link.file_id, "ip": ip})


class RateLimiter:
    """At most `limit` hits per key per window (in this process)."""

    def __init__(self, limit: int = RATE_LIMIT, window: float = RATE_WINDOW_SECONDS,
                 max_keys: int = 4096) -> None:
        self.limit, self.window, self.max_keys = limit, window, max_keys
        self._hits: OrderedDict[str, deque[float]] = OrderedDict()

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        hits = self._hits.pop(key, None) or deque()
        while hits and hits[0] <= now - self.window:
            hits.popleft()
        allowed = len(hits) < self.limit
        if allowed:
            hits.append(now)
        self._hits[key] = hits
        while len(self._hits) > self.max_keys:
            self._hits.popitem(last=False)
        return allowed


_HEADERS = {
    "Cache-Control": "private, no-store",
    "Referrer-Policy": "no-referrer",
    "X-Robots-Tag": "noindex, nofollow",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; "
                               "frame-ancestors 'none'; form-action 'none'",
}
_STYLE = ("body{font-family:system-ui,sans-serif;max-width:32rem;margin:15vh auto;"
          "padding:0 1rem;color:#222}h1{font-size:1.2rem;word-break:break-all}"
          ".muted{color:#666}a.btn{display:inline-block;margin-top:1rem;padding:.6rem 1.2rem;"
          "background:#2457d6;color:#fff;border-radius:6px;text-decoration:none}")


def _page(title: str, body: str, status: int = 200) -> HTMLResponse:
    return HTMLResponse(
        f'<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" '
        f'content="width=device-width,initial-scale=1"><meta name="robots" content="noindex">'
        f"<title>{html.escape(title)}</title><style>{_STYLE}</style></head>"
        f"<body>{body}</body></html>", status, headers=_HEADERS)


def expired_page() -> HTMLResponse:
    """The one answer for expired, revoked and unknown links."""
    return _page("Link expired", "<h1>This link has expired</h1><p class=\"muted\">Ask "
                 "the sender for a new link.</p>", 404)


def _too_many() -> HTMLResponse:
    response = _page("Too many requests", "<h1>Too many requests</h1><p class=\"muted\">"
                     "Try again in a minute.</p>", 429)
    response.headers["Retry-After"] = str(int(RATE_WINDOW_SECONDS))
    return response


def _size(size: int) -> str:
    value = float(size)
    for unit in ("bytes", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{int(value)} {unit}" if unit == "bytes" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{size} bytes"


def client_ip(request: Request) -> str:
    """The client's address: the first X-Forwarded-For hop (Crontal and the router
    forward it), else the socket peer."""
    forwarded = request.headers.get("x-forwarded-for", "")
    first = forwarded.split(",")[0].strip()
    return first or (request.client.host if request.client else "")


def file_links_router(links: Callable[[], FileLinks | None], auth: Authenticator,
                      limiter: RateLimiter | None = None) -> APIRouter:
    """`links()` is the request tenant's FileLinks (None: links are off)."""
    router = APIRouter()
    limiter = limiter or RateLimiter()
    user = Depends(auth.require_principal)

    def service() -> FileLinks | None:
        try:
            return links()
        except Exception:  # no tenant context: the front answers those
            return None

    async def resolved(request: Request, token: str):
        if not limiter.allow(client_ip(request)):
            return None, _too_many()
        found = None
        svc = service()
        if svc is not None:
            try:
                found = await svc.resolve(token)
            except Exception:
                logger.exception("file link lookup failed")
        return (svc, found), None if found else expired_page()

    @router.get("/f/{token}", include_in_schema=False)
    async def link_page(token: str, request: Request) -> Response:
        result, refusal = await resolved(request, token)
        if refusal is not None:
            return refusal
        _, (link, meta) = result
        expires = datetime.fromisoformat(link.expires_at).strftime("%Y-%m-%d %H:%M UTC")
        href = html.escape(f"{quote(token, safe='')}/download")
        return _page(meta.filename, (
            f"<h1>{html.escape(meta.filename)}</h1>"
            f'<p class="muted">{_size(meta.size)} · available until {expires}</p>'
            f'<a class="btn" href="{href}" rel="nofollow noreferrer" download>Download</a>'))

    @router.get("/f/{token}/download", include_in_schema=False)
    async def link_download(token: str, request: Request) -> Response:
        result, refusal = await resolved(request, token)
        if refusal is not None:
            return refusal
        svc, (link, meta) = result
        data = await svc.artifacts.data(meta.id)
        if data is None:
            return expired_page()
        await svc.downloaded(token, link, client_ip(request),
                             request.headers.get("user-agent", ""))
        return Response(data, media_type=meta.content_type, headers={
            **_HEADERS,
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(meta.filename, safe='')}"})

    @router.get("/api/file-links")
    async def list_links(principal: Principal = user) -> list:
        svc = service()
        if svc is None:
            return []
        found = await svc.store.list(None if principal.is_admin else principal.user_id)
        return [link.public() for link in found]

    @router.post("/api/file-links/{link_id}/revoke")
    async def revoke_link(link_id: str, principal: Principal = user) -> dict:
        svc = service()
        link = await svc.store.by_id(link_id) if svc is not None else None
        if link is None or not (principal.is_admin or link.created_by == principal.user_id):
            raise HTTPException(404, "Link not found")
        revoked = await svc.store.revoke(link_id, utcnow().isoformat())
        return {"revoked": revoked or link.revoked_at is not None}

    return router
