"""Real OIDC signatures, fake endpoints and disposable repositories; no live accounts."""

import asyncio
import hashlib
import re
import shutil
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from threading import Event
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import httpx2 as httpx
import pytest
from joserfc import jwk, jwt
from starlette.requests import Request
from starlette.testclient import TestClient

from wiki_hub.auth import create_verifier
from wiki_hub.forgejo import ForgejoError
from wiki_hub.server import create_app
from wiki_hub.state import AccessConflict, State
from wiki_hub.web_state import BrowserState


class FakeIdentity:
    def __init__(self, settings):
        self.settings = settings
        self.key = jwk.RSAKey.generate_key(2048, parameters={"kid": "browser-test"})
        self.nonce = ""
        self.subject = "owner"
        self.id_changes = {}
        self.access_changes = {}
        self.token_calls = []
        self.directory_calls = []
        self.directory_down = False
        self.groups = None
        self.users = {
            "owner": {"id": "owner", "displayName": "Alex Morgan", "username": "alex", "disabled": False,
                      "email": "alex@example.com", "userGroups": []},
            "reader": {"id": "reader", "displayName": "Sam Rivera", "username": "sam", "disabled": False,
                       "email": "sam@example.com", "userGroups": [{"id": "wiki-users"}]},
            "disabled": {"id": "disabled", "displayName": "Disabled person", "username": "disabled",
                         "disabled": True, "email": "disabled@example.com"},
        }

    def sign(self, claims, typ="JWT"):
        return jwt.encode({"alg": "RS256", "typ": typ, "kid": "browser-test"}, claims, self.key)

    def tokens(self):
        now = int(time.time())
        access = {"iss": self.settings.oidc_issuer, "aud": self.settings.oidc_audience, "sub": self.subject,
                  "client_id": self.settings.web_client_id, "scope": "openid wiki:access", "iat": now, "exp": now + 900}
        access.update(self.access_changes)
        identity = {"iss": self.settings.oidc_issuer, "aud": self.settings.web_client_id, "sub": self.subject,
                    "nonce": self.nonce, "iat": now, "exp": now + 900, "name": "Alex Morgan",
                    "email": "alex@example.com"}
        identity.update(self.id_changes)
        return {"access_token": self.sign(access, "at+jwt"), "id_token": self.sign(identity),
                "token_type": "Bearer", "expires_in": 900, "refresh_token": "synthetic-refresh-token"}

    def handle(self, request):
        path = request.url.path
        if path == "/.well-known/openid-configuration":
            return httpx.Response(200, json={
                "issuer": self.settings.oidc_issuer,
                "authorization_endpoint": self.settings.oidc_issuer + "/authorize",
                "token_endpoint": self.settings.oidc_issuer + "/token",
                "jwks_uri": self.settings.oidc_issuer + "/jwks",
            })
        if path == "/jwks":
            return httpx.Response(200, json={"keys": [self.key.as_dict(private=False)]})
        if path == "/token":
            data = parse_qs(request.content.decode())
            self.token_calls.append(data)
            assert data["resource"] == [self.settings.oidc_audience]
            assert request.headers["authorization"].startswith("Basic ")
            if data["grant_type"] == ["authorization_code"]:
                assert len(data["code_verifier"][0]) >= 43
                assert data["redirect_uri"] == [self.settings.public_url + "/auth/callback"]
            return httpx.Response(200, json=self.tokens())
        if path.startswith("/api/"):
            assert request.headers["x-api-key"] == "synthetic-directory-key"
            self.directory_calls.append(path)
            if self.directory_down:
                return httpx.Response(503, text="synthetic-private-diagnostic")
            if path == "/api/oidc/clients/wiki-web":
                return httpx.Response(200, json={"isGroupRestricted": self.groups is not None,
                                               "allowedUserGroups": [{"id": group} for group in self.groups or []]})
            if path == "/api/users":
                return httpx.Response(200, json={"data": list(self.users.values())})
            identifier = path.removeprefix("/api/users/")
            if identifier in self.users:
                return httpx.Response(200, json=self.users[identifier])
            return httpx.Response(404, json={})
        raise AssertionError("Unexpected fake identity endpoint: " + path)


@pytest.fixture
def browser_app(settings, service):
    settings = replace(settings, web_client_id="wiki-web", web_client_secret="synthetic-web-client-secret",
                       web_session_key="synthetic-session-key-32-characters-minimum",
                       directory_url="https://id.example.test", directory_api_key="synthetic-directory-key")
    service.settings = settings
    identity = FakeIdentity(settings)
    verifier = create_verifier(settings)
    verifier._fetch_jwks = AsyncMock(return_value={"keys": [identity.key.as_dict(private=False)]})
    app = create_app(settings, service, verifier, web_transport=httpx.MockTransport(identity.handle))
    return app, identity


def sign_in(client, app, identity, subject="owner", return_to="/"):
    identity.subject = subject
    login = client.get("/auth/login", params={"return_to": return_to}, follow_redirects=False)
    assert login.status_code == 303
    params = parse_qs(urlsplit(login.headers["location"]).query)
    assert params["code_challenge_method"] == ["S256"]
    assert params["resource"] == [app.state.web.settings.oidc_audience]
    identity.nonce = params["nonce"][0]
    return client.get("/auth/callback", params={"code": "synthetic-code", "state": params["state"][0]},
                      follow_redirects=False)


def csrf_headers(client, app):
    web = app.state.web
    session = web.store.session(client.cookies[web.cookie], web.settings.oidc_issuer)
    return {"Origin": web.settings.public_url, "X-CSRF-Token": session["csrf"]}


def change(client, app, subject, role, **extra):
    snapshot = client.get("/ui/api/wikis/starter/access").json()
    return client.post("/ui/api/wikis/starter/access", headers=csrf_headers(client, app), json={
        "subject": subject, "role": role, "version": snapshot["version"],
        "operation_id": "browser-operation-" + str(time.time_ns()), **extra,
    })


@pytest.mark.parametrize("path", [
    "/", "/trash", "/creation-attempts", "/connections", "/agents", "/administration",
    "/wikis/starter", "/wikis/starter/access", "/wikis/starter/settings",
])
def test_signed_out_pages_start_login_and_preserve_return_path(browser_app, path):
    app, identity = browser_app
    with TestClient(app, base_url=identity.settings.public_url) as client:
        response = client.get(path, follow_redirects=False)
        assert response.status_code == 303
        assert response.headers["cache-control"] == "no-store"
        login = urlsplit(response.headers["location"])
        assert login.path == "/auth/login" and not login.netloc
        assert parse_qs(login.query)["return_to"] == [path]
        response = client.get(response.headers["location"], follow_redirects=False)
        assert response.status_code == 303
        provider = urlsplit(response.headers["location"])
        assert provider.scheme + "://" + provider.netloc == identity.settings.oidc_issuer
        params = parse_qs(provider.query)
        identity.nonce = params["nonce"][0]
        response = client.get("/auth/callback", params={"code": "synthetic-code", "state": params["state"][0]},
                              follow_redirects=False)
        assert response.status_code == 303 and response.headers["location"] == path
        home = client.get("/", follow_redirects=False)
        assert home.status_code == 200 and "location" not in home.headers


@pytest.mark.parametrize("path", ["/", "/auth/login", "/auth/signed-out"])
def test_unconfigured_browser_keeps_setup_explanation(settings, service, path):
    app = create_app(settings, service, create_verifier(settings))
    with TestClient(app, base_url=settings.public_url) as client:
        response = client.get(path, follow_redirects=False)
        assert response.status_code == 200 and "location" not in response.headers
        assert "Browser sign-in needs configuration" in response.text
        assert "Sign in again" not in response.text


@pytest.mark.parametrize("path", ["/ui/api/session", "/ui/api/wikis", "/api/wikis"])
def test_signed_out_apis_remain_json_unauthorized(browser_app, path):
    app, identity = browser_app
    with TestClient(app, base_url=identity.settings.public_url) as client:
        response = client.get(path, follow_redirects=False)
        assert response.status_code == 401 and "location" not in response.headers
        assert response.headers["content-type"].startswith("application/json")


@pytest.mark.parametrize("completion_order", [(0, 1), (1, 0)])
def test_overlapping_automatic_logins_are_independent(browser_app, completion_order):
    app, identity = browser_app
    asyncio.run(app.state.service.create("owner", "starter", "Team handbook"))
    with TestClient(app, base_url=identity.settings.public_url) as client:
        pending = []
        for path in ("/", "/connections"):
            page = client.get(path, follow_redirects=False)
            login = client.get(page.headers["location"], follow_redirects=False)
            pending.append((path, parse_qs(urlsplit(login.headers["location"]).query)))
        first_headers = None
        for index in completion_order:
            path, params = pending[index]
            identity.nonce = params["nonce"][0]
            response = client.get("/auth/callback", params={"code": "synthetic-code", "state": params["state"][0]},
                                  follow_redirects=False)
            assert response.status_code == 303 and response.headers["location"] == path
            page = client.get(path)
            if first_headers is None:
                first_headers = {"Origin": identity.settings.public_url, "X-CSRF-Token":
                                 re.search(r'name="csrf-token" content="([^"]+)"', page.text)[1]}
        assert client.get("/ui/api/session").status_code == 200
        snapshot = client.get("/ui/api/wikis/starter/access").json()
        changed = client.post("/ui/api/wikis/starter/access", headers=first_headers, json={
            "subject": "reader", "role": "read", "version": snapshot["version"],
            "operation_id": "overlapping-tab-change"})
        assert changed.status_code == 200, changed.json()
        assert app.state.service.state.role("reader", "starter") == "read"
        assert client.post("/auth/logout", headers=first_headers, json={}).status_code == 200
        assert client.get("/ui/api/session").status_code == 401


def test_delayed_automatic_entry_keeps_the_first_tabs_session_usable(browser_app):
    app, identity = browser_app
    web = app.state.web
    asyncio.run(app.state.service.create("owner", "starter", "Team handbook"))
    with TestClient(app, base_url=identity.settings.public_url) as client:
        entries = [client.get(path, follow_redirects=False).headers["location"] for path in ("/", "/connections")]
        login = client.get(entries[0], follow_redirects=False)
        params = parse_qs(urlsplit(login.headers["location"]).query)
        identity.nonce = params["nonce"][0]
        assert client.get("/auth/callback", params={"code": "synthetic-code", "state": params["state"][0]},
                          follow_redirects=False).status_code == 303
        first = client.get("/")
        headers = {"Origin": identity.settings.public_url, "X-CSRF-Token":
                   re.search(r'name="csrf-token" content="([^"]+)"', first.text)[1]}
        identifier = client.cookies[web.cookie]
        delayed = client.get(entries[1], follow_redirects=False)
        assert delayed.status_code == 303 and delayed.headers["location"] == "/connections"
        assert delayed.headers["cache-control"] == "no-store"
        second = client.get(delayed.headers["location"])
        assert second.status_code == 200
        assert re.search(r'name="csrf-token" content="([^"]+)"', second.text)[1] == headers["X-CSRF-Token"]
        assert client.cookies[web.cookie] == identifier
        assert len(identity.token_calls) == 1
        snapshot = client.get("/ui/api/wikis/starter/access").json()
        changed = client.post("/ui/api/wikis/starter/access", headers=headers, json={
            "subject": "reader", "role": "read", "version": snapshot["version"],
            "operation_id": "delayed-entry-change"})
        assert changed.status_code == 200, changed.json()
        assert app.state.service.state.role("reader", "starter") == "read"
        assert client.post("/auth/logout", headers=headers, json={}).status_code == 200
        assert client.get("/ui/api/session").status_code == 401


@pytest.mark.parametrize("return_to,expected", [
    ("/connections", "/connections"), ("//other.example.test", "/"), ("/auth/login", "/"),
])
def test_authenticated_automatic_entry_only_returns_to_local_ui_pages(browser_app, return_to, expected):
    app, identity = browser_app
    with TestClient(app, base_url=identity.settings.public_url) as client:
        assert sign_in(client, app, identity).status_code == 303
        response = client.get("/auth/login", params={"automatic": "1", "return_to": return_to},
                              follow_redirects=False)
        assert response.status_code == 303 and response.headers["location"] == expected
        assert client.get(response.headers["location"]).status_code == 200
        assert len(identity.token_calls) == 1


