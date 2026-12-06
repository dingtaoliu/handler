"""The shared Crontal Telegram bot on the registry host (real Postgres, fake Bot API):
linking, routing between tenants and users, plan gating, disconnecting, the
webhook's secret and keeping the token out of everything."""
import logging
from urllib.parse import parse_qs, urlsplit

import psycopg
import pytest
from psycopg.rows import dict_row

from handler.runtime import server
from handler.runtime.integrations.telegram import api as api_module
from handler.runtime.integrations.telegram import shared as shared_module
from handler.runtime.integrations.telegram.shared import (
    BAD_CODE_TEXT,
    DISCONNECTED_TEXT,
    NOT_LINKED_TEXT,
    PLAN_TEXT,
    SECRET_ENV,
    TOKEN_ENV,
    UNLINKED_TEXT,
)
from handler.runtime.sinks import NOTIFICATION_CREATED, DomainEvent

from ..integrations.telegram.fake_telegram import TOKEN, FakeTelegram
from .test_tenant_registry import (  # noqa: F401  (fixtures)
    PLATFORM,
    base_env,
    context,
    create,
    execute,
    fake_harness,
    serve,
    spy,
    until,
)

SECRET = "test-webhook-secret_0123456789"
HOOK = {"X-Telegram-Bot-Api-Secret-Token": SECRET}
PAID = {"plan": "paid"}
FREE = {"plan": "free"}


@pytest.fixture
def fake(monkeypatch):
    telegram = FakeTelegram()
    monkeypatch.setattr(api_module, "TRANSPORT", telegram.transport())
    return telegram


@pytest.fixture
def env(base_env):  # noqa: F811
    return {**base_env, TOKEN_ENV: TOKEN, SECRET_ENV: SECRET}


def as_user(merchant: int, user: str) -> dict[str, str]:
    return {"Authorization": f"Bearer admin-{merchant}", "X-Handler-User": user}


async def tenant(client, merchant: int, users: list[str], **body):
    await create(client, merchant, **(body or PAID))
    for user in users:
        response = await client.post(f"/i/m{merchant}/api/users", headers={
            "Authorization": f"Bearer admin-{merchant}"},
            json={"id": user, "display_name": user.capitalize(), "role": "member"})
        assert response.status_code == 201, response.text


async def hook(client, update, headers=HOOK):
    return await client.post("/telegram/webhook", json=update, headers=headers)


def code_of(url: str) -> str:
    return parse_qs(urlsplit(url).query)["start"][0]


async def start(client, merchant, user):
    response = await client.post(f"/i/m{merchant}/api/connections/telegram/start",
                                 headers=as_user(merchant, user))
    assert response.status_code == 200, response.text
    return response.json()


async def connect(client, fake, merchant, user, tg):
    url = (await start(client, merchant, user))["url"]
    response = await hook(client, fake.message(f"/start {code_of(url)}", user=tg,
                                               username=f"{user}_tg"))
    assert response.status_code == 200
    assert fake.sent[-1]["text"].startswith(f"Connected to Crontal as {user.capitalize()}")


async def status(client, merchant, user):
    response = await client.get(f"/i/m{merchant}/api/connections/telegram",
                                headers=as_user(merchant, user))
    assert response.status_code == 200, response.text
    return response.json()


def texts_to(fake, chat) -> list[str]:
    return [p["text"] for p in fake.sent if str(p["chat_id"]) == str(chat)]


def rows(dsn, query, *params):
    with psycopg.connect(dsn, row_factory=dict_row) as conn:
        return conn.execute(query, params).fetchall()


def events(dsn, merchant):
    return rows(dsn, f"SELECT user_id, thread_key, source, payload FROM handler_m{merchant}.events "
                     "WHERE type = 'chat.message' ORDER BY seq")


# ── linking ────────────────────────────────────────────────────────────────


