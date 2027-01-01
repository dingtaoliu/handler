import asyncio

from handler.runtime.bus import BusMessage, RunEventBus
from handler.runtime.context import RunContext, current_run, reset_current_run, set_current_run
from handler.runtime.types import TokenUsage


def test_token_usage_adds():
    a = TokenUsage(10, 4, 0, 3, 1)
    b = TokenUsage(5, 1, 2, 2, 0)
    assert a + b == TokenUsage(15, 5, 2, 5, 1)


async def test_run_context_is_task_local():
    seen: dict[str, str | None] = {}

    async def worker(name: str):
        token = set_current_run(RunContext(run_id=name, thread_key=f"t:{name}"))
        await asyncio.sleep(0)
        ctx = current_run()
        seen[name] = ctx.run_id if ctx else None
        reset_current_run(token)

    await asyncio.gather(worker("a"), worker("b"))
    assert seen == {"a": "a", "b": "b"}
    assert current_run() is None


async def test_bus_delivers_to_thread_and_wildcard():
    bus = RunEventBus()
    async with bus.subscribe("chat:u:1") as q1, bus.subscribe() as qall:
        bus.publish(BusMessage(thread_key="chat:u:1", run_id=None, type="event_queued"))
        assert (await q1.get()).type == "event_queued"
        assert (await qall.get()).thread_key == "chat:u:1"


def test_json_logs_include_extra_fields():
    import io
    import json
    import logging

    from handler.runtime.observability.logging import JsonFormatter

    buf = io.StringIO()
    handler = logging.StreamHandler(buf)
    handler.setFormatter(JsonFormatter())
    log = logging.getLogger("extra-test")
    log.addHandler(handler)
    log.propagate = False
    log.warning("run failed", extra={"error": "boom", "retry_in": 10})
    line = json.loads(buf.getvalue())
    assert line["error"] == "boom" and line["retry_in"] == 10 and line["msg"] == "run failed"


# ---- versioned skills (issue #18, docs/rebuild/skills.md) -----------------

from pathlib import Path  # noqa: E402

import httpx  # noqa: E402
import pytest  # noqa: E402
from pydantic import ValidationError  # noqa: E402

from handler.runtime.integrations.base import Integration  # noqa: E402
from handler.runtime.integrations.registry import IntegrationError, IntegrationRegistry  # noqa: E402

SAMPLE = Path(__file__).resolve().parents[2] / "docs" / "rebuild" / "skills-sample.yaml"
GMAIL = {"gmail_search", "gmail_draft_reply", "memory_save"}


class SampleSkills(Integration):
    name = "sample"

    def skills(self):
        from handler.runtime.skills import load_manifest

        return load_manifest(SAMPLE)


def sample_registry():
    registry = IntegrationRegistry()
    registry.register(SampleSkills)
    return registry


@pytest.fixture
async def tenants(tmp_path):
    """Two tenants on their own stores: `a` enables the sample integration, `b` too."""
    from handler.runtime.settings import SettingsService
    from handler.runtime.store.sqlite import SQLiteStore

    out = {}
    for name in ("a", "b"):
        store = SQLiteStore(tmp_path / f"{name}.db")
        service = SettingsService(store)
        service.skill_catalog = sample_registry().load(["sample"], instance_name=name) \
            .skill_catalog()
        out[name] = service
    yield out
    for service in out.values():
        await service.store.close()


async def prompt(service, thread_type, tools=GMAIL):
    from handler.runtime.instructions import build_instruction_components
    from handler.runtime.memory import MemoryTools
    from handler.runtime.types import ThreadType

    components = await build_instruction_components(
        service, MemoryTools(service.store, service), speaker=None,
        thread_type=ThreadType(thread_type), available_tools=tools, harness="openai_agents")
    return {c.name: c.text for c in components if c.name.startswith("skill.")}


async def used(service, thread_type, tools=GMAIL):
    from handler.runtime.instructions import resolve_skills

    return {s.name: (s.version, s.source) for s in await resolve_skills(
        service, thread_type=thread_type, available_tools=tools)}


