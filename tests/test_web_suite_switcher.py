"""Tests for the optional Connect suite Apps switcher and display-only session groups."""

import json
import logging
import os
import socket
import threading
import time
from dataclasses import replace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import httpx2 as httpx
import pytest
import uvicorn
from playwright.sync_api import expect, sync_playwright
from signin_window.connections import SuiteDirectory
from starlette.testclient import TestClient
from test_web import FakeIdentity, sign_in

from wiki_hub.auth import create_verifier
from wiki_hub.config import Settings, parse_suite_directory
from wiki_hub.server import create_app
from wiki_hub.web_identity import BASE_BROWSER_SCOPE, parse_display_groups

SUITE_JSON = json.dumps({
    "name": "Example Suite",
    "endpoint": {
        "title": "Assistant MCP endpoint",
        "url": "https://mcp.example.com/mcp",
        "help": "Copy into your assistant.",
    },
    "apps": [
        {
            "label": "Wiki Hub",
            "url": "https://wiki.example.test/",
            "section": "Knowledge",
            "description": "Shared knowledge bases",
            "endpoint": True,
        },
        {
            "label": "Connections",
            "url": "https://connect.example.com/",
            "section": "Account",
            "description": "Connected accounts",
        },
        {
            "label": "Research Notes",
            "url": "https://research.example.com/",
            "section": "Knowledge",
            "description": "Research archive",
            "groups": ["research"],
        },
        {
            "label": "Finance Desk",
            "url": "https://finance.example.com/",
            "section": "Operations",
            "description": "Reports and filings",
            "groups": ["finance"],
        },
    ],
})


def _web_settings(settings, suite_directory, dav_enabled=False):
    return replace(
        settings,
        web_client_id="wiki-web",
        web_client_secret="synthetic-web-client-secret",
        web_session_key="synthetic-session-key-32-characters-minimum",
        directory_url="https://id.example.test",
        directory_api_key="synthetic-directory-key",
        suite_directory=suite_directory,
        dav_enabled=dav_enabled,
    )


def _make_app_with_identity(service, identity):
    updated = identity.settings
    service.settings = updated
    verifier = create_verifier(updated)
    verifier._fetch_jwks = AsyncMock(return_value={"keys": [identity.key.as_dict(private=False)]})
    transport = httpx.MockTransport(lambda request: identity.handle(request))
    app = create_app(updated, service, verifier, web_transport=transport)
    return app, identity


def _make_app(settings, service, *, suite_directory=None, dav_enabled=False):
    identity = FakeIdentity(_web_settings(settings, suite_directory, dav_enabled))
    return _make_app_with_identity(service, identity)


def test_unconfigured_directory_keeps_scope_session_and_html_unchanged(settings, service):
    app, identity = _make_app(settings, service, suite_directory=None)
    with TestClient(app, base_url=identity.settings.public_url) as client:
        login = client.get("/auth/login", follow_redirects=False)
        assert login.status_code == 303
        params = parse_qs(urlsplit(login.headers["location"]).query)
        assert params["scope"] == [BASE_BROWSER_SCOPE]
        assert "groups" not in params["scope"][0].split()

        identity.id_changes["groups"] = ["research"]
        identity.nonce = params["nonce"][0]
        callback = client.get(
            "/auth/callback",
            params={"code": "synthetic-code", "state": params["state"][0]},
            follow_redirects=False,
        )
        assert callback.status_code == 303

        web = app.state.web
        session = web.store.session(client.cookies[web.cookie], web.settings.oidc_issuer)
        assert "_groups" not in session["token"]

        home = client.get("/")
        assert home.status_code == 200
        assert "suite-switch" not in home.text
        assert "suite-menu" not in home.text
        assert "<small>Workspace</small>" in home.text


