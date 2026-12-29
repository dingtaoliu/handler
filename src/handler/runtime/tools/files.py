"""`write_file` and `share_file` via the common gateway (native and Codex harnesses).

`write_file` creates txt, md, json, html, csv, xlsx or PDF files in the run's
workspace (file_writer.py). `visibility: "shared"` (and `share_file` for a file
already in the workspace) also stores an immutable copy as a durable artifact
owned by the run's user. The receipt then carries `artifact`; run.py turns it into
a `file` block on the tool message (a download in the web apps) and lists it in
the run's `attachments` (run.finished / run_finished), which channel sinks such
as Telegram deliver.
"""
from __future__ import annotations

import asyncio
import logging
import mimetypes
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..artifacts import ArtifactStore
from ..context import RunContext
from ..file_writer import CONTENT_TYPES, FORMATS, write_file
from ..gateway.base import ToolResult, ToolSpec
from ..spreadsheets import MAX_COLUMNS, MAX_ROWS, MAX_SHEETS
from ..types import Risk

logger = logging.getLogger(__name__)

MAX_SHARE_BYTES = 25 * 1024 * 1024
_SAFE_TYPES = {"application/pdf", "image/png", "image/jpeg", "image/gif", "image/webp",
               "application/zip", "application/msword", "application/vnd.ms-excel",
               "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
               "application/vnd.openxmlformats-officedocument.presentationml.presentation",
               *CONTENT_TYPES.values()}

_COLUMN = {"type": "object", "properties": {
    "key": {"type": "string"}, "heading": {"type": "string"},
    "type": {"type": "string", "enum": ["text", "number", "boolean", "date"]},
    "number_format": {"type": "string",
                      "description": "xlsx only, an Excel format such as '#,##0.00' or '0%'"}},
    "required": ["key", "heading", "type"], "additionalProperties": False}
_SHEET = {"type": "object", "properties": {
    "name": {"type": "string", "description": "sheet/tab name, at most 31 characters"},
    "columns": {"type": "array", "minItems": 1, "maxItems": MAX_COLUMNS, "items": _COLUMN},
    "rows": {"type": "array", "maxItems": MAX_ROWS, "items": {"type": "object"},
             "description": "objects keyed by column key; missing/null cells are blank"}},
    "required": ["name", "columns", "rows"], "additionalProperties": False}

WRITE_DESCRIPTION = (
    "Create a file in the workspace: txt, md, json, html, csv, xlsx (Excel, several "
    "sheets) or pdf. The format is inferred from the path's extension when omitted. "
    "Text formats take `content`; pdf takes `content` as Markdown (headings, lists, "
    "tables, bold; Chinese text works) and is laid out on A4 pages with page numbers. "
    "csv (one sheet) and xlsx take `sheets` of typed columns and rows: supply computed "
    "values (no formulas); formula-looking text is kept as text (literalized_cells). "
    "visibility 'private' (default) keeps the file in the workspace only; 'shared' "
    "also delivers it to the user as an attachment of your reply in every channel "
    "(web, Telegram, ...). Share only what the user should receive. Returns a compact "
    "receipt; a shared file's receipt has `download_url`, a link anyone can open without "
    "signing in until `link_expires_at`. To give the user a link, use exactly that "
    "`download_url`; never build or guess a link yourself.")


def content_type_for(path: Path) -> str:
    suffix = path.suffix.lower().lstrip(".")
    if suffix in CONTENT_TYPES:
        return CONTENT_TYPES[suffix]
    guessed = mimetypes.guess_type(path.name)[0]
    # Anything that a browser might render as active content downloads as bytes.
    return guessed if guessed in _SAFE_TYPES else "application/octet-stream"


