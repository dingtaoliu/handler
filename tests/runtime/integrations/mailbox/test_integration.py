"""The `mailbox` integration on a multi-instance host: wiring, API, isolation."""
import asyncio
import json
from datetime import datetime, timezone

import pytest

from handler.runtime.integrations import default_registry
from handler.runtime.integrations.mailbox import MailboxIntegration
from handler.runtime.integrations.mailbox import transport as transport_module

from ...test_multi_instance import config
from ..test_crontal_integration import CRONTAL_ENV, instance_app, serving, snapshot
from .fake_mail import FakeMailServer, FakeTransport, make_mail

PASSWORD = "auth-code-Zq81"
MAILBOX = {"label": "Sales", "email": "sales@example.cn", "password": PASSWORD,
           "imap_host": "imap.example.cn", "imap_port": 993, "imap_security": "tls",
           "smtp_host": "smtp.example.cn", "smtp_port": 465, "smtp_security": "tls"}


@pytest.fixture
def fake(monkeypatch):
    server = FakeMailServer(username="sales@example.cn", password=PASSWORD)
    monkeypatch.setattr(transport_module, "StdlibTransport", lambda: FakeTransport(server))
    return server


def headers(name):
    return {"Authorization": f"Bearer {name}-admin"}


def integration(app) -> MailboxIntegration:
    return next(i for i in app.state.integrations.integrations if i.name == "mailbox")


def test_mailbox_is_registered():
    assert "mailbox" in default_registry.names()


async def test_enabling_on_bss_adds_mailboxes_and_keeps_everything_else(tmp_path, monkeypatch,
                                                                         fake):
    base = {**config(tmp_path), **CRONTAL_ENV}
    async with serving(base, monkeypatch) as (_, host, calls):
        legacy = {n: snapshot(instance_app(host, n), calls) for n in ("main", "bss")}
    env = {**base, "HANDLER_I_BSS__INTEGRATIONS": "crontal,mailbox"}
    async with serving(env, monkeypatch) as (_, host, calls):
        snaps = {n: snapshot(instance_app(host, n), calls) for n in ("main", "bss")}
    assert snaps["main"] == legacy["main"]  # HANDLER_INTEGRATIONS unset there
    bss, old = snaps["bss"], legacy["bss"]
    assert old["routes"] <= bss["routes"] and old["sinks"] == bss["sinks"]
    assert old["connector"] == bss["connector"] and old["tools"] <= bss["tools"]
    assert bss["tools"] - old["tools"] == {
        "mail_list_mailboxes", "mail_search", "mail_read", "mail_read_thread",
        "mail_get_attachment", "mail_draft_reply", "mail_send", "mail_remember",
        "mail_list_drafts", "mail_read_draft", "mail_update_draft",
        "mail_list_server_drafts", "mail_read_server_draft"}
    # The host app's mailbox routes are served to bss only (route group).
    assert bss["routes"] - old["routes"] == {"integration:mailbox"}


