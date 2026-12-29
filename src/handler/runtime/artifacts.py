"""Immutable generated artifacts stored durably behind authenticated downloads
(and one-click links, file_links.py)."""
from __future__ import annotations

import json
import re
import secrets
from dataclasses import asdict
from typing import Any

from .files import FileStore
from .types import Role
from .uploads import UploadedFile, sanitize_filename

_ID = re.compile(r"[0-9a-f]{32}")
_LINK = re.compile(r"https?://[^\s/]+(/[^\s]*)?/f/[a-z][a-z0-9_]{0,31}\.[A-Za-z0-9_-]{43}")


class ArtifactStore:
    def __init__(self, files: FileStore):
        self.files = files

    async def save(self, owner: str, filename: str, data: bytes, content_type: str) -> UploadedFile:
        file_id = secrets.token_hex(16)
        meta = UploadedFile(file_id, owner, sanitize_filename(filename), len(data), content_type)
        # Publish metadata only after its bytes exist; an incomplete write is not downloadable.
        await self.files.put(f"artifacts/{file_id}/data", data, content_type)
        await self.files.put(f"artifacts/{file_id}/meta.json", json.dumps(asdict(meta)).encode(),
                             "application/json")
        return meta

    async def get(self, file_id: str) -> UploadedFile | None:
        if not _ID.fullmatch(file_id):
            return None
        data = await self.files.get(f"artifacts/{file_id}/meta.json")
        if data is None:
            return None
        try:
            meta = UploadedFile(**json.loads(data))
            return meta if meta.id == file_id else None
        except (ValueError, TypeError):
            return None

    async def data(self, file_id: str) -> bytes | None:
        if not _ID.fullmatch(file_id):
            return None
        return await self.files.get(f"artifacts/{file_id}/data")


SHARED_STATUSES = ("shared", "ready_to_download")  # write_file/share_file; old CSV receipts


def artifact_block(output: Any) -> dict | None:
    """The `file` block of a shared-file receipt (write_file, share_file), decoded
    through native/CLI MCP content wrappers; None for any other output."""
    if isinstance(output, str):
        try:
            output = json.loads(output)
        except ValueError:
            return None
    if isinstance(output, list):
        for part in output:
            if block := artifact_block(part):
                return block
    if isinstance(output, dict):
        artifact = output.get("artifact")
        if (isinstance(artifact, dict) and output.get("status") in SHARED_STATUSES
                and _ID.fullmatch(str(artifact.get("id", "")))):
            size = artifact.get("size")
            block = {"type": "file", "file_id": artifact["id"],
                     "filename": sanitize_filename(artifact.get("filename")),
                     "content_type": str(artifact.get("content_type")
                                         or "application/octet-stream"),
                     "size": size if isinstance(size, int) else None}
            url = output.get("download_url")
            if isinstance(url, str) and _LINK.fullmatch(url):
                block["url"] = url  # file_links.py: opens without signing in
                block["expires_at"] = str(output.get("link_expires_at") or "") or None
            return block
        for key in ("text", "content"):
            if key in output and (block := artifact_block(output[key])):
                return block
    return None


def run_attachments(messages: list[Any] | None) -> list[dict]:
    """The files a run shared (its tool messages' file blocks), once each."""
    seen: set[str] = set()
    found: list[dict] = []
    for message in messages or []:
        if message.role != Role.TOOL:
            continue
        for block in message.blocks:
            if block.get("type") == "file" and block.get("file_id") not in seen:
                seen.add(block["file_id"])
                entry = {"file_id": block["file_id"], "filename": block.get("filename"),
                         "content_type": block.get("content_type"), "size": block.get("size")}
                if block.get("url"):  # a one-click download link (file_links.py)
                    entry.update(url=block["url"], expires_at=block.get("expires_at"))
                found.append(entry)
    return found