def test_configured_directory_adds_groups_scope_filters_links_marks_current_and_omits_endpoint(
    settings, service, caplog
):
    directory = SuiteDirectory.from_json(SUITE_JSON)
    app, identity = _make_app(settings, service, suite_directory=directory)
    with caplog.at_level(logging.DEBUG):
        with TestClient(app, base_url=identity.settings.public_url) as client:
            login = client.get("/auth/login", follow_redirects=False)
            assert login.status_code == 303
            params = parse_qs(urlsplit(login.headers["location"]).query)
            assert params["scope"] == [BASE_BROWSER_SCOPE + " groups"]

            identity.id_changes["groups"] = ["research"]
            identity.nonce = params["nonce"][0]
            callback = client.get(
                "/auth/callback",
                params={"code": "synthetic-code", "state": params["state"][0]},
                follow_redirects=False,
            )
            assert callback.status_code == 303

            home = client.get("/")
            assert home.status_code == 200
            assert 'class="suite-switch"' in home.text
            assert 'aria-label="Apps"' in home.text
            assert "<small>Example Suite</small>" in home.text
            assert "<h2>Knowledge</h2>" in home.text
            assert "<h2>Account</h2>" in home.text
            assert "<h2>Operations</h2>" not in home.text
            assert 'href="https://wiki.example.test/" aria-current="page"' in home.text
            assert 'href="https://connect.example.com/"' in home.text
            assert 'href="https://research.example.com/"' in home.text
            assert "Research archive" in home.text
            assert 'href="https://finance.example.com/"' not in home.text
            assert "suite-mark" in home.text
            # Endpoint row is never rendered in Wiki Hub.
            assert "Assistant MCP endpoint" not in home.text
            assert "https://mcp.example.com/mcp" not in home.text
            assert 'class="endpoint"' not in home.text

    # Group names are never logged.
    for record in caplog.records:
        assert "research" not in record.getMessage()


def test_unrestricted_entries_shown_when_provider_omits_groups_claim(settings, service):
    directory = SuiteDirectory.from_json(SUITE_JSON)
    app, identity = _make_app(settings, service, suite_directory=directory)
    with TestClient(app, base_url=identity.settings.public_url) as client:
        callback = sign_in(client, app, identity)
        assert callback.status_code == 303
        home = client.get("/")
        assert home.status_code == 200
        assert 'class="suite-switch"' in home.text
        assert 'href="https://connect.example.com/"' in home.text
        assert 'href="https://wiki.example.test/" aria-current="page"' in home.text
        assert 'href="https://research.example.com/"' not in home.text
        assert 'href="https://finance.example.com/"' not in home.text


def test_switcher_without_current_match_still_renders_without_current_marker(settings, service):
    other_only = SuiteDirectory.from_json(json.dumps({
        "name": "Example Suite",
        "apps": [
            {"label": "Connections", "url": "https://connect.example.com/", "section": "Account"},
            {"label": "Research", "url": "https://research.example.com/", "groups": ["research"]},
        ],
    }))
    app, identity = _make_app(settings, service, suite_directory=other_only)
    with TestClient(app, base_url=identity.settings.public_url) as client:
        identity.id_changes["groups"] = ["research"]
        assert sign_in(client, app, identity).status_code == 303
        home = client.get("/")
        assert home.status_code == 200
        assert 'class="suite-switch"' in home.text
        assert 'href="https://connect.example.com/"' in home.text
        assert 'href="https://research.example.com/"' in home.text
        menu_html = home.text.split('class="suite-menu"', 1)[1].split("</details>", 1)[0]
        assert 'aria-current="page"' not in menu_html


