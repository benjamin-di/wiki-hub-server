"""Real lifecycle through HTTP/browser routes with disposable backend storage."""

import asyncio

import httpx
import pytest
from starlette.testclient import TestClient
from test_http_mcp import FixtureVerifier
from test_web import browser_app as browser_app
from test_web import csrf_headers, sign_in

from wiki_hub.lifecycle import safe_remove
from wiki_hub.server import create_app


@pytest.fixture
def removable_backend(service, monkeypatch):
    # Only the external repository adapter is fake. Public lifecycle methods,
    # state, locks, authorization, deadlines and local cleanup are real.
    def delete(_owner, slug, _identifier):
        safe_remove(service.forgejo.directory, slug + ".git")

    monkeypatch.setattr(service.forgejo, "delete_repository", delete, raising=False)
    return service


@pytest.mark.parametrize("previous", ["ready", "archived", "initializing"])
async def test_bearer_lifecycle_preserves_previous_state_and_reserves_purged_identity(
        removable_backend, settings, previous):
    service = removable_backend
    await service.create("owner", "handbook", "Handbook")
    await service.share("owner", "handbook", "stranger", "read")
    if previous == "archived":
        await service.archive("owner", "handbook", True)
    elif previous == "initializing":
        service.state.lifecycle_status("handbook", previous)
    app = create_app(settings, service, FixtureVerifier())
    headers = {"Authorization": "Bearer owner-token"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=settings.public_url,
                                 headers=headers) as client:
        response = await client.post("/api/wikis/handbook/trash")
        assert response.status_code == 200
        assert response.json()["pending"] is False
        assert response.json()["previous_status"] == previous
        deadline = response.json()["purge_at"]
        assert (await client.get("/api/wikis?include_archived=true")).json() == []
        [row] = (await client.get("/api/wikis?trash=true")).json()
        assert row["slug"] == "handbook" and row["purge_at"] == deadline
        assert (await client.get("/api/wikis/handbook/pages")).status_code == 403
        denied = await client.post("/api/wikis/handbook/restore",
                                   headers={"Authorization": "Bearer stranger-token"})
        assert denied.status_code == 403
        restored = await client.post("/api/wikis/handbook/restore")
        assert restored.status_code == 200 and restored.json()["status"] == previous
        assert restored.json()["pending"] is False
        assert (await client.get("/api/wikis?trash=true")).json() == []
        assert (await client.post("/api/wikis/handbook/trash")).status_code == 200
        purged = await client.request("DELETE", "/api/wikis/handbook", json={"confirm": "handbook"})
        assert purged.status_code == 200 and purged.json()["status"] == "purged"
        assert service.state.wiki("handbook") is None
        assert not service.git.repo("handbook").exists()
        assert not (service.forgejo.directory / "handbook.git").exists()
        # A lost deletion response is observable, without recreating any data.
        repeated = await client.request("DELETE", "/api/wikis/handbook", json={"confirm": "handbook"})
        assert repeated.status_code == 200 and repeated.json()["status"] == "purged"
        created = await client.post("/api/wikis", json={"slug": "handbook", "title": "Another wiki"})
        assert created.status_code == 409
        assert not (service.forgejo.directory / "handbook.git").exists()


def test_browser_trash_uses_real_backend_and_retains_current_grants(browser_app, removable_backend):
    app, identity = browser_app
    service = removable_backend
    asyncio.run(service.create("owner", "handbook", "Handbook"))
    asyncio.run(service.share("owner", "handbook", "reader", "read"))
    with TestClient(app, base_url=identity.settings.public_url) as client:
        sign_in(client, app, identity)
        assert "Delete wiki…" in client.get("/wikis/handbook/settings").text
        response = client.post("/ui/api/wikis/handbook/trash", headers=csrf_headers(client, app))
        assert response.status_code == 200 and response.json()["pending"] is False
        deadline = response.json()["purge_at"]
        assert 'class="wiki-title"' not in client.get("/").text
        trash = client.get("/trash")
        assert trash.status_code == 200 and deadline in trash.text
        assert "Handbook" in trash.text and "Restore" in trash.text
        assert client.get("/wikis/handbook").status_code == 403
        assert client.get("/ui/api/wikis/handbook/sources").status_code == 403
        restored = client.post("/ui/api/wikis/handbook/restore", headers=csrf_headers(client, app))
        assert restored.status_code == 200 and restored.json()["status"] == "ready"
        assert service.state.role("reader", "handbook") == "read"
        assert client.get("/wikis/handbook").status_code == 200
        assert "Trash is empty" in client.get("/trash").text
