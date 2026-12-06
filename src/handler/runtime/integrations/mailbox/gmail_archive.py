"""Archive Gmail messages read by automations into the email inbox."""

from __future__ import annotations

import asyncio
import hashlib
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from ...auth import Principal
from ...gateway.gmail import GmailError, GmailTools, _headers, attachments, body_text
from ...gateway.google_oauth import INSTANCE_OWNER, READ_SCOPES, GoogleOAuth, user_owner
from ...types import utcnow
from ...uploads import sanitize_filename
from .message import MAX_ATTACHMENTS, MAX_BODY_CHARS, _addresses, _iso, message_ids, normalize_subject
from .service import MAX_PARTICIPANTS, conversation_id_for
from .store import MailStore


def _account_id(owner: str, email: str) -> str:
    return "gmail_" + hashlib.sha256(f"{owner}\0{email.casefold()}".encode()).hexdigest()[:24]


@dataclass(frozen=True)
class ArchivedGmailMailbox:
    id: str
    email: str
    owner: str
    status: str
    last_sync_at: str | None = None


class GmailArchive:
    def __init__(self, store: MailStore, oauth: GoogleOAuth | None, tools: GmailTools | None) -> None:
        self.store = store
        self.oauth = oauth
        self.tools = tools
        self._lock = asyncio.Lock()

    async def visible_mailboxes(self, principal: Principal) -> list[ArchivedGmailMailbox]:
        if self.oauth is None:
            return []
        owners = [user_owner(principal.user_id)] if principal.user_id else []
        if principal.is_admin:
            owners.append(INSTANCE_OWNER)
        mailboxes = []
        for owner in owners:
            connection = await self.oauth.connection(owner)
            if (connection is None or not connection.external_ref
                    or connection.status not in ("active", "needs_reauth")
                    or not set(connection.scopes).intersection(READ_SCOPES)):
                continue
            email = connection.external_ref
            mailboxes.append(ArchivedGmailMailbox(
                _account_id(owner, email), email, owner,
                "active" if connection.status == "active" else "auth_failed"))
        return mailboxes

    async def record(self, owner: str, account: str, result: dict[str, Any]) -> None:
        mailbox_id = _account_id(owner, account)
        async with self._lock:
            for message in result.get("messages", [result]):
                await self._record_message(mailbox_id, message)

    async def _record_message(self, mailbox_id: str, message: dict[str, Any]) -> None:
        provider_id, provider_thread = message.get("id"), message.get("threadId")
        payload = message.get("payload")
        labels = message.get("labelIds") or []
        if not provider_id or not provider_thread or not payload or "DRAFT" in labels:
            return
        headers = _headers(payload)
        rfc_ids = message_ids(headers.get("message-id"))
        message_id = rfc_ids[0] if rfc_ids else f"gmail-{provider_id}@handler.invalid"
        if await self.store.find_message(mailbox_id, message_id) is not None:
            return
        conversation_id = conversation_id_for(mailbox_id, provider_thread)
        existing = await self.store.get_conversation(mailbox_id, conversation_id)
        sender, to, cc = (_addresses([headers.get(key, "")]) for key in ("from", "to", "cc"))
        addresses = ((existing or {}).get("participants") or [])
        participants = list(dict.fromkeys([*addresses, *(
            a.address.casefold() for a in [*sender, *to, *cc])]))[:MAX_PARTICIPANTS]
        text = body_text(payload)
        subject = headers.get("subject", "")
        try:
            date = datetime.fromtimestamp(int(message["internalDate"]) / 1000, timezone.utc).isoformat()
        except (KeyError, ValueError, TypeError, OverflowError, OSError):
            date = _iso(headers.get("date")) or utcnow().isoformat()
        refs = message_ids(headers.get("references"))
        replies = message_ids(headers.get("in-reply-to"))
        files = [
            {"index": index, "filename": sanitize_filename(item["filename"], default="attachment"),
             "size": item["size"], "content_type": item["mime_type"], "gmail_id": provider_id,
             "part_id": item["part_id"]}
            for index, item in enumerate(attachments(payload)[:MAX_ATTACHMENTS])
            if item["part_id"] is not None
        ]
        row_id = "mm_" + hashlib.sha256(f"{mailbox_id}\0{message_id}".encode()).hexdigest()[:20]
        await self.store.add_message({
            "id": row_id, "account_id": mailbox_id, "conversation_id": conversation_id,
            "message_id": message_id, "subject": subject,
            "from_addr": sender[0].address if sender else "",
            "from_name": sender[0].name if sender else "",
            "to_addrs": [address.as_dict() for address in to],
            "cc_addrs": [address.as_dict() for address in cc],
            "refs": refs, "in_reply_to": replies, "date": date,
            "direction": "out" if "SENT" in labels else "in",
            "body_text": text[:MAX_BODY_CHARS], "body_truncated": len(text) > MAX_BODY_CHARS,
            "attachments": files,
        }, conversation={"subject": subject, "norm_subject": normalize_subject(subject),
                         "participants": participants, "last_message_at": date},
            refs=[message_id, *refs, *replies])

    async def download(self, mailbox: ArchivedGmailMailbox, attachment: dict[str, Any]) -> bytes:
        if self.tools is None:
            raise GmailError("Gmail is not connected")
        return await self.tools.archived_attachment(
            mailbox.owner, mailbox.email, attachment["gmail_id"], attachment["part_id"])
