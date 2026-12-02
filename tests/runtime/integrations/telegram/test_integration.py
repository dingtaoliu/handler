"""The `telegram` integration on a multi-instance host: wiring, API, isolation."""
import contextlib
import json

import httpx
import pytest

from handler.runtime import server
from handler.runtime.integrations import default_registry
from handler.runtime.integrations.telegram import TelegramIntegration
from handler.runtime.integrations.telegram import api as api_module
from handler.runtime.sinks import NOTIFICATION_CREATED, DomainEvent

from ...test_multi_instance import config
from .fake_telegram import TOKEN, FakeTelegram


@contextlib.asynccontextmanager
async def serving(env, monkeypatch):
    async def idle(self, stop, *args):
        await stop.wait()
    monkeypatch.setattr(server.HostRunner, "run", idle)
    monkeypatch.setattr(server.HostTimer, "run", idle)  # tests fire polls themselves

    def no_codex():
        raise FileNotFoundError("test has no codex")
    monkeypatch.setattr(server, "codex_binary", no_codex)
    host = server.create_host(server._parse_args(["serve"], env), env)
    async with host.router.lifespan_context(host):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=host),
                                     base_url="http://handler") as client:
            yield client, host


@pytest.fixture
def fake(monkeypatch):
    telegram = FakeTelegram()
    monkeypatch.setattr(api_module, "TRANSPORT", telegram.transport())
    yield telegram
    from handler.runtime.integrations.telegram import service

    service._TOKEN_OWNERS.clear()


def app_of(host, name):
    return host.state.services.cache.cached(name).app


def telegram_of(app) -> TelegramIntegration:
    return next(i for i in app.state.integrations.integrations if i.name == "telegram")


def admin(name):
    return {"Authorization": f"Bearer {name}-admin"}


async def add_user(client, instance, user_id):
    prefix = "" if instance == "main" else f"/i/{instance}"
    response = await client.post(f"{prefix}/api/users", headers=admin(instance), json={
        "id": user_id, "display_name": user_id, "role": "member"})
    assert response.status_code == 201, response.text


def test_telegram_is_registered():
    assert "telegram" in default_registry.names()


def test_the_token_is_never_inherited_by_another_instance(tmp_path):
    env = {**config(tmp_path), "HANDLER_TELEGRAM_BOT_TOKEN": TOKEN}
    main, bss = server.instance_configs(server._parse_args(["serve"], env), env)
    assert main[2]["HANDLER_TELEGRAM_BOT_TOKEN"] == TOKEN
    assert "HANDLER_TELEGRAM_BOT_TOKEN" not in bss[2]
    assert "HANDLER_TELEGRAM_BOT_TOKEN" not in server._inheritable_env(env)


async def test_enabled_on_bss_only_and_off_until_configured(tmp_path, monkeypatch, fake):
    env = {**config(tmp_path), "HANDLER_I_BSS__INTEGRATIONS": "telegram",
           "HANDLER_I_BSS__HANDLER_TELEGRAM_BOT_TOKEN": TOKEN}
    async with serving(env, monkeypatch) as (client, host):
        main, bss = app_of(host, "main"), app_of(host, "bss")
        assert "telegram" in bss.state.outbox.sinks
        assert "telegram" not in main.state.outbox.sinks
        assert "telegram.poll" in bss.state.timer_target.handlers
        assert "telegram.poll" not in main.state.timer_target.handlers
        assert (await client.get("/api/telegram", headers=admin("main"))).status_code == 404
        assert (await client.get("/i/bss/api/telegram",
                                 headers=admin("main"))).status_code == 401
        status = (await client.get("/i/bss/api/telegram", headers=admin("bss"))).json()
        assert status["token_configured"] is True and status["enabled"] is False
        assert status["active"] is False and TOKEN not in json.dumps(status)
        # Off by default: nothing is due and nothing polls.
        integration = telegram_of(bss)
        service = next(iter(integration._built.values()))
        assert await service.poll_due("bot") is None
        assert fake.calls == []