async def test_conversations_scope_messages_and_attachments_to_mailbox(tmp_path, monkeypatch, fake):
    env = {**config(tmp_path), "HANDLER_INTEGRATIONS": "mailbox"}
    async with serving(env, monkeypatch) as (client, host, _):
        admin = headers("main")
        for user_id in ("owner", "other"):
            user = await client.post("/api/users", headers=admin, json={
                "id": user_id, "display_name": user_id, "role": "member",
            })
            assert user.status_code == 201, user.text
        owner = {**admin, "X-Handler-User": "owner"}
        other = {**admin, "X-Handler-User": "other"}
        created = await client.post("/api/mailboxes", headers=admin, json={
            **MAILBOX, "owner_user_id": "owner", "wake_mode": "off",
        })
        mailbox_id = created.json()["id"]
        integration_ = integration(instance_app(host, "main"))
        mailbox = await integration_.mail_store.get_mailbox(mailbox_id)
        await integration_.poller.wait_idle()
        root = "<root@example.com>"
        raw = make_mail(message_id=root, date=datetime(2026, 11, 19, tzinfo=timezone.utc),
                        attachments=[("quote.txt", b"attachment content", "text/plain")])
        fake.deliver(raw)
        reply = make_mail(subject="Re: Quote request", in_reply_to=root, references=root,
                          sender=MAILBOX["email"], to="buyer@client.cn",
                          body="Quote attached.\n\nFrom: Buyer\nSent: Thursday\nTo: Sales\n"
                               "Subject: Quote request\n\nPlease quote.",
                          date=datetime(2026, 11, 20, tzinfo=timezone.utc))
        fake.deliver(reply, folder="Sent")
        await integration_.service.poll(mailbox)

        listing = await client.get("/api/mailboxes/conversations", headers=owner)
        assert listing.status_code == 200, listing.text
        assert listing.headers["cache-control"] == "no-store"
        threads = listing.json()["threads"]
        assert len(threads) == 1 and threads[0]["message_count"] == 2
        assert threads[0]["snippet"].strip() == "Quote attached."
        assert [m["id"] for m in listing.json()["mailboxes"]] == [mailbox_id]
        assert (await client.get("/api/mailboxes/conversations", headers=other)).json()["threads"] == []
        for query in ("QUOTE REQUEST", "buyer@client.cn", "Buyer"):
            match = await client.get("/api/mailboxes/conversations", headers=owner, params={"q": query})
            assert match.json()["threads"] == threads
        for query in ("%", "_", "nonexistent"):
            empty = await client.get("/api/mailboxes/conversations", headers=owner, params={"q": query})
            assert empty.json()["threads"] == []

        path = f"/api/mailboxes/{mailbox_id}/conversations/{threads[0]['id']}"
        assert (await client.get(path, headers=other)).status_code == 404
        detail = await client.get(path, headers=owner)
        messages = detail.json()["messages"]
        assert [message["direction"] for message in messages] == ["in", "out"]
        assert messages[1]["body_text"] == "Quote attached."
        assert messages[1]["quoted_text"].endswith("Please quote.")
        assert messages[0]["attachments"] == [
            {"index": 0, "filename": "quote.txt", "size": len(b"attachment content")}
        ]
        attachment = f"/api/mailboxes/{mailbox_id}/messages/{messages[0]['id']}/attachments/0"
        assert (await client.get(attachment, headers=other)).status_code == 404
        download = await client.get(attachment, headers=owner)
        assert download.status_code == 200, download.text
        assert download.content == b"attachment content"
        assert download.headers["content-type"] == "application/octet-stream"

        second = await client.post("/api/mailboxes", headers=admin, json={
            **MAILBOX, "owner_user_id": "other", "wake_mode": "off", "enabled": False,
        })
        other_mailbox = await integration_.mail_store.get_mailbox(second.json()["id"])
        other_mailbox.enabled = True
        await integration_.mail_store.put_mailbox(other_mailbox)
        await integration_.service.ingest(
            other_mailbox, raw, folder="INBOX", uidvalidity=None, uid=None, wake=False)
        followup = make_mail(
            subject="Delivery question", body="Can you deliver Tuesday?",
            in_reply_to=root, references=root, date=datetime(2026, 11, 21, tzinfo=timezone.utc))
        await integration_.service.ingest(
            other_mailbox, followup, folder="INBOX", uidvalidity=None, uid=None, wake=False)
        listing = await client.get("/api/mailboxes/conversations", headers=admin,
                                   params={"q": "delivery question"})
        threads = listing.json()["threads"]
        assert len(threads) == 1 and threads[0]["message_count"] == 3
        assert threads[0]["snippet"] == "Can you deliver Tuesday?"
        merged = (await client.get(path, headers=admin)).json()["messages"]
        assert len(merged) == 3 and merged[-1]["mailbox_id"] == other_mailbox.id
        attached = next(message for message in merged if message["attachments"])
        merged_attachment = (f"/api/mailboxes/{attached['mailbox_id']}"
                             f"/messages/{attached['id']}/attachments/0")
        assert (await client.get(merged_attachment, headers=admin)).content == b"attachment content"
        assert len((await client.get(path, headers=owner)).json()["messages"]) == 2
        assert (await client.get(path, headers=other)).status_code == 404

        archive = f"/api/mailboxes/{mailbox_id}/archive"
        assert (await client.get(archive, headers=other)).status_code == 404
        assert (await client.get(archive, headers=admin)).status_code == 404
        filtered = await client.get("/api/mailboxes/conversations", headers=owner,
                                    params={"exclude": mailbox_id})
        assert filtered.json()["mailboxes"] == [] and filtered.json()["threads"] == []
        mailbox.enabled = False
        await integration_.mail_store.put_mailbox(mailbox)
        exported = await client.get(archive, headers=owner)
        assert exported.status_code == 200 and PASSWORD not in exported.text
        assert exported.json()["mailbox"]["enabled"] is False
        assert len(exported.json()["messages"]) == 2
        assert exported.json()["inbox"]["last_uid"] >= 1
        export_attachment = f"{archive}/messages/{messages[0]['id']}/attachments/0"
        assert (await client.get(export_attachment, headers=other)).status_code == 404
        assert (await client.get(export_attachment, headers=owner)).content == b"attachment content"


