from datetime import timedelta

import httpx
from fastapi import FastAPI

from handler.runtime.artifacts import ArtifactStore, artifact_block
from handler.runtime.auth import Authenticator
from handler.runtime.context import RunContext
from handler.runtime.file_links import FileLinks, file_links_router, token_hash
from handler.runtime.files import LocalFileStore
from handler.runtime.tenancy.host import TenantHost
from handler.runtime.tools.files import FileTools
from handler.runtime.types import utcnow


async def test_shared_file_link_opens_without_sign_in(world):
    artifacts = ArtifactStore(LocalFileStore(world.tmp_path / "durable"))
    links = FileLinks(world.store, artifacts, tenant="main", base_url="https://crontal.test")
    tool = FileTools(lambda _: world.tmp_path / "workspace", artifacts, links=links).tools()[0]
    result = await tool.handler(RunContext("r", "chat:alice:c", "alice", "alice"), {
        "path": "报价.md", "visibility": "shared", "content": "# Quote"})
    url = result.content["download_url"]
    assert url.startswith("https://crontal.test/f/main.")
    assert artifact_block(result.content)["url"] == url  # reaches channel attachments
    token = url.rsplit("/", 1)[1]
    # The host front routes `/f/<tenant>.<secret>` to the token's tenant.
    assert TenantHost._route({"type": "http", "path": f"/f/{token}", "root_path": ""})[0] == "main"

    app = FastAPI()
    app.include_router(file_links_router(lambda: links, Authenticator(world.store)))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://test") as client:
        page = await client.get(f"/f/{token}")
        assert page.status_code == 200 and "报价.md" in page.text and "Download" in page.text
        assert (await links.store.by_hash(token_hash(token))).download_count == 0  # previews

        response = await client.get(f"/f/{token}/download",
                                    headers={"user-agent": "phone", "x-forwarded-for": "1.2.3.4"})
        assert response.status_code == 200 and response.content == b"# Quote"
        assert response.headers["content-disposition"].startswith("attachment;")
        for header, value in (("x-content-type-options", "nosniff"),
                              ("cache-control", "private, no-store"),
                              ("referrer-policy", "no-referrer")):
            assert response.headers[header] == value
        link = await links.store.by_hash(token_hash(token))
        assert link.download_count == 1 and link.last_downloaded_at
        audit = [e for e in await world.store.list_audit() if e.action == "file.download"]
        assert audit and "ip=1.2.3.4" in audit[0].args_preview

        # Listing and revoking: the owner sees it, another member cannot revoke it.
        owner_list = await client.get("/api/file-links", headers=world.h("alice"))
        assert [entry["id"] for entry in owner_list.json()] == [link.id]
        assert (await client.get("/api/file-links", headers=world.h("bob"))).json() == []
        revoke = f"/api/file-links/{link.id}/revoke"
        assert (await client.post(revoke, headers=world.h("bob"))).status_code == 404

        # A second link, expired; then revoke the first: all look like unknown tokens.
        expired = (await links.create(link.file_id, "报价.md", "alice"))["url"].rsplit("/", 1)[1]
        await links.store._execute("UPDATE file_links SET expires_at = ? WHERE token_hash = ?",
                                   ((utcnow() - timedelta(seconds=1)).isoformat(),
                                    token_hash(expired)))
        assert (await client.post(revoke, headers=world.h("alice"))).json() == {"revoked": True}
        unknown = "main." + "A" * 43
        answers = [await client.get(f"/f/{t}{suffix}") for t in (token, expired, unknown)
                   for suffix in ("", "/download")]
        assert {r.status_code for r in answers} == {404}
        assert len({r.text for r in answers}) == 1
        assert (await links.store.by_hash(token_hash(token))).download_count == 1