@pytest.mark.parametrize("invalidated", ["expired", "idle", "revoked"])
def test_automatic_entry_with_an_invalid_session_starts_sign_in(browser_app, invalidated):
    app, identity = browser_app
    web = app.state.web
    with TestClient(app, base_url=identity.settings.public_url) as client:
        assert sign_in(client, app, identity).status_code == 303
        if invalidated == "revoked":
            web.store.delete_session(client.cookies[web.cookie])
        else:
            with web.store.state.connect() as db:
                column = "expires" if invalidated == "expired" else "touched"
                db.execute(f"UPDATE browser_sessions SET {column}=0")
        response = client.get("/auth/login?automatic=1&return_to=%2Fconnections", follow_redirects=False)
        assert response.status_code == 303
        assert response.headers["location"].startswith(identity.settings.oidc_issuer + "/authorize?")


def test_automatic_entry_keeps_account_suspension_checks(browser_app):
    app, identity = browser_app
    with TestClient(app, base_url=identity.settings.public_url) as client:
        assert sign_in(client, app, identity, subject="reader").status_code == 303
        app.state.service.state.set_user_status("reader", True)
        response = client.get("/auth/login?automatic=1&return_to=%2Fconnections")
        assert response.status_code == 403 and "You do not have access to this page." in response.text
        assert len(identity.token_calls) == 1


@pytest.mark.parametrize("pause_at", ["request", "response", "refresh"])
def test_logout_survives_an_inflight_page_redirect(browser_app, monkeypatch, pause_at):
    app, identity = browser_app
    web = app.state.web
    entered, release, armed = Event(), Event(), Event()
    refresh = web.identity.refresh

    async def delayed_refresh(token, subject):
        if armed.is_set():
            entered.set()
            assert await asyncio.to_thread(release.wait, 10)
        return await refresh(token, subject)

    async def delayed_app(scope, receive, send):
        if armed.is_set() and scope.get("path") == "/connections" and pause_at == "request":
            entered.set()
            assert await asyncio.to_thread(release.wait, 10)

        async def delayed_send(message):
            if (armed.is_set() and scope.get("path") == "/connections" and pause_at == "response"
                    and message["type"] == "http.response.start"):
                entered.set()
                assert await asyncio.to_thread(release.wait, 10)
            await send(message)
        await app(scope, receive, delayed_send)

    if pause_at == "refresh":
        monkeypatch.setattr(web.identity, "refresh", delayed_refresh)
    with TestClient(delayed_app, base_url=identity.settings.public_url) as client:
        assert sign_in(client, app, identity).status_code == 303
        headers = csrf_headers(client, app)
        identifier = client.cookies[web.cookie]
        if pause_at == "response":
            web.store.delete_session(identifier)
        elif pause_at == "refresh":
            session = web.store.session(identifier, identity.settings.oidc_issuer)
            web.store.update_session(identifier, {**session["token"], "expires_at": time.time() + 10}, session["csrf"])
        armed.set()
        with ThreadPoolExecutor(max_workers=1) as pool:
            navigation = pool.submit(client.get, "/connections", follow_redirects=False)
            try:
                assert entered.wait(10)
                assert client.post("/auth/logout", headers=headers, json={}).status_code == 200
                assert client.get("/ui/api/session").status_code == 401
            finally:
                release.set()
                page = navigation.result(timeout=10)
        armed.clear()
        assert page.status_code == 303
        entry = client.get(page.headers["location"], follow_redirects=False)
        if entry.status_code == 303:
            params = parse_qs(urlsplit(entry.headers["location"]).query)
            identity.nonce = params["nonce"][0]
            client.get("/auth/callback", params={"code": "synthetic-code", "state": params["state"][0]},
                       follow_redirects=False)
        assert client.get("/ui/api/session").status_code == 401
        assert entry.status_code == 200 and "You’re signed out of Wiki Hub." in entry.text
        assert 'href="/auth/login?return_to=%2Fconnections"' in entry.text
        assert sign_in(client, app, identity, return_to="/connections").headers["location"] == "/connections"


def test_overlapping_callbacks_share_a_session_before_the_first_cookie_arrives(browser_app, monkeypatch):
    app, identity = browser_app
    web = app.state.web
    entered, release = Event(), Event()
    exchange = web.identity.exchange
    first_state = None

    async def delayed_exchange(code, transaction):
        if transaction["state"] == first_state:
            entered.set()
            assert await asyncio.to_thread(release.wait, 10)
        identity.nonce = transaction["nonce"]
        return await exchange(code, transaction)

    monkeypatch.setattr(web.identity, "exchange", delayed_exchange)
    with TestClient(app, base_url=identity.settings.public_url) as client:
        login = client.get("/auth/login", follow_redirects=False)
        first = parse_qs(urlsplit(login.headers["location"]).query)
        first_state = first["state"][0]
        first_cookies = {"Cookie": "; ".join(f"{key}={value}" for key, value in client.cookies.items())}
        with ThreadPoolExecutor(max_workers=1) as pool:
            callback = pool.submit(client.get, "/auth/callback", params={
                "code": "synthetic-first", "state": first_state}, headers=first_cookies, follow_redirects=False)
            try:
                assert entered.wait(10)
                assert sign_in(client, app, identity).status_code == 303
                headers = csrf_headers(client, app)
                identifier = client.cookies[web.cookie]
            finally:
                release.set()
                response = callback.result(timeout=10)
        assert response.status_code == 303
        assert client.cookies[web.cookie] == identifier
        assert client.post("/auth/logout", headers=headers, json={}).status_code == 200
        assert client.get("/ui/api/session").status_code == 401


@pytest.mark.parametrize("second_subject,second_sid", [("reader", ""), ("owner", "another-provider-session")])
def test_overlapping_logins_do_not_share_different_identities_or_provider_sessions(
        browser_app, second_subject, second_sid):
    app, identity = browser_app
    web = app.state.web
    with TestClient(app, base_url=identity.settings.public_url) as client:
        pending = [parse_qs(urlsplit(client.get("/auth/login", follow_redirects=False).headers["location"]).query)
                   for _ in range(2)]
        identity.nonce = pending[0]["nonce"][0]
        assert client.get("/auth/callback", params={"code": "synthetic-first", "state": pending[0]["state"][0]},
                          follow_redirects=False).status_code == 303
        first = client.cookies[web.cookie]
        first_headers = csrf_headers(client, app)
        identity.subject = second_subject
        identity.id_changes["sid"] = second_sid
        identity.nonce = pending[1]["nonce"][0]
        assert client.get("/auth/callback", params={"code": "synthetic-second", "state": pending[1]["state"][0]},
                          follow_redirects=False).status_code == 303
        assert client.cookies[web.cookie] != first
        session = web.store.session(client.cookies[web.cookie], identity.settings.oidc_issuer)
        assert session["subject"] == second_subject and session["sid"] == second_sid
        assert client.post("/auth/logout", headers=first_headers, json={}).status_code == 403
        assert client.post("/auth/logout", headers=csrf_headers(client, app), json={}).status_code == 200


@pytest.mark.parametrize("abandoned_sibling", [False, True])
def test_explicit_reauthentication_rotates_with_an_abandoned_sibling(browser_app, abandoned_sibling):
    app, identity = browser_app
    web = app.state.web
    with TestClient(app, base_url=identity.settings.public_url) as client:
        first = parse_qs(urlsplit(client.get("/auth/login", follow_redirects=False).headers["location"]).query)
        if abandoned_sibling:
            assert client.get("/auth/login", follow_redirects=False).status_code == 303
        identity.nonce = first["nonce"][0]
        assert client.get("/auth/callback", params={"code": "synthetic-first", "state": first["state"][0]},
                          follow_redirects=False).status_code == 303
        identifier, headers = client.cookies[web.cookie], csrf_headers(client, app)
        assert sign_in(client, app, identity).status_code == 303
        assert client.cookies[web.cookie] != identifier
        assert csrf_headers(client, app)["X-CSRF-Token"] != headers["X-CSRF-Token"]
        assert web.store.session(identifier, identity.settings.oidc_issuer) is None
        assert client.post("/auth/logout", headers=headers, json={}).status_code == 403
        assert client.post("/auth/logout", headers=csrf_headers(client, app), json={}).status_code == 200


@pytest.mark.parametrize("callback_first", [False, True])
def test_logout_revokes_an_attempt_missing_from_its_cookie_snapshot(browser_app, callback_first):
    app, identity = browser_app
    web = app.state.web
    with TestClient(app, base_url=identity.settings.public_url) as client:
        assert sign_in(client, app, identity).status_code == 303
        old = client.cookies[web.cookie]
        logout_headers = csrf_headers(client, app) | {"Cookie": "; ".join(
            f"{key}={value}" for key, value in client.cookies.items())}
        login = (client.get("/auth/login", follow_redirects=False) if callback_first else
                 client.get("/auth/login?automatic=1&return_to=%2Fconnections", headers={"Cookie": ""},
                            follow_redirects=False))
        params = parse_qs(urlsplit(login.headers["location"]).query)
        callback_headers = {"Cookie": "; ".join(f"{key}={value}" for key, value in client.cookies.items())}
        identity.nonce = params["nonce"][0]

        def complete():
            return client.get("/auth/callback", params={"code": "synthetic-late", "state": params["state"][0]},
                              headers=callback_headers, follow_redirects=False)

        late = None
        if callback_first:
            completed = complete()
            assert completed.status_code == 303
            late = client.cookies[web.cookie]
        assert client.post("/auth/logout", headers=logout_headers, json={}).status_code == 200
        if callback_first:
            # Apply the completed callback's cookie after the logout response.
            client.cookies.extract_cookies(completed)
        else:
            assert complete().status_code == 400
        for cookie in list(client.cookies):
            if cookie.startswith(web.signed_out_cookie_prefix):
                client.cookies.delete(cookie)
        assert web.store.session(old, identity.settings.oidc_issuer) is None
        assert not late or web.store.session(late, identity.settings.oidc_issuer) is None
        assert client.get("/ui/api/session").status_code == 401
        restarted = client.get("/auth/login", follow_redirects=False)
        assert restarted.status_code == 303
        assert client.get("/ui/api/session").status_code == 401
        params = parse_qs(urlsplit(restarted.headers["location"]).query)
        identity.nonce = params["nonce"][0]
        assert client.get("/auth/callback", params={"code": "synthetic-retry", "state": params["state"][0]},
                          follow_redirects=False).status_code == 303
        assert client.get("/ui/api/session").status_code == 200


@pytest.mark.parametrize("refresh_token", [False, True])
def test_sign_in_with_an_immediately_expiring_token_is_a_recoverable_error(browser_app, refresh_token):
    app, identity = browser_app
    original = identity.tokens

    def short_tokens():
        value = original()
        if not refresh_token:
            value.pop("refresh_token")
        return value

    identity.tokens = short_tokens
    identity.access_changes["exp"] = int(time.time()) + 20
    with TestClient(app, base_url=identity.settings.public_url) as client:
        response = sign_in(client, app, identity, return_to="/connections")
        assert response.status_code == 400 and "location" not in response.headers
        assert "Sign-in could not be completed" in response.text
        assert client.get("/ui/api/session").status_code == 401
        assert len(identity.token_calls) == 1
        identity.tokens, identity.access_changes = original, {}
        assert sign_in(client, app, identity, return_to="/connections").headers["location"] == "/connections"
        assert client.get("/connections").status_code == 200


def test_automatic_entry_after_logout_cannot_establish_a_session(browser_app):
    app, identity = browser_app
    with TestClient(app, base_url=identity.settings.public_url) as client:
        assert sign_in(client, app, identity).status_code == 303
        pending_cookies = httpx.Cookies(client.cookies)
        logout = client.post("/auth/logout", headers=csrf_headers(client, app), json={})
        assert logout.status_code == 200
        client.cookies = pending_cookies
        page = client.get("/connections", follow_redirects=False)
        login = client.get(page.headers["location"], follow_redirects=False)
        params = parse_qs(urlsplit(login.headers["location"]).query)
        identity.nonce = params["nonce"][0]
        callback = client.get("/auth/callback", params={"code": "synthetic-late", "state": params["state"][0]},
                              follow_redirects=False)
        assert callback.status_code == 400
        client.cookies.extract_cookies(logout)
        client.cookies.extract_cookies(callback)
        assert client.get("/ui/api/session").status_code == 401
        retry = client.get("/auth/login", follow_redirects=False)
        assert client.get("/ui/api/session").status_code == 401
        params = parse_qs(urlsplit(retry.headers["location"]).query)
        identity.nonce = params["nonce"][0]
        assert client.get("/auth/callback", params={"code": "synthetic-retry", "state": params["state"][0]},
                          follow_redirects=False).status_code == 303
        assert client.get("/ui/api/session").status_code == 200


