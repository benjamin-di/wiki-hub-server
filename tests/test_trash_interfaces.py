"""Presentation contract tests; lifecycle storage and sealing belong to backend integration."""

import asyncio
import json
import time
from unittest.mock import AsyncMock

import httpx
import pytest
from starlette.testclient import TestClient
from test_http_mcp import FixtureVerifier
from test_web import browser_app as browser_app
from test_web import csrf_headers, sign_in

from wiki_hub import cli
from wiki_hub.gitstore import ContentError
from wiki_hub.server import create_app
from wiki_hub.service import Denied
from wiki_hub.web import trash_deadline


class TrashStub:
    """Synthetic service contract only: deliberately does not implement content sealing."""

    def __init__(self, service, monkeypatch):
        self.service = service
        self.previous = "ready"
        self.pending = False
        self.failure = None
        self.calls = []
        self.purge_at = int(time.time()) + 30 * 86400
        for name in ("trash", "restore", "purge", "list_trash"):
            monkeypatch.setattr(service, name, getattr(self, name), raising=False)

    def authorize(self, subject):
        self.service.require_active(subject)
        if subject != "owner":
            raise Denied("Only the owner can change Trash.")
        if self.failure:
            raise self.failure

    def status(self, status):
        with self.service.state.connect() as db:
            db.execute("UPDATE wikis SET status=? WHERE slug='starter'", (status,))

    async def trash(self, subject, slug):
        self.authorize(subject)
        self.calls.append(("trash", subject, slug))
        current = self.service.state.wiki(slug)["status"]
        if current not in {"trashed", "trashing"}:
            self.previous = current
        self.status("trashing" if self.pending else "trashed")
        return {"wiki": slug, "status": "trashing" if self.pending else "trashed", "pending": self.pending,
                "previous_status": self.previous, "purge_at": self.purge_at,
                "can_restore": self.service.state.wiki(slug)["owner"] == subject}

    async def restore(self, subject, slug):
        self.authorize(subject)
        self.calls.append(("restore", subject, slug))
        self.status("restoring" if self.pending else self.previous)
        return {"wiki": slug, "status": "restoring" if self.pending else self.previous, "pending": self.pending}

    async def purge(self, subject, slug, confirm):
        self.authorize(subject)
        if not isinstance(confirm, str) or confirm != slug:
            raise ContentError("Type the canonical wiki slug to confirm permanent deletion.")
        if self.service.state.wiki(slug)["status"] not in {"trashed", "purging"}:
            raise ContentError("Move the wiki to Trash first.")
        self.calls.append(("purge", subject, slug))
        self.status("purging" if self.pending else "purged")
        return {"wiki": slug, "status": "purging" if self.pending else "purged", "pending": self.pending}

    async def list_trash(self, subject):
        self.authorize(subject)
        row = self.service.state.wiki("starter")
        if row["status"] not in {"trashing", "trashed", "restoring", "purging"}:
            return []
        return [{"slug": "starter", "title": row["title"], "label": row["title"],
                 "status": row["status"], "pending": self.pending, "previous_status": self.previous,
                 "purge_at": self.purge_at}]


@pytest.fixture
def trash_web(browser_app, monkeypatch):
    app, identity = browser_app
    asyncio.run(app.state.service.create("owner", "starter", "Team handbook"))
    stub = TrashStub(app.state.service, monkeypatch)
    return app, identity, stub