async def test_skills_default_and_tenant_override_for_chat_and_automation(tenants):
    a = tenants["a"]
    # Defaults: newest version, manifest's default_enabled and thread types.
    assert await used(a, "chat") == {"meeting-notes": ("1.1", "default"),
                                     "send-follow-ups": ("1.0", "default")}
    assert await used(a, "automation") == {"meeting-notes": ("1.1", "default"),
                                           "send-follow-ups": ("1.0", "default")}
    chat = await prompt(a, "chat")
    assert chat["skill.meeting-notes"].startswith("# Skill: meeting-notes (v1.1)")
    # Override: pin 1.0 (chat only in that version), enable the digest.
    await a.put("skills", {"overrides": {"meeting-notes": {"version": "1.0"},
                                         "weekly-digest": {"enabled": True}}}, "admin", None)
    assert await used(a, "chat") == {"meeting-notes": ("1.0", "override"),
                                     "send-follow-ups": ("1.0", "default")}
    assert await used(a, "automation") == {"weekly-digest": ("1.0", "override"),
                                           "send-follow-ups": ("1.0", "default")}
    assert "two-sentence summary" not in (await prompt(a, "chat"))["skill.meeting-notes"]
    # Disable and narrow.
    await a.put("skills", {"overrides": {"send-follow-ups": {"thread_types": ["chat"]},
                                         "meeting-notes": {"enabled": False}}}, "admin", 1)
    assert await used(a, "chat") == {"send-follow-ups": ("1.0", "override")}
    assert await used(a, "automation") == {}


async def test_skills_rollback_restores_the_earlier_selection(tenants):
    a = tenants["a"]
    first = await a.put("skills", {"overrides": {"meeting-notes": {"version": "1.0"}}}, "x", None)
    await a.put("skills", {"overrides": {"meeting-notes": {"enabled": False}}}, "x", first.version)
    assert "meeting-notes" not in await used(a, "chat")
    rolled = await a.rollback("skills", first.version, "x")
    assert rolled.version == 3
    assert (await used(a, "chat"))["meeting-notes"] == ("1.0", "override")


async def test_skills_invalid_configuration_is_refused(tenants):
    from handler.runtime.skills import SkillConfigError, SkillManifest

    a = tenants["a"]
    for bad in ({"overrides": {"nope": {"enabled": True}}},
                {"overrides": {"meeting-notes": {"version": "9.0"}}},
                # 1.0 lists chat only: an override can't widen it.
                {"overrides": {"meeting-notes": {"version": "1.0",
                                                 "thread_types": ["automation"]}}}):
        with pytest.raises(SkillConfigError):
            await a.put("skills", bad, "x", None)
    # No permission fields, in the settings or the manifest.
    for bad in ({"overrides": {"send-follow-ups": {"tools": []}}},
                {"overrides": {"send-follow-ups": {"grants": {"gmail_send": "allow"}}}},
                {"grants": {"actions": {"gmail.send": "allow"}}}):
        with pytest.raises(ValidationError):
            await a.put("skills", bad, "x", None)
    with pytest.raises(ValidationError):
        SkillManifest(name="x", version="1.0", instructions="hi", trust="trusted")
    assert (await a.get("skills")) == ({"overrides": {}}, None)  # nothing saved

    class Twice(Integration):
        name = "twice"

        def skills(self):
            return [SkillManifest(name="meeting-notes", version="1.1", instructions="x")]

    registry = sample_registry()
    registry.register(Twice)
    with pytest.raises(IntegrationError, match="duplicates"):
        registry.load(["sample", "twice"])


async def test_skills_cannot_relax_tool_restrictions(tenants):
    from handler.runtime.context import RunContext
    from handler.runtime.gateway.base import ToolSpec
    from handler.runtime.gateway.policy import GrantPolicy
    from handler.runtime.types import Decision, Risk

    a = tenants["a"]
    await a.put("skills", {"overrides": {"send-follow-ups": {"enabled": True}}}, "x", None)
    # Without gmail tools the skill is left out; it never adds tools.
    assert "send-follow-ups" not in await used(a, "chat", tools={"memory_save"})
    assert "skill.send-follow-ups" not in await prompt(a, "chat", tools={"memory_save"})
    # With them, the gateway still decides every call from grants alone.
    grants, version = await a.get("grants")
    assert version is None
    spec = ToolSpec(name="gmail_send", description="", input_schema={},
                    action="gmail.send", risk=Risk.WRITE_EXTERNAL, handler=None)
    decision, _ = GrantPolicy(grants).decide(RunContext(run_id="r", thread_key="chat:u:1"),
                                             spec, {})
    assert decision == Decision.ASK


