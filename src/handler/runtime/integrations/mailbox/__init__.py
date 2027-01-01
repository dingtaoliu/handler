"""IMAP/SMTP mailbox integration (`mailbox`).

Connects any number of password-authenticated mailboxes to one instance:
- input: the host timer polls each enabled mailbox (timer kind `mailbox.poll`, one
  due row per mailbox) and ingests new mail into the instance's store and, per the
  mailbox's wake mode, wakes the agent on a `mail` thread
  (`mail:<mailbox_id>:<conversation_id>`) with a `mail.received` event; with
  `sync_sent` on, mail sent from other clients is a `mail.sent` observation;
- tools: `mail_list_mailboxes`, `mail_search`, `mail_read`, `mail_read_thread`,
  `mail_get_attachment`, `mail_draft_reply`, `mail_send` (always approved);
- HTTP: `/api/mailboxes` admin API (Crontal proxies it), registered once on the
  host's app and served to tenants that enable `mailbox`;
- email intake copies: with `/ingest/email` on (`HANDLER_EMAIL_SECRET`), each
  accepted message is also stored under the read-only `intake` account
  (`intake.py`; `HANDLER_EMAIL_INTAKE_ADDRESS` names it until mail arrives);
- UI: a Connections card.

Config (all optional): `HANDLER_SECRET_KEY` (falls back to `HANDLER_ADMIN_KEY`)
encrypts passwords; `HANDLER_MAIL_CONCURRENCY` (default 2, process-wide IMAP
sessions); `HANDLER_MAIL_MAX_MESSAGE_BYTES` (default 25 MB; larger messages
are stored headers-only); `HANDLER_MAIL_MAX_WAKES_PER_HOUR` (default 30 per
mailbox). See docs/rebuild/mailbox-integration.md.
"""

from __future__ import annotations

from typing import Any

from ..base import (
    Integration,
    IntegrationConfig,
    IntegrationContext,
    PromptFragment,
    ThreadTypeSpec,
    TimerKind,
    UIManifestEntry,
)
from .events import EVENT_TYPES, GUIDANCE, THREAD_TYPE, render_mail_event


def mail_thread_links(thread_key: str, events: list[Any]) -> list[str]:
    """Memory links of a mail thread: its conversation and the sender's domain."""
    from ...memory import domain_link

    links = [thread_key] if thread_key.count(":") >= 2 else []
    for event in events:
        payload = getattr(event, "payload", None) or {}
        if link := domain_link((payload.get("from") or {}).get("address")):
            links.append(link)
    return links


def _register_link_source() -> None:
    from ...memory import register_link_source

    register_link_source(THREAD_TYPE, mail_thread_links)


_register_link_source()


# A poll waits for one of the host's IMAP slots, then runs up to 10 minutes.
POLL_KIND_TIMEOUT_SECONDS = 1800.0


