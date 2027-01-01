"""UID sync, backfill, UIDVALIDITY resets, threading and wake rules."""
import datetime as dt
import json

from handler.runtime.integrations.mailbox.service import thread_key
from handler.runtime.types import ThreadType

from .fake_mail import make_mail

UTC = dt.timezone.utc


def now():
    return dt.datetime.now(UTC)


async def test_first_sync_backfills_recent_mail_without_waking(env):
    env.server.deliver(make_mail(subject="ancient"), when=now() - dt.timedelta(days=40))
    env.server.deliver(make_mail(subject="last week"), when=now() - dt.timedelta(days=7))
    env.server.deliver(make_mail(subject="today"))
    mailbox = await env.add_mailbox(backfill_days=14)
    result = await env.service.poll(mailbox)
    assert result.new == 2 and result.woke == 0
    rows = await env.mail_store.search([mailbox.id])
    assert sorted(r["subject"] for r in rows) == ["last week", "today"]
    assert await env.events() == []
    state = await env.mail_store.get_folder(mailbox.id, "INBOX")
    assert state["last_uid"] == 3 and state["uidvalidity"] == 1000


async def test_new_mail_after_backfill_wakes_the_agent_once(env):
    env.server.deliver(make_mail(subject="old"))
    mailbox = await env.add_mailbox()
    await env.service.poll(mailbox)
    raw = make_mail(subject="New RFQ", attachments=[("规格书.pdf", b"%PDF-1.4 x", "application/pdf")])
    env.server.deliver(raw)
    result = await env.service.poll(mailbox)
    assert (result.new, result.woke) == (1, 1)
    (event,) = await env.events()
    payload = json.loads(event["payload"])
    assert event["type"] == "mail.received" and event["status"] == "routed"
    assert event["thread_key"].startswith(f"mail:{mailbox.id}:c")
    assert payload["wake_mode"] == "triage" and payload["notify_user_ids"] == ["7"]
    (attachment,) = payload["attachments"]
    assert attachment["filename"] == "规格书.pdf"
    thread = await env.store.get_thread(event["thread_key"])
    assert thread.type == ThreadType.MAIL and thread.owner_user_id == "7"
    saved = next(env.workspaces.iterdir()) / attachment["path"]
    assert saved.read_bytes() == b"%PDF-1.4 x"
    assert f"/{mailbox.id}/" in attachment["path"]
    # Polling again changes nothing: UIDs are remembered.
    again = await env.service.poll(mailbox)
    assert again.fetched == 0 and len(await env.events()) == 1


async def test_uidvalidity_reset_rebuilds_mapping_without_duplicates(env):
    mailbox = await env.add_mailbox()
    await env.service.poll(mailbox)
    env.server.deliver(make_mail(subject="first", message_id="<m1@x>"))
    env.server.deliver(make_mail(subject="second", message_id="<m2@x>"))
    await env.service.poll(mailbox)
    assert len(await env.events()) == 2
    env.server.renumber()  # UIDVALIDITY 1000 -> 1001, UIDs shift by 100
    env.server.deliver(make_mail(subject="during reset", message_id="<m3@x>"))
    result = await env.service.poll(mailbox)
    assert result.duplicates == 2 and result.new == 1
    first = await env.mail_store.find_message(mailbox.id, "m1@x")
    assert first["uidvalidity"] == 1001 and first["uid"] == 101
    events = await env.events()
    # Mail that arrived during the renumbering (after the last sync) still wakes.
    assert [json.loads(e["payload"])["subject"] for e in events] == [
        "first", "second", "during reset"]
    state = await env.mail_store.get_folder(mailbox.id, "INBOX")
    assert state["uidvalidity"] == 1001