def test_switcher_absent_on_signed_out_signin_error_and_refused_pages(settings, service):
    directory = SuiteDirectory.from_json(SUITE_JSON)
    app, identity = _make_app(settings, service, suite_directory=directory, dav_enabled=False)
    with TestClient(app, base_url=identity.settings.public_url) as client:
        signed_out = client.get("/auth/signed-out")
        assert signed_out.status_code == 200
        assert "suite-switch" not in signed_out.text

        bad_callback = client.get("/auth/callback", params={"code": "x", "state": "invalid"})
        assert bad_callback.status_code == 400
        assert "suite-switch" not in bad_callback.text

        # Signed-in non-owner hitting refused page (/administration -> 403) and error page (/desktop -> 404).
        identity.id_changes["groups"] = ["research"]
        assert sign_in(client, app, identity, subject="reader").status_code == 303

        refused = client.get("/administration")
        assert refused.status_code == 403
        assert "suite-switch" not in refused.text

        not_found = client.get("/desktop")
        assert not_found.status_code == 404
        assert "suite-switch" not in not_found.text

        # Suspended person failing admission gets refused without switcher.
        service.state.set_user_status("reader", True)
        suspended = client.get("/")
        assert suspended.status_code == 403
        assert "suite-switch" not in suspended.text

    # Unconfigured browser sign-in page omits switcher.
    disabled_settings = replace(settings, web_client_id="", web_session_key="", suite_directory=directory)
    disabled_app = create_app(disabled_settings, service, create_verifier(disabled_settings))
    with TestClient(disabled_app, base_url=disabled_settings.public_url) as client:
        page = client.get("/")
        assert page.status_code == 200
        assert "suite-switch" not in page.text


@pytest.mark.parametrize(
    "raw",
    [
        "not-json-SENSITIVE_MARKER_12345",
        '{"name": "SENSITIVE_MARKER_12345", "apps": "bad"}',
        '{"name": "Suite", "apps": [{"label": "Bad", "url": "http://SENSITIVE_MARKER_12345.example.com"}]}',
    ],
)
def test_malformed_directory_fails_closed_and_omits_value_from_warning(monkeypatch, caplog, raw, settings, service):
    with caplog.at_level(logging.WARNING):
        parsed = parse_suite_directory(raw)
    assert parsed is None
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "SIGNIN_WINDOW_SUITE" in warnings[0]
    assert "SENSITIVE_MARKER_12345" not in warnings[0]

    # Settings.from_env() fails closed to None and leaves authorization scope unchanged.
    caplog.clear()
    env = {
        "WIKI_PUBLIC_URL": "https://wiki.example.test",
        "OIDC_ISSUER": "https://id.example.test",
        "WIKI_OIDC_CLIENT_ID": "wiki-cli",
        "FORGEJO_URL": "https://git.example.test",
        "FORGEJO_PUBLIC_URL": "https://git.example.test",
        "FORGEJO_USERNAME": "system",
        "FORGEJO_PASSWORD": "synthetic-password",
        "WIKI_INGEST_URL": "https://ingest.example.test",
        "WIKI_EXTRACTION_URL": "https://extract.example.test",
        "SIGNIN_WINDOW_SUITE": raw,
    }
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    with caplog.at_level(logging.WARNING):
        loaded = Settings.from_env()
    assert loaded.suite_directory is None
    assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 1
    assert all("SENSITIVE_MARKER_12345" not in r.getMessage() for r in caplog.records)

    app, identity = _make_app(settings, service, suite_directory=loaded.suite_directory)
    with TestClient(app, base_url=identity.settings.public_url) as client:
        login = client.get("/auth/login", follow_redirects=False)
        params = parse_qs(urlsplit(login.headers["location"]).query)
        assert params["scope"] == [BASE_BROWSER_SCOPE]


@pytest.mark.parametrize(
    "bad_claim",
    [
        "research",
        {"research": True},
        123,
        ["research", 42],
        ["research", None],
        [f"group-{i}" for i in range(101)],
        ["x" * 201],
    ],
)
def test_groups_claim_validation_bounds_reject_malformed_and_proceed(settings, service, bad_claim):
    assert parse_display_groups(bad_claim) is None
    directory = SuiteDirectory.from_json(SUITE_JSON)
    app, identity = _make_app(settings, service, suite_directory=directory)
    with TestClient(app, base_url=identity.settings.public_url) as client:
        identity.id_changes["groups"] = bad_claim
        assert sign_in(client, app, identity).status_code == 303
        web = app.state.web
        session = web.store.session(client.cookies[web.cookie], web.settings.oidc_issuer)
        assert session["token"]["_groups"] == []
        home = client.get("/")
        assert home.status_code == 200
        assert 'href="https://connect.example.com/"' in home.text
        assert 'href="https://research.example.com/"' not in home.text