def test_explicit_logout_fence_is_scoped_and_expires(browser_app):
    app, identity = browser_app
    store, issuer = app.state.web.store, identity.settings.oidc_issuer
    token = {"access_token": "synthetic-token"}
    first, _ = store.create_session(issuer, "owner", token)
    other, _ = store.create_session(issuer, "owner", token)
    store.logout(first, ())
    assert store.session(first, issuer) is None
    assert store.session(other, issuer) is not None
    with pytest.raises(ValueError, match="sign-in has ended"):
        store.create_session(issuer, "owner", token, old=first)
    with store.state.connect() as db:
        row = db.execute("SELECT id FROM browser_signed_out_sessions").fetchone()
        assert row["id"] == hashlib.sha256(first.encode()).hexdigest()
        db.execute("UPDATE browser_signed_out_sessions SET expires=0")
    fresh, _ = store.create_session(issuer, "owner", token, old=first)
    assert store.session(fresh, issuer) is not None
    assert store.session(other, issuer) is not None


def test_logout_fence_upgrade_on_copied_state_preserves_existing_sessions(browser_app, tmp_path):
    app, identity = browser_app
    web = app.state.web
    with TestClient(app, base_url=identity.settings.public_url) as client:
        assert sign_in(client, app, identity).status_code == 303
        identifier, headers = client.cookies[web.cookie], csrf_headers(client, app)
    original = web.store.state
    with original.connect() as db:
        db.execute("DROP TABLE browser_signed_out_sessions")
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    before = hashlib.sha256(original.path.read_bytes()).hexdigest()
    copied = tmp_path / "copied-browser-state"
    copied.mkdir()
    shutil.copy2(original.path, copied / original.path.name)
    upgraded = BrowserState(State(copied), web.settings.web_session_key)
    session = upgraded.session(identifier, identity.settings.oidc_issuer)
    assert session["csrf"] == headers["X-CSRF-Token"]
    upgraded.logout(identifier, ())
    assert upgraded.session(identifier, identity.settings.oidc_issuer) is None
    with pytest.raises(ValueError, match="sign-in has ended"):
        upgraded.create_session(identity.settings.oidc_issuer, "owner", session["token"], old=identifier)
    assert hashlib.sha256(original.path.read_bytes()).hexdigest() == before


def test_failed_callback_does_not_cancel_another_login(browser_app):
    app, identity = browser_app
    with TestClient(app, base_url=identity.settings.public_url) as client:
        pending = [parse_qs(urlsplit(client.get("/auth/login", follow_redirects=False).headers["location"]).query)
                   for _ in range(2)]
        denied = client.get("/auth/callback", params={"error": "access_denied", "state": pending[0]["state"][0]},
                            follow_redirects=False)
        assert denied.status_code == 400 and "location" not in denied.headers
        identity.nonce = pending[1]["nonce"][0]
        response = client.get("/auth/callback", params={"code": "synthetic-code", "state": pending[1]["state"][0]},
                              follow_redirects=False)
        assert response.status_code == 303


@pytest.mark.parametrize("invalid_state", ["unrelated", "x" * 129, ["pending", "pending"]])
def test_invalid_callback_preserves_a_valid_pending_login(browser_app, invalid_state):
    app, identity = browser_app
    with TestClient(app, base_url=identity.settings.public_url) as client:
        login = client.get("/auth/login", follow_redirects=False)
        params = parse_qs(urlsplit(login.headers["location"]).query)
        state = params["state"][0]
        supplied = [state, state] if isinstance(invalid_state, list) else invalid_state
        response = client.get("/auth/callback", params={"code": "synthetic-code", "state": supplied},
                              follow_redirects=False)
        assert response.status_code == 400
        identity.nonce = params["nonce"][0]
        response = client.get("/auth/callback", params={"code": "synthetic-code", "state": state},
                              follow_redirects=False)
        assert response.status_code == 303


@pytest.mark.parametrize("path", ["/", "/wikis/starter/access"])
def test_logout_requires_explicit_reentry_even_on_legacy_return_path(browser_app, path):
    app, identity = browser_app
    with TestClient(app, base_url=identity.settings.public_url) as client:
        sign_in(client, app, identity)
        assert client.post("/auth/logout", headers=csrf_headers(client, app), json={}).status_code == 200
        response = client.get(path, follow_redirects=False)
        assert response.status_code == 200 and "location" not in response.headers
        assert "You’re signed out of Wiki Hub." in response.text
        assert client.get("/ui/api/session").status_code == 401
        assert sign_in(client, app, identity, return_to=path).headers["location"] == path
        assert client.get("/ui/api/session").status_code == 200


def test_signed_out_page_redirects_an_authenticated_browser(browser_app):
    app, identity = browser_app
    with TestClient(app, base_url=identity.settings.public_url) as client:
        sign_in(client, app, identity)
        response = client.get("/auth/signed-out", follow_redirects=False)
        assert response.status_code == 303 and response.headers["location"] == "/"
        assert client.get("/ui/api/session").status_code == 200


def test_logout_prevents_a_pending_callback_from_restoring_the_session(browser_app):
    app, identity = browser_app
    with TestClient(app, base_url=identity.settings.public_url) as client:
        sign_in(client, app, identity)
        login = client.get("/auth/login", follow_redirects=False)
        params = parse_qs(urlsplit(login.headers["location"]).query)
        assert client.post("/auth/logout", headers=csrf_headers(client, app), json={}).status_code == 200
        identity.nonce = params["nonce"][0]
        response = client.get("/auth/callback", params={"code": "synthetic-code", "state": params["state"][0]},
                              follow_redirects=False)
        assert response.status_code == 400 and "location" not in response.headers
        assert client.get("/ui/api/session").status_code == 401
        assert sign_in(client, app, identity).status_code == 303


@pytest.mark.parametrize("pause_at", ["exchange", "response"])
def test_logout_wins_against_an_inflight_automatic_callback(browser_app, monkeypatch, pause_at):
    app, identity = browser_app
    entered, release, armed = Event(), Event(), Event()
    exchange = app.state.web.identity.exchange

    async def delayed_exchange(code, transaction):
        if pause_at == "exchange" and armed.is_set():
            entered.set()
            assert await asyncio.to_thread(release.wait, 10)
        return await exchange(code, transaction)

    async def delayed_app(scope, receive, send):
        async def delayed_send(message):
            if (pause_at == "response" and armed.is_set() and scope.get("path") == "/auth/callback"
                    and message["type"] == "http.response.start"):
                entered.set()
                assert await asyncio.to_thread(release.wait, 10)
            await send(message)
        await app(scope, receive, delayed_send)

    monkeypatch.setattr(app.state.web.identity, "exchange", delayed_exchange)
    with TestClient(delayed_app, base_url=identity.settings.public_url) as client:
        pending = []
        for path in ("/", "/connections"):
            page = client.get(path, follow_redirects=False)
            login = client.get(page.headers["location"], follow_redirects=False)
            pending.append(parse_qs(urlsplit(login.headers["location"]).query))
        identity.nonce = pending[0]["nonce"][0]
        assert client.get("/auth/callback", params={"code": "synthetic-code", "state": pending[0]["state"][0]},
                          follow_redirects=False).status_code == 303
        headers = csrf_headers(client, app)
        identity.nonce = pending[1]["nonce"][0]
        armed.set()
        with ThreadPoolExecutor(max_workers=1) as pool:
            callback = pool.submit(client.get, "/auth/callback", params={
                "code": "synthetic-code", "state": pending[1]["state"][0]}, follow_redirects=False)
            try:
                assert entered.wait(10)
                assert client.post("/auth/logout", headers=headers, json={}).status_code == 200
                assert client.get("/ui/api/session").status_code == 401
            finally:
                release.set()
                response = callback.result(timeout=10)
        assert response.status_code == (400 if pause_at == "exchange" else 303)
        assert client.get("/ui/api/session").status_code == 401
        assert "You’re signed out of Wiki Hub." in client.get("/auth/signed-out").text


def test_logout_wins_against_an_older_automatic_login_response(browser_app):
    app, identity = browser_app
    entered, release, armed = Event(), Event(), Event()

    async def delayed_app(scope, receive, send):
        async def delayed_send(message):
            if (armed.is_set() and scope.get("path") == "/auth/login"
                    and message["type"] == "http.response.start"):
                entered.set()
                assert await asyncio.to_thread(release.wait, 10)
            await send(message)
        await app(scope, receive, delayed_send)

    with TestClient(delayed_app, base_url=identity.settings.public_url) as client:
        urls = [client.get(path, follow_redirects=False).headers["location"] for path in ("/", "/connections")]
        first_login = client.get(urls[0], follow_redirects=False)
        first = parse_qs(urlsplit(first_login.headers["location"]).query)
        armed.set()
        with ThreadPoolExecutor(max_workers=1) as pool:
            login = pool.submit(client.get, urls[1], follow_redirects=False)
            try:
                assert entered.wait(10)
                identity.nonce = first["nonce"][0]
                assert client.get("/auth/callback", params={"code": "synthetic-code", "state": first["state"][0]},
                                  follow_redirects=False).status_code == 303
                assert client.post("/auth/logout", headers=csrf_headers(client, app), json={}).status_code == 200
            finally:
                release.set()
                second_login = login.result(timeout=10)
        second = parse_qs(urlsplit(second_login.headers["location"]).query)
        identity.nonce = second["nonce"][0]
        assert client.get("/auth/callback", params={"code": "synthetic-code", "state": second["state"][0]},
                          follow_redirects=False).status_code == 400
        assert client.get("/ui/api/session").status_code == 401
        assert "You’re signed out of Wiki Hub." in client.get("/", follow_redirects=False).text


def test_login_real_signatures_server_side_encryption_and_bearer_separation(browser_app):
    app, identity = browser_app
    with TestClient(app, base_url=identity.settings.public_url) as client:
        assert client.get("/", follow_redirects=False).status_code == 303
        response = sign_in(client, app, identity, return_to="/wikis/starter/access")
        assert response.status_code == 303 and response.headers["location"] == "/wikis/starter/access"
        cookie = response.headers["set-cookie"]
        assert "Secure" in cookie and "HttpOnly" in cookie and "SameSite=lax" in cookie and "Domain=" not in cookie
        home = client.get("/")
        assert home.status_code == 200 and "Alex Morgan" in home.text and "Create wiki" in home.text
        assert "synthetic-refresh-token" not in home.text
        assert client.get("/api/wikis").status_code == 401  # browser cookie never authorizes bearer routes
        with app.state.service.state.connect() as db:
            row = db.execute("SELECT * FROM browser_sessions").fetchone()
            assert "synthetic-refresh-token" not in row["payload"] and "access_token" not in row["payload"]
            assert client.cookies[app.state.web.cookie] not in row["id"]
        assert "frame-ancestors 'none'" in home.headers["content-security-policy"]
        assert home.headers["cache-control"] == "no-store"


@pytest.mark.parametrize("changes", [
    {"nonce": "wrong-nonce"}, {"iss": "https://other.example.test"}, {"aud": "another-app"},
    {"sub": "another-person"}, {"exp": 1}, {"iat": True},
])
def test_login_rejects_wrong_identity_claims(browser_app, changes):
    app, identity = browser_app
    identity.id_changes = changes
    with TestClient(app, base_url=identity.settings.public_url) as client:
        assert sign_in(client, app, identity).status_code == 400
        assert app.state.web.cookie not in client.cookies


@pytest.mark.parametrize("changes", [{"client_id": "wiki-cli"}, {"scope": "openid"}, {"sub": "client-workload"}])
def test_login_rejects_wrong_access_contract(browser_app, changes):
    app, identity = browser_app
    identity.access_changes = changes
    with TestClient(app, base_url=identity.settings.public_url) as client:
        assert sign_in(client, app, identity).status_code == 400


def test_login_binding_replay_expiry_and_local_redirects(browser_app):
    app, identity = browser_app
    web = app.state.web
    with TestClient(app, base_url=identity.settings.public_url) as client:
        for return_to in ("https://other.example.test", "//other.example.test", "/wikis/%2f%2fother", "/wikis/a?x=1"):
            assert sign_in(client, app, identity, return_to=return_to).headers["location"] == "/"
        login = client.get("/auth/login", follow_redirects=False)
        params = parse_qs(urlsplit(login.headers["location"]).query)
        identity.nonce = params["nonce"][0]
        callback = "/auth/callback?code=synthetic-code&state=" + params["state"][0]
        cookie = web.login_cookie(params["state"][0])
        binding = client.cookies[cookie]
        client.cookies.delete(cookie)
        assert client.get(callback).status_code == 400
        client.cookies.set(cookie, binding)
        assert client.get(callback, follow_redirects=False).status_code == 303
        assert client.get(callback).status_code == 400
        login = client.get("/auth/login", follow_redirects=False)
        params = parse_qs(urlsplit(login.headers["location"]).query)
        with web.store.state.connect() as db:
            db.execute("UPDATE browser_logins SET expires=0")
        expired = client.get("/auth/callback", params={"code": "synthetic-code", "state": params["state"][0]})
        assert expired.status_code == 400