async def test_linking_flow(env, pg_dsn, fake):
    async with serve(env) as (app, client):
        await tenant(client, 1, ["alice", "bob"])
        before = await status(client, 1, "alice")
        assert before == {"available": True, "reason": None, "bot_username": "handler_test_bot",
                          "link": None, "pending": None}

        first = await start(client, 1, "alice")
        assert first["url"].startswith("https://t.me/handler_test_bot?start=")
        assert len(code_of(first["url"])) >= 32  # 192 random bits
        assert (await status(client, 1, "alice"))["pending"] == first
        # A new start replaces the pending code: the first no longer links.
        second = await start(client, 1, "alice")
        await hook(client, fake.message(f"/start {code_of(first['url'])}", user=1001))
        assert fake.sent[-1]["text"] == BAD_CODE_TEXT
        assert (await status(client, 1, "alice"))["link"] is None

        await hook(client, fake.message(f"/start {code_of(second['url'])}", user=1001,
                                        username="alice_tg"))
        assert fake.sent[-1]["chat_id"] == 1001
        assert fake.sent[-1]["text"].startswith("Connected to Crontal as Alice")
        linked = await status(client, 1, "alice")
        assert linked["link"]["telegram_user_id"] == 1001
        assert linked["link"]["username"] == "alice_tg"
        assert linked["link"]["linked_at"] and linked["link"]["last_message_at"] is None
        assert linked["pending"] is None
        # Already linked: disconnect first.
        conflict = await client.post("/i/m1/api/connections/telegram/start",
                                     headers=as_user(1, "alice"))
        assert conflict.status_code == 409 and "detail" in conflict.json()

        # Single use: the same code from anyone else does nothing.
        await hook(client, fake.message(f"/start {code_of(second['url'])}", user=1002))
        assert fake.sent[-1]["text"] == BAD_CODE_TEXT
        # A wrong code, and an expired one.
        await hook(client, fake.message("/start not-a-real-code", user=1002))
        assert fake.sent[-1]["text"] == BAD_CODE_TEXT
        bob = await start(client, 1, "bob")
        execute(pg_dsn, "UPDATE handler_control.telegram_link_codes "
                        "SET expires_at = now() - interval '1 second'")
        await hook(client, fake.message(f"/start {code_of(bob['url'])}", user=1002))
        assert fake.sent[-1]["text"] == BAD_CODE_TEXT
        assert (await status(client, 1, "bob"))["link"] is None
        assert (await status(client, 1, "bob"))["pending"] is None

        # One Telegram account, one user: linking it to bob moves it off alice.
        await connect(client, fake, 1, "bob", 1001)
        assert (await status(client, 1, "alice"))["link"] is None
        assert (await status(client, 1, "bob"))["link"]["telegram_user_id"] == 1001

        # A bare admin key has no user to link.
        bare = await client.get("/i/m1/api/connections/telegram",
                                headers={"Authorization": "Bearer admin-1"})
        assert bare.status_code == 400


async def test_not_configured_without_the_shared_bot(base_env, fake):  # noqa: F811
    async with serve(base_env) as (app, client):
        await tenant(client, 1, ["alice"])
        assert app.state.services.telegram_shared is None
        assert (await status(client, 1, "alice")) == {
            "available": False, "reason": "not_configured", "bot_username": None,
            "link": None, "pending": None}
        refused = await client.post("/i/m1/api/connections/telegram/start",
                                    headers=as_user(1, "alice"))
        assert refused.status_code == 503
        assert (await client.delete("/i/m1/api/connections/telegram",
                                    headers=as_user(1, "alice"))).json() == {"ok": True}
        assert (await hook(client, fake.message("hi", user=1))).status_code == 404


async def test_webhook_can_retry_link_after_database_error(env, pg_dsn, fake):
    async with serve(env) as (app, client):
        await tenant(client, 1, ["alice", "bob"])
        await connect(client, fake, 1, "bob", 1001)
        pending = await start(client, 1, "alice")
        update = fake.message(f"/start {code_of(pending['url'])}", user=1001)
        execute(pg_dsn, "ALTER TABLE handler_control.telegram_links ADD CONSTRAINT "
                        "test_link_failure CHECK (user_id <> 'alice')")

        with pytest.raises(psycopg.errors.CheckViolation):
            await hook(client, update)
        assert (await status(client, 1, "alice"))["pending"] == pending
        assert (await status(client, 1, "bob"))["link"]["telegram_user_id"] == 1001

        execute(pg_dsn, "ALTER TABLE handler_control.telegram_links "
                        "DROP CONSTRAINT test_link_failure")
        assert (await hook(client, update)).status_code == 200
        assert (await status(client, 1, "alice"))["link"]["telegram_user_id"] == 1001
        assert (await status(client, 1, "alice"))["pending"] is None
        assert (await status(client, 1, "bob"))["link"] is None