def test_groups_claim_validation_accepts_max_bounds():
    boundary = ["g" * 200 for _ in range(100)]
    assert parse_display_groups(boundary) == boundary


def test_groups_are_fixed_at_sign_in_and_refresh_never_escalates_scope_or_reads_new_groups(settings, service):
    directory = SuiteDirectory.from_json(SUITE_JSON)
    identity = FakeIdentity(_web_settings(settings, directory))
    token_requests = []
    original_handle = identity.handle
    original_tokens = identity.tokens
    inject_body_groups = False

    def recording_handle(request):
        if request.url.path == "/token":
            token_requests.append(parse_qs(request.content.decode()))
        return original_handle(request)

    def custom_tokens():
        payload = original_tokens()
        if inject_body_groups:
            payload["_groups"] = ["finance"]
        return payload

    identity.handle = recording_handle
    identity.tokens = custom_tokens
    app, _ = _make_app_with_identity(service, identity)

    with TestClient(app, base_url=identity.settings.public_url) as client:
        identity.id_changes["groups"] = ["research"]
        assert sign_in(client, app, identity).status_code == 303
        web = app.state.web
        sid = client.cookies[web.cookie]

        # The provider now reports different groups, in the identity token and in the response body.
        identity.id_changes["groups"] = ["finance"]
        inject_body_groups = True
        session = web.store.session(sid, web.settings.oidc_issuer)
        session["token"]["expires_at"] = 0
        web.store.update_session(sid, session["token"], session["csrf"])
        home = client.get("/")
        assert home.status_code == 200
        assert 'href="https://research.example.com/"' in home.text
        assert 'href="https://finance.example.com/"' not in home.text
        assert web.store.session(sid, web.settings.oidc_issuer)["token"]["_groups"] == ["research"]

    refreshes = [form for form in token_requests if form.get("grant_type") == ["refresh_token"]]
    assert refreshes
    assert all(form["scope"] == [BASE_BROWSER_SCOPE] for form in refreshes)


def test_refresh_survives_identity_key_outage_and_keeps_rotated_tokens(settings, service):
    directory = SuiteDirectory.from_json(SUITE_JSON)
    identity = FakeIdentity(_web_settings(settings, directory))
    fail_keys = False
    original_handle = identity.handle

    def flaky_handle(request):
        if fail_keys and "jwks" in request.url.path:
            raise httpx.ConnectError("synthetic key endpoint outage")
        return original_handle(request)

    identity.handle = flaky_handle
    app, _ = _make_app_with_identity(service, identity)
    with TestClient(app, base_url=identity.settings.public_url) as client:
        identity.id_changes["groups"] = ["research"]
        assert sign_in(client, app, identity).status_code == 303
        web = app.state.web
        sid = client.cookies[web.cookie]
        web.identity.keys_until = 0
        session = web.store.session(sid, web.settings.oidc_issuer)
        session["token"]["expires_at"] = 0
        web.store.update_session(sid, session["token"], session["csrf"])
        fail_keys = True
        home = client.get("/")
        assert home.status_code == 200
        stored = web.store.session(sid, web.settings.oidc_issuer)["token"]
        assert stored["_groups"] == ["research"]
        assert stored["expires_at"] > 0