def test_session_refresh_rotation_logout_and_csrf(browser_app):
    app, identity = browser_app
    with TestClient(app, base_url=identity.settings.public_url) as client:
        sign_in(client, app, identity)
        web = app.state.web
        old = client.cookies[web.cookie]
        session = web.store.session(old, identity.settings.oidc_issuer)
        session["token"]["expires_at"] = time.time() - 1
        web.store.update_session(old, session["token"], session["csrf"])
        assert client.get("/").status_code == 200
        assert identity.token_calls[-1]["grant_type"] == ["refresh_token"]
        sign_in(client, app, identity)
        assert client.cookies[web.cookie] != old and web.store.session(old, identity.settings.oidc_issuer) is None
        assert client.post("/auth/logout", json={}).status_code == 403
        old = client.cookies[web.cookie]
        assert client.post("/auth/logout", headers=csrf_headers(client, app), json={}).status_code == 200
        assert web.cookie not in client.cookies and web.store.session(old, identity.settings.oidc_issuer) is None
        for _ in range(2):
            signed_out = client.get("/auth/signed-out", follow_redirects=False)
            assert signed_out.status_code == 200 and "location" not in signed_out.headers
            assert "You’re signed out of Wiki Hub." in signed_out.text
            assert 'href="/auth/login"' in signed_out.text and "Sign in again" in signed_out.text
            assert signed_out.headers["cache-control"] == "no-store"
        assert "You’re signed out of Wiki Hub." in client.get("/", follow_redirects=False).text


@pytest.mark.parametrize(("error", "status"), [
    ("temporarily_unavailable", 503), ("server_error", 500),
    ("temporarily_unavailable", 400), ("server_error", 400),
])
def test_temporary_provider_refresh_failure_retains_browser_session(browser_app, error, status):
    app, identity = browser_app
    web = app.state.web
    with TestClient(app, base_url=identity.settings.public_url) as client:
        sign_in(client, app, identity)
        identifier = client.cookies[web.cookie]
        session = web.store.session(identifier, identity.settings.oidc_issuer)
        session["token"]["expires_at"] = time.time() - 1
        web.store.update_session(identifier, session["token"], session["csrf"])

        def unavailable(request):
            if request.url.path == "/token":
                return httpx.Response(status, json={"error": error, "error_description": "synthetic-private-detail"})
            return identity.handle(request)

        web.identity.transport = httpx.MockTransport(unavailable)
        entry = client.get("/auth/login?automatic=1&return_to=%2Fconnections", follow_redirects=False)
        assert entry.status_code == 303 and entry.headers["location"] == "/connections"
        assert client.get(entry.headers["location"]).status_code == 503
        response = client.get("/ui/api/session")
        assert response.status_code == 503
        assert "synthetic-private-detail" not in response.text
        retained = web.store.session(identifier, identity.settings.oidc_issuer)
        assert retained["token"] == session["token"] and retained["csrf"] == session["csrf"]

        web.identity.transport = httpx.MockTransport(identity.handle)
        assert client.get("/ui/api/session").status_code == 200
        assert client.cookies[web.cookie] == identifier


def test_revoked_provider_refresh_grant_ends_browser_session(browser_app):
    app, identity = browser_app
    web = app.state.web
    with TestClient(app, base_url=identity.settings.public_url) as client:
        sign_in(client, app, identity)
        identifier = client.cookies[web.cookie]
        session = web.store.session(identifier, identity.settings.oidc_issuer)
        session["token"]["expires_at"] = time.time() - 1
        web.store.update_session(identifier, session["token"], session["csrf"])

        def revoked(request):
            if request.url.path == "/token":
                return httpx.Response(400, json={"error": "invalid_grant"})
            return identity.handle(request)

        web.identity.transport = httpx.MockTransport(revoked)
        entry = client.get("/auth/login?automatic=1&return_to=%2Fconnections", follow_redirects=False)
        assert entry.status_code == 303 and entry.headers["location"] == "/connections"
        page = client.get(entry.headers["location"], follow_redirects=False)
        assert page.status_code == 303 and page.headers["location"].startswith("/auth/login?automatic=1&")
        retry = client.get(page.headers["location"], follow_redirects=False)
        assert retry.status_code == 303
        assert retry.headers["location"].startswith(identity.settings.oidc_issuer + "/authorize?")
        assert client.get("/ui/api/session").status_code == 401
        assert web.store.session(identifier, identity.settings.oidc_issuer) is None


def test_web_create_share_change_remove_and_activity(browser_app):
    app, identity = browser_app
    with TestClient(app, base_url=identity.settings.public_url) as client:
        sign_in(client, app, identity)
        created = client.post("/ui/api/wikis", headers=csrf_headers(client, app),
                              json={"slug": "starter", "title": "Team handbook"})
        assert created.status_code == 201
        assert "Team handbook" in client.get("/").text
        assert "Manage access" in client.get("/wikis/starter/access").text
        people = client.get("/ui/api/wikis/starter/people?q=sa").json()["people"]
        assert {person["subject"] for person in people} == {"owner", "reader"}
        assert all(set(person) == {"subject", "name", "email", "username"} for person in people)
        for role in ("read", "contribute", "write", "admin"):
            response = change(client, app, "reader", role)
            assert response.status_code == 200 and response.json()["operation"]["status"] == "completed"
            assert app.state.service.state.role("reader", "starter") == role
        response = change(client, app, "reader", "none")
        assert response.status_code == 200
        current = client.get("/ui/api/wikis/starter/access").json()
        assert current["grants"] == [] and len(current["activity"]) == 5
        assert all(event["actor"] == "owner" for event in current["activity"])


def test_backend_pending_receipt_replay_retry_restart_and_supersession(browser_app, monkeypatch):
    app, identity = browser_app
    service = app.state.service
    asyncio.run(service.create("owner", "starter", "Team handbook"))
    original = service.forgejo.set_collaborator
    calls = []

    def unavailable(*args):
        calls.append(args)
        raise ForgejoError("synthetic-private-diagnostic")

    with TestClient(app, base_url=identity.settings.public_url) as client:
        sign_in(client, app, identity)
        monkeypatch.setattr(service.forgejo, "set_collaborator", unavailable)
        operation = "retained-access-operation"
        result = change(client, app, "reader", "write", operation_id=operation)
        assert result.status_code == 202 and result.json()["pending"]
        assert "synthetic-private" not in result.text
        assert State(service.settings.state_dir).access_operation(operation)["status"] == "pending"
        assert service.state.role("reader", "starter") is None
        assert change(client, app, "reader", "write", operation_id=operation).status_code == 200
        assert len(calls) == 1  # status/replay does not retry a backend mutation
        assert client.get("/ui/api/wikis/starter/access").json()["pending_operations"][0]["id"] == operation
        monkeypatch.setattr(service.forgejo, "set_collaborator", original)
        assert change(client, app, "reader", "write", operation_id=operation, retry=True).status_code == 200
        assert service.state.role("reader", "starter") == "write"
        monkeypatch.setattr(service.forgejo, "set_collaborator", unavailable)
        assert change(client, app, "reader", "none", operation_id="pending-removal-operation").status_code == 202
        monkeypatch.setattr(service.forgejo, "set_collaborator", original)
        change(client, app, "reader", "read")
        result = change(client, app, "reader", "none", operation_id="pending-removal-operation", retry=True)
        assert result.status_code == 409 and service.state.role("reader", "starter") == "read"


def test_current_grants_suspension_private_pages_and_self_demotion(browser_app):
    app, identity = browser_app
    service = app.state.service
    asyncio.run(service.create("owner", "starter", "Private title"))
    asyncio.run(service.share("owner", "starter", "reader", "read"))
    with TestClient(app, base_url=identity.settings.public_url) as client:
        sign_in(client, app, identity, subject="reader")
        assert client.get("/wikis/starter").status_code == 200
        for path in ("/wikis/starter/access", "/ui/api/wikis/starter/access", "/ui/api/wikis/starter/people?q=sa"):
            response = client.get(path)
            assert response.status_code == 403 and "Private title" not in response.text
        assert client.post("/ui/api/wikis", headers=csrf_headers(client, app),
                           json={"slug": "new", "title": "New"}).status_code == 201
        assert service.state.wiki("new")["owner"] == "reader"
        assert service.state.grants("new") == []
        assert [row["slug"] for row in asyncio.run(service.list_wikis("owner"))] == ["starter"]
        asyncio.run(service.share("owner", "starter", "reader", "admin"))
        response = change(client, app, "reader", "read")
        assert response.status_code == 200 and set(response.json()) == {"operation"}
        assert client.get("/ui/api/wikis/starter/access").status_code == 403
        asyncio.run(service.share("owner", "starter", "reader", "none"))
        assert "Private title" not in client.get("/").text
        assert client.get("/wikis/starter").status_code == 403
        asyncio.run(service.user_status("owner", "reader", True))
        assert client.get("/").status_code == 403
        assert client.post("/ui/api/wikis", headers=csrf_headers(client, app),
                           json={"slug": "blocked", "title": "Blocked"}).status_code == 403
        assert client.post("/auth/logout", headers=csrf_headers(client, app), json={}).status_code == 200


def test_directory_filters_admission_and_revalidates_selected_identity(browser_app):
    app, identity = browser_app
    asyncio.run(app.state.service.create("owner", "starter", "Starter"))
    identity.groups = {"wiki-users"}
    with TestClient(app, base_url=identity.settings.public_url) as client:
        sign_in(client, app, identity)
        rows = client.get("/ui/api/wikis/starter/people?q=sa").json()["people"]
        assert [person["subject"] for person in rows] == ["reader"]
        identity.users["reader"]["disabled"] = True
        assert change(client, app, "reader", "read").status_code == 400
        identity.users["reader"]["disabled"] = False
        assert change(client, app, "reader", "read").status_code == 200
        identity.directory_down = True
        result = client.get("/ui/api/wikis/starter/people?q=sa")
        assert result.status_code == 503 and "synthetic-private" not in result.text
        assert change(client, app, "reader", "none").status_code == 200
        assert client.get("/ui/api/wikis/starter/access").status_code == 200


def test_csrf_wrong_origin_stale_tabs_and_xss_escaping(browser_app):
    app, identity = browser_app
    service = app.state.service
    asyncio.run(service.create("owner", "starter", '<script>alert("title")</script>'))
    with TestClient(app, base_url=identity.settings.public_url) as client:
        sign_in(client, app, identity)
        assert "<script>alert" not in client.get("/").text
        assert "&lt;script&gt;" in client.get("/").text
        headers = csrf_headers(client, app)
        payload = {"subject": "reader", "role": "read", "version": 0, "operation_id": "stale-tab-operation"}
        for invalid in ({}, {**headers, "Origin": "https://other.example.test"},
                        {**headers, "X-CSRF-Token": "wrong"}):
            assert client.post("/ui/api/wikis/starter/access", headers=invalid, json=payload).status_code == 403
        asyncio.run(service.share("owner", "starter", "other", "read"))
        assert client.post("/ui/api/wikis/starter/access", headers=headers,
                           json=payload).status_code == 409
        assert service.state.role("reader", "starter") is None
        assert client.get("/ui/assets/unknown.js").status_code == 404
        for name in ("app.css", "app.js", "logo.svg"):
            assert client.get("/ui/assets/" + name).status_code == 200


def test_schema_rehearsal_on_copied_state_preserves_original(settings, tmp_path):
    state = State(settings.state_dir)
    state.add_wiki("starter", "Starter", "owner", "owner", 1)
    state.set_grant("starter", "reader", "write")
    state.projected("starter", "reader")
    with state.connect() as db:
        db.execute("DROP TABLE access_operations")
        db.execute("DROP TABLE access_versions")
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    before = hashlib.sha256(state.path.read_bytes()).hexdigest()
    copied = tmp_path / "rehearsal"
    copied.mkdir()
    shutil.copy2(state.path, copied / state.path.name)
    upgraded = State(copied)
    store = BrowserState(upgraded, "synthetic-copy-rehearsal-session-key")
    assert upgraded.role("reader", "starter") == "write"
    assert upgraded.wiki("starter")["owner"] == "owner"
    assert store.profile(settings.oidc_issuer, "reader")["name"] == "Unknown person"
    assert hashlib.sha256(state.path.read_bytes()).hexdigest() == before