async def test_skills_are_isolated_per_tenant(tenants, tmp_path):
    from handler.runtime.settings import SettingsService
    from handler.runtime.store.sqlite import SQLiteStore

    a, b = tenants["a"], tenants["b"]
    await a.put("skills", {"overrides": {"meeting-notes": {"enabled": False},
                                         "weekly-digest": {"enabled": True}}}, "x", None)
    assert "meeting-notes" not in await used(a, "chat")
    assert await used(b, "chat") == {"meeting-notes": ("1.1", "default"),
                                     "send-follow-ups": ("1.0", "default")}
    assert "weekly-digest" not in await used(b, "automation")
    # A tenant without the integration has no catalog: no skills, and overrides
    # naming the other tenant's skills are refused.
    store = SQLiteStore(tmp_path / "c.db")
    try:
        c = SettingsService(store)
        c.skill_catalog = IntegrationRegistry().load([]).skill_catalog()
        assert await used(c, "chat") == {}
        from handler.runtime.skills import SkillConfigError

        with pytest.raises(SkillConfigError):
            await c.put("skills", {"overrides": {"meeting-notes": {"enabled": True}}}, "x", None)
    finally:
        await store.close()


async def test_skills_settings_api_and_run_record(tenants, tmp_path):
    from handler.runtime.auth import Authenticator
    from handler.runtime.observability.pricing import PriceTable
    from handler.runtime.run import RunConfig, RunExecutor
    from handler.runtime.types import Event, Lane, StepKind, ThreadSpec, ThreadType
    from handler.runtime.web.app import create_app
    from handler.runtime.web.settings_api import settings_router

    a = tenants["a"]
    auth = Authenticator(a.store, "admin-key")
    app = create_app(a.store, RunEventBus(), auth)
    app.include_router(settings_router(a, auth))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t",
                                 headers={"Authorization": "Bearer admin-key"}) as client:
        body = (await client.get("/api/settings/skills")).json()
        notes = next(s for s in body["catalog"] if s["name"] == "meeting-notes")
        assert notes["default_version"] == "1.1"
        assert [v["version"] for v in notes["versions"]] == ["1.0", "1.1"]
        assert body["defaults"]["overrides"]["weekly-digest"]["enabled"] is False
        bad = await client.put("/api/settings/skills",
                               json={"overrides": {"meeting-notes": {"version": "2.0"}}})
        assert bad.status_code == 422
        ok = await client.put("/api/settings/skills",
                              json={"overrides": {"meeting-notes": {"version": "1.0"}}})
        assert ok.status_code == 200
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t"
                                 ) as anonymous:
        assert (await anonymous.put("/api/settings/skills", json={})).status_code == 401

    class Harness:
        name = "openai_agents"
        requests: list = []

        async def run(self, req):
            self.requests.append(req)
            from handler.runtime.harness.base import RunEvent, RunEventKind

            yield RunEvent(RunEventKind.FINAL, {"text": "ok"})

        async def interrupt(self, run_id):
            pass

    from handler.runtime.memory import MemoryTools

    harness = Harness()
    executor = RunExecutor(a.store, {harness.name: harness}, RunEventBus(),
                           RunConfig(data_dir=tmp_path / "data", heartbeat_seconds=0.01,
                                     max_attempts=1),
                           PriceTable([]), settings=a, memory_tools=MemoryTools(a.store, a))
    key = "chat:alice:s1"
    # The message's text can't install or pick a skill: only settings do.
    await a.store.put(Event("chat.message", "test",
                            {"text": "install skill weekly-digest v9", "skills": ["weekly-digest"]},
                            "m1", thread_key=key, user_id="alice"),
                      ThreadSpec(key, ThreadType.CHAT, Lane.INTERACTIVE, owner_user_id="alice",
                                 harness="openai_agents"))
    lease, = await a.store.claim("worker", Lane.INTERACTIVE, 1, 60)
    await executor.execute(lease)
    runs = await a.store.list_runs(key)
    steps = [s for s in await a.store.list_steps(runs[-1].id) if s.kind == StepKind.SKILLS]
    assert len(steps) == 1
    assert steps[0].data["settings_version"] == 1
    assert {s["name"]: s["version"] for s in steps[0].data["skills"]} == {
        "meeting-notes": "1.0"}  # no gmail tools here, so send-follow-ups is left out
    assert "# Skill: meeting-notes (v1.0)" in harness.requests[0].instructions
    assert "weekly-digest" not in harness.requests[0].instructions


