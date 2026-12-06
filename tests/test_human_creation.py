"""Every active person can start a private collection without operator authority."""

import asyncio

import httpx
import pytest
from starlette.testclient import TestClient
from test_aliases_api import Humans
from test_web import browser_app as browser_app
from test_web import csrf_headers, sign_in

from wiki_hub.forgejo import ForgejoError
from wiki_hub.server import create_app
from wiki_hub.service import Denied
from wiki_hub.state import AccessConflict


async def test_person_creates_private_wiki_and_shares_it_explicitly(service):
    created = await service.create("reader", "notebook", "Notebook")
    assert created == {"slug": "notebook", "title": "Notebook", "status": "ready"}
    assert service.state.wiki("notebook")["owner"] == "reader"
    assert service.state.grants("notebook") == []
    assert "Notebook" in (await service.read_page("reader", "notebook", "wiki/index.md"))["content"]
    for subject in ("owner", "stranger"):
        assert await service.list_wikis(subject) == []
        with pytest.raises(Denied):
            await service.read_page(subject, "notebook", "wiki/index.md")
    with pytest.raises(AccessConflict):
        await service.create("stranger", "notebook", "Another notebook")
    assert await service.create("reader", "notebook", "Notebook") == created
    await service.share("reader", "notebook", "stranger", "read")
    assert await service.read_page("stranger", "notebook", "wiki/index.md")


async def test_person_recovers_their_own_initializing_wiki(service, monkeypatch):
    seed = service.git.seed

    def interrupted(*args):
        raise ForgejoError("Interrupted seed")

    monkeypatch.setattr(service.git, "seed", interrupted)
    with pytest.raises(ForgejoError):
        await service.create("reader", "notebook", "Notebook")
    assert service.state.wiki("notebook")["status"] == "initializing"
    monkeypatch.setattr(service.git, "seed", seed)
    assert (await service.create("reader", "notebook", "Notebook"))["status"] == "ready"


@pytest.mark.parametrize("owner", ["owner", "stranger"])
async def test_person_cannot_create_for_another_owner(service, owner):
    with pytest.raises(Denied):
        await service.create("reader", "notebook", "Notebook", owner=owner)
    assert service.state.wiki("notebook") is None
    assert service.state.creation_claim("notebook") is None


@pytest.mark.parametrize("suspended", [False, True])
async def test_pending_or_suspended_person_cannot_create(service, suspended):
    service.state.set_user_status("reader", suspended)
    with pytest.raises(Denied):
        await service.create("reader", "notebook", "Notebook")
    assert service.state.creation_claim("notebook") is None


async def test_suspension_while_waiting_to_create_prevents_provisioning(service):
    async with service.copy_lock:
        pending = asyncio.create_task(service.create("reader", "notebook", "Notebook"))
        await asyncio.sleep(0)
        service.state.set_user_status("reader", True)
    with pytest.raises(Denied):
        await pending
    assert service.state.creation_claim("notebook") is None


def test_signed_in_person_sees_create_and_gets_a_private_wiki(browser_app):
    app, identity = browser_app
    with TestClient(app, base_url=identity.settings.public_url) as client:
        assert client.post("/ui/api/wikis", json={"slug": "notebook", "title": "Notebook"}).status_code == 401
        assert sign_in(client, app, identity, "reader").status_code == 303
        home = client.get("/")
        assert 'id="create-open"' in home.text and 'id="create-dialog"' in home.text
        assert "General" in home.text and "Owned by you" in home.text
        payload = {"slug": "notebook", "title": "Notebook", "owner": "owner"}
        assert client.post("/ui/api/wikis", json=payload).status_code == 403
        created = client.post("/ui/api/wikis", headers=csrf_headers(client, app), json=payload)
        assert created.status_code == 201, created.json()
        assert app.state.service.state.wiki("notebook")["owner"] == "reader"
        assert client.get("/wikis/notebook").status_code == 200
        assert 'href="/administration"' not in client.get("/").text
        assert client.get("/administration").status_code == 403
    assert asyncio.run(app.state.service.list_wikis("owner")) == []


async def test_bearer_creation_uses_callers_ownership_and_denies_impersonation(service, settings):
    app = create_app(settings, service, Humans())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=settings.public_url) as client:
        payload = {"slug": "notebook", "title": "Notebook"}
        assert (await client.post("/api/wikis", json=payload)).status_code == 401
        client.headers["Authorization"] = "Bearer reader"
        assert (await client.post("/api/wikis", json={**payload, "owner": "owner"})).status_code == 403
        created = await client.post("/api/wikis", json=payload)
        assert created.status_code == 201, created.json()
        assert service.state.wiki("notebook")["owner"] == "reader"
        assert (await client.get("/api/wikis/notebook/pages")).status_code == 200
        client.headers["Authorization"] = "Bearer owner"
        assert (await client.get("/api/wikis")).json() == []
        assert (await client.get("/api/wikis/notebook/pages")).status_code == 403
