"""Offline workspace memory stress check. Run from the repository root with
TRACE=1 PYTHONPATH=src .venv/bin/python scripts/profile_runs.py
Leave TRACE unset for RSS alone. Allow 700 MiB of scratch space. The first
automation writes 16 files to exercise one full sync batch. A fake S3 client
simulates request latency and discards the data. RSS excludes reader children.
"""

import asyncio
import os
import resource
import subprocess
import sys
import tempfile
import time
import tracemalloc
from pathlib import Path


from handler.runtime import server  # noqa: F401 - load host imports before sampling
from handler.runtime.files import S3FileStore
from handler.runtime.workspaces import WorkspaceSync
from handler.runtime.bus import RunEventBus
from handler.runtime.context import set_current_tenant
from handler.runtime.documents import capped_read, read, shutdown_readers
from handler.runtime.harness.base import RunEvent, RunEventKind
from handler.runtime.observability.pricing import PriceTable
from handler.runtime.run import RunConfig, RunExecutor, thread_slug
from handler.runtime.store.sqlite import SQLiteStore
from handler.runtime.types import Event, Lane, RunStatus, ThreadSpec, ThreadType


class Sink:
    def put_object(self, *, Body, **kwargs):
        time.sleep(0.1)
        if hasattr(Body, "read"):
            while Body.read(256 * 1024):
                pass


class Harness:
    name = "openai_agents"

    def __init__(self, path):
        self.path = path

    async def run(self, req):
        if self.path.parent.name == "alpha" and not self.path.with_suffix(".done").exists():
            for n in range(16):
                with (req.workspace / f"{n}.bin").open("wb") as f:
                    f.truncate(20 * 2**20)
            self.path.with_suffix(".done").touch()
        data = {"id": "read", "tool": "read_file", "input": {"path": self.path.name}}
        yield RunEvent(RunEventKind.TOOL_STARTED, data)
        page = await capped_read("profile", read, self.path)
        assert page.text.startswith("invoice")
        yield RunEvent(RunEventKind.TOOL_FINISHED, dict(data, output=page.text, status="completed"))
        yield RunEvent(RunEventKind.FINAL, {"text": "ok"})


async def profile(root):
    tenants = {}
    for name in ("alpha", "beta", "gamma"):
        folder = root / name
        folder.mkdir()
        path = folder / "invoice.txt"
        path.write_text(f"invoice {name} 12345 USD 100.00\n" * 300000)
        store = SQLiteStore(folder / "store.db")
        tenants[name] = store, RunExecutor(store, {Harness.name: Harness(path)}, RunEventBus(),
            RunConfig(data_dir=folder, max_attempts=1), PriceTable([]))
    if os.getenv("TRACE"):
        tracemalloc.start()
    for i in range(7):
        if i in (0, 1, 3, 6):
            rss = int(subprocess.check_output(["ps", "-o", "rss=", "-p", str(os.getpid())]))
            print(i, "RSS MiB", round(rss / 1024, 1), "traced MiB",
                  round(tracemalloc.get_traced_memory()[0] / 2**20, 1), flush=True)
        if i == 6:
            break
        name = list(tenants)[i % 3]
        set_current_tenant(name)
        store, executor = tenants[name]
        key = f"automation:{i}"
        await store.put(Event("automation.tick", "test", {"text": "read invoice"}, key,
                              thread_key=key), ThreadSpec(key, ThreadType.AUTOMATION,
                              Lane.BACKGROUND, harness=Harness.name))
        lease, = await store.claim("worker", Lane.BACKGROUND, 1, 60)
        await executor.execute(lease)
        run, = await store.list_runs(key)
        assert run.status == RunStatus.COMPLETED, run
        if i == 0:
            sync = WorkspaceSync(S3FileStore("test", client=Sink()), root / name)
            await sync.persist(thread_slug(key))
            peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
            print("peak RSS MiB", peak / (2**20 if sys.platform == "darwin" else 1024),
                  "peak traced MiB", tracemalloc.get_traced_memory()[1] / 2**20, flush=True)
    if tracemalloc.is_tracing():
        for line in tracemalloc.take_snapshot().statistics("lineno")[:5]:
            print(line)
    for store, _ in tenants.values():
        await store.close()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(dir=".") as root:
        try:
            asyncio.run(profile(Path(root)))
        finally:
            shutdown_readers()