async def test_api_never_returns_secrets_and_instances_are_isolated(tmp_path, monkeypatch,
                                                                    fake):
    env = {**config(tmp_path), "HANDLER_INTEGRATIONS": "mailbox",
           "HANDLER_I_BSS__INTEGRATIONS": "mailbox"}
    async with serving(env, monkeypatch) as (client, host, _):
        bad = await client.post("/i/bss/api/mailboxes", headers=headers("bss"),
                                json={**MAILBOX, "imap_port": 0})
        assert bad.status_code == 422 and PASSWORD not in bad.text
        created = await client.post("/i/bss/api/mailboxes", headers=headers("bss"),
                                    json={**MAILBOX, "wake_mode": "off"})
        assert created.status_code == 201, created.text
        body = created.json()
        assert PASSWORD not in created.text and "secret_ref" not in body
        assert body["has_password"] is True and body["wake_mode"] == "off"
        mailbox_id = body["id"]

        tested = await client.post(f"/i/bss/api/mailboxes/{mailbox_id}/test",
                                   headers=headers("bss"))
        assert tested.json()["ok"] is True, tested.text
        assert tested.json()["imap"]["drafts_folder"] == "草稿箱"
        wrong = await client.post("/i/bss/api/mailboxes/test", headers=headers("bss"),
                                  json={**MAILBOX, "password": "not-it-777"})
        assert wrong.json()["ok"] is False and "not-it-777" not in wrong.text
        assert "authorization code" in wrong.json()["imap"]["error"] or \
            "login failed" in wrong.json()["imap"]["error"]

        bss_app, main_app = instance_app(host, "bss"), instance_app(host, "main")
        stored = await integration(bss_app).mail_store.list_mailboxes()
        secret = await integration(bss_app).service.store.get_secret(stored[0].secret_ref)
        assert secret and PASSWORD not in secret  # ciphertext at rest

        # Main has its own (empty) mailbox list and cannot reach bss's mailbox.
        listing = await client.get("/api/mailboxes", headers=headers("main"))
        assert listing.json()["mailboxes"] == []
        assert (await client.get(f"/api/mailboxes/{mailbox_id}",
                                 headers=headers("main"))).status_code == 404
        # And bss's admin key is not valid on main.
        assert (await client.get("/api/mailboxes", headers=headers("bss"))).status_code == 401

        # Ingest on bss: switch to triage, deliver, poll.
        poller = integration(bss_app).poller
        patched = await client.patch(f"/i/bss/api/mailboxes/{mailbox_id}",
                                     headers=headers("bss"), json={"wake_mode": "triage"})
        assert patched.json()["wake_mode"] == "triage" and PASSWORD not in patched.text
        await asyncio.sleep(0.1)
        await poller.wait_idle()  # a poll that read the mailbox as "off" has finished
        fake.deliver(make_mail(subject="New order"))
        # Saving the mailbox makes its poll due now (the host timer's row).
        await client.patch(f"/i/bss/api/mailboxes/{mailbox_id}", headers=headers("bss"),
                           json={"wake_mode": "triage"})
        bss_store = integration(bss_app).service.store
        for _ in range(250):  # the host timer's poll
            await asyncio.sleep(0.02)
            await poller.wait_idle()
            thread_rows = await bss_store._call(lambda db: [dict(r) for r in db.execute(
                "SELECT key, type FROM threads")])
            if thread_rows:
                break
        main_store = integration(main_app).service.store
        main_rows = await main_store._call(lambda db: [dict(r) for r in db.execute(
            "SELECT key FROM threads")])
        assert [r["type"] for r in thread_rows] == ["mail"]
        assert thread_rows[0]["key"].startswith(f"mail:{mailbox_id}:")
        assert main_rows == []

        detail = await client.get(f"/i/bss/api/mailboxes/{mailbox_id}", headers=headers("bss"))
        assert detail.json()["sync"][0]["folder"] == "INBOX"
        assert detail.json()["status"] == "active" and detail.json()["last_sync_at"]
        assert detail.json()["directions"]["out"]["enabled"] is False  # opt-in

        # Sent sync: list the server's folders, choose one, opt in.
        folders = await client.get(f"/i/bss/api/mailboxes/{mailbox_id}/folders",
                                   headers=headers("bss"))
        assert folders.json()["detected_sent_folder"] == "Sent", folders.text
        assert {"name": "Sent", "flags": ["\\Sent"], "sent": True, "drafts": False} in \
            folders.json()["folders"]
        chosen = await client.patch(f"/i/bss/api/mailboxes/{mailbox_id}", headers=headers("bss"),
                                    json={"sync_sent": True, "sent_folder": "Sent"})
        assert chosen.json()["sync_sent"] is True and chosen.json()["sent_folder_selected"]
        out = (await client.get(f"/i/bss/api/mailboxes/{mailbox_id}",
                                headers=headers("bss"))).json()["directions"]["out"]
        assert out["enabled"] and out["folder"] == "Sent" and out["selected"]
        cleared = await client.patch(f"/i/bss/api/mailboxes/{mailbox_id}",
                                     headers=headers("bss"), json={"sent_folder": ""})
        assert cleared.json()["sent_folder_selected"] is False

        deleted = await client.delete(f"/i/bss/api/mailboxes/{mailbox_id}",
                                      headers=headers("bss"))
        assert deleted.json() == {"deleted": True}
        assert await bss_store.get_secret(stored[0].secret_ref) is None
        manifest = await client.get("/i/bss/api/ui/manifest", headers=headers("bss"))
        assert any(e["id"] == "mailboxes" for e in manifest.json()["entries"])


