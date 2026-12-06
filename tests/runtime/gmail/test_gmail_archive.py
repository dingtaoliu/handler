from dataclasses import replace
from types import SimpleNamespace

import httpx
from fastapi import FastAPI

from handler.runtime.auth import Authenticator, User
from handler.runtime.gateway.gmail import GmailTools
from handler.runtime.gateway.google_oauth import user_owner
from handler.runtime.integrations.mailbox.api import mailboxes_router
from handler.runtime.integrations.mailbox.gmail_archive import GmailArchive
from handler.runtime.integrations.mailbox.store import MailStore

from .conftest import message, part


async def test_automation_archive_is_idempotent_and_private_to_the_connected_owner(world):
    owner = user_owner("u")
    connection = await world.connect(owner=owner)
    mail_store = MailStore(world.store)
    gmail = GmailTools(world.oauth, workspace_for=lambda _: world.workspace,
                       client=world.oauth._client, owner_for=lambda ctx: user_owner(ctx.user_id))
    archive = GmailArchive(mail_store, world.oauth, gmail)
    gmail.archive = archive.record
    tools = {tool.name: tool.handler for tool in gmail.tools()}
    root = message("m1", "t1", subject="Delivery quote", parts=[
        part("text/plain", "Please quote.", part_id="0"),
        part("text/csv", filename="quote.csv", attachment_id="att", part_id="1", size=3),
    ])
    reply = message("m2", "t1", subject="Re: Delivery quote", parts=[
        part("text/plain", "Confirmed.\n\nOn Monday you wrote:\n> Please quote."),
    ], extra_headers={"In-Reply-To": "<m1@mail.test>"})
    draft = message("draft", "t1")
    draft["labelIds"] = ["DRAFT"]
    world.google.messages.update(m1=root, m2=reply, draft=draft)
    world.google.attachments["att"] = b"x,y"
    automation = replace(world.ctx, thread_key="automation:schedule-1")
    for user in (User("u", "Owner"), User("other", "Another admin", role="admin")):
        await world.store.create_user(user)
    app = FastAPI()
    app.include_router(mailboxes_router(SimpleNamespace(max_message_bytes=1024),
                                        mail_store, None, Authenticator(world.store, "local"),
                                        archive))
    own = {"Authorization": "Bearer local", "X-Handler-User": "u"}
    other = {"Authorization": "Bearer local", "X-Handler-User": "other"}
    route = "/api/mailboxes/conversations"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://local.test") as client:
        await tools["gmail_read_message"](world.ctx, {"message_id": "m1"})
        assert (await client.get(route, headers=own)).json()["threads"] == []
        assert not (await tools["gmail_search"](automation, {"query": "in:inbox"})).is_error
        assert not (await tools["gmail_read_thread"](automation, {"thread_id": "t1"})).is_error
        page = (await client.get(route, headers=own, params={"q": "delivery"})).json()
        mailbox, = page["mailboxes"]
        assert mailbox["provider"] == "gmail"
        thread, = page["threads"]
        assert thread["message_count"] == 2
        assert (await client.get(route, headers=other)).json()["mailboxes"] == []
        detail = f"/api/mailboxes/{mailbox['id']}/conversations/{thread['id']}"
        assert (await client.get(detail, headers=other)).status_code == 404
        messages = (await client.get(detail, headers=own)).json()["messages"]
        original = next(item for item in messages if item["attachments"])
        answer = next(item for item in messages if item["id"] != original["id"])
        assert answer["body_text"] == "Confirmed."
        assert answer["quoted_text"].endswith("> Please quote.")
        download = f"/api/mailboxes/{mailbox['id']}/messages/{original['id']}/attachments/0"
        assert (await client.get(download, headers=own)).content == b"x,y"
        assert (await client.get(download, headers=other)).status_code == 404
        await world.store.put_connection(replace(connection, external_ref="replacement@example.test"))
        assert (await client.get(detail, headers=own)).status_code == 404
        assert (await client.get(download, headers=own)).status_code == 404