async def test_grant_journal_lost_reply_current_access_and_reused_identifier(service):
    await service.create("owner", "starter", "Starter")
    version = service.state.access_version("starter")
    result = await service.share("owner", "starter", "reader", "write",
                                 operation_id="lost-reply-operation", expected_version=version)
    assert result["operation"]["status"] == "completed"
    await service.share("owner", "starter", "reader", "read")
    replay = await service.share("owner", "starter", "reader", "write", operation_id="lost-reply-operation")
    assert replay["operation"]["status"] == "completed" and service.state.role("reader", "starter") == "read"
    with pytest.raises(AccessConflict):
        await service.share("owner", "starter", "other", "read", operation_id="lost-reply-operation")


def test_signin_capacity_is_a_safe_retryable_error(browser_app):
    app, identity = browser_app
    with app.state.service.state.connect() as db:
        db.executemany("INSERT INTO browser_logins VALUES(?,?,?,?)",
                       [(str(i), "binding", "encrypted", time.time() + 600) for i in range(2000)])
    with TestClient(app, base_url=identity.settings.public_url) as client:
        response = client.get("/auth/login", follow_redirects=False)
        assert response.status_code == 503
        assert "temporarily unavailable" in response.text
        assert response.headers["cache-control"] == "no-store"
        assert not any(name.startswith(app.state.web.login_cookie_prefix) for name in client.cookies)


def test_deleted_directory_recipient_is_rejected_without_saving_intent(browser_app):
    app, identity = browser_app
    service = app.state.service
    asyncio.run(service.create("owner", "starter", "Starter"))
    with TestClient(app, base_url=identity.settings.public_url) as client:
        sign_in(client, app, identity)
        assert client.get("/ui/api/wikis/starter/people?q=sa").status_code == 200
        del identity.users["reader"]
        response = change(client, app, "reader", "read")
        assert response.status_code == 400
        assert "active person" in response.json()["error"]
        assert service.state.grants("starter") == []
        assert service.state.access_activity("starter") == []


async def test_slow_session_refresh_does_not_block_another_browser(browser_app, monkeypatch):
    app, identity = browser_app
    web = app.state.web
    token = identity.tokens()
    token["expires_at"] = time.time() - 1
    slow_id, _ = web.store.create_session(identity.settings.oidc_issuer, "owner", token)
    fresh_token = identity.tokens()
    fresh_token["expires_at"] = time.time() + 900
    fast_id, _ = web.store.create_session(identity.settings.oidc_issuer, "owner", fresh_token)
    started, finish = asyncio.Event(), asyncio.Event()

    async def refresh(*_):
        started.set()
        await finish.wait()
        return fresh_token

    monkeypatch.setattr(web.identity, "refresh", refresh)
    def request(identifier):
        return Request({"type": "http", "headers": [(b"cookie", f"{web.cookie}={identifier}".encode())]})

    slow = asyncio.create_task(web.principal(request(slow_id)))
    try:
        await asyncio.wait_for(started.wait(), 2)
        fast = await asyncio.wait_for(web.principal(request(fast_id)), 2)
        assert fast["subject"] == "owner"
    finally:
        finish.set()
        await slow
    assert not web.refresh_locks  # Finished sessions do not accumulate lock entries.


def logout_token(identity, **changes):
    issued = int(time.time())
    claims = {"iss": identity.settings.oidc_issuer, "aud": identity.settings.web_client_id,
              "iat": issued, "exp": issued + 300, "jti": "synthetic-logout-event", "sub": "owner",
              "events": {"http://schemas.openid.net/event/backchannel-logout": {}}}
    claims.update(changes)
    return identity.sign({k: v for k, v in claims.items() if v is not None}, "logout+jwt")


def test_provider_logout_replay_new_login_and_inflight_login_fence(browser_app):
    app, identity = browser_app
    web = app.state.web
    with TestClient(app, base_url=identity.settings.public_url) as client:
        assert sign_in(client, app, identity).status_code == 303
        original = web.store.session(client.cookies[web.cookie], identity.settings.oidc_issuer)
        issued = original["token"]["_issued_at"]
        token = logout_token(identity, iat=issued)
        response = client.post("/auth/backchannel-logout", data={"logout_token": token})
        assert response.status_code == 200
        assert client.get("/ui/api/agents").status_code == 401
        with pytest.raises(ValueError, match="revoked"):
            web.store.create_session(identity.settings.oidc_issuer, "owner", original["token"])
        identity.id_changes["iat"] = issued + 1
        assert sign_in(client, app, identity).status_code == 303
        # Retries of one notification cannot sign out a newer browser login.
        assert client.post("/auth/backchannel-logout", data={"logout_token": token}).status_code == 200
        assert client.get("/ui/api/agents").status_code == 200


@pytest.mark.parametrize("changes", [
    {"iss": "https://other.example.test"}, {"aud": "wiki-cli"}, {"iat": True},
    {"iat": time.time() - 600}, {"nonce": "not-a-logout"}, {"events": {}},
    {"sub": "", "sid": ""}, {"exp": 1}, {"jti": []},
])
def test_provider_logout_rejects_invalid_tokens(browser_app, changes):
    app, identity = browser_app
    with TestClient(app, base_url=identity.settings.public_url) as client:
        sign_in(client, app, identity)
        response = client.post("/auth/backchannel-logout", data={"logout_token": logout_token(identity, **changes)})
        assert response.status_code == 400
        assert client.get("/ui/api/agents").status_code == 200


def test_provider_session_logout_does_not_end_another_session(browser_app):
    app, identity = browser_app
    web = app.state.web
    token = {**identity.tokens(), "_sid": "second-provider-session", "_issued_at": int(time.time())}
    second, _ = web.store.create_session(identity.settings.oidc_issuer, "owner", token)
    identity.id_changes["sid"] = "first-provider-session"
    with TestClient(app, base_url=identity.settings.public_url) as client:
        sign_in(client, app, identity)
        response = client.post("/auth/backchannel-logout", data={
            "logout_token": logout_token(identity, sub=None, sid="first-provider-session")})
        assert response.status_code == 200
        assert client.get("/ui/api/agents").status_code == 401
        assert web.store.session(second, identity.settings.oidc_issuer)


def test_web_settings_agents_accounts_and_current_authority(browser_app, monkeypatch):
    app, identity = browser_app
    service = app.state.service
    asyncio.run(service.create("owner", "starter", "Starter"))
    asyncio.run(service.share("owner", "starter", "reader", "admin"))
    with TestClient(app, base_url=identity.settings.public_url) as client:
        sign_in(client, app, identity)
        for page in ("/wikis/starter/settings", "/connections", "/agents", "/administration"):
            assert client.get(page).status_code == 200
        headers = csrf_headers(client, app)
        registered = client.post("/ui/api/agents", headers=headers, json={"name": "Synthetic agent"})
        assert registered.status_code == 200
        agent = registered.json()
        assert agent["credential"].startswith("whagent_")
        assert agent["credential"] not in client.get("/agents").text
        assert "Synthetic agent" in client.get("/wikis/starter/access").text
        assert change(client, app, agent["id"], "contribute").status_code == 200
        assert client.post(f"/ui/api/agents/{agent['id']}/revoke", headers=headers, json={}).status_code == 200
        assert service.state.token_agent(agent["credential"]) is None
        assert client.post("/ui/api/wikis/starter/archive", headers=headers,
                           json={"archived": True}).status_code == 200
        assert "Archived" in client.get("/wikis/starter/settings").text
        assert client.post("/ui/api/wikis/starter/archive", headers=headers,
                           json={"archived": False}).status_code == 200
        original = service.forgejo.revoke_copies
        monkeypatch.setattr(service.forgejo, "revoke_copies", lambda *_: (_ for _ in ()).throw(ForgejoError("private")))
        response = client.post("/ui/api/wikis/starter/settings", headers=headers, json={"local_copies": False})
        assert response.status_code == 202 and response.json()["pending"]
        assert "Copy settings are pending" in client.get("/wikis/starter/settings").text
        monkeypatch.setattr(service.forgejo, "revoke_copies", original)
        assert client.post("/ui/api/wikis/starter/settings", headers=headers,
                           json={"local_copies": False}).status_code == 200
        sign_in(client, app, identity, subject="reader")
        headers = csrf_headers(client, app)
        assert client.get("/administration").status_code == 403
        assert client.post("/ui/api/accounts/status", headers=headers,
                           json={"subject": "owner", "suspended": True}).status_code == 403
        assert client.post("/ui/api/agents", headers=headers, json={"name": "Denied"}).status_code == 403
        assert client.get("/connections?subject=owner").status_code == 403
        assert client.post("/ui/api/wikis/starter/settings", headers=headers,
                           json={"local_copies": True}).status_code == 200
        asyncio.run(service.share("owner", "starter", "reader", "read"))
        assert client.post("/ui/api/wikis/starter/settings", headers=headers,
                           json={"local_copies": False}).status_code == 403
        assert client.get("/wikis/starter/settings").status_code == 403
        response = client.get("/ui/api/session?page=/wikis/starter/settings")
        assert response.status_code == 403 and response.json()["access_lost"]


def test_explicit_profile_refresh_preserves_grants_and_directory_failure(browser_app):
    app, identity = browser_app
    service = app.state.service
    asyncio.run(service.create("owner", "starter", "Starter"))
    asyncio.run(service.share("owner", "starter", "reader", "read"))
    with TestClient(app, base_url=identity.settings.public_url) as client:
        sign_in(client, app, identity)
        identity.users["reader"]["displayName"] = "Sam Updated"
        identity.users["reader"]["disabled"] = True
        response = client.post("/ui/api/wikis/starter/profiles", headers=csrf_headers(client, app), json={})
        assert response.status_code == 200
        current = client.get("/ui/api/wikis/starter/access").json()
        assert current["grants"][0]["profile"]["name"] == "Sam Updated"
        assert service.state.role("reader", "starter") == "read"  # Display refresh never changes grants.
        identity.directory_down = True
        response = client.post("/ui/api/wikis/starter/profiles", headers=csrf_headers(client, app), json={})
        assert response.status_code == 202 and response.json()["unavailable"] == 2
        assert "Sam Updated" in client.get("/wikis/starter/access").text
        assert change(client, app, "reader", "none").status_code == 200


def test_administration_refresh_resolves_never_signed_in_people_without_changing_access(browser_app):
    app, identity = browser_app
    web, service = app.state.web, app.state.service
    asyncio.run(service.create("owner", "starter", "Starter"))
    asyncio.run(service.share("owner", "starter", "reader", "read"))
    # Labels remain useful for disabled people: refresh is not admission or a new grant.
    identity.users["reader"]["disabled"] = True
    with TestClient(app, base_url=identity.settings.public_url) as client:
        sign_in(client, app, identity)
        assert web.store.profile(identity.settings.oidc_issuer, "reader")["name"] == "Unknown person"
        assert 'id="refresh-account-names"' in client.get("/administration").text
        grants = service.state.grants("starter")
        status = service.state.user_status("reader")
        copies = service.state.copy_setting("user", "reader")
        denied = client.post("/ui/api/accounts/profiles", json={})
        assert denied.status_code == 403 and not identity.directory_calls
        result = client.post("/ui/api/accounts/profiles", headers=csrf_headers(client, app), json={})
        assert result.status_code == 200 and result.json()["unavailable"] == 0
        assert next(p for p in result.json()["people"] if p["subject"] == "reader")["name"] == "Sam Rivera"
        assert service.state.grants("starter") == grants
        assert service.state.user_status("reader") == status
        assert service.state.copy_setting("user", "reader") == copies
        assert "Sam Rivera" in client.get("/administration").text
        identity.directory_down = True
        result = client.post("/ui/api/accounts/profiles", headers=csrf_headers(client, app), json={})
        assert result.status_code == 200 and result.json()["unavailable"] == 2
        assert web.store.profile(identity.settings.oidc_issuer, "reader")["name"] == "Sam Rivera"
        identity.directory_calls.clear()
        sign_in(client, app, identity, subject="reader")
        assert client.post("/ui/api/accounts/profiles", headers=csrf_headers(client, app), json={}).status_code == 403
        assert not identity.directory_calls


async def test_profile_refresh_rechecks_owner_after_waiting_and_bounds_parallel_lookups(browser_app, monkeypatch):
    app, identity = browser_app
    web = app.state.web
    active = peak = 0
    authorized = True

    async def display(subject):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0)
        active -= 1
        return {"subject": subject, "name": "Synthetic Person", "email": "", "username": ""}

    def authorize():
        from wiki_hub.service import Denied
        if not authorized:
            raise Denied("Current access lost")

    monkeypatch.setattr(web.directory, "display", display)
    recipients = [f"person-{n}" for n in range(9)] + ["agent:skip", "client-skip"]
    assert await web.refresh_profiles(recipients, authorize) == (0, 0)
    assert peak == 4
    authorized = False
    from wiki_hub.service import Denied
    with pytest.raises(Denied):
        await web.refresh_profiles(["late-person"], authorize)
    assert web.store.profile(identity.settings.oidc_issuer, "late-person")["name"] == "Unknown person"