# ---- shared automation policies (issue #19, docs/rebuild/event-rules.md) ----

async def test_live_and_scheduled_inputs_run_one_shared_skill(env, tmp_path):
    """mail.received, mail.sent and automation.fired reach the same catalog skill
    through one dispatch path: one run per claim, trust kept on retry, no reply
    from sent mail, no legacy run beside a rule, legacy kept as the fallback."""
    import httpx
    from fastapi import FastAPI

    from handler.runtime.auth import Authenticator
    from handler.runtime.bus import RunEventBus
    from handler.runtime.context import RunContext
    from handler.runtime.gateway.base import ToolSpec
    from handler.runtime.gateway.policy import GrantPolicy
    from handler.runtime.harness.base import HarnessError, RunEvent, RunEventKind
    from handler.runtime.memory import MemoryTools
    from handler.runtime.observability.pricing import PriceTable
    from handler.runtime.run import OBSERVATION_TEXT, RunConfig, RunExecutor
    from handler.runtime.settings import SettingsService
    from handler.runtime.skills import SkillCatalog, SkillManifest
    from handler.runtime.store.sqlite_users import User
    from handler.runtime.types import (
        Decision,
        Event,
        Lane,
        Risk,
        RunStatus,
        Schedule,
        StepKind,
        ThreadSpec,
        ThreadType,
    )
    from handler.runtime.web.event_rules import event_rules_router

    store, owner = env.store, "7"
    await store.create_user(User(owner, "Owner"))
    settings = SettingsService(store)
    settings.skill_catalog = SkillCatalog([("sample", SkillManifest(
        name="mail-policy", version="1.0", thread_types=("mail", "automation"),
        instructions="Classify the input and record what it changes."))])
    primary = await env.add_mailbox(wake_mode="triage", sync_sent=True, sent_folder="Sent")
    copy = await env.add_mailbox(label="Copy", email="sales2@example.cn",
                                 username="sales2@example.cn", wake_mode="triage")
    daily = Schedule(name="Daily mail review", prompt="Legacy prompt", spec="every 1h",
                     created_by=owner, next_run_at=datetime(2027, 1, 1, tzinfo=timezone.utc))
    legacy = Schedule(name="Legacy report", prompt="Legacy only", spec="every 1h",
                      created_by=owner, next_run_at=datetime(2027, 1, 1, tzinfo=timezone.utc))
    broken = Schedule(name="Retired skill", prompt="Legacy", spec="every 1h",
                      created_by=owner, next_run_at=datetime(2027, 1, 1, tzinfo=timezone.utc))
    for schedule in (daily, legacy, broken):
        await store.create_schedule(schedule)

    api = FastAPI()
    api.include_router(event_rules_router(store, Authenticator(store, admin_key="k")))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://t",
                                 headers={"Authorization": "Bearer k",
                                          "X-Handler-User": owner}) as client:
        skill = {"type": "skill", "skill": "mail-policy"}
        for kind, scope in (("mail.received", None), ("mail.sent", None)):
            made = await client.post("/api/event-rules", json={
                "source": "mailbox", "kind": kind, "enabled": True, "action": skill,
                "scope": scope})
            assert made.status_code == 201, made.text
        made = await client.post("/api/event-rules", json={
            "source": "scheduler", "kind": "automation.fired", "enabled": True,
            "action": skill, "scope": {"schedule_id": daily.id}})
        assert made.json()["scope"] == {"schedule_id": daily.id}
        assert made.json()["action"] == {**skill, "prompt": ""}
        assert (await client.post("/api/event-rules", json={
            "source": "scheduler", "kind": "automation.fired", "enabled": True,
            "action": {"type": "skill", "skill": "retired-skill"},
            "scope": {"schedule_id": broken.id}})).status_code == 201
        bad = await client.post("/api/event-rules", json={
            "source": "mailbox", "kind": "mail.sent", "enabled": True, "action": skill,
            "scope": {"schedule_id": daily.id}})
        assert bad.status_code == 422
        # Cutover for mail: the managed switch replaces the legacy mail thread.
        assert (await client.put("/api/event-rules/managed-email/mailbox",
                                 json={"enabled": True})).is_success

    # Live inputs: one inbound message delivered to two connected accounts, and
    # one message a person sent from their own client.
    inbound = make_mail(subject="RFQ 304 pipe", message_id="<rfq-1@client.cn>")
    assert await env.service.ingest(primary, inbound, folder="INBOX", uidvalidity=1, uid=1,
                                    wake=True) == "woke"
    assert await env.service.ingest(copy, inbound, folder="INBOX", uidvalidity=1, uid=1,
                                    wake=True) == "copy"
    sent = make_mail(subject="Re: RFQ 304 pipe", sender="sales@example.cn",
                     to="buyer@client.cn", in_reply_to="<rfq-1@client.cn>",
                     message_id="<reply-1@example.cn>", body="Quote attached.")
    assert await env.service.ingest(primary, sent, folder="Sent", uidvalidity=1, uid=2,
                                    wake=True) == "observed"
    # Scheduled inputs, through the schedule's own atomic fire.
    for schedule in (daily, legacy, broken):
        event = Event(type="automation.fired", source="scheduler",
                      payload={"schedule_id": schedule.id, "name": schedule.name,
                               "prompt": schedule.prompt, "notify": []},
                      idempotency_key=f"automation:{schedule.id}:1", thread_key=
                      f"automation:{schedule.id}", user_id=owner)
        spec = ThreadSpec(f"automation:{schedule.id}", ThreadType.AUTOMATION, Lane.BACKGROUND,
                          owner_user_id=owner, harness="fake")
        assert await store.fire_schedule(schedule, schedule.next_run_at, None, event, spec)

    class Fake:
        name = "fake"

        def __init__(self):
            self.requests, self.failed = [], set()

        async def run(self, req):
            self.requests.append(req)
            if req.thread_key.startswith("mail:") and req.thread_key not in self.failed:
                self.failed.add(req.thread_key)
                raise HarnessError("provider hiccup", retryable=True)
            yield RunEvent(RunEventKind.FINAL, {"text": "noted"})

        async def interrupt(self, run_id):
            pass

    harness = Fake()
    executor = RunExecutor(store, {"fake": harness, "codex": harness}, RunEventBus(),
                           RunConfig(data_dir=tmp_path / "data", heartbeat_seconds=0.01,
                                     max_attempts=3, retry_backoff_seconds=(0.0,)),
                           PriceTable([]), settings=settings,
                           memory_tools=MemoryTools(store, settings))
    for _ in range(3):  # the failed first attempt is claimed again
        for lease in await store.claim("worker", Lane.BACKGROUND, 10, 60):
            await executor.execute(lease)

    threads = await store._call(lambda db: [dict(r) for r in db.execute(
        "SELECT key FROM threads ORDER BY key")])
    keys = [row["key"] for row in threads]
    mail_keys = [k for k in keys if k.startswith("mail:")]
    # No legacy mail thread (managed), one action per claim, one observation.
    assert len(mail_keys) == 2, keys
    action = next(k for k in mail_keys if ":action_" in k)
    observe = next(k for k in mail_keys if ":observe_" in k)
    assert all(k.startswith(f"mail:{owner}:") for k in mail_keys)
    # The daily schedule's rule replaced its legacy run; the other stays legacy.
    assert f"automation:{daily.id}" not in keys and f"automation:{legacy.id}" in keys
    scheduled = [k for k in keys if k.startswith(f"automation:{owner}:action_")]
    assert len(scheduled) == 2  # daily and broken

    events = {row["thread_key"]: json.loads(row["payload"])
              for row in await env.events() if row["source"] == "automation"}
    daily_key = next(k for k in scheduled if events[k]["_action"]["schedule_id"] == daily.id)
    broken_key = next(k for k in scheduled if k != daily_key)
    by_key: dict = {}
    for req in harness.requests:
        by_key.setdefault(req.thread_key, []).append(req)
    assert len(by_key[action]) == 2  # failed once, retried once
    assert len(by_key[observe]) == 2
    assert len(by_key[daily_key]) == 1
    skill_text = "# Skill: mail-policy (v1.0)"
    for key in (action, observe, daily_key):
        assert all(skill_text in req.instructions for req in by_key[key])
        assert by_key[key][-1].prompt.startswith("Apply the skill mail-policy")
    assert skill_text not in by_key[f"automation:{legacy.id}"][0].instructions
    assert OBSERVATION_TEXT in by_key[observe][0].prompt
    assert OBSERVATION_TEXT not in by_key[action][0].prompt

    # Dispatch records: original trust, direction and account scope.
    assert events[action]["_action"].items() >= {
        "trust": "external", "direction": "in", "skill": "mail-policy", "owner": owner,
        "mailbox_id": primary.id, "kind": "mail.received"}.items()
    assert events[observe]["_action"]["direction"] == "out"
    assert events[daily_key]["_action"]["trust"] == "internal"
    # One event per logical message: the second account's copy added nothing.
    mail_events = [row for row in await env.events() if row["type"] == "mail.received"]
    assert len(mail_events) == 2  # the original (unrouted) and its one action

    # Retry kept external trust: the same untrusted thread, so outward calls ask.
    runs = sorted(await store.list_runs(action), key=lambda r: r.started_at)
    assert [r.status for r in runs] == [RunStatus.FAILED, RunStatus.COMPLETED]
    steps = [s for s in await store.list_steps(runs[-1].id) if s.kind == StepKind.SKILLS]
    assert steps[0].data["skills"][0].items() >= {"name": "mail-policy",
                                                  "source": "rule"}.items()
    policy = GrantPolicy({"actions": {"mail.send": "allow", "notify.send": "allow"}})

    async def noop(ctx, args):
        return None
    send = ToolSpec("mail_send", "mail.send", Risk.WRITE_EXTERNAL, "", {}, noop)
    notify = ToolSpec("notify", "notify.send", Risk.WRITE_INTERNAL, "", {}, noop)
    retried = RunContext(run_id=runs[-1].id, thread_key=action, user_id=owner)
    assert policy.decide(retried, send, {})[0] == Decision.ASK
    # Sent mail never leads to a reply, a send or a notification.
    watched = RunContext(run_id="r", thread_key=observe, user_id=owner)
    assert policy.decide(watched, send, {})[0] == Decision.DENY
    assert policy.decide(watched, notify, {})[0] == Decision.DENY

    # A rule whose skill the catalog no longer has fails explicitly, once.
    (failed,) = await store.list_runs(broken_key)
    assert failed.status == RunStatus.FAILED and "retired-skill" in failed.error
    assert len(by_key.get(broken_key, [])) == 0