async def test_threading_by_headers_then_subject(env):
    mailbox = await env.add_mailbox()
    await env.service.poll(mailbox)
    env.server.deliver(make_mail(subject="304 pipe quote", message_id="<root@client.cn>",
                                 sender="Buyer <buyer@client.cn>"))
    env.server.deliver(make_mail(subject="Re: 304 pipe quote", message_id="<r1@client.cn>",
                                 in_reply_to="<root@client.cn>",
                                 references="<root@client.cn>"))
    # A reply whose client dropped the headers: matched by subject + participant.
    env.server.deliver(make_mail(subject="回复: 304 pipe quote", message_id="<r2@client.cn>",
                                 sender="buyer@client.cn"))
    # Same subject from an unrelated sender: a separate conversation.
    env.server.deliver(make_mail(subject="Re: 304 pipe quote", message_id="<z@other.cn>",
                                 sender="someone@other.cn"))
    # A child arriving before its (never seen) parent still groups by the root id.
    env.server.deliver(make_mail(subject="Re: steel", message_id="<k2@y>",
                                 references="<k0@y> <k1@y>", sender="k@y.cn"))
    env.server.deliver(make_mail(subject="Re: steel", message_id="<k3@y>",
                                 references="<k0@y> <k2@y>", sender="k@y.cn"))
    await env.service.poll(mailbox)
    rows = {r["message_id"]: r["conversation_id"]
            for r in await env.mail_store.search([mailbox.id], limit=50)}
    assert rows["root@client.cn"] == rows["r1@client.cn"] == rows["r2@client.cn"]
    assert rows["z@other.cn"] != rows["root@client.cn"]
    assert rows["k2@y"] == rows["k3@y"]
    keys = {e["thread_key"] for e in await env.events()}
    assert thread_key(mailbox.id, rows["root@client.cn"]) in keys and len(keys) == 3


async def test_outbound_and_off_mode_never_wake(env):
    mailbox = await env.add_mailbox()
    await env.service.poll(mailbox)
    env.server.deliver(make_mail(subject="our own", sender="Sales <SALES@example.cn>"))
    env.server.deliver(make_mail(subject="sent copy", sender="x@y.cn"), folder="Sent")
    mailbox.folders = ["INBOX", "Sent"]
    await env.mail_store.put_mailbox(mailbox)
    await env.service.poll(mailbox)
    assert await env.events() == []
    mailbox.wake_mode = "off"
    await env.mail_store.put_mailbox(mailbox)
    env.server.deliver(make_mail(subject="ingest only"))
    result = await env.service.poll(mailbox)
    assert result.new == 1 and result.woke == 0 and await env.events() == []
    found = await env.mail_store.search([mailbox.id], text="ingest only")
    assert found and found[0]["direction"] == "in"
    directions = {r["subject"]: r["direction"] for r in await env.mail_store.search([mailbox.id])}
    assert directions["our own"] == "out" and directions["sent copy"] == "out"


async def test_wake_rate_limit_and_large_messages(env):
    env.service.max_wakes_per_hour = 2
    env.service.max_message_bytes = 2000
    mailbox = await env.add_mailbox()
    await env.service.poll(mailbox)
    for i in range(3):
        env.server.deliver(make_mail(subject=f"burst {i}"))
    env.server.deliver(make_mail(subject="huge", attachments=[("big.bin", b"x" * 5000,
                                                                "application/octet-stream")]))
    result = await env.service.poll(mailbox)
    assert result.new == 4 and result.woke == 2
    (huge,) = await env.mail_store.search([mailbox.id], subject="huge")
    assert huge["attachments"] == []  # headers only; fetched on demand


async def test_poll_is_bounded_per_cycle(env, monkeypatch):
    from handler.runtime.integrations.mailbox import service as service_module

    monkeypatch.setattr(service_module, "MAX_MESSAGES_PER_POLL", 3)
    for i in range(7):
        env.server.deliver(make_mail(subject=f"m{i}"))
    mailbox = await env.add_mailbox()
    first = await env.service.poll(mailbox)
    assert first.new == 3 and first.folders["INBOX"]["pending"] == 4
    await env.service.poll(mailbox)
    third = await env.service.poll(mailbox)
    assert third.new == 1 and len(await env.mail_store.search([mailbox.id], limit=50)) == 7
    assert await env.events() == []  # all backfill