async def test_bearer_trash_routes_and_exact_method_isolation(settings, service, monkeypatch):
    await service.create("owner", "starter", "Team handbook")
    stub = TrashStub(service, monkeypatch)
    app = create_app(settings, service, FixtureVerifier())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=settings.public_url) as client:
        headers = {"Authorization": "Bearer owner-token"}
        assert (await client.post("/api/wikis/starter/trash", json={})).status_code == 401
        for method in ("DELETE", "PATCH"):
            for path in ("/api/wikis", "/api/me", "/api/agents", "/api/users/status",
                         "/api/wikis/starter/archive", "/api/wikis/starter/trash", "/api/wikis/starter/restore"):
                response = await client.request(method, path, headers=headers, json={"confirm": "starter"})
                assert response.status_code == 405, (method, path, response.text)
        assert not stub.calls
        assert (await client.delete("/api/wikis/starter", headers=headers)).status_code == 400
        for confirm in (None, [], True, "other"):
            response = await client.request("DELETE", "/api/wikis/starter", headers=headers, json={"confirm": confirm})
            assert response.status_code == 400
        response = await client.post("/api/wikis/starter/trash", headers=headers)
        assert response.status_code == 200 and response.json()["status"] == "trashed"
        assert response.headers["Cache-Control"] == "no-store"
        listing = await client.get("/api/wikis?trash=true", headers=headers)
        assert listing.json()[0]["purge_at"] == stub.purge_at
        assert listing.headers["Cache-Control"] == "no-store"
        assert (await client.get("/api/wikis?trash=1", headers=headers)).status_code == 400
        stub.pending = True
        response = await client.post("/api/wikis/starter/restore", headers=headers)
        assert response.status_code == 202 and response.json()["pending"] is True
        stub.pending = False
        assert (await client.post("/api/wikis/starter/restore", headers=headers)).json()["status"] == "ready"
        assert (await client.post("/api/wikis/starter/trash", headers=headers)).status_code == 200
        response = await client.request("DELETE", "/api/wikis/starter", headers=headers, json={"confirm": "starter"})
        assert response.json()["status"] == "purged"
        for path in ("/api/wikis?trash=true", "/api/wikis/starter/trash", "/api/wikis/starter/restore"):
            response = await client.request("GET" if "?" in path else "POST", path,
                                            headers={"Authorization": "Bearer stranger-token"})
            assert response.status_code == 403


@pytest.mark.parametrize("method,path", [("POST", "/ui/api/wikis/starter/trash"),
                                         ("POST", "/ui/api/wikis/starter/restore"),
                                         ("DELETE", "/ui/api/wikis/starter")])
def test_browser_lifecycle_keeps_cookie_csrf_boundary(trash_web, method, path):
    app, identity, stub = trash_web
    with TestClient(app, base_url=identity.settings.public_url) as client:
        sign_in(client, app, identity)
        for headers in ({}, {"Authorization": "Bearer owner-token"}, {"Origin": "https://foreign.example.test"}):
            assert client.request(method, path, headers=headers, json={"confirm": "starter"}).status_code == 403
        assert not stub.calls
        assert client.post("/api/wikis/starter/trash", json={}).status_code == 401
        if method == "DELETE":
            stub.status("trashed")
        response = client.request(method, path, headers=csrf_headers(client, app), json={"confirm": "starter"})
        assert response.status_code == 200
        assert response.headers["Cache-Control"] == "no-store"


def test_web_trash_is_separate_metadata_only_and_owner_controlled(trash_web, monkeypatch):
    app, identity, stub = trash_web
    with TestClient(app, base_url=identity.settings.public_url) as client:
        sign_in(client, app, identity)
        settings = client.get("/wikis/starter/settings").text
        assert "Danger zone" in settings and "Delete wiki…" in settings and "Archive wiki…" in settings
        assert "Delete permanently…" not in settings
        client.post("/ui/api/wikis/starter/trash", headers=csrf_headers(client, app), json={})
        # Normal catalog exclusion works even with the old state list and an unsealed stub.
        assert 'class="wiki-title"' not in client.get("/").text
        for suffix in ("", "/access", "/settings"):
            assert client.get("/wikis/starter" + suffix).status_code == 403
        content = AsyncMock(side_effect=AssertionError("Trash must never load wiki content"))
        monkeypatch.setattr(app.state.service, "read_page", content)
        trash = client.get("/trash")
        assert trash.status_code == 200
        assert "Team handbook" in trash.text and "30 days remaining" in trash.text
        assert trash_deadline(stub.purge_at)["purge_time"] in trash.text
        assert "Restore" in trash.text and "Delete permanently…" in trash.text
        assert "ID and all its aliases stay reserved" in trash.text
        assert "reuse the title" in trash.text
        assert '/wikis/starter"' not in trash.text
        content.assert_not_called()
        assert client.get("/ui/api/wikis?trash=true").json()[0]["slug"] == "starter"
        for method in ("DELETE", "PATCH"):
            assert client.request(method, "/ui/api/wikis/starter/access", headers=csrf_headers(client, app),
                                  json={"confirm": "starter"}).status_code == 405