class FileTools:
    def __init__(self, workspace_for: Callable[[str], Path], artifacts: ArtifactStore,
                 links: Any = None):
        self.workspace_for = workspace_for
        self.artifacts = artifacts
        self.links = links  # FileLinks: a one-click download link per shared file

    async def _share(self, ctx: RunContext, workspace: Path, receipt: dict[str, Any]
                     ) -> ToolResult:
        owner = ctx.acting_as or ctx.user_id
        if not owner:
            receipt.update(status="generated", note="No user owner for a shared file; deliver "
                           "it to an authorized user explicitly (e.g. upload it to Crontal).")
            return ToolResult(receipt)
        try:
            data = await asyncio.to_thread((workspace / receipt["path"]).read_bytes)
            artifact = await self.artifacts.save(owner, receipt["filename"], data,
                                                 receipt["content_type"])
        except Exception:
            logger.exception("Could not persist a shared file")
            # The workspace file is still there; don't claim delivery succeeded.
            return ToolResult({**receipt, "status": "generated", "error":
                "Storing the shared copy failed. The file remains in the workspace; retry "
                "with share_file."}, is_error=True)
        receipt.update(status="shared", artifact=artifact.public())
        link = None
        if self.links is not None:
            try:
                link = await self.links.create(artifact.id, artifact.filename, owner,
                                               ctx.thread_key)
            except Exception:
                logger.exception("Could not create a download link")
        if link:
            receipt.update(download_url=link["url"], link_expires_at=link["expires_at"])
        else:
            receipt["note"] = ("No download link is available; the file is attached to "
                               "your reply. Do not write a link for it.")
        return ToolResult(receipt)

    async def _write(self, ctx: RunContext, args: dict) -> ToolResult:
        workspace = self.workspace_for(ctx.thread_key)
        visibility = args.get("visibility", "private")
        if visibility not in ("private", "shared"):
            return ToolResult("visibility must be private or shared", is_error=True)
        try:
            receipt = await asyncio.to_thread(
                write_file, workspace, args["path"], format=args.get("format"),
                content=args.get("content"), sheets=args.get("sheets"),
                overwrite=bool(args.get("overwrite", False)))
        except FileExistsError:
            return ToolResult(f"{args['path']} exists; pass overwrite=true to replace it",
                              is_error=True)
        except (ValueError, OSError) as exc:
            return ToolResult(str(exc), is_error=True)
        if visibility == "shared":
            return await self._share(ctx, workspace, receipt)
        receipt["status"] = "written"
        return ToolResult(receipt)

    async def _share_existing(self, ctx: RunContext, args: dict) -> ToolResult:
        workspace = self.workspace_for(ctx.thread_key)
        root = workspace.resolve()
        target = (root / str(args.get("path") or "")).resolve()
        if target == root or root not in target.parents:
            return ToolResult("path escapes the workspace", is_error=True)
        if not target.is_file():
            return ToolResult(f"not a file: {args.get('path')}", is_error=True)
        size = target.stat().st_size
        if size > MAX_SHARE_BYTES:
            return ToolResult(f"file exceeds {MAX_SHARE_BYTES} bytes; too large to share",
                              is_error=True)
        receipt = {"path": str(target.relative_to(root)), "filename": target.name,
                   "content_type": content_type_for(target), "size": size}
        return await self._share(ctx, workspace, receipt)

    def tools(self) -> list[ToolSpec]:
        return [
            ToolSpec("write_file", "file.write", Risk.WRITE_INTERNAL, WRITE_DESCRIPTION,
                {"type": "object", "properties": {
                    "path": {"type": "string", "description": "workspace-relative path"},
                    "format": {"type": "string", "enum": list(FORMATS)},
                    "content": {"type": "string",
                                "description": "txt/md/json/html text, or Markdown for pdf"},
                    "sheets": {"type": "array", "minItems": 1, "maxItems": MAX_SHEETS,
                               "items": _SHEET, "description": "csv (one) or xlsx sheets"},
                    "visibility": {"type": "string", "enum": ["private", "shared"],
                                   "default": "private"},
                    "overwrite": {"type": "boolean", "default": False}},
                    "required": ["path"], "additionalProperties": False}, self._write),
            ToolSpec("share_file", "file.share", Risk.WRITE_INTERNAL,
                "Deliver an existing workspace file (e.g. a downloaded PO or a file you "
                "wrote privately) to the user as an attachment of your reply in every "
                f"channel. At most {MAX_SHARE_BYTES // (1024 * 1024)} MB. Returns a receipt "
                "with `download_url` (a link that works without signing in, until "
                "`link_expires_at`); give the user only that exact link, never one you build.",
                {"type": "object", "properties": {"path": {"type": "string"}},
                 "required": ["path"], "additionalProperties": False}, self._share_existing),
        ]