async def test_poll_marks_nothing_read_and_never_writes_flags(env):
    env.server.deliver(make_mail(subject="a"))
    mailbox = await env.add_mailbox()
    await env.service.poll(mailbox)
    assert env.server.folders["INBOX"].messages[1][2] == ""  # flags untouched


def _reader_fails_on(monkeypatch, marker: bytes, *, headers_too: bool):
    """Make the reader fail (as when it goes over its memory limit) for one message."""
    from handler.runtime import documents
    from handler.runtime.integrations.mailbox import service as service_module

    real = documents.capped_parse

    async def capped_parse(source, function, data, *args, **kwargs):
        if marker in data and (headers_too or not kwargs.get("headers_only")):
            raise documents.ReaderFailed(
                "x.eml is too large to read: the reader used more than 220 MB of memory "
                "and was stopped", "memory")
        return await real(source, function, data, *args, **kwargs)

    monkeypatch.setattr(service_module.documents, "capped_parse", capped_parse)


async def _poll_three_with_bad_middle(env, monkeypatch, *, headers_too: bool):
    from handler.runtime.integrations.mailbox.poller import MailboxPoller

    _reader_fails_on(monkeypatch, b"POISON-PART", headers_too=headers_too)
    mailbox = await env.add_mailbox()
    await env.service.poll(mailbox)  # empty folder: everything after this is live mail
    env.server.deliver(make_mail(subject="first"))
    bad = env.server.deliver(make_mail(subject="huge scan", body="POISON-PART", attachments=[
        ("scan.pdf", b"%PDF-1.4 " * 200, "application/pdf")]))
    third = env.server.deliver(make_mail(subject="third"))
    await MailboxPoller(env.service, env.mail_store).poll_due(mailbox.id)
    state = await env.mail_store.get_folder(mailbox.id, "INBOX")
    stored = await env.mail_store.get_mailbox(mailbox.id)
    assert state["last_uid"] == third and bad < third
    assert stored.status == "active" and stored.last_error is None
    assert stored.last_sync_at is not None
    return mailbox


async def test_unreadable_message_is_stored_headers_only_and_sync_continues(env, monkeypatch):
    mailbox = await _poll_three_with_bad_middle(env, monkeypatch, headers_too=False)
    subjects = {r["subject"] for r in await env.mail_store.search([mailbox.id])}
    assert subjects == {"first", "huge scan", "third"}
    (huge,) = await env.mail_store.search([mailbox.id], subject="huge scan")
    row = await env.mail_store.get_message(huge["id"])
    assert row["attachments"] == [] and row["size"] > 1000
    assert row["body_text"].startswith("[Message too large to read (")
    assert row["from_addr"] and row["date"]
    payloads = [json.loads(e["payload"]) for e in await env.events()]
    flagged = next(p for p in payloads if p["subject"] == "huge scan")
    assert flagged["unreadable"] and flagged["headers_only"]


async def test_message_unreadable_even_headers_only_is_skipped(env, monkeypatch):
    mailbox = await _poll_three_with_bad_middle(env, monkeypatch, headers_too=True)
    subjects = {r["subject"] for r in await env.mail_store.search([mailbox.id])}
    assert subjects == {"first", "third"}


