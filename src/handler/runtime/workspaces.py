"""Durable copies of thread workspaces and isolated harness homes."""

from __future__ import annotations

import asyncio
import contextlib
import fnmatch
import hashlib
import json
import logging
import os
import re
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory

from .files import FileStore

logger = logging.getLogger(__name__)


_CREDENTIAL_NAMES = (
    "auth.json", "auth.json.*", "auth.*.json", "auth.toml", "auth.yaml", "auth.yml",
    "*credentials*", "*secret*",
    "token", "tokens", "token.*", "tokens.*", "*-token*", "*_token*", "*.token",
    "api_key*", "api-key*", "*oauth*", "client_secret*", "service-account*.json", "service_account*.json",
    "mcp-auth.*", "mcp_auth.*", ".env", ".env.*", "*.env", ".envrc",
    "*.pem", "*.key", "*.p12", "*.pfx", "id_rsa*", "id_ed25519*",
    "id_ecdsa*", "id_dsa*", ".netrc", ".npmrc", ".pypirc",
    ".aws", ".ssh", ".gnupg", ".azure", ".docker", "gcloud",
)


# Regenerable harness caches. Codex keeps a ~100 MB, ~5,000-file plugin
# catalog in .tmp/; syncing it made every run spend minutes on S3 transfers.
_HOME_CACHE_DIRS = {".tmp", "tmp", ".cache", "cache", "log", "logs"}


def _cache_path(path: Path | str, *, home: bool) -> bool:
    parts = Path(path).parts
    return home and bool(parts) and parts[0] in _HOME_CACHE_DIRS


def _credential_path(path: Path, *, home: bool) -> bool:
    parts = tuple(part.lower() for part in path.parts)
    if any(fnmatch.fnmatchcase(part.lstrip("."), pattern.lstrip("."))
           for part in parts for pattern in _CREDENTIAL_NAMES):
        return True
    # Codex MCP configuration can contain bearer tokens and stdio secrets.
    return parts[-1].startswith("config.toml") and (home or ".codex" in parts)


def _copy_durable(source: Path, target: Path, *, home: bool) -> None:
    target.mkdir(parents=True, exist_ok=True)
    for directory, dirs, files in os.walk(source, followlinks=False):
        base = Path(directory)
        dirs[:] = [name for name in dirs
                   if not (base / name).is_symlink()
                   and not _cache_path((base / name).relative_to(source), home=home)
                   and not _credential_path((base / name).relative_to(source), home=home)]
        for name in files:
            path = base / name
            relative = path.relative_to(source)
            if (path.is_symlink() or not path.is_file() or _cache_path(relative, home=home)
                    or _credential_path(relative, home=home)):
                continue
            destination = target / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, destination)


