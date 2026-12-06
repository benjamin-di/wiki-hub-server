"""Aliases preserve canonical lifecycle locks, storage and permanent reservations."""

import asyncio

import httpx
import pytest
from starlette.testclient import TestClient
from test_http_mcp import FixtureVerifier
from test_trash import backend as backend
from test_web import browser_app as browser_app
from test_web import csrf_headers, sign_in

from wiki_hub import cli
from wiki_hub.server import create_app
from wiki_hub.service import Denied
from wiki_hub.state import AccessConflict, State


async def name_twice(service):
    await service.create("owner", "handbook", "Handbook")
    await service.short_name("owner", "handbook", short_name="notes", expected_short_name="handbook",
                             expected_name_version=0)
    await service.short_name("owner", "notes", short_name="guide", expected_short_name="notes",
                             expected_name_version=1)


async def test_bearer_alias_lifecycle_reserves_all_names_and_retries_only_canonical_tombstone(backend, settings):
    await name_twice(backend)
    await backend.share("owner", "notes", "stranger", "read")
    app = create_app(settings, backend, FixtureVerifier())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=settings.public_url,
                                 headers={"Authorization": "Bearer owner-token"}) as client:
        deleted = await client.post("/api/wikis/notes/trash")
        assert deleted.status_code == 200
        assert deleted.json()["wiki"] == "handbook" and deleted.json()["requested_name"] == "notes"
        [row] = (await client.get("/api/wikis?trash=true")).json()
        assert (row["slug"], row["short_name"], row["name_version"]) == ("handbook", "guide", 2)
        for name in ("handbook", "notes", "guide"):
            assert (await client.get(f"/api/wikis/{name}/pages")).status_code == 403
        restored = await client.post("/api/wikis/guide/restore")
        assert restored.status_code == 200 and restored.json()["wiki"] == "handbook"
        assert backend.state.role("stranger", "handbook") == "read"
        assert backend.git.repo("handbook").exists() and not backend.git.repo("guide").exists()
        await client.post("/api/wikis/guide/trash")
        wrong = await client.request("DELETE", "/api/wikis/notes", json={"confirm": "notes"})
        assert wrong.status_code == 400
        purged = await client.request("DELETE", "/api/wikis/notes", json={"confirm": "handbook"})
        assert purged.status_code == 200 and purged.json()["wiki"] == "handbook"
        assert not backend.git.repo("handbook").exists()
        assert (await client.request("DELETE", "/api/wikis/handbook",
                                     json={"confirm": "handbook"})).status_code == 200
        assert (await client.request("DELETE", "/api/wikis/notes",
                                     json={"confirm": "notes"})).status_code == 403
    reopened = State(settings.state_dir)
    for name in ("handbook", "notes", "guide"):
        assert reopened.resolve_name(name) is None and reopened.name_reserved(name)
        with pytest.raises(AccessConflict):
            await backend.create("owner", name, "Replacement")
    assert not (backend.forgejo.directory / "guide.git").exists()


async def test_alias_lifecycle_authority_is_current_and_uses_canonical_locks(backend):
    await name_twice(backend)
    await backend.share("owner", "handbook", "manager", "admin")
    with pytest.raises(Denied):
        await backend.trash("manager", "notes")
    seen = []
    original = backend.access_lock

    def lock(slug):
        seen.append(slug)
        return original(slug)

    backend.access_lock = lock
    await backend.trash("owner", "guide")
    with pytest.raises(Denied):
        await backend.restore("manager", "notes")
    await backend.restore("owner", "notes")
    assert seen and set(seen) == {"handbook"}


def test_browser_alias_lifecycle_and_tombstone_retry(browser_app, backend):
    app, identity = browser_app
    asyncio.run(name_twice(backend))
    with TestClient(app, base_url=identity.settings.public_url) as client:
        sign_in(client, app, identity)
        assert client.get("/wikis/notes/settings").status_code == 200
        deleted = client.post("/ui/api/wikis/notes/trash", headers=csrf_headers(client, app))
        assert deleted.status_code == 200 and deleted.json()["wiki"] == "handbook"
        restored = client.post("/ui/api/wikis/guide/restore", headers=csrf_headers(client, app))
        assert restored.status_code == 200 and restored.json()["wiki"] == "handbook"
        client.post("/ui/api/wikis/notes/trash", headers=csrf_headers(client, app))
        for _ in range(2):
            result = client.request("DELETE", "/ui/api/wikis/handbook", headers=csrf_headers(client, app),
                                    json={"confirm": "handbook"})
            assert result.status_code == 200 and result.json()["status"] == "purged"


@pytest.mark.parametrize("action,status", [("delete", "trashed"), ("restore", "ready"), ("purge", "purged")])
def test_cli_alias_lifecycle_accepts_bound_canonical_response(tmp_path, monkeypatch, action, status):
    store = cli.CredentialStore(tmp_path / "config")
    store.set_server("https://wiki.example.test")
    calls = []

    def request(method, path, **kwargs):
        calls.append((method, path, kwargs))
        return {"wiki": "handbook", "requested_name": "notes", "status": status, "pending": False}

    client = type("Caller", (), {"request": staticmethod(request)})()
    monkeypatch.setattr(cli, "CredentialStore", lambda: store)
    monkeypatch.setattr(cli, "APIClient", lambda *_args: client)
    args = [action, "notes"] + (["--confirm", "handbook"] if action == "purge" else [])
    assert cli.main(args) == 0
    assert calls[0][1].startswith("/api/wikis/notes")
    if action == "purge":
        assert calls[0][2] == {"json": {"confirm": "handbook"}}


@pytest.mark.parametrize("trashed", [False, True])
async def test_unauthorized_lifecycle_requests_cannot_probe_aliases_or_canonical_targets(backend, settings, trashed):
    await name_twice(backend)
    if trashed:
        await backend.trash("owner", "handbook")
    app = create_app(settings, backend, FixtureVerifier())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=settings.public_url,
                                 headers={"Authorization": "Bearer stranger-token"}) as client:
        for name in ("handbook", "notes", "unknown"):
            for action in ("trash", "restore"):
                response = await client.post(f"/api/wikis/{name}/{action}")
                assert response.status_code == 403 and response.json() == {"error": "No access to this wiki."}
            for confirm in ("handbook", "notes", "unknown", None):
                response = await client.request("DELETE", f"/api/wikis/{name}", json={"confirm": confirm})
                assert response.status_code == 403 and response.json() == {"error": "No access to this wiki."}