@pytest.mark.parametrize("previous", ["ready", "archived", "initializing"])
def test_browser_restore_returns_previous_state_without_reopen(trash_web, previous):
    app, identity, stub = trash_web
    stub.status(previous)
    with TestClient(app, base_url=identity.settings.public_url) as client:
        sign_in(client, app, identity)
        client.post("/ui/api/wikis/starter/trash", headers=csrf_headers(client, app), json={})
        response = client.post("/ui/api/wikis/starter/restore", headers=csrf_headers(client, app), json={})
        assert response.json()["status"] == previous
        assert [c[0] for c in stub.calls] == ["trash", "restore"]


def test_trashed_links_explain_deletion_only_to_existing_members(trash_web):
    app, identity, stub = trash_web
    app.state.service.state.set_grant("starter", "reader", "read")
    app.state.service.state.projected("starter", "reader")
    stub.status("trashed")
    with TestClient(app, base_url=identity.settings.public_url) as client:
        sign_in(client, app, identity, subject="reader")
        response = client.get("/wikis/starter")
        assert response.status_code == 403 and "deleted by its owner" in response.text
        assert "Team handbook" not in response.text
        for path in ("/ui/api/session?page=/wikis/starter", "/ui/api/wikis/starter/sources",
                     "/ui/api/wikis/starter/submission?id=unknown"):
            assert client.get(path).status_code == 403
    # A person without a grant learns neither the title nor deletion state.
    with TestClient(app, base_url=identity.settings.public_url) as client:
        sign_in(client, app, identity, subject="stranger")
        response = client.get("/wikis/starter")
        assert response.status_code == 403
        assert "deleted by its owner" not in response.text and "Team handbook" not in response.text


def test_instance_owner_trash_does_not_offer_restore_for_another_owner(trash_web):
    app, identity, stub = trash_web
    stub.status("trashed")
    with app.state.service.state.connect() as db:
        db.execute("UPDATE wikis SET owner='another-owner' WHERE slug='starter'")
    with TestClient(app, base_url=identity.settings.public_url) as client:
        sign_in(client, app, identity)
        response = client.get("/trash")
        assert response.status_code == 200 and "Team handbook" in response.text
        assert 'type="submit">Restore</button>' not in response.text
        assert "Delete permanently…" in response.text


def test_browser_purge_validation_and_pending_response(trash_web):
    app, identity, stub = trash_web
    with TestClient(app, base_url=identity.settings.public_url) as client:
        sign_in(client, app, identity)
        headers = csrf_headers(client, app)
        for confirm in (None, [], True, "wrong"):
            assert client.request("DELETE", "/ui/api/wikis/starter", headers=headers,
                                  json={"confirm": confirm}).status_code == 400
        assert client.request("DELETE", "/ui/api/wikis/starter", headers=headers,
                              json={"confirm": "starter"}).status_code == 400
        assert not stub.calls
        stub.pending = True
        response = client.post("/ui/api/wikis/starter/trash", headers=headers, json={})
        assert response.status_code == 202 and response.json()["pending"] is True
        # A backend may persist trashed while revocations are still pending.
        stub.status("trashed")
        assert "Retry move to Trash…" in client.get("/trash").text
        response = client.post("/ui/api/wikis/starter/restore", headers=headers, json={})
        assert response.status_code == 202 and response.json()["pending"] is True


