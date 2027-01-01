"""Logical message identity across the connected accounts of one tenant.

The same email often reaches several connected mailboxes (a buyer writes to
sales@ and cc's the owner, a forwarding rule copies it, a shared alias fans
out). Each copy is kept as its own `mail_messages` row in its own account, so
per-account access is unchanged. The copies share one *logical id*, and only
one copy (the one that wins the durable claim in `mail_claims`) starts a run.

Identity is the Message-ID plus a content digest (sender, Date header,
recipients, subject, body text and the sha256 of every attachment):

- Same Message-ID, same content: a copy (`duplicate`).
- Same Message-ID, different content (a changed attachment, an edited body):
  a `revision`, with its own logical id and its own claim.
- Different Message-ID (a forward with new instructions): a new message.
- Missing Message-ID (the parser then derives one from the raw bytes, which
  differ per account): correlated by content only when the message has a Date
  header; without one every copy is processed on its own.
- Rewritten Message-ID (a relay replaced it): correlated by content only with a
  copy in *another* account and only when the message has a Date header. The
  same content twice in one account is two sends.

Headers-only copies (too large to download) digest what they have, marked as
such, so they only ever match other headers-only copies.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass

from .message import MailMessage

SYNTHETIC_SUFFIX = "@handler.invalid"
# Stored Message-ID of a revision that reached an account already holding the
# original under the same Message-ID (`mail_messages` is unique per account).
REVISION_MARK = "~rev-"
CLAIM_LEASE_SECONDS = 300  # a claim older than this that never finished is taken over


def has_real_id(parsed: MailMessage) -> bool:
    return not (parsed.message_id.startswith("sha256-")
                and parsed.message_id.endswith(SYNTHETIC_SUFFIX))


def _text(value: str) -> str:
    lines = (value or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    return "\n".join(line.rstrip() for line in lines).strip()


def content_digest(parsed: MailMessage) -> str:
    """sha256 over what a copy must share with the original to be the same message."""
    parts = [
        "headers-only" if parsed.headers_only else "full",
        (parsed.sender.address or "").lower(),
        parsed.date_iso or "",
        ",".join(sorted(a.address.lower() for a in parsed.to if a.address)),
        ",".join(sorted(a.address.lower() for a in parsed.cc if a.address)),
        _text(parsed.subject),
        _text(parsed.body_text),
        ",".join(sorted(f"{a.content_type.lower()}:{hashlib.sha256(a.data).hexdigest()}"
                        for a in parsed.attachments)),
    ]
    return hashlib.sha256("\0".join(parts).encode()).hexdigest()


def logical_id_for(message_id: str, content: str) -> str:
    return "ml_" + hashlib.sha256(f"{message_id}\0{content}".encode()).hexdigest()[:24]


def stored_message_id(message_id: str, content: str) -> str:
    return f"{message_id}{REVISION_MARK}{content[:12]}"


def header_message_id(stored: str) -> str:
    """The Message-ID header of a stored row (revisions carry a suffix)."""
    return stored.split(REVISION_MARK, 1)[0]


@dataclass
class Identity:
    logical_id: str
    content: str
    match: str  # "message_id", "content" (rewritten or missing id) or "none"
    revision_of: str | None = None


async def resolve(mail, account_id: str, row_id: str, parsed: MailMessage,
                  content: str) -> Identity:
    """The logical id of *parsed* in this tenant (see the module docstring)."""
    real = has_real_id(parsed)
    dated = bool(parsed.date_iso)
    if real:
        identity = Identity(logical_id_for(parsed.message_id, content), content, "message_id")
        if dated and not await mail.logical_exists(identity.logical_id):
            other = await mail.logical_by_content(content, exclude_account=account_id)
            if other and header_message_id(other["message_id"]) != parsed.message_id:
                identity = Identity(other["logical_id"], content, "content")
    elif dated:
        identity = Identity(logical_id_for("", content), content, "content")
    else:
        # No Message-ID and no Date: nothing safe to correlate on.
        identity = Identity(logical_id_for(row_id, content), content, "none")
    if real:
        earlier = await mail.logical_ids_for_message(parsed.message_id)
        identity.revision_of = next((e for e in earlier if e != identity.logical_id), None)
    return identity