def _int(env, key: str, default: int, minimum: int = 1) -> int:
    raw = (env.get(key) or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ValueError(f"{key} must be an integer") from None
    if value < minimum:
        raise ValueError(f"{key} must be at least {minimum}")
    return value


class MailboxIntegration(Integration):
    name = "mailbox"
    label = "Mailboxes (IMAP/SMTP)"

    def configure(self, config: IntegrationConfig) -> None:
        super().configure(config)
        from ...gateway.secret_box import SecretBox

        env = config.env
        self.box = SecretBox.from_env(env)
        if self.box is None:
            raise ValueError("HANDLER_SECRET_KEY (or HANDLER_ADMIN_KEY) is required to "
                             "encrypt mailbox passwords")
        self.concurrency = _int(env, "HANDLER_MAIL_CONCURRENCY", 2)
        self.max_message_bytes = _int(env, "HANDLER_MAIL_MAX_MESSAGE_BYTES",
                                      25 * 1024 * 1024, 1024)
        self.max_wakes_per_hour = _int(env, "HANDLER_MAIL_MAX_WAKES_PER_HOUR", 30, 0)
        self.transport = None  # tests inject a fake before the runtime hooks run
        self._built: dict[int, Any] = {}
        from ...instructions import register_guidance, register_tool_hint
        from ...run import register_event_renderer

        for event_type in EVENT_TYPES:
            register_event_renderer(event_type, render_mail_event)
        register_guidance(THREAD_TYPE, GUIDANCE)
        for fragment in self.prompt_fragments():
            register_tool_hint(fragment.key, fragment.text)

    def thread_types(self) -> list[ThreadTypeSpec]:
        return [ThreadTypeSpec(name=THREAD_TYPE, lane="background", visibility="shared",
                               acts_as="owner", label="Mailbox email",
                               default_instructions=GUIDANCE, render_turn=render_mail_event)]

    def prompt_fragments(self) -> list[PromptFragment]:
        return [PromptFragment("mail_tools", (
            "If you have mail_* tools: mail_search and mail_read cover the connected "
            "mailboxes (and, read-only, mail received by the email intake: mailbox_id "
            "'intake', when it is listed by mail_list_mailboxes). Prepare replies with mail_draft_reply. Send (mail_send) only when "
            "the user asked for it: every send waits for a human's approval, so never say "
            "an email was sent until a result says status 'sent'. Use the original recipient's "
            "mailbox and its saved signature. Reuse a buyer/domain inquiry_key across duplicate "
            "mailbox copies; inspect existing drafts before editing with mail_update_draft. "
            "Server draft reads include untracked copies; do not claim they are editable or deleted."))]

    def skills(self):
        from .replay import SKILL

        return [SKILL]

    def ui_entries(self) -> list[UIManifestEntry]:
        return [UIManifestEntry("connection", "mailboxes", "Mailboxes (IMAP/SMTP)",
                                path="/api/mailboxes"),
                UIManifestEntry("thread_type", THREAD_TYPE, "Mailbox email")]

    # ── runtime ────────────────────────────────────────────────────────────

    def _parts(self, ctx: IntegrationContext):
        """Service, store and poller of this instance (built once per context)."""
        key = id(ctx)
        if key in self._built:
            return self._built[key]
        from ...gateway.secret_box import EncryptedSecrets
        from .gmail_archive import GmailArchive
        from .poller import MailboxPoller
        from .service import MailboxService
        from .store import MailStore
        from .transport import StdlibTransport

        mail_store = MailStore(ctx.store)
        service = MailboxService(
            store=ctx.store, mail_store=mail_store,
            secrets=EncryptedSecrets(ctx.store, self.box),
            transport=self.transport or StdlibTransport(), settings=ctx.settings,
            workspace_sync=ctx.workspace_sync, workspaces_dir=ctx.workspaces_dir,
            notifier=ctx.notifier, instance_name=ctx.instance_name,
            max_message_bytes=self.max_message_bytes,
            max_wakes_per_hour=self.max_wakes_per_hour)
        poller = MailboxPoller(service, mail_store, concurrency=self.concurrency,
                               notifier=ctx.notifier)
        # Email intake copies (intake.py), only where /ingest/email is on.
        self.intake = None
        if (ctx.env.get("HANDLER_EMAIL_SECRET") or "").strip():
            from .intake import IntakeArchive

            self.intake = IntakeArchive(
                service, (ctx.env.get("HANDLER_EMAIL_INTAKE_ADDRESS") or "").strip() or None)
        gmail_tools = ctx.extra.get("gmail_tools")
        gmail_archive = GmailArchive(mail_store, ctx.extra.get("google_oauth"), gmail_tools)
        if gmail_tools is not None:
            gmail_tools.archive = gmail_archive.record
        self._built[key] = (service, mail_store, poller, gmail_archive)
        self.service, self.mail_store, self.poller = service, mail_store, poller
        return self._built[key]

    def routers(self, tenant) -> list[Any]:
        """Registered once for the host: each request uses its tenant's service,
        store and poller (that tenant's configured instance builds them)."""
        from .api import mailboxes_router

        def piece(index: int):
            return tenant.local(lambda integration, ctx: integration._parts(ctx)[index],
                                ("service", "mail_store", "poller", "gmail_archive")[index])

        return [mailboxes_router(piece(0), piece(1), piece(2), tenant.auth, piece(3))]

    def tool_sets(self, ctx: IntegrationContext) -> list[Any]:
        from ...run import thread_slug
        from .tools import MailTools

        service, mail_store, _, _ = self._parts(ctx)
        workspaces_dir = ctx.workspaces_dir
        tools = MailTools(service, mail_store,
                          workspace_for=lambda key: workspaces_dir / thread_slug(key),
                          intake=self.intake)
        # Provenance for files the agent uploads to Crontal from an email
        # (read by CrontalApiTools, see gateway/crontal_api.py UploadSource).
        if not ctx.extra.get("mail_upload_source"):
            ctx.extra["mail_upload_source"] = True
            ctx.extra.setdefault("upload_sources", []).append(tools.upload_source)
        return [tools]

    def email_intake_observers(self, ctx: IntegrationContext) -> list[Any]:
        self._parts(ctx)
        return [self.intake] if self.intake is not None else []

    def timer_kinds(self) -> list[TimerKind]:
        return [TimerKind("mailbox.poll", self._poll_due, backfill=self._backfill_polls,
                          timeout_seconds=POLL_KIND_TIMEOUT_SECONDS)]

    async def _poll_due(self, ctx: IntegrationContext, item: Any):
        _, _, poller, _ = self._parts(ctx)
        return await poller.poll_due(item.ref)

    async def _backfill_polls(self, ctx: IntegrationContext) -> None:
        _, _, poller, _ = self._parts(ctx)
        await poller.backfill()