@pytest.mark.parametrize("setting", ["web_client_id", "oidc_client_id"])
def test_human_client_cannot_be_registered_as_a_workload(browser_app, setting):
    app, identity = browser_app
    with TestClient(app, base_url=identity.settings.public_url) as client:
        assert sign_in(client, app, identity).status_code == 303
        response = client.post("/ui/api/agents", headers=csrf_headers(client, app), json={
            "name": "Mistaken human client", "client_id": getattr(identity.settings, setting),
        })
        current = client.get("/ui/api/agents")
        assert (response.status_code, current.status_code) == (400, 200)
        assert "Human sign-in clients" in response.json()["error"]
        assert app.state.service.state.agents("owner") == []
        # Rejected registration must leave both the existing browser and a new
        # sign-in usable; revoked workload bindings are intentionally retained.
        assert client.get("/ui/api/agents").status_code == 200
        assert sign_in(client, app, identity).status_code == 303


def test_access_overview_and_service_details_are_scoped_and_escape_html(browser_app):
    app, identity = browser_app
    service = app.state.service
    asyncio.run(service.create('owner', 'starter', 'Starter'))
    agent = asyncio.run(service.add_agent('owner', 'Source helper'))
    asyncio.run(service.share('owner', 'starter', agent['id'], 'contribute'))
    revoked = asyncio.run(service.add_agent('owner', 'Old helper'))
    asyncio.run(service.revoke_agent('owner', revoked['id']))
    with TestClient(app, base_url=identity.settings.public_url) as client:
        sign_in(client, app, identity)
        page = client.get('/agents')
        assert 'Services acting for you' in page.text and 'Apps signed in as you' in page.text
        assert 'Contributor' in page.text and 'No wiki access' not in page.text
        assert 'Revoked services (1)' in page.text and 'Not observed yet' in page.text
        assert identity.settings.web_client_id in page.text
        endpoint = '/ui/api/agents/' + agent['id']
        assert client.post(endpoint, json={'name': 'Changed'}).status_code == 403
        response = client.post(endpoint, headers=csrf_headers(client, app), json={
            'name': '<script>name</script>', 'purpose': '<script>purpose</script>'})
        assert response.status_code == 200
        page = client.get('/agents')
        assert '<script>purpose</script>' not in page.text and '&lt;script&gt;purpose' in page.text
        assert service.state.role(agent['id'], 'starter') == 'contribute'
        sign_in(client, app, identity, subject='reader')
        assert 'Source helper' not in client.get('/agents').text
        assert client.post(endpoint, headers=csrf_headers(client, app), json={'name': 'Stolen'}).status_code == 403