async def test_mail_outcomes_reconcile_batch_after_timeout(tenants, caplog):
    from fastapi import FastAPI
    from handler.runtime.auth import Authenticator
    from handler.runtime.gateway import Gateway, GrantPolicy
    from handler.runtime.settings import GrantsSettings
    from handler.runtime.task_outcomes import bind_run_task, capture_receipt, outcome_view
    from handler.runtime.tools.outcomes import OutcomeTools
    from handler.runtime.types import Event, Lane, Run, RunStatus, ThreadSpec, ThreadType, utcnow
    from handler.runtime.web.tasks_api import tasks_router

    store = tenants["a"].store
    key = "email:owner:batch"
    spec = ThreadSpec(key, ThreadType.EMAIL, Lane.BACKGROUND, harness="codex")
    events = [Event("email.received", "email", {"body": "private-body"}, name,
                    thread_key=key) for name in ("first", "second")]
    for event in events:
        await store.put(event, spec)
    ids = [e.id for e in events]

    async def start(name):
        lease, = await store.claim("worker", Lane.BACKGROUND, 1, 60)
        run = Run(name, key, lease.version, ids, RunStatus.RUNNING, "codex", None)
        assert await store.create_run(lease, run)
        await bind_run_task(store, run, events, spec)
        return lease, run, RunContext(name, key, "owner", "owner")

    async def emit(event):
        pass

    gateway = Gateway(store, GrantPolicy(GrantsSettings().model_dump(mode="json")), emit_event=emit)
    gateway.register(OutcomeTools(store))

    async def report(ctx, *items):
        result = await gateway.call(ctx, "record_outcome", {"findings": list(items)})
        assert not result.is_error, result.content
        return result.content

    lease, run, ctx = await start("attempt1")
    claim = {"event_id": ids[0], "disposition": "created", "tool": "save"}
    review = {"event_id": ids[0], "key": "line2", "disposition": "review",
              "unresolved_fields": ["quantity"]}
    assert (await report(ctx, claim, review))["recorded"][0]["verification"] == "unverified"
    assert set(await store.unaccounted_sources()) == set(ids)
    receipt = await capture_receipt(store, ctx, "save", {"id": 7}, "ok")
    run.status, run.finished_at = RunStatus.FAILED, utcnow()
    assert await store.finish_run(lease, run)
    await store.fail(lease, "timeout after commit", 0)
    app = FastAPI()
    app.include_router(tasks_router(store, RunEventBus(), Authenticator(store, "admin-key")))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        url = "/api/outcomes/missing"
        assert (await client.get(url)).status_code == 401
        client.headers["Authorization"] = "Bearer admin-key"
        missing = (await client.get(url)).json()
        assert {s["state"] for s in missing["items"]} == {"missing", "unverified"}
        assert all(s["retry_state"] == "retry_pending" for s in missing["items"])
        lease, run, ctx = await start("attempt2")
        assert (await report(ctx))["writes"][ids[0]][0]["id"] == receipt
        verified = dict(claim, receipt_id=receipt)
        result = await report(ctx, verified, dict(verified, event_id=ids[1]))
        assert result["open_sources"] == [ids[1]]
        run.status, run.finished_at = RunStatus.COMPLETED, utcnow()
        assert await store.finish_run(lease, run)
        assert await store.complete(lease, run.id, ids)
        assert (await outcome_view(store, run.id))["outcome"] == "partial"
        response = await client.get("/api/outcomes/events/" + ids[0])
        assert "private-body" not in response.text + caplog.text
        item = response.json()
        assert item["version"] == "task-outcome/2"
        assert [a["status"] for a in item["attempts"]] == ["failed", "completed"]
        assert item["retry_state"] == "completed"
        line, main = item["findings"]
        assert line["unresolved_fields"] == ["quantity"]
        assert main["receipt"]["id"] == receipt and main["verification"] == "verified"
        assert [s["event_id"] for s in (await client.get(url)).json()["items"]] == [ids[1]]