def test_old_format_stored_session_loads_without_groups(settings, service):
    directory = SuiteDirectory.from_json(SUITE_JSON)
    app, identity = _make_app(settings, service, suite_directory=directory)
    web = app.state.web
    tokens = identity.tokens()
    tokens["expires_at"] = int(time.time()) + 900
    tokens.update(_sid="", _issued_at=int(time.time()))
    assert "_groups" not in tokens
    sid, _ = web.store.create_session(web.settings.oidc_issuer, "owner", tokens)
    web.store.put_profile(web.settings.oidc_issuer, {
        "subject": "owner", "name": "Alex Morgan", "email": "alex@example.com", "username": "alex",
    })
    with TestClient(app, base_url=identity.settings.public_url) as client:
        client.cookies.set(web.cookie, sid)
        home = client.get("/")
        assert home.status_code == 200
        assert 'class="suite-switch"' in home.text
        assert 'href="https://connect.example.com/"' in home.text
        assert 'href="https://research.example.com/"' not in home.text


def test_stored_groups_never_affect_access_decisions(settings, service):
    directory = SuiteDirectory.from_json(SUITE_JSON)
    app, identity = _make_app(settings, service, suite_directory=directory)
    # Create starter wiki owned by "owner" first.
    with TestClient(app, base_url=identity.settings.public_url) as owner_client:
        assert sign_in(owner_client, app, identity, subject="owner").status_code == 303
        assert owner_client.get("/").status_code == 200

    def probe_reader(groups):
        with TestClient(app, base_url=identity.settings.public_url) as client:
            identity.id_changes["groups"] = groups
            assert sign_in(client, app, identity, subject="reader").status_code == 303
            return {
                "admin": client.get("/administration").status_code,
                "owner_wiki": client.get("/wikis/starter").status_code,
                "owner_access_api": client.get("/ui/api/wikis/starter/access").status_code,
                "home": client.get("/").status_code,
            }

    baseline = probe_reader([])
    invented = probe_reader(["owner", "admin", "admins", "wiki-admins", "superusers", "*"])
    assert baseline == {"admin": 403, "owner_wiki": 403, "owner_access_api": 403, "home": 200}
    assert invented == baseline


def test_directory_labels_descriptions_sections_and_name_are_escaped(settings, service):
    xss = SuiteDirectory.from_json(json.dumps({
        "name": "<script>alert(1)</script>",
        "apps": [
            {
                "label": "Wiki <b>Hub</b>",
                "url": "https://wiki.example.test/",
                "section": "<img src=x>",
                "description": 'Desc <script>alert("a")</script>',
            },
            {
                "label": "<svg onload=alert(2)>",
                "url": "https://other.example.com/",
                "section": "<img src=x>",
                "description": "<script>alert(3)</script>",
            },
        ],
    }))
    app, identity = _make_app(settings, service, suite_directory=xss)
    with TestClient(app, base_url=identity.settings.public_url) as client:
        assert sign_in(client, app, identity).status_code == 303
        home = client.get("/")
        assert home.status_code == 200
        assert "<script>alert(1)</script>" not in home.text
        assert "<svg onload=alert(2)>" not in home.text
        assert "<script>alert(3)</script>" not in home.text
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in home.text
        assert "&lt;img src=x&gt;" in home.text
        assert "&lt;svg onload=alert(2)&gt;" in home.text
        assert "&lt;script&gt;alert(3)&lt;/script&gt;" in home.text