async def test_sent_sync_observes_each_outgoing_message_once_without_loops(env):
    """Incoming mail, a reply sent from another client, a locally sent copy and a
    restart: one live observation per message and nothing sent back."""
    from handler.runtime.integrations.mailbox.api import directions
    from handler.runtime.integrations.mailbox.events import render_mail_event
    from handler.runtime.integrations.mailbox.service import MailboxService

    env.server.deliver(make_mail(subject="old reply", sender="sales@example.cn",
                                 to="buyer@client.cn", message_id="<hist@example.cn>"),
                       folder="Sent")
    mailbox = await env.add_mailbox(sync_sent=True)
    first = await env.service.poll(mailbox)
    assert first.new == 1 and first.observed == 0 and await env.events() == []
    history = await env.mail_store.find_message(mailbox.id, "hist@example.cn")
    assert (history["direction"], history["origin"]) == ("out", "backfill")

    # 1. An incoming message wakes the agent (its thread now exists).
    env.server.deliver(make_mail(subject="304 pipe quote", message_id="<q1@client.cn>"))
    assert (await env.service.poll(mailbox)).woke == 1

    # 2. An employee replies from their own mail client: one `mail.sent` observation.
    env.server.deliver(make_mail(subject="Re: 304 pipe quote", sender="Sales <sales@example.cn>",
                                 to="buyer@client.cn", message_id="<r1@example.cn>",
                                 in_reply_to="<q1@client.cn>", references="<q1@client.cn>"),
                       folder="Sent")
    result = await env.service.poll(mailbox)
    assert (result.new, result.woke, result.observed) == (1, 0, 1)

    # 3. Handler sends; its copy appended to Sent is a duplicate, not an observation.
    message = env.service.build(mailbox, to="buyer@client.cn", subject="Re: 304 pipe quote",
                                body="Price attached.", in_reply_to="<q1@client.cn>")
    sent = await env.service.send(mailbox, message, ["buyer@client.cn"])
    assert sent["sent_copy"] == "saved to Sent"
    local = await env.service.poll(mailbox)
    assert (local.new, local.observed, local.duplicates) == (0, 0, 1)

    # 4. Restart: a fresh service over the same stores re-reads nothing.
    restarted = MailboxService(store=env.store, mail_store=env.mail_store,
                               secrets=env.secrets, transport=env.transport,
                               workspace_sync=env.service.workspace_sync)
    again = await restarted.poll(await env.mail_store.get_mailbox(mailbox.id))
    assert again.fetched == 0

    events = await env.events()
    assert [e["type"] for e in events] == ["mail.received", "mail.sent"]
    received, observed = (json.loads(e["payload"]) for e in events)
    assert events[0]["thread_key"] == events[1]["thread_key"]
    assert events[1]["status"] == "routed"
    assert (received["direction"], received["origin"]) == ("in", "live")
    assert (observed["direction"], observed["origin"]) == ("out", "live")
    assert observed["notify_user_ids"] == []
    text = render_mail_event(observed)
    assert text.startswith('<event type="mail.sent"') and "Do not reply" in text
    assert "Notify:" not in text
    assert len(env.server.sent) == 1  # only Handler's own send went out
    rows = {r["message_id"]: r for r in await env.mail_store.search([mailbox.id], limit=50)}
    assert rows["r1@example.cn"]["direction"] == "out"
    assert rows[sent["message_id"]]["origin"] == "handler"

    fresh = await env.mail_store.get_mailbox(mailbox.id)
    states = {f["folder"]: f for f in await env.mail_store.list_folders(mailbox.id)}
    health = directions(fresh, states)
    assert health["in"]["health"] == "ok" and health["in"]["last_success_at"]
    assert health["out"]["folder"] == "Sent" and health["out"]["health"] == "ok"
    assert health["out"]["enabled"] and health["out"]["last_success_at"]


async def test_sent_observation_without_thread_is_stored_unrouted(env):
    mailbox = await env.add_mailbox(sync_sent=True)
    await env.service.poll(mailbox)
    env.server.deliver(make_mail(subject="New offer", sender="sales@example.cn",
                                 to="lead@other.cn"), folder="Sent")
    assert (await env.service.poll(mailbox)).observed == 1
    (event,) = await env.events()
    assert event["type"] == "mail.sent" and event["status"] == "ignored"
    assert await env.store.get_thread(event["thread_key"]) is None


async def test_chosen_sent_folder_failure_keeps_inbox_syncing(env):
    from handler.runtime.integrations.mailbox.api import directions

    mailbox = await env.add_mailbox(sync_sent=True, sent_folder="Gone",
                                    sent_folder_selected=True)
    env.server.deliver(make_mail(subject="still arrives"))
    result = await env.service.poll(mailbox)
    assert "error" in result.folders["Gone"]
    assert await env.mail_store.search([mailbox.id], subject="still arrives")
    states = {f["folder"]: f for f in await env.mail_store.list_folders(mailbox.id)}
    health = directions(mailbox, states)
    assert health["out"]["health"] == "error" and health["in"]["health"] == "ok"
