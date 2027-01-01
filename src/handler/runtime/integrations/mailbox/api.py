"""Admin API for mailboxes. Secrets are accepted, never returned.

- GET    /api/mailboxes                    list (any signed-in user)
- GET    /api/mailboxes/presets?email=     host/port presets for an address
- POST   /api/mailboxes                    create (admin)
- POST   /api/mailboxes/test               test unsaved settings (admin; password required)
- GET    /api/mailboxes/{id}               one mailbox with folder sync state and
                                           per-direction cursor health
- GET    /api/mailboxes/{id}/folders       the server's folders, detected Sent (admin)
- PATCH  /api/mailboxes/{id}               update; `password` replaces the stored one (admin)
- POST   /api/mailboxes/{id}/test          test the stored settings (admin)
- POST   /api/mailboxes/{id}/sync          poll now (admin)
- DELETE /api/mailboxes/{id}               delete the mailbox, its password and ingested
                                           mail; threads and runs stay (admin)

Bodies are validated by hand so a 422 never echoes the submitted values
(FastAPI's default error body includes each invalid input, password included).
"""

from __future__ import annotations

import logging
from typing import Any
from urllib.parse import quote

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ValidationError

from ... import documents
from ...auth import Authenticator, Principal
from ...gateway.credentials import NeedsReauth
from ...gateway.gmail import GmailError
from ...gateway.google_oauth import OAuthError
from .config import PRESET_DEFAULTS, PRESETS, Mailbox, MailboxCreate, MailboxTest, MailboxUpdate
from .gmail_archive import ArchivedGmailMailbox
from .identity import header_message_id
from .inbox import conversation_groups, split_quoted_text
from .message import parse_message_file
from .transport import MailError

logger = logging.getLogger("handler.runtime.mailbox")


def _errors(exc: ValidationError) -> JSONResponse:
    return JSONResponse(status_code=422, content={"detail": [
        {"loc": list(e.get("loc", ())), "msg": e.get("msg", "invalid"),
         "type": e.get("type", "")} for e in exc.errors(include_input=False)]})


async def _body(request: Request, model: type[BaseModel]) -> BaseModel | JSONResponse:
    try:
        data = await request.json()
    except ValueError:
        return JSONResponse(status_code=400, content={"detail": "body must be JSON"})
    try:
        return model.model_validate(data if isinstance(data, dict) else {})
    except ValidationError as exc:
        return _errors(exc)


def preset_for(email: str) -> dict[str, Any] | None:
    domain = email.rpartition("@")[2].strip().lower()
    preset = PRESETS.get(domain)
    if preset is None:
        return None
    return {**PRESET_DEFAULTS, **preset, "domain": domain}


def folder_health(state: dict[str, Any] | None) -> str:
    """"ok", "backfilling", "error" or "never_synced" for one folder cursor."""
    if state is None:
        return "never_synced"
    checked, failed = state.get("checked_at"), state.get("last_error_at")
    if failed and (not checked or failed > checked):
        return "error"
    if state.get("uidvalidity") is None:
        return "never_synced"
    if int(state.get("last_uid") or 0) < int(state.get("backfill_until_uid") or 0):
        return "backfilling"
    return "ok"


_HEALTH_ORDER = ("error", "never_synced", "backfilling", "ok")


def cursor(folder: str, state: dict[str, Any] | None) -> dict[str, Any]:
    state = state or {}
    return {"folder": folder, "health": folder_health(state or None),
            "uidvalidity": state.get("uidvalidity"), "last_uid": state.get("last_uid"),
            "backfill_until_uid": state.get("backfill_until_uid"),
            "last_success_at": state.get("checked_at") or state.get("synced_at"),
            "last_error": state.get("last_error"), "last_error_at": state.get("last_error_at")}