@pytest.mark.parametrize("action,status", [("delete", "trashed"), ("restore", "archived"), ("purge", "purged")])
@pytest.mark.parametrize("pending", [False, True])
def test_cli_trash_commands_use_human_api_and_report_pending(tmp_path, monkeypatch, capsys, action, status, pending):
    store = cli.CredentialStore(tmp_path / "config")
    store.keyring = None
    store.set_server("https://wiki.example.test")
    store.put(cli.oauth_key(store.server()), {"access_token": "synthetic-secret", "expires_at": 1e20})

    def handle(request):
        assert request.method == ("DELETE" if action == "purge" else "POST")
        suffix = {"delete": "/trash", "restore": "/restore", "purge": ""}[action]
        assert request.url.path == "/api/wikis/starter" + suffix
        assert json.loads(request.content) == ({"confirm": "starter"} if action == "purge" else {})
        return httpx.Response(202 if pending else 200,
                              json={"wiki": "starter", "status": status, "pending": pending})

    client = cli.APIClient(store.server(), store, httpx.Client(transport=httpx.MockTransport(handle)))
    monkeypatch.setattr(cli, "CredentialStore", lambda: store)
    monkeypatch.setattr(cli, "APIClient", lambda *_args: client)
    assert cli.main([action, "starter"] + (["--confirm", "starter"] if action == "purge" else [])) == int(pending)
    output = capsys.readouterr()
    assert "pending" in output.out and "synthetic-secret" not in output.out + output.err
    assert ("completion has not been confirmed" in output.err) == pending


def test_cli_trash_listing_confirmation_and_failures(tmp_path, monkeypatch, capsys):
    store = cli.CredentialStore(tmp_path / "config")
    store.set_server("https://wiki.example.test")
    client = type("Caller", (), {})()
    calls = []

    def request(method, path, **kwargs):
        calls.append((method, path, kwargs))
        if method == "GET":
            return [{"slug": "starter", "purge_at": "2030-04-05T06:07:08+00:00"}]
        raise cli.CLIError("Unpublished edits block deletion. Ask their holder to publish or discard them.")

    client.request = request
    monkeypatch.setattr(cli, "CredentialStore", lambda: store)
    monkeypatch.setattr(cli, "APIClient", lambda *_args: client)
    assert cli.main(["list", "--trash"]) == 0
    assert calls == [("GET", "/api/wikis", {"params": {"trash": "true"}})]
    assert "2030-04-05T06:07:08+00:00" in capsys.readouterr().out
    assert cli.main(["purge", "starter", "--confirm", "wrong/invalid"]) == 1
    assert cli.main(["delete", "starter/restore"]) == 1
    assert len(calls) == 1
    assert cli.main(["delete", "starter"]) == 1
    assert "Unpublished edits" in capsys.readouterr().err


def test_deadline_preserves_seconds_and_handles_elapsed_retention():
    assert trash_deadline("2030-04-05T08:07:08+02:00")["purge_time"] == "2030-04-05T06:07:08+00:00"
    assert trash_deadline(0)["days_remaining"] == 0
    assert trash_deadline(None)["purge_time"] is None


@pytest.mark.parametrize("result", [None, [], {"wiki": "other", "status": "trashed", "pending": False},
                                    {"wiki": "starter", "status": "trashed"}])
def test_cli_unconfirmed_lifecycle_response_is_a_truthful_failure(tmp_path, monkeypatch, capsys, result):
    store = cli.CredentialStore(tmp_path / "config")
    store.set_server("https://wiki.example.test")
    client = type("Caller", (), {"request": lambda *_args, **_kwargs: result})()
    monkeypatch.setattr(cli, "CredentialStore", lambda: store)
    monkeypatch.setattr(cli, "APIClient", lambda *_args: client)
    assert cli.main(["delete", "starter"]) == 1
    assert "could not be confirmed" in capsys.readouterr().err