def _digests(root: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for path in root.rglob("*"):
        if path.is_file() and not path.is_symlink():
            with path.open("rb") as source:
                out[path.relative_to(root).as_posix()] = hashlib.file_digest(source, "sha256").hexdigest()
    return out


class WorkspaceSync:
    """Remote homes/ maps to the runtime's existing local harness_homes/ layout."""

    def __init__(self, file_store: FileStore | None, local_root: Path) -> None:
        self.file_store = file_store
        self.local_root = Path(local_root)
        # Threads whose local files changed since their last upload. A run marks
        # its thread dirty and, when it ends, starts a background upload of that
        # thread (flush_soon), off the reply path and the run slot. What that
        # misses is uploaded on a timer and at shutdown (Heroku sends SIGTERM
        # ~30 s before killing a dyno).
        self._dirty: set[str] = set()
        self._flush_lock = asyncio.Lock()
        # One upload per thread at a time; counted so idle threads hold no lock.
        self._slug_locks: dict[str, tuple[asyncio.Lock, int]] = {}
        self._background: dict[str, asyncio.Task[bool]] = {}
        self._again: set[str] = set()

    def mark_dirty(self, thread_slug: str) -> None:
        if self.file_store is not None:
            self._dirty.add(thread_slug)

    @property
    def dirty(self) -> frozenset[str]:
        """Threads not yet uploaded, including those whose upload is under way."""
        return frozenset(self._dirty | set(self._background))

    @contextlib.asynccontextmanager
    async def _slug_lock(self, slug: str):
        lock, users = self._slug_locks.get(slug) or (asyncio.Lock(), 0)
        self._slug_locks[slug] = (lock, users + 1)
        try:
            async with lock:
                yield
        finally:
            lock, users = self._slug_locks[slug]
            if users <= 1:
                del self._slug_locks[slug]
            else:
                self._slug_locks[slug] = (lock, users - 1)

    async def _persist_dirty(self, slug: str) -> bool:
        """Upload one thread if it is dirty; on failure it stays dirty."""
        async with self._slug_lock(slug):
            if slug not in self._dirty:
                return True  # uploaded meanwhile, or never changed
            self._dirty.discard(slug)  # a write during the upload marks it again
            try:
                await self.persist(slug)
                return True
            except Exception:
                logger.exception("workspace sync failed", extra={"thread_slug": slug})
                self._dirty.add(slug)
                return False

    def flush_soon(self, thread_slug: str) -> None:
        """Upload this thread's changes now, in the background (a run just ended).

        Never raises and never waits: the run's slot and reply don't depend on
        S3. A failed upload leaves the thread dirty for the periodic flush.
        """
        if thread_slug not in self._dirty:
            return  # nothing changed (or the lease was lost: nothing to upload)
        if thread_slug in self._background:
            self._again.add(thread_slug)  # upload again once the current one ends
            return
        task = asyncio.create_task(self._flush_in_background(thread_slug),
                                   name=f"workspace-flush:{thread_slug}")
        self._background[thread_slug] = task
        # Also on a cancel before it started, when its own `finally` never runs.
        task.add_done_callback(lambda finished: self._forget(thread_slug, finished))

    def _forget(self, slug: str, task: asyncio.Task) -> None:
        if self._background.get(slug) is task:
            del self._background[slug]

    async def _flush_in_background(self, slug: str) -> bool:
        try:
            while True:
                synced = await self._persist_dirty(slug)
                if not synced or slug not in self._again:
                    break
                self._again.discard(slug)  # another run ended during the upload
            if synced:
                logger.info("workspace synced at run end", extra={"thread_slug": slug})
            return synced
        finally:
            self._again.discard(slug)
            self._forget(slug, asyncio.current_task())

    async def flush(self) -> int:
        """Upload every dirty thread; failures stay dirty for the next flush."""
        async with self._flush_lock:
            # Run-end uploads under way finish first, so a shutdown flush returns
            # only once they are done too (asyncio.wait: a cut-short flush
            # leaves them running).
            in_flight = list(self._background.values())
            if in_flight:
                await asyncio.wait(in_flight)
            done = sum(1 for task in in_flight if not task.cancelled()
                       and task.exception() is None and task.result())
            for slug in sorted(self._dirty):
                if await self._persist_dirty(slug):
                    done += 1
            return done


    def _locations(self, slug: str) -> list[tuple[str, Path, bool]]:
        if not re.fullmatch(r"[A-Za-z0-9._-]+", slug) or slug in (".", ".."):
            raise ValueError(f"invalid thread slug: {slug!r}")
        return [
            (f"workspaces/{slug}/", self.local_root / "workspaces" / slug, False),
            (f"homes/{slug}/", self.local_root / "harness_homes" / slug, True),
        ]

    def _manifest_path(self, prefix: str) -> Path:
        return self.local_root / ".sync" / (prefix.strip("/").replace("/", "__") + ".json")

    def _read_manifest(self, prefix: str) -> dict[str, str]:
        try:
            return json.loads(self._manifest_path(prefix).read_text())
        except (OSError, ValueError):
            return {}

    def _write_manifest(self, prefix: str, digests: dict[str, str]) -> None:
        path = self._manifest_path(prefix)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(digests))
        tmp.replace(path)

    async def put_file(self, thread_slug: str, relative: str, data: bytes) -> None:
        """Write one file into a thread's workspace before any run touches it.

        Goes straight to the durable copy (so it survives a restart before the
        next sync), and into the local workspace only if that already exists:
        a missing local copy is restored, new file included, at the next run.
        """
        prefix, local, _ = self._locations(thread_slug)[0]
        parts = [p for p in relative.split("/") if p not in ("", ".")]
        if not parts or ".." in parts or "\\" in relative or "\0" in relative:
            raise ValueError(f"invalid workspace path: {relative!r}")
        if self.file_store is not None:
            await self.file_store.put(prefix + "/".join(parts), data)
        if local.is_dir() or self.file_store is None:
            target = local.joinpath(*parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            await asyncio.to_thread(target.write_bytes, data)
            if self.file_store is not None:
                self.mark_dirty(thread_slug)

    async def copy_input(self, source: str, target: str, relative: str) -> None:
        """Seed an isolated action with one intake file, never the source session."""
        prefix, root, _ = self._locations(source)[0]
        path = Path(relative)
        if path.is_absolute() or ".." in path.parts:
            raise ValueError("Invalid input file path")
        if self.file_store is not None:
            data = await self.file_store.get(prefix + relative)
        else:
            local = (root / path).resolve()
            if not local.is_relative_to(root.resolve()):
                raise ValueError("Invalid input file path")
            data = await asyncio.to_thread(local.read_bytes)
        if data is not None:
            await self.put_file(target, relative, data)

    async def restore(self, thread_slug: str) -> None:
        if self.file_store is None:
            return
        for prefix, local, home in self._locations(thread_slug):
            if local.exists():
                continue
            local.parent.mkdir(parents=True, exist_ok=True)
            # Publish only a complete download; a failed restore stays retryable.
            with TemporaryDirectory(dir=local.parent, prefix=".restore-") as staging:
                downloaded, ready = Path(staging) / "download", Path(staging) / "ready"
                await self.file_store.sync_down(
                    prefix, downloaded, skip=lambda rel, home=home: _cache_path(rel, home=home))
                await asyncio.to_thread(_copy_durable, downloaded, ready, home=home)
                digests = await asyncio.to_thread(_digests, ready)
                ready.replace(local)
                # What is local now matches the remote copy; don't upload it again.
                self._write_manifest(prefix, digests)

    async def persist(self, thread_slug: str) -> None:
        if self.file_store is None:
            return
        for prefix, local, home in self._locations(thread_slug):
            if not local.is_dir() or local.is_symlink():
                continue
            # Upload from a sanitized snapshot, and only files that changed since
            # the last successful sync (tracked by content hash).
            with TemporaryDirectory(prefix="handler-workspace-") as staging:
                snapshot = Path(staging) / "snapshot"
                await asyncio.to_thread(_copy_durable, local, snapshot, home=home)
                digests = await asyncio.to_thread(_digests, snapshot)
                previous = self._read_manifest(prefix)
                changed = {rel for rel, digest in digests.items() if previous.get(rel) != digest}
                if changed:
                    await self.file_store.sync_up(snapshot, prefix, only=changed)
                self._write_manifest(prefix, digests)


class WorkspaceBackstop:
    """One task for the whole host: retries uploads a run end could not finish.

    Each run uploads its own workspace when it ends (WorkspaceSync.flush_soon); a
    failed upload leaves the thread dirty. Every `interval_seconds` this flushes the
    dirty threads of every registered tenant. It never queries the database, and a
    tenant with nothing dirty costs nothing.
    """

    def __init__(self, interval_seconds: float = 300.0) -> None:
        self.interval_seconds = interval_seconds
        self._syncs: dict[int, tuple[str, WorkspaceSync]] = {}

    def register(self, tenant: str, sync: WorkspaceSync) -> None:
        self._syncs[id(sync)] = (tenant, sync)

    def unregister(self, sync: WorkspaceSync) -> None:
        self._syncs.pop(id(sync), None)

    async def flush_once(self) -> int:
        synced = 0
        for tenant, sync in list(self._syncs.values()):
            if not sync._dirty:
                continue
            try:
                count = await sync.flush()
            except Exception:
                logger.exception("workspace backstop flush failed", extra={"tenant": tenant})
                continue
            synced += count
            logger.info("workspaces synced", extra={"tenant": tenant, "threads": count})
        return synced

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), timeout=self.interval_seconds)
            except TimeoutError:
                pass
            if not stop.is_set():
                await self.flush_once()
