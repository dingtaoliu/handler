"""Least privilege on threads fed by outside input (email, crontal notifications)."""

from __future__ import annotations

from pathlib import Path

import pytest

from handler.runtime.context import RunContext
from handler.runtime.gateway import GrantPolicy, ToolSpec
from handler.runtime.gateway.crontal import CRONTAL_TOOLS
from handler.runtime.gateway.crontal_api import CrontalApiTools, outward_call
from handler.runtime.types import Decision, Risk

# The Heroku instance's grants at the time of the audit.
PROD = {"actions": {"crontal.*": "allow", "crontal_api.*": "allow"}}
EMAIL = RunContext(run_id="r", thread_key="email:mallory@evil.example:root@x")
CRONTAL = RunContext(run_id="r", thread_key="crontal:bid:7")
CHAT = RunContext(run_id="r", thread_key="chat:1:abc")


def spec(action, risk=Risk.READ, **kwargs):
    return ToolSpec(action.replace(".", "_"), action, risk, "", {"type": "object"},
                    handler=None, **kwargs)


@pytest.fixture
def call_spec(tmp_path: Path) -> ToolSpec:
    tools = CrontalApiTools("http://crontal", "t", workspace_for=lambda key: tmp_path)
    return {s.name: s for s in tools.tools()}["crontal_api_call"]


INSIDE = [
    ("POST", "/api/v1/rfq", {"name": "316L flat bar"}),
    ("POST", "/api/v1/rfq", {"name": "x", "status": "draft"}),
    ("PUT", "/api/v1/rfq/5", {"name": "y", "status": "DRAFT"}),
    ("POST", "/api/v1/demand_listing", {"rfq_id": 5}),
    ("PUT", "/api/v1/demand_listing/9", {"quantity": 3}),
    ("POST", "/api/v1/bid/start", {"rfq_id": 5}),
    ("PUT", "/api/v1/bid/3", {"terms": "FOB"}),
    ("POST", "/api/v1/bid/3/upload", None),
    ("POST", "/api/v1/files/upload", None),
    ("POST", "/api/v1/contact", {"name": "Wei"}),
    ("PATCH", "/api/v1/operations/partners/4", {"notes": "x"}),
    ("POST", "/api/v1/notification/12/read", None),
]
OUTWARD = [
    ("POST", "/api/v1/rfq", {"name": "x", "status": "published"}),
    ("PUT", "/api/v1/rfq/5", {"status": "PUBLISHED"}),
    ("PUT", "/api/v1/rfq/5", {"status": "closed"}),
    ("POST", "/api/v1/rfq/5/share-email", {"contact_list_id": 1}),
    ("POST", "/api/v1/bid/3/lock", {}),
    ("POST", "/api/v1/bid/token/abc/revisions", {}),
    ("POST", "/api/v1/bid/3/respond", {"response_type": "agree"}),
    ("POST", "/api/v1/chat", {"merchant_id": 9}),
    ("POST", "/api/v1/chat/scoped", {}),
    ("POST", "/api/v1/message/chat/4", {"content": "hi"}),
    ("PUT", "/api/v1/message/8", {"content": "hi"}),
    ("POST", "/api/v1/merchant/2/invites", {"email": "a@b.example"}),
    ("PUT", "/api/v1/merchant/2", {"name": "x"}),
    ("PUT", "/api/v1/card/me", {}),
    ("POST", "/api/v1/auth/forgot-password", {"email": "a@b.example"}),
    ("POST", "/api/v1/agent/chat", {"message": "publish"}),
    ("POST", "/api/v1/supply_listing", {"product_id": 2}),  # live on marketplace
    ("POST", "/api/v1/something-new", {}),  # unknown areas count as outward
    ("POST", "/api/v1/rfq/5/publish", {}),  # future route caught by keyword
    ("POST", "/api/v1/RFQ/5", {}),  # not a known inside path
]


@pytest.mark.parametrize("method, path, body", INSIDE)
def test_inside_writes_run_on_untrusted_threads(call_spec, method, path, body):
    args = {"method": method, "path": path, "json": body}
    assert outward_call(args) is None
    policy = GrantPolicy(PROD)
    for ctx in (EMAIL, CRONTAL, CHAT):
        assert policy.decide(ctx, call_spec, args)[0] == Decision.ALLOW