# ── routing ────────────────────────────────────────────────────────────────


async def test_two_tenants_two_users_each_stay_apart(env, pg_dsn, fake):
    async with serve(env) as (app, client):
        await tenant(client, 1, ["alice", "bob"])
        await tenant(client, 2, ["carol", "dave"])
        people = {(1, "alice"): 1001, (1, "bob"): 1002, (2, "carol"): 2001, (2, "dave"): 2002}
        for (merchant, user), tg in people.items():
            await connect(client, fake, merchant, user, tg)

        for (merchant, user), tg in people.items():
            assert (await hook(client, fake.message(f"hi from {user}", user=tg))).status_code == 200
        for merchant, users in ((1, ("alice", "bob")), (2, ("carol", "dave"))):
            seen = events(pg_dsn, merchant)
            assert [(r["user_id"], r["thread_key"], r["source"]) for r in seen] == [
                (u, f"chat:{u}:tg-{people[(merchant, u)]}", "telegram") for u in users]
            assert [r["payload"]["text"] for r in seen] == [f"hi from {u}" for u in users]
        # Each reply goes back to its own chat only.
        for tg in people.values():
            await until(lambda tg=tg: "done" in texts_to(fake, tg))
        for tg in people.values():
            assert texts_to(fake, tg).count("done") == 1
        assert (await status(client, 1, "alice"))["link"]["last_message_at"] is not None

        # A file lands in the sender's own tenant and uploads.
        fake.add_file("doc-1", b"%PDF-1.4 carol", "documents/file_9.pdf")
        await hook(client, fake.message(None, user=2001, caption="see attached", document={
            "file_id": "doc-1", "file_name": "spec.pdf", "mime_type": "application/pdf",
            "file_size": 14}))
        carol = events(pg_dsn, 2)[-1]
        assert carol["user_id"] == "carol" and carol["payload"]["text"] == "see attached"
        assert len(carol["payload"]["attachments"]) == 1
        assert len(events(pg_dsn, 1)) == 2
        uploads = context(app, "m2").parts.uploads
        assert uploads.get(carol["payload"]["attachments"][0]) is not None
        assert context(app, "m1").parts.uploads.get(carol["payload"]["attachments"][0]) is None

        # Buttons: a token is looked up only in the presser's tenant, chat and message.
        execute(pg_dsn, "INSERT INTO handler_m1.telegram_prompts (token, kind, ref_id, "
                        "chat_id, message_id, thread_key, text, status, created_at, updated_at) "
                        "VALUES ('abcdefabcdef', 'question', 'q_x', '1001', 77, "
                        "'chat:alice:tg-1001', 'Q', 'open', 'now', 'now')")
        for tg in (2001, 1002):  # another tenant's user, and a colleague in another chat
            await hook(client, fake.callback("p:abcdefabcdef:0", message_id=77, user=tg))
            assert fake.methods("answerCallbackQuery")[-1]["text"] == \
                "This button is no longer valid."
        assert rows(pg_dsn, "SELECT status FROM handler_m1.telegram_prompts")[0]["status"] == "open"

        # Notifications: to "all" of one tenant reach only its linked users.
        sent_before = len(fake.sent)
        await context(app, "m1").outbox.emit(DomainEvent(NOTIFICATION_CREATED, "ntf_1", {
            "recipients": "all", "message": "m1 news", "thread_key": "automation:a",
            "run_id": None}))
        await context(app, "m2").outbox.emit(DomainEvent(NOTIFICATION_CREATED, "ntf_2", {
            "recipients": ["carol"], "message": "m2 news", "thread_key": "automation:b",
            "run_id": None}))
        await until(lambda: len(fake.sent) >= sent_before + 3)
        news = [(p["chat_id"], p["text"]) for p in fake.sent[sent_before:]
                if "news" in p["text"]]
        assert sorted(chat for chat, _ in news) == ["1001", "1002", "2001"]
        assert all("m1 news" in text for chat, text in news if chat in ("1001", "1002"))
        assert all("m2 news" in text for chat, text in news if chat == "2001")