async def test_bounded_replay(tmp_path, monkeypatch, fake):
    from handler.runtime.integrations.mailbox import replay

    env = {**config(tmp_path), "HANDLER_INTEGRATIONS": "mailbox",
           "HANDLER_I_BSS__INTEGRATIONS": "mailbox"}
    async with serving(env, monkeypatch) as (client, host, _):
        admin = headers("main")
        created = await client.post("/api/mailboxes", headers=admin, json=MAILBOX)
        account = created.json()["id"]
        integration_ = integration(instance_app(host, "main"))
        await integration_.poller.wait_idle()
        mail = integration_.mail_store
        mailbox = await mail.get_mailbox(account)
        for day in (1, 2, 3):
            raw = make_mail(message_id=f"<day{day}@example.com>",
                            date=datetime(2026, 11, day, tzinfo=timezone.utc))
            await integration_.service.ingest(mailbox, raw, folder="INBOX", uidvalidity=1,
                                              uid=day, wake=False)
        await mail._execute("DELETE FROM mail_refs WHERE account_id=?", (account,))
        root = f"/api/mailboxes/{account}/replays"
        bounds = {"since": "2026-11-01", "until": "2026-11-03"}
        assert (await client.post(root, headers=headers("invalid"), json=bounds)).status_code == 401

        async def start(mode):
            response = await client.post(root, headers=admin, json=dict(bounds, mode=mode))
            assert response.status_code == 201, response.text
            assert response.json()["total"] == 2
            return root + "/" + response.json()["id"]

        preview = await start("preview")
        assert (await client.get("/i/bss" + preview, headers=headers("bss"))).status_code == 404
        page = await client.post(preview + "/resume?limit=1", headers=admin)
        assert page.json()["results"][0]["outcome"] == "would_restore"
        assert not await mail.conversation_for_refs(account, ["day1@example.com"])
        await client.post(preview + "/cancel", headers=admin)
        stopped = (await client.post(preview + "/resume", headers=admin)).json()
        assert stopped["status"] == "cancelled" and stopped["cursor"] == 1

        job = await start("apply")
        dispatch = replay._dispatch

        async def disconnect(*args):
            await dispatch(*args)
            raise ConnectionError("lost response")

        with monkeypatch.context() as patch:
            patch.setattr(replay, "_dispatch", disconnect)
            with pytest.raises(ConnectionError):
                await client.post(job + "/resume", headers=admin)
        first = (await client.get(job, headers=admin)).json()
        assert first["cursor"] == 1 and first["results"][0]["outcome"] == "verified"
        assert await mail.conversation_for_refs(account, ["day1@example.com"])
        settings = integration_.service.settings
        get = settings.get

        async def deny_write(section):
            if section == "grants":
                return {"actions": {"mail.reconcile": "deny"}}, 2
            return await get(section)

        with monkeypatch.context() as patch:
            patch.setattr(settings, "get", deny_write)
            assert (await client.post(job + "/resume", headers=admin)).status_code == 403
        assert not await mail.conversation_for_refs(account, ["day2@example.com"])
        live = make_mail(message_id="<new@example.com>",
                         date=datetime(2026, 11, 2, tzinfo=timezone.utc))
        response, _, _ = await asyncio.gather(
            client.post(job + "/resume", headers=admin),
            client.post(job + "/resume", headers=admin),
            integration_.service.ingest(mailbox, live, folder="INBOX", uidvalidity=1,
                                        uid=4, wake=True))
        done = response.json()
        assert done["status"] == "completed" and done["cursor"] == 2
        assert [r["outcome"] for r in done["results"]] == ["verified", "verified"]
        assert await mail.conversation_for_refs(account, ["day2@example.com"])
        assert not await mail.conversation_for_refs(account, ["day3@example.com"])
        assert not fake.sent and not await mail.list_drafts()