def directions(mailbox: Mailbox, states: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Cursor health per direction: "in" (the inbound folders) and "out" (Sent)."""
    from .service import MailboxService

    synced = MailboxService.sync_folders(mailbox)
    sent = mailbox.sent_folder or None
    inbound = [cursor(f, states.get(f)) for f in synced if f != sent]
    out: dict[str, Any] = {"enabled": mailbox.sync_sent, "folder": sent,
                           "selected": mailbox.sent_folder_selected,
                           "synced": sent in synced}
    if sent in synced:
        out.update(cursor(sent, states.get(sent)))
    else:
        out["health"] = ("off" if not mailbox.sync_sent
                         else "never_synced" if mailbox.sent_folder is None else "no_folder")
        out["last_success_at"] = None

    def worst(items: list[dict]) -> str:
        return min((i["health"] for i in items), key=_HEALTH_ORDER.index, default="never_synced")

    successes = [i["last_success_at"] for i in inbound]
    return {"in": {"health": worst(inbound), "folders": inbound,
                   # Every inbound folder has synced at least this recently.
                   "last_success_at": min(successes) if successes and all(successes) else None},
            "out": out}


def mailboxes_router(service, mail_store, poller, auth: Authenticator,
                    gmail_archive=None) -> APIRouter:
    router = APIRouter()

    async def public(mailbox: Mailbox, *, detail: bool = False) -> dict[str, Any]:
        data = mailbox.public()
        data["thread_key_prefix"] = f"mail:{mailbox.id}:"
        if detail:
            states = {f["folder"]: f for f in await mail_store.list_folders(mailbox.id)}
            data["sync"] = [{**{k: f.get(k) for k in (
                "folder", "uidvalidity", "last_uid", "backfill_until_uid", "synced_at",
                "checked_at", "last_error", "last_error_at")}, "health": folder_health(f)}
                for f in states.values()]
            data["directions"] = directions(mailbox, states)
            data["messages"] = await mail_store.counts(mailbox.id)
        return data

    async def get(mailbox_id: str) -> Mailbox:
        mailbox = await mail_store.get_mailbox(mailbox_id)
        if mailbox is None:
            raise HTTPException(404, "mailbox not found")
        return mailbox

    def can_read(mailbox: Mailbox, principal: Principal) -> bool:
        return mailbox.enabled and (
            principal.is_admin
            or (principal.user_id is not None and principal.user_id == mailbox.owner_user_id)
        )

    async def readable_mailbox(mailbox_id: str, principal: Principal) -> Mailbox | ArchivedGmailMailbox:
        if mailbox_id.startswith("gmail_") and gmail_archive is not None:
            mailbox = next((m for m in await gmail_archive.visible_mailboxes(principal)
                            if m.id == mailbox_id), None)
            if mailbox is not None:
                return mailbox
            raise HTTPException(404, "mailbox not found")
        mailbox = await get(mailbox_id)
        if not can_read(mailbox, principal):
            raise HTTPException(404, "mailbox not found")
        return mailbox

    from .replay import replay_router

    router.include_router(replay_router(service, mail_store, auth, readable_mailbox))

    def mailbox_summary(mailbox: Mailbox | ArchivedGmailMailbox) -> dict:
        return {"id": mailbox.id, "email": mailbox.email, "status": mailbox.status,
                "last_sync_at": mailbox.last_sync_at,
                "provider": "gmail" if isinstance(mailbox, ArchivedGmailMailbox) else "imap"}

    async def visible_mailboxes(principal: Principal) -> list[Mailbox | ArchivedGmailMailbox]:
        mailboxes: list[Mailbox | ArchivedGmailMailbox] = [
            mailbox for mailbox in await mail_store.list_mailboxes() if can_read(mailbox, principal)]
        if gmail_archive is not None:
            mailboxes.extend(await gmail_archive.visible_mailboxes(principal))
        return mailboxes

    @router.get("/api/mailboxes/conversations")
    async def list_conversations(response: Response,
                                 offset: int = Query(0, ge=0),
                                 q: str = Query("", max_length=200),
                                 exclude: list[str] = Query(default=[]),
                                 principal: Principal = Depends(auth.require_principal)):
        excluded = set(exclude)
        mailboxes = [m for m in await visible_mailboxes(principal) if m.id not in excluded]
        mailbox_ids = [mailbox.id for mailbox in mailboxes]
        limit = 40
        groups = conversation_groups(await mail_store.conversation_links(mailbox_ids))
        rows = await mail_store.list_conversations(mailbox_ids, search=q.strip())
        summaries = {(row["account_id"], row["id"]): row for row in rows}
        seen = set()
        listed = []
        for key, latest in summaries.items():
            if key in seen:
                continue
            members = [member for member in groups.get(key, [key]) if member in summaries]
            seen.update(members)
            sources = [summaries[member] for member in members]
            if not any(row["matches_search"] for row in sources):
                continue
            canonical = sources[0]
            listed.append((key, members, {
                "id": canonical["id"], "account_id": canonical["account_id"],
                "subject": canonical["subject"], "last_message_at": latest["last_message_at"],
                "participants": list(dict.fromkeys(
                    address for row in sources for address in row["participants"] or [])),
                "message_count": canonical["message_count"],
            }))
        page = listed[offset:offset + limit]
        counts = await mail_store.grouped_message_counts([members for _, members, _ in page])
        snippets = await mail_store.conversation_snippets([key for key, _, _ in page])
        threads = []
        for index, (key, _, row) in enumerate(page):
            snippet, _ = split_quoted_text(snippets.get(key) or "")
            threads.append({**row, "message_count": counts.get(index, row["message_count"]),
                            "snippet": snippet[:240] or None})
        response.headers["Cache-Control"] = "no-store"
        return {"mailboxes": [mailbox_summary(m) for m in mailboxes],
                "threads": threads,
                "next_offset": offset + limit if len(listed) > offset + limit else None}

    @router.get("/api/mailboxes/{mailbox_id}/conversations/{conversation_id}")
    async def read_conversation(mailbox_id: str, conversation_id: str, response: Response,
                                offset: int = Query(0, ge=0),
                                exclude: list[str] = Query(default=[]),
                                principal: Principal = Depends(auth.require_principal)):
        excluded = set(exclude)
        mailboxes = {m.id: m for m in await visible_mailboxes(principal) if m.id not in excluded}
        mailbox = mailboxes.get(mailbox_id)
        if mailbox is None:
            raise HTTPException(404, "mailbox not found")
        conversation = await mail_store.get_conversation(mailbox.id, conversation_id)
        if conversation is None:
            raise HTTPException(404, "conversation not found")
        key = (mailbox.id, conversation_id)
        groups = conversation_groups(await mail_store.conversation_links(list(mailboxes)))
        members = groups.get(key, [key])
        if members[0] != key:
            primary_account, primary_thread = members[0]
            primary = await mail_store.get_conversation(primary_account, primary_thread)
            if primary is not None:
                mailbox = mailboxes[primary_account]
                conversation = primary
        limit = 10
        rows = await mail_store.page_conversation_messages(
            members, limit=limit + 1, offset=offset)
        messages = []
        for row in reversed(rows[:limit]):
            message = {key: row[key] for key in (
                "id", "subject", "from_addr", "from_name", "to_addrs", "cc_addrs",
                "date", "direction", "body_text", "body_truncated")}
            message["origin"] = row.get("origin")
            message["mailbox_id"] = row["account_id"]
            message["body_text"], message["quoted_text"] = split_quoted_text(
                row.get("body_text") or "")
            message["attachments"] = [
                {key: item[key] for key in ("index", "filename", "size")}
                for item in row.get("attachments") or []
            ]
            messages.append(message)
        response.headers["Cache-Control"] = "no-store"
        return {"mailbox": mailbox_summary(mailbox), "subject": conversation["subject"],
                "messages": messages,
                "next_offset": offset + limit if len(rows) > limit else None}

    async def archive_mailbox(mailbox_id: str, principal: Principal) -> Mailbox:
        mailbox = await get(mailbox_id)
        if principal.user_id is None or principal.user_id != mailbox.owner_user_id:
            raise HTTPException(404, "mailbox not found")
        return mailbox

    @router.get("/api/mailboxes/{mailbox_id}/archive")
    async def export_archive(mailbox_id: str, response: Response,
                             after: str = Query("", max_length=64),
                             principal: Principal = Depends(auth.require_principal)):
        mailbox = await archive_mailbox(mailbox_id, principal)
        if not mailbox.enabled:
            await poller.wait_mailbox_idle(mailbox.id)
        limit = 20
        rows = await mail_store.archive_page(mailbox.id, after, limit + 1)
        fields = ("id", "conversation_id", "message_id", "folder", "uidvalidity", "uid",
                  "subject", "from_addr", "from_name", "to_addrs", "cc_addrs", "refs",
                  "in_reply_to", "date", "direction", "body_text", "body_truncated")
        messages = [{**{key: row.get(key) for key in fields}, "attachments": [
            {key: item.get(key) for key in ("index", "filename", "size", "content_type")}
            for item in row.get("attachments") or []
        ]} for row in rows[:limit]]
        checkpoint = await mail_store.get_folder(mailbox.id, "INBOX")
        response.headers["Cache-Control"] = "no-store"
        return {
            "mailbox": {"id": mailbox.id, "email": mailbox.email, "enabled": mailbox.enabled,
                        "owner_user_id": mailbox.owner_user_id, "host": mailbox.imap_host,
                        "port": mailbox.imap_port, "security": mailbox.imap_security,
                        "username": mailbox.username},
            "inbox": {key: checkpoint[key] for key in ("uidvalidity", "last_uid")}
                     if checkpoint else None,
            "messages": messages, "next_after": rows[limit - 1]["id"] if len(rows) > limit else None,
        }

    @router.get("/api/mailboxes/{mailbox_id}/archive/messages/{message_id}/attachments/{index}")
    async def export_attachment(mailbox_id: str, message_id: str, index: int,
                                principal: Principal = Depends(auth.require_principal)):
        return await attachment_response(await archive_mailbox(mailbox_id, principal),
                                         message_id, index)

    @router.get("/api/mailboxes/{mailbox_id}/messages/{message_id}/attachments/{index}")
    async def download_attachment(mailbox_id: str, message_id: str, index: int,
                                  principal: Principal = Depends(auth.require_principal)):
        mailbox = await readable_mailbox(mailbox_id, principal)
        return await attachment_response(mailbox, message_id, index)

    async def attachment_response(mailbox: Mailbox | ArchivedGmailMailbox,
                                  message_id: str, index: int):
        row = await mail_store.get_message(message_id)
        if row is None or row["account_id"] != mailbox.id:
            raise HTTPException(404, "message not found")
        meta = next((item for item in row.get("attachments") or []
                     if item.get("index") == index), None)
        if meta is None:
            raise HTTPException(404, "attachment not found")
        if isinstance(mailbox, ArchivedGmailMailbox):
            if meta["size"] > service.max_message_bytes:
                raise HTTPException(413, "attachment is too large")
            try:
                data = await gmail_archive.download(mailbox, meta)
            except (GmailError, NeedsReauth, OAuthError, httpx.HTTPError):
                raise HTTPException(502, "attachment unavailable from Gmail") from None
            if len(data) > service.max_message_bytes:
                raise HTTPException(413, "attachment is too large")
        else:
            data = await fetch_imap_attachment(mailbox, row, index)
        return Response(data, media_type="application/octet-stream",
                        headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
                                 "Content-Disposition": "attachment; filename*=UTF-8''"
                                 + quote(meta["filename"], safe="")})

    async def fetch_imap_attachment(mailbox: Mailbox, row: dict, index: int) -> bytes:
        try:
            raw = await service.fetch_raw(mailbox, row)
            if len(raw) > service.max_message_bytes:
                raise HTTPException(413, "message is too large")
            parsed = await documents.capped_parse("mailbox", parse_message_file, raw)
        except MailError:
            raise HTTPException(502, "attachment unavailable from mail server") from None
        except documents.ReadError:
            raise HTTPException(502, "attachment could not be read") from None
        if (parsed.message_id != header_message_id(row["message_id"])
                or not 0 <= index < len(parsed.attachments)):
            raise HTTPException(404, "attachment not found")
        return parsed.attachments[index].data

    @router.get("/api/mailboxes")
    async def list_mailboxes(_p: Principal = Depends(auth.require_principal)):
        return {"mailboxes": [await public(m) for m in await mail_store.list_mailboxes()],
                "presets": sorted(PRESETS)}

    @router.get("/api/mailboxes/presets")
    async def presets(email: str = "", _p: Principal = Depends(auth.require_principal)):
        return {"preset": preset_for(email) if email else None,
                "providers": {domain: {**PRESET_DEFAULTS, **p} for domain, p in PRESETS.items()}}

    @router.post("/api/mailboxes/test")
    async def test_unsaved(request: Request, _p: Principal = Depends(auth.require_admin)):
        body = await _body(request, MailboxTest)
        if isinstance(body, JSONResponse):
            return body
        return await service.test(body, body.password)

    @router.post("/api/mailboxes", status_code=201)
    async def create(request: Request, principal: Principal = Depends(auth.require_admin)):
        body = await _body(request, MailboxCreate)
        if isinstance(body, JSONResponse):
            return body
        values = body.model_dump(exclude={"password"})
        values["username"] = values.get("username") or values["email"]
        values["label"] = values.get("label") or values["email"]
        values["owner_user_id"] = values.get("owner_user_id") or principal.user_id
        sent_folder = values.pop("sent_folder", None)
        mailbox = Mailbox(**values, created_by=principal.identity)
        if sent_folder:
            mailbox.sent_folder, mailbox.sent_folder_selected = sent_folder, True
        if not mailbox.enabled:
            mailbox.status = "disabled"
        await service.set_password(mailbox, body.password)
        await mail_store.put_mailbox(mailbox)
        logger.info("mailbox created", extra={"mailbox": mailbox.id, "email": mailbox.email,
                                               "by": principal.identity})
        if poller is not None and mailbox.enabled:
            await poller.poll_soon(mailbox.id)
        return await public(mailbox)

    @router.get("/api/mailboxes/{mailbox_id}")
    async def read(mailbox_id: str, _p: Principal = Depends(auth.require_principal)):
        return await public(await get(mailbox_id), detail=True)

    @router.patch("/api/mailboxes/{mailbox_id}")
    async def update(mailbox_id: str, request: Request,
                     principal: Principal = Depends(auth.require_admin)):
        mailbox = await get(mailbox_id)
        body = await _body(request, MailboxUpdate)
        if isinstance(body, JSONResponse):
            return body
        changes = body.model_dump(exclude_unset=True, exclude={"password"})
        changes = {k: v for k, v in changes.items()
                   if v is not None or k in ("owner_user_id",)}
        connection_changed = any(k.startswith(("imap_", "smtp_")) or k in (
            "username", "allow_self_signed") for k in changes) or body.password is not None
        sent_folder = changes.pop("sent_folder", None)
        for key, value in changes.items():
            setattr(mailbox, key, value)
        if "imap_host" in changes or "username" in changes:
            mailbox.drafts_folder = None  # detect again
            if not mailbox.sent_folder_selected:
                mailbox.sent_folder = None
        if sent_folder == "":  # forget the chosen folder; detect it again
            mailbox.sent_folder, mailbox.sent_folder_selected = None, False
            changes["sent_folder"] = ""
        elif sent_folder:
            mailbox.sent_folder, mailbox.sent_folder_selected = sent_folder, True
            changes["sent_folder"] = sent_folder
        if body.password is not None:
            await service.set_password(mailbox, body.password)
        if "enabled" in changes:
            mailbox.status = "active" if mailbox.enabled else "disabled"
        elif connection_changed and mailbox.status in ("auth_failed", "error"):
            mailbox.status = "active"
        await mail_store.put_mailbox(mailbox)
        logger.info("mailbox updated", extra={
            "mailbox": mailbox.id, "fields": sorted(changes) + (
                ["password"] if body.password is not None else []),
            "by": principal.identity})
        if poller is not None and mailbox.enabled:
            await poller.poll_soon(mailbox.id)
        return await public(mailbox)

    @router.get("/api/mailboxes/{mailbox_id}/folders")
    async def server_folders(mailbox_id: str, _p: Principal = Depends(auth.require_admin)):
        mailbox = await get(mailbox_id)
        try:
            found = await service.server_folders(mailbox)
        except MailError as exc:
            raise HTTPException(502, f"could not list folders: {exc}") from None
        return {**found, "sent_folder": mailbox.sent_folder,
                "sent_folder_selected": mailbox.sent_folder_selected,
                "sync_sent": mailbox.sync_sent}

    @router.post("/api/mailboxes/{mailbox_id}/test")
    async def test_saved(mailbox_id: str, _p: Principal = Depends(auth.require_admin)):
        return await service.test(await get(mailbox_id))

    @router.post("/api/mailboxes/{mailbox_id}/sync")
    async def sync_now(mailbox_id: str, _p: Principal = Depends(auth.require_admin)):
        mailbox = await get(mailbox_id)
        if not mailbox.enabled:
            raise HTTPException(409, "mailbox is disabled")
        if poller is not None:
            await poller.poll_soon(mailbox.id)
        return {"status": "scheduled"}

    @router.delete("/api/mailboxes/{mailbox_id}")
    async def delete(mailbox_id: str, principal: Principal = Depends(auth.require_admin)):
        mailbox = await get(mailbox_id)
        await service.delete(mailbox)
        logger.info("mailbox deleted", extra={"mailbox": mailbox.id, "by": principal.identity})
        return {"deleted": True}

    return router