def test_access_page_sorts_services_summarizes_grants_and_labels_apps(browser_app):
    from datetime import UTC, datetime, timedelta

    app, identity = browser_app
    service = app.state.service
    for slug, title in (("alpha", "Alpha"), ("beta", "Beta"), ("gamma", "Gamma")):
        asyncio.run(service.create("owner", slug, title))
    unused_no_access = asyncio.run(service.add_agent("owner", "Unused canary"))
    stale_agent = asyncio.run(service.add_agent("owner", "Stale helper"))
    active_agent = asyncio.run(service.add_agent("owner", "Active helper"))
    for slug in ("alpha", "beta", "gamma"):
        asyncio.run(service.share("owner", slug, active_agent["id"], "contribute"))
    asyncio.run(service.share("owner", "alpha", stale_agent["id"], "read"))

    now = datetime.now(UTC)
    recent_ts = (now - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    stale_ts = (now - timedelta(days=24)).strftime("%Y-%m-%dT%H:%M:%SZ")
    with service.state.connect() as db:
        db.execute("UPDATE agents SET last_seen=? WHERE id=?", (recent_ts, active_agent["id"]))
        db.execute("UPDATE agents SET last_seen=? WHERE id=?", (stale_ts, stale_agent["id"]))

    service.state.observe_actor("owner", "dcr-c-0123456789abcdef", "gateway")
    service.state.observe_actor("owner", "mcp-claude-code", "gateway")
    service.state.observe_actor("owner", "mcp-chatgpt", "gateway")

    with TestClient(app, base_url=identity.settings.public_url) as client:
        sign_in(client, app, identity)
        html = client.get("/agents").text
        # Active service sorted before stale service, which is sorted before unused no-access service.
        assert html.index("Active helper") < html.index("Stale helper") < html.index("Unused canary")
        # Collapsible summary for 3+ wiki grants, inline chip for 1 wiki grant, No wiki access for 0.
        assert "3 wikis · Contributor" in html
        assert "Inactive 24d" in html
        assert "1 inactive" in html
        assert "No wiki access" in html
        # Friendly app labels preserve underlying client IDs.
        assert "<h3>Wiki Hub Web</h3>" in html
        assert "This browser" in html
        assert "<h3>Connected MCP client</h3>" in html
        assert "<code>dcr-c-0123456789abcdef</code>" in html
        assert "<h3>Claude Code</h3>" in html
        assert "<code>mcp-claude-code</code>" in html
        assert "<h3>ChatGPT</h3>" in html
        assert "<code>mcp-chatgpt</code>" in html
        assert unused_no_access["id"] in html


def wait_source(client, slug, job_id):
    import time
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        result = client.get(f"/ui/api/wikis/{slug}/sources")
        assert result.status_code == 200, result.text
        job = next(j for j in result.json()["jobs"] if j["id"] == job_id)
        if job["status"] not in ("queued", "running", "publishing"):
            return job
        time.sleep(.02)
    raise AssertionError("Synthetic ingestion did not finish")


def test_browser_first_source_preserves_original_and_recovers_lost_reply(browser_app):
    import base64
    app, identity = browser_app
    service = app.state.service
    with TestClient(app, base_url=identity.settings.public_url) as client:
        sign_in(client, app, identity)
        headers = csrf_headers(client, app)
        data = {"slug": "new-wiki", "title": "New wiki", "purpose": "Keep plans"}
        assert client.post("/ui/api/wikis", headers=headers, json=data).status_code == 201
        assert client.post("/ui/api/wikis", headers=headers, json=data).status_code == 409
        overview = client.get("/wikis/new-wiki")
        assert "Only you have access" in overview.text and 'id="source-form"' in overview.text
        assert not client.get("/ui/api/wikis/new-wiki/sources").json()["has_sources"]
        source = "Original café notes\nDoors open at 09:30.\n"
        body = {"filename": "notes.txt", "content_base64": base64.b64encode(source.encode()).decode(),
                "submission_id": "browser-source-one", "placement": {"mode": "exact", "folder": "raw/notes/"}}
        assert client.post("/ui/api/wikis/new-wiki/sources", json=body).status_code == 403
        first = client.post("/ui/api/wikis/new-wiki/sources", headers=headers, json=body)
        assert first.status_code == 202
        job_id = first.json()["id"]
        assert first.json()["client_id"] == "wiki-web"
        recovered = client.get("/ui/api/wikis/new-wiki/submission?id=browser-source-one").json()["job"]
        assert recovered["id"] == job_id
        replay = client.post("/ui/api/wikis/new-wiki/sources", headers=headers, json=body)
        assert replay.json()["id"] == job_id
        done = wait_source(client, "new-wiki", job_id)
        assert done["status"] == "completed", done
        snapshot = client.get("/ui/api/wikis/new-wiki/sources").json()
        assert snapshot["has_sources"] and snapshot["filing_folders"] == [{"path": "raw/notes", "files": 1}]
        assert done["filed_path"] == "raw/notes/notes.txt"
        assert service.git.original(service.state.wiki("new-wiki"), done["filed_path"]).read_text() == source
        assert len(service.state.jobs("new-wiki")) == 1
        body["content_base64"] = base64.b64encode(b"changed").decode()
        assert client.post("/ui/api/wikis/new-wiki/sources", headers=headers, json=body).status_code == 400


def test_browser_source_current_roles_archive_failures_and_body_bounds(browser_app):
    import base64
    app, identity = browser_app
    service = app.state.service
    asyncio.run(service.create("owner", "starter", "Team handbook"))
    async def fail(*args):
        raise RuntimeError("Synthetic model failure")
    service.runner = fail
    body = {"filename": "note.txt", "content_base64": base64.b64encode(b"Workshop source").decode(),
            "submission_id": "browser-failure"}
    with TestClient(app, base_url=identity.settings.public_url) as owner:
        sign_in(owner, app, identity)
        assert owner.post("/ui/api/wikis/starter/sources", headers=csrf_headers(owner, app),
                          json=body).status_code == 202
        job = owner.get("/ui/api/wikis/starter/submission?id=browser-failure").json()["job"]
        assert wait_source(owner, "starter", job["id"])["status"] == "failed"
        for _ in range(2):
            assert owner.get("/ui/api/wikis/starter/sources").json()["jobs"][0]["status"] == "failed"
        assert len(service.state.jobs("starter")) == 1
        limit = app.state.web.settings.upload_limit
        huge = {**body, "content_base64": "x" * (limit * 2)}
        assert owner.post("/ui/api/wikis/starter/sources", headers=csrf_headers(owner, app),
                          json=huge).status_code == 400
        asyncio.run(service.share("owner", "starter", "reader", "read"))
        # The application has one server lifespan; a second browser session
        # must not start/shut down that same service on another event loop.
        with closing(TestClient(app, base_url=identity.settings.public_url)) as reader:
            sign_in(reader, app, identity, "reader")
            assert 'id="source-form"' not in reader.get("/wikis/starter").text
            assert reader.get("/ui/api/wikis/starter/sources").status_code == 200
            assert reader.get("/ui/api/wikis/starter/submission?id=browser-failure").json()["job"] is None
            denied = reader.post("/ui/api/wikis/starter/sources", headers=csrf_headers(reader, app), json=body)
            assert denied.status_code == 403 and not denied.json()["access_lost"]
            asyncio.run(service.share("owner", "starter", "reader", "contribute"))
            assert 'id="source-form"' in reader.get("/wikis/starter").text
            asyncio.run(service.share("owner", "starter", "reader", "none"))
            assert reader.get("/ui/api/wikis/starter/sources").status_code == 403
        asyncio.run(service.archive("owner", "starter", True))
        assert 'id="source-form"' not in owner.get("/wikis/starter").text
        assert owner.post("/ui/api/wikis/starter/sources", headers=csrf_headers(owner, app),
                          json=body).status_code == 403


def test_browser_unfinished_creation_is_visible_without_accepting_sources(browser_app, monkeypatch):
    from wiki_hub.gitstore import GitError
    app, identity = browser_app
    service = app.state.service
    def fail_seed(*args):
        raise GitError("Synthetic seed unavailable")
    monkeypatch.setattr(service.git, "seed", fail_seed)
    with TestClient(app, base_url=identity.settings.public_url) as client:
        sign_in(client, app, identity)
        headers = csrf_headers(client, app)
        assert client.post("/ui/api/wikis", headers=headers,
                           json={"slug": "unfinished", "title": "Original title"}).status_code == 503
        page = client.get("/wikis/unfinished")
        assert page.status_code == 200 and "Wiki creation is unfinished" in page.text
        assert 'id="source-form"' not in page.text
        assert client.get("/ui/api/wikis/unfinished/sources").json()["jobs"] == []
        assert client.post("/ui/api/wikis/unfinished/sources", headers=headers,
                           json={}).status_code == 400
        assert service.state.jobs("unfinished") == []


@pytest.mark.parametrize("status,label,archived", [
    ("ready", "Ready", False), ("initializing", "Setting up…", False),
    ("importing", "Importing…", False), ("archiving", "Archiving…", True),
    ("archived", "Archived", True), ("reopening", "Reopening…", True),
])
def test_web_wiki_states_are_metadata_and_truthful(browser_app, status, label, archived):
    app, identity = browser_app
    service = app.state.service
    asyncio.run(service.create("owner", "starter", "Starter"))
    with service.state.connect() as db:
        db.execute("UPDATE wikis SET status=? WHERE slug='starter'", (status,))
    with TestClient(app, base_url=identity.settings.public_url) as client:
        sign_in(client, app, identity)
        summary = app.state.web.summarize("owner", "starter")
        assert summary["state_label"] == label
        assert summary["archived"] is archived
        home = client.get("/")
        assert home.status_code == 200
        assert 'data-archived="' + str(archived).lower() + '"' in home.text
        overview = client.get("/wikis/starter")
        assert overview.status_code == 200
        access = client.get("/wikis/starter/access")
        assert access.status_code == 200
        assert ("Content is sealed from everyone until a Manager reopens" in access.text) is archived
        if archived:
            assert 'id="sources-page"' not in overview.text
            assert "Use this wiki" not in overview.text
            assert "content until a Manager reopens" in overview.text
            assert client.get("/wikis/starter/access").status_code == 200
            assert client.get("/wikis/starter/settings").status_code == 200
            assert client.get("/ui/api/session", params={"page": "/wikis/starter"}).status_code == 200
            result = client.get("/ui/api/wikis/starter/sources")
            assert result.status_code == 403 and result.json()["access_lost"]
        else:
            assert 'id="sources-page"' in overview.text
            assert "Use this wiki" in overview.text
            assert "wiki search" not in overview.text


def test_web_connections_groups_sorts_and_collapses_revoked_devices(browser_app, monkeypatch):
    app, identity = browser_app
    service = app.state.service
    devices = [
        {"id": "d-revoked-old", "name": "Old acceptance", "account": "wd1", "created": "2026-10-30T03:42:56+00:00",
         "revoked": True, "pending": False, "last_seen": None, "connected": False},
        {"id": "d-idle", "name": "Idle laptop", "account": "wd2", "created": "2026-11-01T00:08:55+00:00",
         "revoked": False, "pending": False, "last_seen": "2026-11-20T10:00:00+00:00", "connected": False},
        {"id": "d-pending-rev", "name": "Stuck laptop", "account": "wd3", "created": "2026-11-15T00:00:00+00:00",
         "revoked": True, "pending": True, "last_seen": None, "connected": False},
        {"id": "d-connected", "name": "Workstation", "account": "wd4", "created": "2026-11-21T00:09:12+00:00",
         "revoked": False, "pending": False, "last_seen": "2026-11-22T12:00:00+00:00", "connected": True},
        {"id": "d-revoked-new", "name": "Recent acceptance", "account": "wd5", "created": "2026-11-22T11:52:00+00:00",
         "revoked": True, "pending": False, "last_seen": None, "connected": False},
    ]

    async def fake_devices(_subject, _recipient=None):
        return devices

    with TestClient(app, base_url=identity.settings.public_url) as client:
        assert sign_in(client, app, identity).status_code == 303
        monkeypatch.setattr(service.drive, "enabled", True)
        monkeypatch.setattr(service.drive, "observed", lambda: {"age": 5, "generation": 10, "devices": {}})
        monkeypatch.setattr(service.state, "drive_generation", lambda: 10)
        monkeypatch.setattr(service, "drive_devices", fake_devices)
        response = client.get("/connections", follow_redirects=False)
        assert response.status_code == 200
        html = response.text
        assert "File server online" in html
        assert "Active devices (2)" in html
        assert "Pending revocations (1)" in html
        assert "Revoked devices (2)" in html
        assert "Connect macOS, Linux, or manually" in html
        assert 'data-confirm-apply="Revoke device"' in html
        # Connected active device appears before idle active device.
        assert html.index("Workstation") < html.index("Idle laptop")
        # Pending revocation appears above active devices; confirmed revoked devices stay inside <details>.
        assert html.index("Stuck laptop") < html.index("Active devices (2)")
        revoked_section = html[html.index("Revoked devices (2)"):]
        assert "Recent acceptance" in revoked_section and "Old acceptance" in revoked_section
        assert revoked_section.index("Recent acceptance") < revoked_section.index("Old acceptance")
        assert "Old acceptance" not in html[:html.index("Revoked devices (2)")]


def test_web_opencloud_desktop_onboarding_and_hierarchy(browser_app, monkeypatch):
    from dataclasses import replace

    app, identity = browser_app
    service = app.state.service
    web = app.state.web

    with TestClient(app, base_url=identity.settings.public_url) as client:
        assert sign_in(client, app, identity).status_code == 303
        # Disabled by default: /desktop returns 404 and UI omits OpenCloud Desktop.
        assert client.get("/desktop").status_code == 404
        assert "OpenCloud Desktop" not in client.get("/").text
        assert "OpenCloud Desktop" not in client.get("/connections").text
        slug = service.state.list_wikis("owner")[0]["slug"]

        # Enable DAV desktop sync with dedicated OIDC client ID.
        dav_settings = replace(web.settings, dav_enabled=True, dav_oidc_client_id="wiki-desktop")
        monkeypatch.setattr(web, "settings", dav_settings)
        monkeypatch.setattr(service.drive, "enabled", True)
        monkeypatch.setattr(service.drive, "observed", lambda: {"age": 5, "generation": 10, "devices": {}})
        monkeypatch.setattr(service.state, "drive_generation", lambda: 10)

        # Home shows dismissible onboarding banner before wiki-desktop is observed.
        home = client.get("/")
        assert home.status_code == 200
        assert 'data-dismiss-key="wiki-desktop-banner-dismissed"' in home.text
        assert 'href="/desktop"' in home.text

        # Connections leads with OpenCloud Desktop as primary recommended option above SMB Network drive.
        conn = client.get("/connections")
        assert conn.status_code == 200
        assert "OpenCloud Desktop" in conn.text
        assert "Recommended · Works anywhere" in conn.text
        assert "Not set up yet" in conn.text
        assert conn.text.index("OpenCloud Desktop") < conn.text.index("Network drive")
        assert "(LAN · no install)" in conn.text
        assert "AI apps &amp; MCP" in conn.text
        assert f"{identity.settings.public_url.rstrip('/')}/mcp" in conn.text
        assert "wiki login" not in conn.text
        assert "Wiki CLI" not in conn.text

        # Dedicated /desktop setup page has server copy box, OS tabs, Microsoft Store / GitHub links, and folder guide.
        desktop = client.get("/desktop")
        assert desktop.status_code == 200
        assert identity.settings.public_url.rstrip("/") in desktop.text
        assert "https://apps.microsoft.com/detail/9pbx43hcmldq" in desktop.text
        assert "https://github.com/opencloud-eu/desktop/releases/latest" in desktop.text
        assert "winget install 9PBX43HCMLDQ" in desktop.text
        assert "How your Wikis folder works" in desktop.text
        for folder in ("wiki/", "raw/", "output/", "reference/"):
            assert folder in desktop.text

        # Wiki overview links to /desktop.
        wiki_page = client.get(f"/wikis/{slug}")
        assert wiki_page.status_code == 200
        assert 'href="/desktop"' in wiki_page.text

        # Once wiki-desktop is observed, banner hides and Last seen status + friendly name appear.
        service.state.observe_actor("owner", "wiki-desktop", "oauth")
        assert 'data-dismiss-key="wiki-desktop-banner-dismissed"' not in client.get("/").text
        conn_after = client.get("/connections")
        assert "Last seen" in conn_after.text and "Not set up yet" not in conn_after.text
        assert "Last seen" in client.get("/desktop").text
        agents_html = client.get("/agents").text
        assert "<h3>OpenCloud Desktop</h3>" in agents_html
        assert "<code>wiki-desktop</code>" in agents_html


def test_people_excludes_completed_revocations_and_default_rows_and_prunes_tombstones(tmp_path):
    from wiki_hub.state import State
    from wiki_hub.web_state import BrowserState

    db_path = tmp_path / "wiki-hub.db"
    state = State(db_path)
    state.add_wiki("starter", "Starter", "owner", "repo-owner", 1)
    # Completed revocation via complete_share removes the grants row.
    op, _ = state.begin_share("starter", "owner", "revoked-person", "read", "op-share-12345678")
    state.complete_share("starter", "revoked-person", op["id"])
    op2, _ = state.begin_share("starter", "owner", "revoked-person", "none", "op-revoke-12345678")
    state.complete_share("starter", "revoked-person", op2["id"])
    # Pending revocation stays visible until projection completes.
    state.begin_share("starter", "owner", "pending-revoke", "none", "op-pending-12345678")
    # Active grant stays visible; case-sensitive agent:/client- namespaces are excluded across all tables.
    op3, _ = state.begin_share("starter", "owner", "active-reader", "read", "op-active-12345678")
    state.complete_share("starter", "active-reader", op3["id"])
    op4, _ = state.begin_share("starter", "owner", "Client-human", "read", "op-client-human-1234")
    state.complete_share("starter", "Client-human", op4["id"])
    state.set_grant("starter", "client-workload", "read")
    state.projected("starter", "client-workload")
    state.set_user_status("client-suspended", True)
    state.user_projected("client-suspended")
    state.set_user_status("agent:suspended", True)
    state.user_projected("agent:suspended")
    # Completed revocation via projected() also deletes the tombstone.
    state.set_grant("starter", "projected-revoke", "none")
    state.projected("starter", "projected-revoke")
    # Default user_status / copy_settings rows are excluded; active/pending ones stay visible.
    state.set_user_status("unsuspended-person", False)
    state.user_projected("unsuspended-person")
    state.set_user_status("suspended-person", True)
    state.user_projected("suspended-person")
    state.set_copy_setting("user", "default-copies", True)
    state.copy_projected("user", "default-copies")
    state.set_copy_setting("user", "blocked-copies", False)
    state.copy_projected("user", "blocked-copies")
    # Revoked agent owner with no other state is excluded; active agent owner and active drive user stay visible.
    state.add_agent("agent:revoked", "revoked-agent-owner", "Old", "hash-1")
    state.revoke_agent("revoked-agent-owner", "agent:revoked")
    state.add_agent("agent:active", "active-agent-owner", "Live", "hash-2")
    state.add_drive_device("dev-1", "drive-person", "Laptop")

    # Legacy completed role='none' tombstone inserted directly is pruned on State startup.
    with state.connect() as db:
        db.execute(
            "INSERT INTO grants(wiki,subject,role,pending,updated) VALUES(?,?,?,?,?)",
            ("starter", "legacy-tombstone", "none", 0, "2026-10-24T10:04:38+00:00"),
        )
    state = State(db_path)
    with state.connect() as db:
        remaining = {row["subject"] for row in db.execute("SELECT subject FROM grants WHERE role='none' AND pending=0")}
    assert remaining == set()

    store = BrowserState(state, "0" * 64)
    subjects = {person["subject"] for person in store.people("https://id.example")}
    assert subjects == {
        "owner",
        "pending-revoke",
        "active-reader",
        "Client-human",
        "suspended-person",
        "blocked-copies",
        "active-agent-owner",
        "drive-person",
    }


def test_refresh_profiles_distinguishes_not_found_from_directory_outage(browser_app):
    app, identity = browser_app
    service = app.state.service
    service.state.add_wiki("starter", "Starter", "owner", "repo-owner", 1)
    service.state.set_user_status("deleted-user", True)
    service.state.user_projected("deleted-user")
    op, _ = service.state.begin_share("starter", "owner", "deleted-user", "read", "op-deleted-12345678")
    service.state.complete_share("starter", "deleted-user", op["id"])

    with TestClient(app, base_url=identity.settings.public_url) as client:
        sign_in(client, app, identity)
        # Healthy directory with a missing user reports not_found=1, unavailable=0.
        result = client.post("/ui/api/accounts/profiles", headers=csrf_headers(client, app), json={})
        assert result.status_code == 200
        body = result.json()
        assert body["unavailable"] == 0 and body["not_found"] == 1

        wiki_result = client.post("/ui/api/wikis/starter/profiles", headers=csrf_headers(client, app), json={})
        assert wiki_result.status_code == 200
        wiki_body = wiki_result.json()
        assert wiki_body["unavailable"] == 0 and wiki_body["not_found"] == 1 and wiki_body["pending"] is False

        # Outage reports unavailable>0 and pending=True on wiki profiles.
        identity.directory_down = True
        outage = client.post("/ui/api/accounts/profiles", headers=csrf_headers(client, app), json={})
        assert outage.status_code == 200 and outage.json()["unavailable"] == 2 and outage.json()["not_found"] == 0
        wiki_outage = client.post("/ui/api/wikis/starter/profiles", headers=csrf_headers(client, app), json={})
        assert wiki_outage.status_code == 202 and wiki_outage.json()["pending"] is True


def test_api_share_validates_human_recipient_against_directory(browser_app, monkeypatch):
    app, identity = browser_app
    service = app.state.service
    service.state.add_wiki("starter", "Starter", "owner", "repo-owner", 1)

    async def noop_project(*_args, **_kwargs):
        return None

    async def noop_drive(*_args, **_kwargs):
        return None

    monkeypatch.setattr(service, "_project_copies", noop_project)
    monkeypatch.setattr(service, "_drive_access_changed", noop_drive)

    def bearer(subject):
        identity.subject = subject
        return {"Authorization": "Bearer " + identity.tokens()["access_token"]}

    with TestClient(app, base_url=identity.settings.public_url) as client:
        # Unauthorized caller fails before touching the directory (no subject enumeration).
        identity.directory_calls.clear()
        denied = client.post(
            "/api/wikis/starter/share",
            headers=bearer("reader"),
            json={"subject": "missing-person", "role": "read"},
        )
        assert denied.status_code == 403 and not identity.directory_calls

        # Unknown subject is rejected with 400 and never written to grants.
        rejected = client.post(
            "/api/wikis/starter/share",
            headers=bearer("owner"),
            json={"subject": "missing-person", "role": "read"},
        )
        assert rejected.status_code == 400
        assert service.state.grants("starter") == []

        # Directory outage fails closed with 503 for new grants.
        identity.directory_down = True
        down = client.post(
            "/api/wikis/starter/share",
            headers=bearer("owner"),
            json={"subject": "reader", "role": "read"},
        )
        assert down.status_code == 503
        identity.directory_down = False

        # Valid admitted directory user succeeds and caches their profile.
        ok = client.post(
            "/api/wikis/starter/share",
            headers=bearer("owner"),
            json={"subject": "reader", "role": "read"},
        )
        assert ok.status_code == 200
        assert app.state.web.store.profile(identity.settings.oidc_issuer, "reader")["name"] == "Sam Rivera"

        # Unshare succeeds even if the user was deleted from the directory and the directory is down.
        del identity.users["reader"]
        identity.directory_down = True
        unshare = client.post(
            "/api/wikis/starter/unshare",
            headers=bearer("owner"),
            json={"subject": "reader"},
        )
        assert unshare.status_code == 200
        with service.state.connect() as db:
            assert db.execute("SELECT * FROM grants WHERE wiki='starter' AND subject='reader'").fetchone() is None


def test_api_share_fails_closed_on_missing_directory_key_and_malformed_directory_responses(browser_app, monkeypatch):
    from dataclasses import replace

    app, identity = browser_app
    service = app.state.service
    web = app.state.web
    service.state.add_wiki("starter", "Starter", "owner", "repo-owner", 1)

    async def noop_project(*_args, **_kwargs):
        return None

    async def noop_drive(*_args, **_kwargs):
        return None

    monkeypatch.setattr(service, "_project_copies", noop_project)
    monkeypatch.setattr(service, "_drive_access_changed", noop_drive)

    def bearer(subject):
        identity.subject = subject
        return {"Authorization": "Bearer " + identity.tokens()["access_token"]}

    with TestClient(app, base_url=identity.settings.public_url) as client:
        # Partial directory config (URL set, API key missing) must fail closed with 503.
        original_settings = web.directory.settings
        partial_settings = replace(original_settings, directory_api_key="")
        monkeypatch.setattr(web.directory, "settings", partial_settings)
        partial = client.post(
            "/api/wikis/starter/share",
            headers=bearer("owner"),
            json={"subject": "reader", "role": "read"},
        )
        assert partial.status_code == 503
        assert service.state.grants("starter") == []
        # Revocation still succeeds even when directory config is incomplete.
        revoke = client.post(
            "/api/wikis/starter/share",
            headers=bearer("owner"),
            json={"subject": "reader", "role": "none"},
        )
        assert revoke.status_code == 200
        monkeypatch.setattr(web.directory, "settings", original_settings)

        # Malformed JSON from directory returns 503 (not 400 invalid person).
        async def bad_json(*_args, **_kwargs):
            return httpx.Response(200, content=b"not-json")

        monkeypatch.setattr(web.identity, "transport", httpx.MockTransport(bad_json))
        malformed_json = client.post(
            "/api/wikis/starter/share",
            headers=bearer("owner"),
            json={"subject": "reader", "role": "read"},
        )
        assert malformed_json.status_code == 503

        # Missing allowedUserGroups field in restricted client response returns 503 (not 400 KeyError).
        async def missing_groups(request):
            if "/oidc/clients/" in request.url.path:
                return httpx.Response(200, json={"isGroupRestricted": True})
            return httpx.Response(200, json=identity.users["reader"])

        monkeypatch.setattr(web.identity, "transport", httpx.MockTransport(missing_groups))
        missing_field = client.post(
            "/api/wikis/starter/share",
            headers=bearer("owner"),
            json={"subject": "reader", "role": "read"},
        )
        assert missing_field.status_code == 503

        # Malformed user record (missing boolean disabled) returns 503 (not 400).
        async def bad_user(request):
            if "/oidc/clients/" in request.url.path:
                return httpx.Response(200, json={"isGroupRestricted": False})
            return httpx.Response(200, json={"id": "reader"})

        monkeypatch.setattr(web.identity, "transport", httpx.MockTransport(bad_user))
        malformed_user = client.post(
            "/api/wikis/starter/share",
            headers=bearer("owner"),
            json={"subject": "reader", "role": "read"},
        )
        assert malformed_user.status_code == 503
        assert service.state.grants("starter") == []


def test_web_backend_error_logs_sanitized_warning_and_agent_revoke_returns_pending(browser_app, monkeypatch, caplog):
    app, identity = browser_app
    service = app.state.service
    asyncio.run(service.create("owner", "starter", "Starter"))
    agent = asyncio.run(service.add_agent("owner", "Pending helper"))
    asyncio.run(service.share("owner", "starter", agent["id"], "contribute"))

    def failing_revoke(*_args):
        raise ForgejoError("Cannot remove Git access (HTTP 503). Retry unshare.")

    monkeypatch.setattr(service.forgejo, "revoke_copies", failing_revoke)
    with TestClient(app, base_url=identity.settings.public_url) as client:
        sign_in(client, app, identity)
        headers = csrf_headers(client, app)
        with caplog.at_level("WARNING", logger="wiki_hub.web"):
            response = client.post(f"/ui/api/agents/{agent['id']}/revoke", headers=headers, json={})
        assert response.status_code == 202
        assert response.json() == {"pending": True}
        assert any("ForgejoError" in record.getMessage() and "HTTP 503" in record.getMessage()
                   for record in caplog.records)
        page = client.get("/agents").text
        assert "Pending revocations (1)" in page
        assert "Retry revocation" in page
        assert "Revoked services" not in page


def test_cross_site_logout_csrf_rejected_even_without_session(browser_app):
    app, identity = browser_app
    web = app.state.web
    with TestClient(app, base_url=identity.settings.public_url) as client:
        for headers in ({}, {"Origin": "https://evil.example.test"}):
            response = client.post("/auth/logout", headers=headers, json={})
            assert response.status_code == 403
            set_cookies = response.headers.get_list("set-cookie")
            assert not any(web.cookie in header for header in set_cookies)
            assert not any(web.signed_out_cookie_prefix in header for header in set_cookies)
        # Automatic sign-in is not blocked by a cross-site logout attempt.
        entry = client.get("/", follow_redirects=False)
        assert entry.status_code == 303 and entry.headers["location"].startswith("/auth/login?automatic=1")

        # An expired or unknown session cookie also refuses cross-site logout without setting signed-out markers.
        client.cookies.set(web.cookie, "stale-unknown-session")
        stale = client.post("/auth/logout", headers={"Origin": "https://evil.example.test"}, json={})
        assert stale.status_code == 403
        set_cookies = stale.headers.get_list("set-cookie")
        assert not any(web.cookie in header for header in set_cookies)
        assert not any(web.signed_out_cookie_prefix in header for header in set_cookies)

        # Same-origin logout without a live session still clears cookies and sets the signed-out marker.
        same_origin = client.post("/auth/logout", headers={"Origin": identity.settings.public_url}, json={})
        assert same_origin.status_code == 200
        assert any(web.signed_out_cookie_prefix in header for header in same_origin.headers.get_list("set-cookie"))


def test_wiki_overview_keeps_non_searchable_output_files_alongside_searchable(browser_app, tmp_path, monkeypatch):
    import subprocess

    app, identity = browser_app
    service = app.state.service
    asyncio.run(service.create("owner", "starter", "Starter"))
    wiki = service.state.wiki("starter")
    checkout = tmp_path / "seed-outputs"
    remote = service.forgejo.repository_url(wiki["repo_owner"], "starter")
    subprocess.run(["git", "clone", remote, str(checkout)], check=True, capture_output=True)
    (checkout / "output").mkdir(parents=True, exist_ok=True)
    (checkout / "output" / "summary.md").write_text("# Quarterly Summary\n\nKey figures.\n", encoding="utf-8")
    (checkout / "output" / "chart.png").write_bytes(b"\x89PNG\r\n\x1a\nfake-png-bytes")
    subprocess.run(["git", "-C", str(checkout), "add", "output/summary.md", "output/chart.png"],
                   check=True, capture_output=True)
    subprocess.run(["git", "-C", str(checkout), "-c", "user.name=Owner", "-c", "user.email=owner@example.com",
                    "commit", "-m", "Add searchable and binary output files"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(checkout), "push", "origin", "HEAD:main"], check=True, capture_output=True)
    service.git.sync(wiki)
    original_pages = service.pages

    async def pages_with_searchable_output(*args, **kwargs):
        listing = await original_pages(*args, **kwargs)
        if not any(item.get("path") == "output/summary.md" for item in listing["files"]):
            listing["files"] = [*listing["files"], {"path": "output/summary.md", "title": "Quarterly Summary"}]
        return listing

    monkeypatch.setattr(service, "pages", pages_with_searchable_output)
    with TestClient(app, base_url=identity.settings.public_url) as client:
        sign_in(client, app, identity)
        page = client.get("/wikis/starter")
        assert page.status_code == 200
        assert "Outputs (2)" in page.text
        assert "Quarterly Summary" in page.text
        assert "/wikis/starter/view?path=output/summary.md" in page.text
        assert "output/chart.png" in page.text
        assert "Open in an authorized local copy" in page.text
        assert "/wikis/starter/view?path=output/chart.png" not in page.text


def test_short_name_patch_denied_reports_access_lost(browser_app):
    app, identity = browser_app
    service = app.state.service
    asyncio.run(service.create("owner", "starter", "Starter"))
    asyncio.run(service.share("owner", "starter", "reader", "admin"))
    with TestClient(app, base_url=identity.settings.public_url) as client:
        sign_in(client, app, identity, subject="reader")
        headers = csrf_headers(client, app)
        # Demote reader from admin to write; PATCH short-name must report access_lost: true.
        asyncio.run(service.share("owner", "starter", "reader", "write"))
        payload = {"short_name": "renamed", "expected_short_name": "starter", "expected_name_version": 0}
        denied = client.patch("/ui/api/wikis/starter/short-name", headers=headers, json=payload)
        assert denied.status_code == 403
        assert denied.json()["access_lost"] is True
        # Unshare completely; GET short-name must also report access_lost: true.
        asyncio.run(service.share("owner", "starter", "reader", "none"))
        denied_get = client.get("/ui/api/wikis/starter/short-name")
        assert denied_get.status_code == 403
        assert denied_get.json()["access_lost"] is True


def test_archive_pending_check_handles_concurrent_wiki_purge(browser_app, monkeypatch):
    app, identity = browser_app
    service = app.state.service
    asyncio.run(service.create("owner", "starter", "Starter"))
    with TestClient(app, base_url=identity.settings.public_url) as client:
        sign_in(client, app, identity)
        headers = csrf_headers(client, app)
        original_wiki = service.state.wiki

        async def archive_during_purge(*_args, **_kwargs):
            monkeypatch.setattr(service.state, "wiki", lambda slug: None if slug == "starter" else original_wiki(slug))
            raise ForgejoError("backend failed during archive")

        monkeypatch.setattr(service, "archive", archive_during_purge)
        response = client.post("/ui/api/wikis/starter/archive", headers=headers, json={"archived": True})
        assert response.status_code == 503
        assert "did not complete" in response.json()["error"]


def test_importing_wiki_sources_endpoint_and_conversation_panel_gating(browser_app):
    app, identity = browser_app
    service = app.state.service
    service.state.add_wiki("importing-wiki", "Importing Wiki", "owner", "repo-owner", 99)
    with service.state.connect() as db:
        db.execute("UPDATE wikis SET status='importing' WHERE slug='importing-wiki'")

    with TestClient(app, base_url=identity.settings.public_url) as client:
        sign_in(client, app, identity)
        headers = csrf_headers(client, app)

        sources = client.get("/ui/api/wikis/importing-wiki/sources")
        assert sources.status_code == 200
        body = sources.json()
        assert body["has_sources"] is False
        assert body["jobs"] == []
        assert body["access"]["status"] == "importing"

        posted = client.post(
            "/ui/api/wikis/importing-wiki/sources",
            headers=headers,
            json={"filename": "note.txt", "content_base64": "aGk=", "submission_id": "sub-1"},
        )
        assert posted.status_code == 400
        assert "import" in posted.json()["error"].lower() or "finish" in posted.json()["error"].lower()

        page = client.get("/wikis/importing-wiki")
        assert page.status_code == 200
        assert 'id="conversation-page"' not in page.text