@pytest.mark.skipif(
    not os.environ.get("WIKI_TEST_BROWSER"),
    reason="Run make check-browser to enable Chromium",
)
def test_suite_switcher_browser_interaction_responsive_and_themes(settings, service):
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    public = f"http://127.0.0.1:{port}"
    local_suite = SuiteDirectory.from_json(json.dumps({
        "name": "Example Suite",
        "apps": [
            {
                "label": "Wiki Hub",
                "url": "https://wiki.example.com/",
                "section": "Knowledge",
                "description": "Shared knowledge bases",
            },
            {
                "label": "Connections",
                "url": "https://connect.example.com/",
                "section": "Account",
                "description": "Connected accounts",
            },
            {
                "label": "Research Notes",
                "url": "https://research.example.com/",
                "section": "Knowledge",
                "description": "Research archive",
                "groups": ["research"],
            },
        ],
    }))
    updated = replace(
        settings,
        public_url=public,
        web_client_id="wiki-web",
        web_client_secret="synthetic-web-client-secret",
        web_session_key="synthetic-session-key-32-characters-minimum",
        suite_directory=local_suite,
    )
    service.settings = updated
    identity = FakeIdentity(updated)
    verifier = create_verifier(updated)
    verifier._fetch_jwks = AsyncMock(return_value={"keys": [identity.key.as_dict(private=False)]})
    app = create_app(updated, service, verifier, web_transport=httpx.MockTransport(identity.handle))

    web = app.state.web
    tokens = identity.tokens()
    tokens["expires_at"] = int(time.time()) + 900
    tokens.update(_sid="", _issued_at=int(time.time()), _groups=["research"])
    sid, _ = web.store.create_session(web.settings.oidc_issuer, "owner", tokens)
    web.store.put_profile(web.settings.oidc_issuer, {
        "subject": "owner", "name": "Alex Morgan", "email": "alex@example.com", "username": "alex",
    })

    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    assert server.started

    try:
        chrome = os.environ.get("CHROME_PATH") or None
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(executable_path=chrome)
            try:
                for scheme in ("light", "dark"):
                    for width, height in ((320, 740), (390, 844), (1280, 800)):
                        context = browser.new_context(
                            viewport={"width": width, "height": height},
                            color_scheme=scheme,
                        )
                        context.add_cookies([{
                            "name": web.cookie, "value": sid, "url": public,
                        }])
                        page = context.new_page()
                        errors = []
                        page.on("pageerror", lambda err, e=errors: e.append(str(err)))
                        page.goto(public + "/", wait_until="networkidle")

                        switcher = page.locator("details.suite-switch")
                        summary = switcher.locator("summary")
                        expect(summary).to_be_visible()
                        box = summary.bounding_box()
                        assert box is not None and box["width"] >= 44 and box["height"] >= 44
                        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")

                        # Open via keyboard, verify menu links & touch targets, close via Escape.
                        summary.focus()
                        page.keyboard.press("Enter")
                        expect(switcher).to_have_attribute("open", "")
                        expect(page.locator(".suite-menu")).to_be_visible()
                        link_box = page.locator(".suite-menu a").first.bounding_box()
                        assert link_box is not None and link_box["height"] >= 44
                        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")

                        page.keyboard.press("Escape")
                        expect(switcher).not_to_have_attribute("open", "")
                        expect(summary).to_be_focused()

                        # Open via click, close via outside click.
                        summary.click()
                        expect(switcher).to_have_attribute("open", "")
                        page.mouse.click(10, height - 20)
                        expect(switcher).not_to_have_attribute("open", "")
                        assert not errors
                        context.close()
            finally:
                browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=5)


@pytest.mark.parametrize("configured", [False, True])
def test_sign_in_never_adopts_groups_from_the_token_response_body(settings, service, configured):
    directory = SuiteDirectory.from_json(SUITE_JSON) if configured else None
    identity = FakeIdentity(_web_settings(settings, directory))
    original_tokens = identity.tokens

    def tokens_with_body_groups():
        payload = original_tokens()
        payload["_groups"] = ["finance"]
        return payload

    identity.tokens = tokens_with_body_groups
    app, _ = _make_app_with_identity(service, identity)
    with TestClient(app, base_url=identity.settings.public_url) as client:
        assert sign_in(client, app, identity).status_code == 303
        web = app.state.web
        stored = web.store.session(client.cookies[web.cookie], web.settings.oidc_issuer)["token"]
        assert stored.get("_groups", []) == []
        assert ("_groups" in stored) is configured