@pytest.mark.parametrize("method, path, body", OUTWARD)
def test_outward_writes_need_approval_on_untrusted_threads(call_spec, method, path, body):
    args = {"method": method, "path": path, "json": body}
    assert outward_call(args)
    policy = GrantPolicy(PROD)
    for ctx in (EMAIL, CRONTAL):
        decision, reason = policy.decide(ctx, call_spec, args)
        assert decision == Decision.ASK and "outside input" in reason
    # Chat keeps the instance rules.
    assert policy.decide(CHAT, call_spec, args)[0] == Decision.ALLOW
    # An exact instance rule doesn't lift the floor either; deny stays deny.
    exact = GrantPolicy({"actions": {"crontal_api.call": "allow"}})
    assert exact.decide(EMAIL, call_spec, args)[0] == Decision.ASK
    denied = GrantPolicy({"actions": {"crontal_api.call": "deny"}})
    assert denied.decide(EMAIL, call_spec, args)[0] == Decision.DENY


def test_status_in_a_multipart_form_counts_too():
    assert outward_call({"method": "PUT", "path": "/api/v1/rfq/5",
                         "form": {"status": "published"}})


def test_reads_stay_allowed(call_spec):
    policy = GrantPolicy(PROD)
    assert policy.decide(EMAIL, spec("crontal_api.get"), {"path": "/api/v1/bid/3"})[0] \
        == Decision.ALLOW
    assert policy.decide(EMAIL, spec("gmail.search"), {})[0] == Decision.ALLOW


def test_cross_thread_writes_exec_and_mail_need_approval():
    policy = GrantPolicy({"actions": {"memory.*": "allow", "automation.*": "allow",
                                      "gmail.send": "allow", "shell.*": "allow"}})
    for action in ("memory.rewrite", "memory.delete", "automation.create",
                   "automation.delete"):
        s = spec(action, Risk.WRITE_INTERNAL)
        assert policy.decide(EMAIL, s, {})[0] == Decision.ASK
        assert policy.decide(CRONTAL, s, {})[0] == Decision.ASK
        assert policy.decide(CHAT, s, {})[0] == Decision.ALLOW
    # memory.save only appends and marks the topic source_untrusted: owner's
    # decision, it runs unasked on untrusted threads too.
    save = spec("memory.save", Risk.WRITE_INTERNAL)
    for ctx in (EMAIL, CRONTAL, CHAT, MAIL):
        assert policy.decide(ctx, save, {})[0] == Decision.ALLOW
    assert GrantPolicy().decide(MAIL, save, {})[0] == Decision.ALLOW
    # ...unless the instance's own rules ask for it.
    assert GrantPolicy({"actions": {"memory.save": "ask"}}).decide(MAIL, save, {})[0] \
        == Decision.ASK
    send = spec("gmail.send", Risk.WRITE_EXTERNAL, explicit_allow_only=True)
    assert policy.decide(EMAIL, send, {})[0] == Decision.ASK
    assert policy.decide(CHAT, send, {})[0] == Decision.ALLOW
    assert GrantPolicy().decide(EMAIL, spec("shell.run", Risk.EXEC), {})[0] == Decision.ASK
    assert policy.decide(EMAIL, spec("shell.run", Risk.EXEC), {})[0] == Decision.ASK
    # Work that stays in the thread or the merchant still runs.
    for action in ("thread.set_title", "notify.send", "gmail.create_draft",
                   "gmail.update_draft"):
        assert GrantPolicy().decide(EMAIL, spec(action, Risk.WRITE_INTERNAL), {})[0] \
            == Decision.ALLOW


def test_a_failing_classifier_asks():
    def broken(args):
        raise KeyError("boom")

    s = spec("x.call", Risk.WRITE_EXTERNAL, outward=broken)
    assert GrantPolicy({"actions": {"x.*": "allow"}}).decide(EMAIL, s, {})[0] == Decision.ASK