async def test_settings_api_validates_and_turns_polling_on(tmp_path, monkeypatch, fake):
    env = {**config(tmp_path), "HANDLER_INTEGRATIONS": "telegram",
           "HANDLER_TELEGRAM_BOT_TOKEN": TOKEN}
    async with serving(env, monkeypatch) as (client, host):
        await add_user(client, "main", "danny")
        bad = await client.put("/api/telegram", headers=admin("main"),
                               json={"enabled": True, "users": {"111": "ghost"}})
        assert bad.status_code == 422 and "ghost" in bad.text
        bad = await client.put("/api/telegram", headers=admin("main"),
                               json={"users": {"@danny": "danny"}})
        assert bad.status_code == 422
        member = {**admin("main"), "X-Handler-User": "danny"}
        # Only an admin reads or changes it.
        assert (await client.get("/api/telegram", headers=member)).status_code == 403
        assert (await client.put("/api/telegram", headers=member,
                                 json={"enabled": True})).status_code == 403
        ok = await client.put("/api/telegram", headers=admin("main"), json={
            "enabled": True, "users": {"111": "danny"}})
        assert ok.status_code == 200, ok.text
        assert ok.json()["active"] is True and ok.json()["users"] == {"111": "danny"}

        app = app_of(host, "main")
        assert "telegram.poll" in app.state.timer_target.handlers
        fake.message("hello from telegram", user=111)
        service = next(iter(telegram_of(app)._built.values()))
        # Button presses decide through this tenant's own gateway and questions.
        assert service.gateway is app.state.gateway
        assert service.questions is app.state.lifecycle.questions
        await service.poll_due("bot")
        # An ordinary chat of danny's, so it shows in his web app.
        threads = (await client.get("/api/threads", headers=member)).json()
        assert [t["key"] for t in threads] == ["chat:danny:tg-111"]

        # A notification to danny goes through main's outbox to his chat.
        await app.state.outbox.emit(DomainEvent(NOTIFICATION_CREATED, "ntf_x", {
            "recipients": ["danny"], "message": "hi", "thread_key": "automation:a",
            "run_id": None}))
        await app.state.outbox.deliver_once()
        assert fake.sent[-1]["chat_id"] == "111"

        off = await client.put("/api/telegram", headers=admin("main"), json={"enabled": False})
        assert off.json()["active"] is False and off.json()["users"] == {"111": "danny"}


async def test_enabling_without_a_token_is_refused(tmp_path, monkeypatch, fake):
    env = {**config(tmp_path), "HANDLER_INTEGRATIONS": "telegram"}
    async with serving(env, monkeypatch) as (client, _):
        response = await client.put("/api/telegram", headers=admin("main"),
                                    json={"enabled": True})
        assert response.status_code == 409
        assert "HANDLER_TELEGRAM_BOT_TOKEN" in response.text


async def test_two_tenants_two_bots_stay_apart(tmp_path, monkeypatch, fake):
    other = FakeTelegram(token="999:OTHER-bot")
    env = {**config(tmp_path), "HANDLER_INTEGRATIONS": "telegram",
           "HANDLER_TELEGRAM_BOT_TOKEN": TOKEN,
           "HANDLER_I_BSS__INTEGRATIONS": "telegram",
           "HANDLER_I_BSS__HANDLER_TELEGRAM_BOT_TOKEN": other.token}

    def route(request):  # one fake per token
        return (other if "OTHER-bot" in request.url.path else fake).handle(request)

    monkeypatch.setattr(api_module, "TRANSPORT", httpx.MockTransport(route))
    async with serving(env, monkeypatch) as (client, host):
        await add_user(client, "main", "danny")
        await add_user(client, "bss", "danny")  # same user id in another tenant
        for name, prefix in (("main", ""), ("bss", "/i/bss")):
            response = await client.put(f"{prefix}/api/telegram", headers=admin(name), json={
                "enabled": True, "users": {"111": "danny"}})
            assert response.status_code == 200, response.text
        fake.message("for main", user=111)
        other.message("for bss", user=111)
        for name in ("main", "bss"):
            service = next(iter(telegram_of(app_of(host, name))._built.values()))
            await service.poll_due("bot")
        main_events = await app_of(host, "main").state.lifecycle.store.pending_events(
            "chat:danny:tg-111")
        bss_events = await app_of(host, "bss").state.lifecycle.store.pending_events(
            "chat:danny:tg-111")
        assert [e.payload["text"] for e in main_events] == ["for main"]
        assert [e.payload["text"] for e in bss_events] == ["for bss"]
        bss_status = (await client.get("/i/bss/api/telegram", headers=admin("bss"))).json()
        assert [c["chat_id"] for c in bss_status["chats"]] == ["111"]
        assert bss_status["bot"]["username"] == "handler_test_bot"