async def test_unlinked_senders_groups_and_rate_limit(env, pg_dsn, fake):
    async with serve(env) as (app, client):
        await tenant(client, 1, ["alice"])
        await hook(client, fake.message("hello?", user=9999))
        await hook(client, fake.message("anyone?", user=9999))
        assert texts_to(fake, 9999) == [UNLINKED_TEXT]  # once, then quiet
        await hook(client, fake.message("/start", user=9999))
        assert texts_to(fake, 9999) == [UNLINKED_TEXT, UNLINKED_TEXT]  # asked: answered
        await hook(client, fake.message("/disconnect", user=9999))
        assert texts_to(fake, 9999)[-1] == NOT_LINKED_TEXT
        await hook(client, fake.callback("p:abcdefabcdef:y", message_id=5, user=9999))
        assert fake.methods("answerCallbackQuery")[-1]["text"] == NOT_LINKED_TEXT

        # Groups and channels are ignored, even from a linked user.
        await connect(client, fake, 1, "alice", 1001)
        sent = len(fake.sent)
        await hook(client, fake.message("in a group", user=1001, chat=-5, chat_type="group"))
        assert len(fake.sent) == sent and events(pg_dsn, 1) == []


# ── plans ──────────────────────────────────────────────────────────────────


async def test_telegram_is_paid_only(env, pg_dsn, fake):
    async with serve(env) as (app, client):
        await tenant(client, 3, ["erin"], **FREE)
        free = await status(client, 3, "erin")
        assert (free["available"], free["reason"], free["bot_username"]) == (
            False, "plan", "handler_test_bot")
        refused = await client.post("/i/m3/api/connections/telegram/start",
                                    headers=as_user(3, "erin"))
        assert refused.status_code == 403
        assert refused.json()["error"] == "plan_requires_upgrade"
        assert refused.json()["feature"] == "telegram"
        assert (await client.delete("/i/m3/api/connections/telegram",
                                    headers=as_user(3, "erin"))).json() == {"ok": True}

        await tenant(client, 1, ["alice", "bob"])
        await connect(client, fake, 1, "alice", 1001)
        pending = await start(client, 1, "bob")
        await create(client, 1, **FREE)  # downgraded
        await until(lambda: context(app, "m1") is None
                    or not context(app, "m1").parts.telegram.plan_allows())

        await hook(client, fake.message("still there?", user=1001))
        await hook(client, fake.message("hello??", user=1001))
        assert texts_to(fake, 1001)[-1] == PLAN_TEXT
        assert texts_to(fake, 1001).count(PLAN_TEXT) == 1  # not on every message
        assert events(pg_dsn, 1) == []  # nothing stored, nothing held
        # A code issued before the downgrade doesn't link now.
        await hook(client, fake.message(f"/start {code_of(pending['url'])}", user=1002))
        assert texts_to(fake, 1002) == [PLAN_TEXT]
        kept = await status(client, 1, "alice")
        assert kept["link"]["telegram_user_id"] == 1001 and kept["reason"] == "plan"

        await create(client, 1, **PAID)  # upgraded: the kept link works again
        await until(lambda: context(app, "m1") is None
                    or context(app, "m1").parts.telegram.plan_allows())
        await hook(client, fake.message("back again", user=1001))
        assert [r["payload"]["text"] for r in events(pg_dsn, 1)] == ["back again"]


async def test_inputs_count_against_the_monthly_limit(env, pg_dsn, fake):
    async with serve(env) as (app, client):
        await tenant(client, 1, ["alice"], plan="paid", limits={"monthly_inputs": 1})
        await connect(client, fake, 1, "alice", 1001)
        await hook(client, fake.message("one", user=1001))
        await hook(client, fake.message("two", user=1001))
        assert [r["payload"]["text"] for r in events(pg_dsn, 1)] == ["one"]
        assert any("used all 1 inputs" in text for text in texts_to(fake, 1001))


# ── disconnecting ──────────────────────────────────────────────────────────