def test_curated_crontal_tools_are_classified():
    policy = GrantPolicy(PROD)

    def curated(name):
        cfg = CRONTAL_TOOLS[name]
        return spec(f"crontal.{cfg['rename']}", Risk(cfg["risk"]), outward=cfg.get("outward"))

    assert policy.decide(EMAIL, curated("app_create_rfq"), {"name": "x"})[0] == Decision.ALLOW
    assert policy.decide(EMAIL, curated("app_update_rfq"),
                         {"rfq_id": 1, "status": "published"})[0] == Decision.ASK
    assert policy.decide(EMAIL, curated("app_update_rfq"),
                         {"rfq_id": 1, "fields": {"status": "closed"}})[0] == Decision.ASK
    assert policy.decide(EMAIL, curated("app_publish_rfq"), {"rfq_id": 1})[0] == Decision.ASK
    assert policy.decide(EMAIL, curated("app_add_demand_listings"), {})[0] == Decision.ALLOW
    assert policy.decide(EMAIL, curated("app_define_shape"), {})[0] == Decision.ASK
    assert policy.decide(CHAT, curated("app_publish_rfq"), {})[0] == Decision.ALLOW
    crontal_mail = RunContext(run_id="r", thread_key="crontal_mail:1:4:abc")
    assert policy.decide(crontal_mail, curated("app_create_received_rfq"),
                         {"name": "x"})[0] == Decision.ALLOW
    assert policy.decide(crontal_mail, curated("app_publish_rfq"),
                         {"rfq_id": 1})[0] == Decision.ASK


MAIL = RunContext(run_id="r", thread_key="mail:mbx1:conv1")


def test_mailbox_threads_are_untrusted(call_spec):
    """Anyone can email a connected mailbox, so its threads get the same floor."""
    policy = GrantPolicy(PROD)
    for method, path, body in OUTWARD:
        decision, reason = policy.decide(MAIL, call_spec, {"method": method, "path": path,
                                                           "json": body})
        assert decision == Decision.ASK, (method, path)
        assert "mail thread carries outside input" in reason
    for method, path, body in INSIDE:
        decision, _ = policy.decide(MAIL, call_spec, {"method": method, "path": path,
                                                      "json": body})
        assert decision == Decision.ALLOW, (method, path)


def test_mailbox_drafts_stay_allowed_but_memory_does_not():
    policy = GrantPolicy({"actions": {"mail.*": "allow", "memory.*": "allow"}})
    assert policy.decide(MAIL, spec("mail.draft_reply", Risk.WRITE_INTERNAL), {})[0] \
        == Decision.ALLOW
    assert policy.decide(MAIL, spec("memory.write", Risk.WRITE_INTERNAL), {})[0] \
        == Decision.ASK
    assert policy.decide(MAIL, spec("shell.exec", Risk.EXEC), {})[0] == Decision.ASK


def test_crontal_mail_threads_are_untrusted(call_spec):
    """Crontal-polled mail is written by outsiders too: the same floor applies."""
    policy = GrantPolicy(PROD)
    ctx = RunContext(run_id="r", thread_key="crontal_mail:1:4:abc")
    for method, path, body in OUTWARD:
        decision, reason = policy.decide(ctx, call_spec, {"method": method, "path": path,
                                                          "json": body})
        assert decision == Decision.ASK, (method, path)
        assert "crontal_mail thread carries outside input" in reason


@pytest.mark.parametrize("key", [
    "mail:mbx1:conv1", "mail:1:action_0123456789abcdef",
    "chat:1:action_0123456789abcdef", "automation:daily",
    "automation:1:action_0123456789abcdef",
])
def test_forwarded_input_and_retry_keep_private_boundary(call_spec, key):
    policy = GrantPolicy({"actions": {"crontal_api.call": "allow", "mail.send": "allow"}})
    correction = {"method": "PATCH", "path": "/api/v1/operations/partners/4",
                  "json": {"notes": "Corrected from invoice"}}
    evidence = {"method": "POST", "path": "/api/v1/files/upload",
                "upload_file": "invoice.pdf", "form": {"folder_id": 7}}
    for attempt in ("first", "retry"):
        ctx = RunContext(attempt, key, user_id="1", acting_as="1")
        for args in (correction, evidence):
            assert policy.decide(ctx, call_spec, args)[0] == Decision.ALLOW
            assert GrantPolicy().decide(ctx, call_spec, args)[0] == Decision.ASK
        for args in (
            {**correction, "method": "DELETE"},
            {**correction, "path": correction["path"] + "/approve"},
            {**correction, "json": {"role": "admin"}},
            {**correction, "json": {"notes": {"status": "published"}}},
            {**correction, "query": {"notify": True}},
            {**evidence, "form": {"visibility": "public"}},
            {"method": "PUT", "path": "/api/v1/bid/3", "json": {"status": "submitted"}},
            {"method": "POST", "path": "/api/v1/rfq", "json": {"publish": True}},
            {"method": "POST", "path": "/api/v1/message/chat/4"},
        ):
            assert policy.decide(ctx, call_spec, args)[0] == Decision.ASK
        assert policy.decide(ctx, spec("mail.send", Risk.WRITE_EXTERNAL), {})[0] == Decision.ASK
