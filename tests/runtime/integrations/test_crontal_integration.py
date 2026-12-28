"""The `crontal` integration wires exactly what the legacy Crontal blocks did."""
import contextlib

import httpx

from handler.runtime import server
from handler.runtime.integrations import default_registry
from handler.runtime.integrations.crontal import connector as crontal_connector_module
from handler.runtime.types import ThreadType

from ..test_multi_instance import config

CRONTAL_ENV = {
    "CRONTAL_URL": "http://crontal.invalid/api/v1/agent-mcp",
    "CRONTAL_AGENT_TOKEN": "main-agent",
    "HANDLER_I_BSS__CRONTAL_URL": "http://crontal.invalid/api/v1/agent-mcp",
    "HANDLER_I_BSS__CRONTAL_AGENT_TOKEN": "bss-agent",
}


@contextlib.asynccontextmanager
async def serving(env, monkeypatch):
    async def idle(self, stop, *args):
        await stop.wait()
    monkeypatch.setattr(server.HostRunner, "run", idle)

    def no_codex():
        raise FileNotFoundError("test has no codex")
    monkeypatch.setattr(server, "codex_binary", no_codex)
    calls = []

    async def fake_ensure(self):
        if self.url and self.token:
            calls.append((self.url, self.token, id(self.gateway)))
        return True
    monkeypatch.setattr(crontal_connector_module.CrontalTools, "ensure", fake_ensure)
    host = server.create_host(server._parse_args(["serve"], env), env)
    async with host.router.lifespan_context(host):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=host),
                                     base_url="http://handler") as client:
            yield client, host, calls


def instance_app(host, name):
    return host.state.services.cache.cached(name).app  # SQLite: built at start


def snapshot(app, calls):
    gateway = app.state.gateway
    return {
        "routes": set(app.context.routes),  # route groups of the host app it is served
        "tools": {s.name for s in gateway.specs()},
        "sinks": set(app.state.outbox.sinks),
        "thread_types": {t.value for t in ThreadType} | set(app.state.integrations.thread_types),
        "connector": sorted((url, token) for url, token, gid in calls if gid == id(gateway)),
    }


def crontal_parts(snap):
    return {
        "routes": {group for group in snap["routes"] if "crontal" in group},
        "tools": {name for name in snap["tools"] if name.startswith("crontal")},
        "sinks": {name for name in snap["sinks"] if name.startswith("crontal")},
        "connector": snap["connector"],
    }


async def snapshots(tmp_path, monkeypatch, extra):
    env = {**config(tmp_path), **CRONTAL_ENV, **extra}
    async with serving(env, monkeypatch) as (_, host, calls):
        return {name: snapshot(instance_app(host, name), calls) for name in ("main", "bss")}


def test_crontal_is_registered():
    assert "crontal" in default_registry.names()


async def test_enabled_matches_legacy(tmp_path, monkeypatch):
    legacy = await snapshots(tmp_path / "legacy", monkeypatch, {})
    enabled = await snapshots(tmp_path / "enabled", monkeypatch, {
        "HANDLER_INTEGRATIONS": "crontal", "HANDLER_I_BSS__INTEGRATIONS": "crontal"})
    for name in ("main", "bss"):
        assert enabled[name] == legacy[name], name
        parts = crontal_parts(legacy[name])
        # Legacy really wires Crontal here, so the comparison is meaningful.
        assert "integration:crontal" in parts["routes"]  # its /ingest/crontal
        assert parts["tools"] and parts["sinks"] == {"crontal.notifications"}
        assert len(parts["connector"]) == 1
    assert "crontal" in enabled["bss"]["thread_types"]


async def test_empty_integrations_has_no_crontal(tmp_path, monkeypatch):
    snaps = await snapshots(tmp_path, monkeypatch, {
        "HANDLER_INTEGRATIONS": "", "HANDLER_I_BSS__INTEGRATIONS": ""})
    for name in ("main", "bss"):
        assert crontal_parts(snaps[name]) == {"routes": set(), "tools": set(),
                                              "sinks": set(), "connector": []}, name


async def test_enabled_on_one_instance_only(tmp_path, monkeypatch):
    legacy = await snapshots(tmp_path / "legacy", monkeypatch, {})
    snaps = await snapshots(tmp_path / "mixed", monkeypatch, {
        "HANDLER_INTEGRATIONS": "", "HANDLER_I_BSS__INTEGRATIONS": "crontal"})
    assert crontal_parts(snaps["main"]) == {"routes": set(), "tools": set(),
                                            "sinks": set(), "connector": []}
    assert snaps["bss"] == legacy["bss"]
    assert set(snaps["bss"]["thread_types"]) >= {"crontal"}


async def test_crontal_mail_fetch_uses_webhook_tenants_credentials(tmp_path, monkeypatch):
    import json

    from handler.runtime.integrations.crontal import email as crontal_email
    from handler.runtime.web.ingest import sign

    calls = []

    async def fetch(origin, agent_token, event_id, token):
        calls.append((origin, agent_token, event_id, token))
        return {
            "id": 41, "mailbox_id": 3, "owner_user_id": 17,
            "thread_id": "conversation", "mailbox_email": "owner@example.com",
            "subject": "Booking", "received_at": "2026-11-23T12:00:00Z",
            "headers": {}, "attachments": [],
            "body_text": "New booking", "body_truncated": False,
        }

    monkeypatch.setattr(crontal_email, "fetch_email", fetch)
    env = {**config(tmp_path), **CRONTAL_ENV,
           "HANDLER_INTEGRATIONS": "crontal", "HANDLER_I_BSS__INTEGRATIONS": "crontal"}
    token = "b" * 43
    body = json.dumps({"id": "9", "type": "mail.received", "entity_type": "email_message",
                       "entity_id": 41, "recipient_user_id": 17,
                       "data": {"mailbox_id": 3, "fetch_token": token}}).encode()
    async with serving(env, monkeypatch) as (client, host, _):
        path = "/i/bss/ingest/crontal"
        bad = await client.post(path, content=body, headers={
            "X-Crontal-Signature": sign("main-hook", body),
        })
        assert bad.status_code == 401
        assert calls == []
        ok = await client.post(path, content=body, headers={
            "X-Crontal-Signature": sign("bss-hook", body),
        })
        assert ok.status_code == 202
        assert calls == [("http://crontal.invalid", "bss-agent", 9, token)]
        key = ok.json()["thread_key"]
        bss = await instance_app(host, "bss").context.store.pending_events(key)
        assert [event.type for event in bss] == ["mail.received"]
        assert await instance_app(host, "main").context.store.pending_events(key) == []