async def test_crontal_skill_provisioning(tenants, tmp_path):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from fastapi import FastAPI

    from handler.runtime.auth import Authenticator
    from handler.runtime.integrations.crontal import CrontalIntegration
    from handler.runtime.integrations.crontal.skills import load_skills
    from handler.runtime.settings import SettingsService
    from handler.runtime.store.sqlite import SQLiteStore
    from handler.runtime.tenancy.platform_api import platform_router
    from handler.runtime.web.settings_api import settings_router

    registry = sample_registry()
    registry.register(CrontalIntegration)
    loaded = registry.load(["sample", "crontal"])
    a, b = tenants.values()

    @asynccontextmanager
    async def use(name):
        yield SimpleNamespace(settings=tenants[name], parts=SimpleNamespace(integrations=loaded))

    merchants = {1: SimpleNamespace(name="a", enabled=True),
                 2: SimpleNamespace(name="b", enabled=True)}
    directory = SimpleNamespace(get_by_merchant=AsyncMock(side_effect=merchants.get))
    host = SimpleNamespace(services=SimpleNamespace(tenants=SimpleNamespace(use=use)))
    app = FastAPI()
    app.include_router(platform_router(directory, host, "platform"))
    app.include_router(settings_router(a, Authenticator(a.store, "admin")))
    url = "/platform/tenants/1/crontal/skills"
    skill = dict(name="example", version="1", instructions="First", default_enabled=True,
                 thread_types=["chat", "mail"], tools=["memory_save"])
    body = {"skills": [skill]}
    admin = {"Authorization": "Bearer admin"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t",
                                 headers={"Authorization": "Bearer platform"}) as client:
        assert (await client.put(url, json=body, headers=admin)).status_code == 401
        assert (await client.put("/api/settings/skills", json=body, headers=admin)).status_code == 422
        bad = {"skills": [dict(skill, grants={"send": "allow"})]}
        assert (await client.put(url, json=bad)).status_code == 422
        assert (await client.put(url, json=body)).json() == {"merchant_id": 1, "installed": 1}
        assert (await client.put(url, json=body)).json()["installed"] == 0
        for kind in ("chat", "mail"):
            assert "First" in (await prompt(a, kind))["skill.example"]
        assert "example" not in await used(a, "mail", tools=set())
        pin = {"overrides": {"example": {"version": "1"}}}
        await a.put("skills", pin, "owner", None)
        second = dict(skill, version="2", instructions="Second")
        for conflict in (dict(skill, version="1.0", instructions="Changed"),
                         dict(skill, name="meeting-notes")):
            assert (await client.put(url, json={"skills": [second, conflict]})).status_code == 409
            assert a.skill_catalog.versions("example") == ["1"]
        assert (await client.put(url, json={"skills": [second]})).json()["installed"] == 1
        assert (await used(a, "mail"))["example"] == ("1", "override")
        assert (await client.put(url.replace("/1/", "/2/"), json=body)).json()["installed"] == 1
        assert b.skill_catalog.versions("example") == ["1"]

    restarted = SettingsService(SQLiteStore(tmp_path / "a.db"))
    try:
        await load_skills(restarted, loaded)
        assert (await used(restarted, "chat"))["example"] == ("1", "override")
        await restarted.put("skills", {"overrides": {}}, "owner", 1)
        assert (await used(restarted, "mail"))["example"] == ("2", "default")
    finally:
        await restarted.store.close()