async def test_disconnect_from_crontal_and_from_telegram(env, pg_dsn, fake):
    async with serve(env) as (app, client):
        await tenant(client, 1, ["alice"])
        await connect(client, fake, 1, "alice", 1001)
        removed = await client.delete("/i/m1/api/connections/telegram",
                                      headers=as_user(1, "alice"))
        assert removed.json() == {"ok": True}
        assert texts_to(fake, 1001)[-1] == DISCONNECTED_TEXT
        assert (await status(client, 1, "alice"))["link"] is None
        await hook(client, fake.message("hello", user=1001))
        assert texts_to(fake, 1001)[-1] == UNLINKED_TEXT and events(pg_dsn, 1) == []
        # Nothing reaches a disconnected user.
        sent = len(fake.sent)
        await context(app, "m1").outbox.emit(DomainEvent(NOTIFICATION_CREATED, "ntf_9", {
            "recipients": ["alice"], "message": "hidden", "thread_key": "automation:a",
            "run_id": None}))
        await context(app, "m1").outbox.deliver_once()
        assert len(fake.sent) == sent

        await connect(client, fake, 1, "alice", 1001)
        await hook(client, fake.message("/disconnect", user=1001))
        assert texts_to(fake, 1001)[-1] == DISCONNECTED_TEXT
        assert (await status(client, 1, "alice"))["link"] is None
        assert rows(pg_dsn, "SELECT count(*) AS n FROM handler_control.telegram_links")[0]["n"] == 0

        # Disconnecting also drops a pending code, so it can't link afterwards.
        code = code_of((await start(client, 1, "alice"))["url"])
        await client.delete("/i/m1/api/connections/telegram", headers=as_user(1, "alice"))
        assert (await status(client, 1, "alice"))["pending"] is None
        await hook(client, fake.message(f"/start {code}", user=1001))
        assert texts_to(fake, 1001)[-1] == BAD_CODE_TEXT


# ── the webhook and the token ──────────────────────────────────────────────


async def test_webhook_needs_the_secret(env, pg_dsn, fake):
    async with serve(env) as (app, client):
        await tenant(client, 1, ["alice"])
        code = code_of((await start(client, 1, "alice"))["url"])
        for headers in ({}, {"X-Telegram-Bot-Api-Secret-Token": "wrong-secret-0123456789"}):
            response = await hook(client, fake.message(f"/start {code}", user=1001), headers)
            assert response.status_code == 401
        assert fake.sent == []
        assert (await status(client, 1, "alice"))["link"] is None
        assert (await hook(client, fake.message(f"/start {code}", user=1001))).status_code == 200
        assert (await status(client, 1, "alice"))["link"] is not None


async def test_webhook_secret_must_be_strong(base_env):  # noqa: F811
    weak = {**base_env, TOKEN_ENV: TOKEN, SECRET_ENV: "short"}
    host = server.create_host(server._parse_args(["serve"], weak), weak)
    assert host.state.services.telegram_shared is None


async def test_the_token_stays_out_of_tenants_apis_and_logs(env, pg_dsn, fake, caplog,
                                                            spy):  # noqa: F811
    caplog.set_level(logging.DEBUG)
    assert TOKEN_ENV not in server._inheritable_env(env)
    assert SECRET_ENV not in server._inheritable_env(env)
    single = server.instance_configs(server._parse_args(["serve"], env), env)
    assert all(TOKEN_ENV not in scoped and SECRET_ENV not in scoped
               for _, _, scoped, _ in single)
    async with serve(env) as (app, client):
        await tenant(client, 1, ["alice"])
        await connect(client, fake, 1, "alice", 1001)
        fake.fail("sendMessage", 500, f"oops bot{TOKEN} broke")
        await hook(client, fake.message("/disconnect", user=1001))  # its reply fails
        bodies = [(await status(client, 1, "alice"))]
        bodies.append((await client.get("/i/m1/api/me", headers=as_user(1, "alice"))).json())
        assert all(TOKEN not in str(body) and SECRET not in str(body) for body in bodies)
        assert TOKEN not in repr(app.state.services.telegram_shared)
        tenant_env = str(spy.envs["m1"])  # what the tenant (and its harness) is given
        assert TOKEN not in tenant_env and SECRET not in tenant_env
    logged = "\n".join(record.getMessage() for record in caplog.records)
    assert "sendMessage" in logged or "reply failed" in logged
    assert TOKEN not in logged and SECRET not in logged
    assert shared_module.WEBHOOK_PATH == "/telegram/webhook"
