"""Opt-in real browser acceptance against fake OIDC and disposable Git state.

Run `make check-browser` after installing Playwright Chromium and its OS libraries.
"""

import asyncio
import json
import os
import re
import socket
import subprocess
import threading
import time
from contextlib import asynccontextmanager
from dataclasses import replace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, quote, urlencode

import httpx
import httpx2
import pytest
import uvicorn
from playwright.sync_api import expect, sync_playwright
from starlette.responses import HTMLResponse, RedirectResponse
from starlette.routing import Route
from test_drive import FakeAgent
from test_web import FakeIdentity

from wiki_hub.auth import create_verifier
from wiki_hub.forgejo import Forgejo, ForgejoError
from wiki_hub.lifecycle import safe_remove
from wiki_hub.server import create_app
from wiki_hub.service import Denied, Service

pytestmark = [
    pytest.mark.skipif(not os.environ.get("WIKI_TEST_BROWSER"),
                       reason="Run make check-browser to enable Chromium"),
    pytest.mark.soak,
]


@pytest.mark.parametrize("revision", ["a" * 40, "b" * 64, "unknown"])
def test_build_revision_disclosure_with_keyboard_and_touch(running_web, revision):
    app, _identity, public = running_web
    app.state.web.templates.globals.update(source_revision=revision, short_revision=revision[:12])
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        context = browser.new_context(viewport={"width": 320, "height": 844}, has_touch=True)
        page = context.new_page()
        page.goto(public + "/auth/login")
        summary = page.locator(".app-footer summary")
        details = page.locator(".app-footer details")
        for _ in range(20):
            page.keyboard.press("Tab")
            if summary.evaluate("el => el === document.activeElement"):
                break
        expect(summary).to_be_focused()
        page.keyboard.press("Enter")
        expect(details).to_have_attribute("open", "")
        page.keyboard.press("Space")
        expect(details).not_to_have_attribute("open", "")
        summary.tap()
        code = details.locator("code")
        expect(code).to_have_text(revision)
        code.click(click_count=3)
        assert page.evaluate("getSelection().toString().trim()") == revision
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        browser.close()


@pytest.mark.surface("web:drive_windows_setup")
@pytest.mark.parametrize("running_web", ["drive"], indirect=True)
def test_windows_setup_download_copy_and_narrow_layout(running_web):
    app, _identity, public = running_web
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        context = browser.new_context(permissions=["clipboard-read", "clipboard-write"])
        page = context.new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto(public + "/drive/windows")
        expect(page.get_by_role("heading", name="Your wikis. In Explorer.")).to_be_visible()
        expect(page.get_by_text("No install · No administrator access", exact=False)).to_be_visible()
        with page.expect_download() as pending:
            page.get_by_role("link", name="Download for Windows").click()
        assert pending.value.suggested_filename == "Wiki-Connect.cmd"
        expect(page.get_by_role("status").filter(has_text="Download requested")).to_be_visible()
        assert "-EncodedCommand" in open(pending.value.path()).read()
        assert app.state.service.state.drive_devices("owner") == []
        page.get_by_text("Use PowerShell instead", exact=True).click()
        page.get_by_role("button", name="Copy command", exact=True).click()
        expect(page.locator("#drive-copy-status")).to_have_text("Copied. Paste into PowerShell and press Enter.")
        assert page.evaluate("navigator.clipboard.readText()") == page.locator("#drive-command").input_value()
        page.set_viewport_size({"width": 375, "height": 812})
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        expect(page.get_by_role("link", name="Download for Windows")).to_be_visible()
        assert not errors
        browser.close()


@pytest.mark.parametrize("running_web", ["drive"], indirect=True)
def test_windows_setup_without_clipboard_or_javascript(running_web):
    _app, _identity, public = running_web
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        page.goto(public + "/drive/windows?format=page&action=disconnect")
        expect(page.get_by_role("heading", name="Disconnect this PC.")).to_be_visible()
        page.get_by_text("Use PowerShell instead", exact=True).click()
        page.evaluate("Object.defineProperty(navigator, 'clipboard', {value: undefined, configurable: true})")
        page.get_by_role("button", name="Copy command", exact=True).click()
        expect(page.locator("#drive-copy-status")).to_contain_text("Press Ctrl+C")
        assert page.locator("#drive-command").evaluate("el => el.selectionEnd === el.value.length")
        context = browser.new_context(java_script_enabled=False)
        without_js = context.new_page()
        without_js.goto(public + "/drive/windows")
        with without_js.expect_download() as pending:
            without_js.get_by_role("link", name="Download for Windows").click()
        assert pending.value.suggested_filename == "Wiki-Connect.cmd"
        without_js.get_by_text("Use PowerShell instead", exact=True).click()
        expect(without_js.get_by_label("Connect command")).to_be_visible()
        browser.close()


@pytest.fixture
def running_web(settings, service, request):
    if getattr(request, "param", None) == "drive":
        settings = replace(settings, drive_dir=settings.state_dir / "drive",
                           drive_control_dir=settings.state_dir / "control", drive_server="files.example.test",
                           drive_confirm_seconds=1)
        service = Service(settings, service.forgejo, runner=service.runner)
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    public = f"http://127.0.0.1:{listener.getsockname()[1]}"
    settings = replace(settings, public_url=public, oidc_audience=public + "/mcp", web_client_id="wiki-web",
                       web_client_secret="synthetic-web-client-secret",
                       web_session_key="synthetic-browser-session-key-32",
                       directory_url="https://id.example.test", directory_api_key="synthetic-directory-key")
    identity = FakeIdentity(settings)
    verifier = create_verifier(settings)
    verifier._fetch_jwks = AsyncMock(return_value={"keys": [identity.key.as_dict(private=False)]})
    nonces = {}

    def identity_endpoint(request):
        if request.url.path == "/token":
            code = parse_qs(request.content.decode()).get("code", [""])[0]
            if code in nonces:
                identity.nonce = nonces.pop(code)
        response = identity.handle(request)
        if request.url.path == "/.well-known/openid-configuration":
            value = response.json()
            value["authorization_endpoint"] = public + "/synthetic-authorize"
            return httpx2.Response(200, json=value)
        return response

    async def authorize(request):
        code = "synthetic-code-" + request.query_params["state"]
        nonces[code] = request.query_params["nonce"]
        return RedirectResponse(public + "/auth/callback?" + urlencode({
            "state": request.query_params["state"], "code": code}), status_code=303)

    app = create_app(settings, service, verifier, web_transport=httpx2.MockTransport(identity_endpoint))
    if settings.drive_enabled:
        file_server = app.state.file_server = FakeAgent(settings.drive_control_dir)
        original_lifespan = app.router.lifespan_context

        @asynccontextmanager
        async def lifespan(app):
            async with original_lifespan(app):
                task = asyncio.create_task(file_server.run())
                try:
                    yield
                finally:
                    file_server.running = False
                    await task

        app.router.lifespan_context = lifespan
    app.router.routes.insert(0, Route("/synthetic-authorize", authorize))
    asyncio.run(service.create("owner", "starter", "Team handbook"))
    server = uvicorn.Server(uvicorn.Config(app, log_level="error", access_log=False))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        if not thread.is_alive() or time.monotonic() > deadline:
            raise RuntimeError("Synthetic web server did not start")
        time.sleep(.02)
    try:
        yield app, identity, public
    finally:
        server.should_exit = True
        thread.join(10)
        listener.close()
        assert not thread.is_alive()


def browser_sign_in(page, identity, public, subject="owner"):
    identity.subject = subject
    page.goto(public)
    expect(page.get_by_role("heading", name="My wikis", exact=True)).to_be_visible()


@pytest.mark.surface("web:auth_signin_signout")
def test_browser_automatic_sign_in_deep_link_and_explicit_sign_out(running_web):
    app, _identity, public = running_web
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        context = browser.new_context()
        page = context.new_page()
        authorizations = []
        page.on("request", lambda request: authorizations.append(request.url)
                if request.url.startswith(public + "/synthetic-authorize?") else None)
        page.goto(public + "/wikis/starter/access")
        expect(page.get_by_role("heading", name="Manage access", exact=True)).to_be_visible()
        expect(page).to_have_url(public + "/wikis/starter/access")
        assert len(authorizations) == 1
        page.get_by_role("button", name="Sign out", exact=True).click()
        expect(page).to_have_url(public + "/auth/signed-out")
        expect(page.get_by_role("heading", name="You’re signed out of Wiki Hub.")).to_be_visible()
        page.reload()
        expect(page.get_by_role("link", name="Sign in again", exact=True)).to_be_visible()
        assert len(authorizations) == 1
        assert context.request.get(public + "/ui/api/session").status == 401
        assert all(cookie["name"] != app.state.web.cookie for cookie in context.cookies())
        page.get_by_role("link", name="Sign in again", exact=True).click()
        expect(page.get_by_role("heading", name="My wikis", exact=True)).to_be_visible()
        assert len(authorizations) == 2
        page.go_back()
        expect(page.get_by_role("heading", name="My wikis", exact=True)).to_be_visible()
        expect(page).to_have_url(public + "/")
        assert len(authorizations) == 2
        context.close()
        browser.close()


def test_browser_retained_legacy_logout_handler_stays_signed_out(running_web):
    _app, _identity, public = running_web
    legacy_script = """
document.getElementById('logout').addEventListener('click', async () => {
  await fetch('/auth/logout', {method: 'POST', credentials: 'same-origin',
    headers: {'Content-Type': 'application/json',
      'X-CSRF-Token': document.querySelector('meta[name="csrf-token"]').content}, body: '{}'});
  location.assign('/');
});
"""
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        context = browser.new_context()
        context.route("**/ui/assets/app.js?*", lambda route: route.fulfill(
            status=200, content_type="text/javascript", body=legacy_script))
        page = context.new_page()
        authorizations = []
        page.on("request", lambda request: authorizations.append(request.url)
                if request.url.startswith(public + "/synthetic-authorize?") else None)
        page.goto(public)
        expect(page.get_by_role("heading", name="My wikis", exact=True)).to_be_visible()
        context.unroute("**/ui/assets/app.js?*")
        page.get_by_role("button", name="Sign out", exact=True).click()
        expect(page.get_by_role("heading", name="You’re signed out of Wiki Hub.")).to_be_visible()
        page.reload()
        expect(page.get_by_role("link", name="Sign in again", exact=True)).to_be_visible()
        assert context.request.get(public + "/ui/api/session").status == 401
        assert len(authorizations) == 1
        page.get_by_role("link", name="Sign in again", exact=True).click()
        expect(page.get_by_role("heading", name="My wikis", exact=True)).to_be_visible()
        assert len(authorizations) == 2
        context.close()
        browser.close()


def test_browser_logout_survives_another_tabs_inflight_navigation(running_web):
    app, _identity, public = running_web
    entered, release = threading.Event(), threading.Event()

    async def delayed_page(request):
        entered.set()
        assert await asyncio.to_thread(release.wait, 10)
        return await app.state.web.page(request)

    app.router.routes.insert(0, Route("/connections", delayed_page))
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        context = browser.new_context()
        first, second = context.new_page(), context.new_page()
        first.goto(public)
        expect(first.get_by_role("heading", name="My wikis", exact=True)).to_be_visible()
        second.evaluate("url => { location.assign(url); }", public + "/connections")
        try:
            assert entered.wait(10)
            first.get_by_role("button", name="Sign out", exact=True).click()
            expect(first.get_by_role("heading", name="You’re signed out of Wiki Hub.")).to_be_visible()
        finally:
            release.set()
        expect(second.get_by_role("heading", name="You’re signed out of Wiki Hub.")).to_be_visible()
        first.reload()
        expect(first.get_by_role("heading", name="You’re signed out of Wiki Hub.")).to_be_visible()
        assert context.request.get(public + "/ui/api/session").status == 401
        second.get_by_role("link", name="Sign in again", exact=True).click()
        expect(second.get_by_role("heading", name="Connections", exact=True)).to_be_visible()
        expect(second).to_have_url(public + "/connections")
        context.close()
        browser.close()


def test_browser_delayed_automatic_entry_keeps_the_first_tab_usable(running_web):
    _app, identity, public = running_web
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        context = browser.new_context()
        first, second = context.new_page(), context.new_page()
        held = []

        def hold_redirect(route):
            held.append((route, route.fetch(max_redirects=0)))

        second.route(public + "/connections", hold_redirect, times=1)
        second.evaluate("url => { location.assign(url); }", public + "/connections")
        deadline = time.monotonic() + 10
        while not held and time.monotonic() < deadline:
            second.wait_for_timeout(20)
        assert len(held) == 1 and held[0][1].status == 303
        first.goto(public)
        expect(first.get_by_role("heading", name="My wikis", exact=True)).to_be_visible()
        token = first.locator('meta[name="csrf-token"]').get_attribute("content")
        held[0][0].fulfill(response=held[0][1])
        expect(second.get_by_role("heading", name="Connections", exact=True)).to_be_visible()
        assert second.locator('meta[name="csrf-token"]').get_attribute("content") == token
        assert len(identity.token_calls) == 1
        snapshot = context.request.get(public + "/ui/api/wikis/starter/access").json()
        changed = context.request.post(public + "/ui/api/wikis/starter/access", data={
            "subject": "reader", "role": "read", "version": snapshot["version"],
            "operation_id": "delayed-browser-entry-change"},
            headers={"Origin": public, "X-CSRF-Token": token})
        assert changed.status == 200
        first.get_by_role("button", name="Sign out", exact=True).click()
        expect(first.get_by_role("heading", name="You’re signed out of Wiki Hub.")).to_be_visible()
        assert context.request.get(public + "/ui/api/session").status == 401
        context.close()
        browser.close()


@pytest.mark.parametrize("logout_tab", [0, 3])
def test_browser_concurrent_tab_signins_keep_mutations_and_logout_usable(running_web, logout_tab):
    _app, _identity, public = running_web
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        context = browser.new_context()
        paths = ["/", "/connections", "/trash", "/agents"]
        tabs = [context.new_page() for _ in paths]
        for tab, path in zip(tabs, paths, strict=True):
            tab.evaluate("url => { location.assign(url); }", public + path)
        tokens = []
        for tab, path in zip(tabs, paths, strict=True):
            expect(tab).to_have_url(public + path)
            expect(tab.locator('meta[name="csrf-token"]')).to_have_count(1)
            tokens.append(tab.locator('meta[name="csrf-token"]').get_attribute("content"))
        snapshot = context.request.get(public + "/ui/api/wikis/starter/access").json()
        changed = context.request.post(public + "/ui/api/wikis/starter/access", data={
            "subject": "reader", "role": "read", "version": snapshot["version"],
            "operation_id": "concurrent-tabs-change"},
            headers={"Origin": public, "X-CSRF-Token": tokens[logout_tab]})
        assert changed.status == 200
        assert len(set(tokens)) == 1
        tabs[logout_tab].get_by_role("button", name="Sign out", exact=True).click()
        expect(tabs[logout_tab].get_by_role("heading", name="You’re signed out of Wiki Hub.")).to_be_visible()
        assert context.request.get(public + "/ui/api/session").status == 401
        tabs[1].reload()
        expect(tabs[1].get_by_role("heading", name="You’re signed out of Wiki Hub.")).to_be_visible()
        context.close()
        browser.close()


def test_browser_explicit_reauthentication_rotates_with_an_abandoned_tab(running_web):
    app, _identity, public = running_web
    provider = next(route.endpoint for route in app.router.routes if route.path == "/synthetic-authorize")
    prompted = []

    async def authorize(request):
        if not prompted:
            prompted.append(True)
            return HTMLResponse("<h1>Synthetic provider prompt</h1>")
        return await provider(request)

    app.router.routes.insert(0, Route("/synthetic-authorize", authorize))
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        context = browser.new_context()
        abandoned, first, retry = [context.new_page() for _ in range(3)]
        abandoned.goto(public + "/connections")
        expect(abandoned.get_by_role("heading", name="Synthetic provider prompt")).to_be_visible()
        abandoned.close()
        first.goto(public)
        expect(first.get_by_role("heading", name="My wikis", exact=True)).to_be_visible()
        old_token = first.locator('meta[name="csrf-token"]').get_attribute("content")
        retry.goto(public + "/auth/callback?state=stale")
        retry.get_by_role("link", name="Sign in again", exact=True).click()
        expect(retry.get_by_role("heading", name="My wikis", exact=True)).to_be_visible()
        assert retry.locator('meta[name="csrf-token"]').get_attribute("content") != old_token
        assert context.request.post(public + "/ui/api/agents", data={"name": "Rotation probe"},
                                    headers={"Origin": public, "X-CSRF-Token": old_token}).status == 403
        retry.get_by_role("button", name="Sign out", exact=True).click()
        expect(retry.get_by_role("heading", name="You’re signed out of Wiki Hub.")).to_be_visible()
        context.close()
        browser.close()


@pytest.mark.parametrize("login_after_logout", [False, True])
def test_browser_logout_rejects_a_callback_missing_from_its_cookie_snapshot(running_web, login_after_logout):
    app, _identity, public = running_web
    web = app.state.web
    armed, prompt = threading.Event(), threading.Event()
    login_done, logout_arrived, callback_arrived, logout_done, marker_seen = [threading.Event() for _ in range(5)]
    provider = next(route.endpoint for route in app.router.routes if route.path == "/synthetic-authorize")

    async def authorize(request):
        return HTMLResponse("<h1>Synthetic provider prompt</h1>") if prompt.is_set() else await provider(request)

    async def login(request):
        response = await web.login(request)
        if armed.is_set():
            login_done.set()
            assert await asyncio.to_thread(logout_arrived.wait, 10)
        return response

    async def logout(request):
        if armed.is_set() and not login_after_logout:
            logout_arrived.set()
            assert await asyncio.to_thread(callback_arrived.wait, 10)
        response = await web.logout(request)
        logout_done.set()
        if armed.is_set() and login_after_logout:
            logout_arrived.set()
            assert await asyncio.to_thread(callback_arrived.wait, 10)
        return response

    async def callback(request):
        if armed.is_set():
            callback_arrived.set()
            assert await asyncio.to_thread(logout_done.wait, 10)
        response = await web.callback(request)
        if armed.is_set():
            assert await asyncio.to_thread(marker_seen.wait, 10)
        return response

    for route in (Route("/synthetic-authorize", authorize), Route("/auth/login", login),
                  Route("/auth/logout", logout, methods=["POST"]), Route("/auth/callback", callback)):
        app.router.routes.insert(0, route)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        context = browser.new_context()
        first, second = context.new_page(), context.new_page()
        first.goto(public)
        expect(first.get_by_role("heading", name="My wikis", exact=True)).to_be_visible()
        second.goto(public + ("/connections" if login_after_logout else "/auth/callback?state=stale"))
        armed.set()
        if login_after_logout:
            first.get_by_role("button", name="Sign out", exact=True).click(no_wait_after=True)
            assert logout_done.wait(10)
            second.evaluate("() => location.reload()")
        else:
            second.get_by_role("link", name="Sign in again", exact=True).click(no_wait_after=True)
            assert login_done.wait(10)
            first.get_by_role("button", name="Sign out", exact=True).click(no_wait_after=True)
        deadline = time.monotonic() + 10
        while not any(cookie["name"].startswith(web.signed_out_cookie_prefix) for cookie in context.cookies()):
            assert time.monotonic() < deadline
            first.wait_for_timeout(20)
        marker_seen.set()
        expect(first.get_by_role("heading", name="You’re signed out of Wiki Hub.")).to_be_visible()
        expect(second.get_by_text("Sign-in could not be completed. Start sign-in again.")).to_be_visible()
        armed.clear()
        assert context.request.get(public + "/ui/api/session").status == 401
        persistent = [cookie for cookie in context.cookies() if cookie["expires"] != -1]
        prompt.set()
        second.get_by_role("link", name="Sign in again", exact=True).click()
        expect(second.get_by_role("heading", name="Synthetic provider prompt")).to_be_visible()
        assert context.request.get(public + "/ui/api/session").status == 401
        restarted = browser.new_context()
        restarted.add_cookies(persistent)
        page = restarted.new_page()
        page.goto(public)
        expect(page.get_by_role("heading", name="Synthetic provider prompt")).to_be_visible()
        assert restarted.request.get(public + "/ui/api/session").status == 401
        restarted.close()
        prompt.clear()
        second.reload()
        expect(second.get_by_role("heading", name="My wikis", exact=True)).to_be_visible()
        assert context.request.get(public + "/ui/api/session").status == 200
        context.close()
        browser.close()


def test_browser_immediately_expiring_sign_in_stops_on_a_recoverable_error(running_web):
    _app, identity, public = running_web
    original = identity.tokens

    def short_tokens():
        identity.access_changes = {"exp": int(time.time()) + 20}
        value = original()
        value.pop("refresh_token")
        return value

    identity.tokens = short_tokens
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        context = browser.new_context()
        page = context.new_page()
        page.goto(public + "/connections")
        expect(page.get_by_text("Sign-in could not be completed. Start sign-in again.")).to_be_visible()
        assert len(identity.token_calls) == 1
        assert context.request.get(public + "/ui/api/session").status == 401
        identity.tokens, identity.access_changes = original, {}
        page.get_by_role("link", name="Sign in again", exact=True).click()
        expect(page.get_by_role("heading", name="My wikis", exact=True)).to_be_visible()
        assert len(identity.token_calls) == 2
        context.close()
        browser.close()


def test_browser_full_sharing_pending_recovery_mobile_and_keyboard(running_web, monkeypatch, tmp_path):
    app, identity, public = running_web
    service = app.state.service
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        context = browser.new_context(viewport={"width": 1280, "height": 960})
        page = context.new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        browser_sign_in(page, identity, public)
        page.get_by_role("link", name="Share", exact=True).click()
        expect(page.get_by_role("heading", name="Manage access")).to_be_visible()
        page.locator("#add-open").click()
        expect(page.locator("#person-search")).to_be_focused()
        page.keyboard.press("Escape")
        expect(page.locator("#add-dialog")).not_to_be_visible()
        expect(page.locator("#add-open")).to_be_focused()
        page.locator("#add-open").click()
        page.get_by_label("Name or account email").fill("Sam")
        page.get_by_role("button").filter(has_text="Sam Rivera").click()
        page.locator("#new-role").select_option("contribute")
        expect(page.locator("#role-description")).to_contain_text("Accepted ingests save automatically")
        # Selection must survive a real rejection before intent was saved.
        identity.users["reader"]["disabled"] = True
        page.locator("#add-submit").click()
        expect(page.locator("#add-error")).to_contain_text("active person")
        expect(page.locator("#add-dialog")).to_be_visible()
        expect(page.locator("#new-role")).to_have_value("contribute")
        identity.users["reader"]["disabled"] = False
        lost_reply = False

        def lose_first_reply(route):
            nonlocal lost_reply
            if route.request.method == "POST" and not lost_reply:
                route.fetch()  # Server accepted the change, but its reply never reaches the caller.
                lost_reply = True
                route.abort()
            else:
                route.continue_()

        page.route(public + "/ui/api/wikis/starter/access", lose_first_reply)
        page.locator("#add-submit").click()
        member = page.locator('[data-member="reader"]')
        expect(member.get_by_role("combobox")).to_have_value("contribute")
        expect(page.locator("#add-dialog")).not_to_be_visible()
        assert len(service.state.access_activity("starter")) == 1
        member.get_by_role("combobox").select_option("write")
        member.get_by_role("button", name="Save", exact=True).click()
        expect(page.locator("#message")).to_contain_text("confirmed")
        expect(member.get_by_role("combobox")).to_have_value("write")
        # The confirmation from adding this person can still be visible, and
        # the select already contains the unsaved draft. Wait for the saved row
        # before changing the backend used by the in-flight role update.
        expect(member.get_by_role("button", name="Save", exact=True)).not_to_be_visible()
        assert service.state.role("reader", "starter") == "write"
        original = service.forgejo.set_collaborator

        def unavailable(*_args):
            raise ForgejoError("Synthetic backend outage")

        monkeypatch.setattr(service.forgejo, "set_collaborator", unavailable)
        member.get_by_role("button", name="Remove access for Sam Rivera", exact=True).click()
        page.get_by_role("button", name="Remove access", exact=True).click()
        expect(member).to_contain_text("Removal pending")
        assert service.state.role("reader", "starter") is None
        expect(member).to_contain_text("Git or drive access may remain")
        page.screenshot(path=str(tmp_path / "web-access-desktop.png"), full_page=True)
        page.set_viewport_size({"width": 360, "height": 800})
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.screenshot(path=str(tmp_path / "web-access-mobile.png"), full_page=True)
        monkeypatch.setattr(service.forgejo, "set_collaborator", original)
        member.get_by_role("button", name="Retry update").click()
        expect(member).to_have_count(0)
        expect(page.locator("#activity-list")).to_contain_text("removed access")
        assert service.state.grants("starter") == [] and errors == []
        context.close()
        browser.close()


def test_browser_revoked_session_clears_membership_on_focus(running_web):
    app, identity, public = running_web
    service = app.state.service
    asyncio.run(service.share("owner", "starter", "reader", "admin"))
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        browser_sign_in(page, identity, public, subject="reader")
        page.locator('a[href="/wikis/starter/access"]').click()
        expect(page.locator("#member-list")).to_be_visible()
        identity.subject = "owner"
        response = httpx2.post(public + "/api/wikis/starter/unshare", json={"subject": "reader"},
                               headers={"Authorization": "Bearer " + identity.tokens()["access_token"]})
        assert response.status_code == 200
        page.evaluate("window.dispatchEvent(new Event('focus'))")
        expect(page.get_by_role("heading", name="Access unavailable")).to_be_visible()
        expect(page.locator("#member-list")).to_have_count(0)
        expect(page.locator("#main")).not_to_contain_text("Team handbook")
        browser.close()


@pytest.mark.parametrize("invalidated", ["logout", "read_lost", "expired", "deleted", "suspended"])
def test_browser_access_loss_discards_inflight_success(running_web, invalidated):
    app, identity, public = running_web
    service = app.state.service
    asyncio.run(service.share("owner", "starter", "reader", "read"))
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        context = browser.new_context()
        first = context.new_page()
        browser_sign_in(first, identity, public, subject="reader")
        delayed = []
        # Deliver a late successful reply even if the page aborts its request.
        first.add_init_script("""const originalFetch = window.fetch;
          window.fetch = (url, options) => originalFetch(url, String(url).endsWith('/sources')
            ? {...options, signal: undefined} : options);""")

        def hold_first_success(route):
            if delayed:
                route.continue_()
            else:
                response = route.fetch()
                assert response.status == 200
                delayed.append((route, response))
                first.evaluate("window.syntheticResponseHeld = true")

        first.route("**/ui/api/wikis/starter/sources", hold_first_success)
        first.goto(public + "/wikis/starter")
        expect(first.locator("#wiki-label")).to_contain_text("Team handbook")
        first.wait_for_function("() => window.syntheticResponseHeld === true")
        assert delayed
        if invalidated == "logout":
            second = context.new_page()
            second.goto(public)
            second.get_by_role("button", name="Sign out", exact=True).click()
            expect(second.get_by_role("heading", name="You’re signed out of Wiki Hub.")).to_be_visible()
        else:
            if invalidated == "read_lost":
                identity.subject = "owner"
                response = httpx2.post(public + "/api/wikis/starter/unshare", json={"subject": "reader"},
                                       headers={"Authorization": "Bearer " + identity.tokens()["access_token"]})
                assert response.status_code == 200
            elif invalidated == "suspended":
                service.state.set_user_status("reader", True)
            elif invalidated == "expired":
                with service.state.connect() as db:
                    db.execute("UPDATE browser_sessions SET expires=0")
            else:
                cookie = next(cookie for cookie in context.cookies() if cookie["name"] == app.state.web.cookie)
                app.state.web.store.delete_session(cookie["value"])
            first.evaluate("window.dispatchEvent(new Event('focus'))")
        expect(first.get_by_role("heading", name="Access unavailable")).to_be_visible()
        for route, response in delayed:
            route.fulfill(response=response)
        expect(first.locator("#wiki-label")).to_have_count(0)
        expect(first.locator("#main")).not_to_contain_text("Team handbook")
        browser.close()


def test_administration_automatically_resolves_names_and_retry_preserves_unsaved_settings(running_web):
    app, identity, public = running_web
    asyncio.run(app.state.service.share("owner", "starter", "reader", "read"))
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        browser_sign_in(page, identity, public)
        page.goto(public + "/administration")
        row = page.locator('[data-account="reader"]')
        expect(row.get_by_role("heading")).to_have_text("Sam Rivera")
        expect(row.locator("[data-account-detail]")).to_have_text("sam@example.com")
        checkbox = row.get_by_label("Allow managed copies and drive access")
        checkbox.set_checked(not checkbox.is_checked())
        draft = checkbox.is_checked()
        identity.directory_down = True
        page.get_by_role("button", name="Refresh names", exact=True).click()
        expect(page.locator("#profile-message")).to_contain_text("could not be refreshed")
        expect(row.get_by_role("heading")).to_have_text("Sam Rivera")
        assert checkbox.is_checked() == draft
        identity.directory_down = False
        identity.users["reader"]["displayName"] = '<script>name is text</script>'
        page.get_by_role("button", name="Refresh names", exact=True).click()
        expect(row.get_by_role("heading")).to_have_text('<script>name is text</script>')
        assert row.locator("script").count() == 0 and checkbox.is_checked() == draft
        assert app.state.service.state.role("reader", "starter") == "read"
        browser.close()


def test_browser_older_refresh_cannot_replace_a_confirmed_role(running_web):
    app, identity, public = running_web
    asyncio.run(app.state.service.share("owner", "starter", "reader", "read"))
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        browser_sign_in(page, identity, public)
        page.get_by_role("link", name="Share", exact=True).click()
        member = page.locator('[data-member="reader"]')
        expect(member.get_by_role("combobox")).to_have_value("read")
        held = []

        def hold_first_snapshot(route):
            if route.request.method == "GET" and not held:
                held.append((route, route.fetch()))
            else:
                route.continue_()

        page.route(public + "/ui/api/wikis/starter/access", hold_first_snapshot)
        page.evaluate("window.dispatchEvent(new Event('focus'))")
        deadline = time.monotonic() + 10
        while not held and time.monotonic() < deadline:
            page.wait_for_timeout(25)
        assert held
        member.get_by_role("combobox").select_option("write")
        member.get_by_role("button", name="Save", exact=True).click()
        expect(page.locator("#message")).to_contain_text("confirmed")
        expect(member.get_by_role("combobox")).to_have_value("write")
        expect(member.get_by_role("button", name="Save", exact=True)).not_to_be_visible()
        route, response = held[0]
        route.fulfill(response=response)
        page.wait_for_load_state("networkidle")
        expect(member.get_by_role("combobox")).to_have_value("write")
        assert app.state.service.state.role("reader", "starter") == "write"
        browser.close()


def test_browser_restored_share_page_rechecks_revoked_access(running_web):
    app, identity, public = running_web
    service = app.state.service
    asyncio.run(service.share("owner", "starter", "reader", "admin"))
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        browser_sign_in(page, identity, public, subject="reader")
        page.goto(public + "/wikis/starter/access")
        expect(page.locator('[data-member="reader"]')).to_be_visible()
        page.locator("#add-open").click()
        identity.subject = "owner"
        response = httpx2.post(public + "/api/wikis/starter/unshare", json={"subject": "reader"},
                               headers={"Authorization": "Bearer " + identity.tokens()["access_token"]})
        assert response.status_code == 200
        # A browser restoring a document need not emit focus or visibilitychange.
        page.evaluate("window.dispatchEvent(new PageTransitionEvent('pageshow', {persisted: true}))")
        expect(page.get_by_role("heading", name="Access unavailable")).to_be_visible()
        expect(page.locator("#member-list")).to_have_count(0)
        expect(page.locator("#add-dialog")).to_have_count(0)
        browser.close()


def test_browser_saving_one_member_preserves_another_members_draft(running_web):
    app, identity, public = running_web
    for subject in ("reader", "other"):
        asyncio.run(app.state.service.share("owner", "starter", subject, "read"))
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        browser_sign_in(page, identity, public)
        page.get_by_role("link", name="Share", exact=True).click()
        reader = page.locator('[data-member="reader"]')
        other = page.locator('[data-member="other"]')
        expect(reader.get_by_role("combobox")).to_have_value("read")
        reader.get_by_role("combobox").select_option("write")
        other.get_by_role("combobox").select_option("contribute")
        reader.get_by_role("button", name="Save", exact=True).click()
        expect(page.locator("#message")).to_contain_text("confirmed")
        expect(reader.get_by_role("combobox")).to_have_value("write")
        expect(reader.get_by_role("button", name="Save", exact=True)).not_to_be_visible()
        expect(other.get_by_role("combobox")).to_have_value("contribute")
        expect(other.get_by_role("button", name="Save", exact=True)).to_be_visible()
        assert app.state.service.state.role("other", "starter") == "read"
        browser.close()


@pytest.mark.surface("web:agents_manage")
def test_browser_agent_secret_is_once_only_and_registration_grants_nothing(running_web):
    app, identity, public = running_web
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 360, "height": 800})
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        browser_sign_in(page, identity, public)
        page.get_by_role("link", name="Wiki access", exact=True).click()
        page.get_by_text("Register a service", exact=True).click()
        page.get_by_label("Service name", exact=True).fill("Synthetic helper")
        page.get_by_role("button", name="Register service", exact=True).click()
        expect(page.locator("#credential-dialog")).to_be_visible()
        secret = page.locator("#credential-values dd").nth(1).inner_text()
        assert secret.startswith("whagent_")
        agent = app.state.service.state.token_agent(secret)
        assert app.state.service.state.role(agent, 'starter') is None
        assert page.evaluate("localStorage.length + sessionStorage.length") == 0
        page.keyboard.press("Escape")
        expect(page.locator("#credential-dialog")).to_be_visible()
        page.get_by_role("button", name="I have saved them").click()
        expect(page.get_by_role("heading", name="Synthetic helper", exact=True)).to_be_visible()
        assert secret not in page.content()
        page.on("dialog", lambda dialog: dialog.accept())
        page.get_by_text("Edit details", exact=True).click()
        page.get_by_label("Name", exact=True).fill("Workshop filing")
        page.get_by_label("Purpose", exact=True).fill("Files workshop sources")
        page.get_by_role("button", name="Save details", exact=True).click()
        expect(page.get_by_role("heading", name="Workshop filing", exact=True)).to_be_visible()
        expect(page.locator("main")).to_contain_text("Files workshop sources")
        page.get_by_role("button", name="Revoke Workshop filing", exact=True).click()
        page.locator("#confirm-apply").click()
        expect(page.locator("main")).to_contain_text("Revoked")
        assert app.state.service.state.token_agent(secret) is None
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert errors == []
        browser.close()


@pytest.mark.surface("web:wiki_settings_copies")
def test_browser_settings_pending_retry_and_revoked_manager_focus(running_web, monkeypatch):
    app, identity, public = running_web
    service = app.state.service
    asyncio.run(service.share('owner', 'starter', 'reader', 'admin'))
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        browser_sign_in(page, identity, public, subject='reader')
        page.goto(public + '/wikis/starter/settings')
        page.on('dialog', lambda dialog: dialog.accept())
        original = service.forgejo.revoke_copies

        def unavailable(*_args):
            raise ForgejoError('Synthetic backend unavailable')

        monkeypatch.setattr(service.forgejo, 'revoke_copies', unavailable)
        page.get_by_label('Allow managed copies and drive access').uncheck()
        page.get_by_role('button', name='Save copy settings', exact=True).click()
        page.locator("#confirm-apply").click()
        expect(page.locator('#message')).to_contain_text('pending')
        assert service.state.copy_setting('wiki', 'starter')['pending']
        page.get_by_role('link', name='Refresh status', exact=True).click()
        expect(page.get_by_role('button', name='Retry copy settings', exact=True)).to_be_visible()
        monkeypatch.setattr(service.forgejo, 'revoke_copies', original)
        page.get_by_role('button', name='Retry copy settings', exact=True).click()
        page.locator("#confirm-apply").click()
        expect(page.get_by_role('button', name='Save copy settings', exact=True)).to_be_visible()
        assert not service.state.copy_setting('wiki', 'starter')['pending']
        identity.subject = 'owner'
        response = httpx2.post(public + '/api/wikis/starter/share', json={'subject': 'reader', 'role': 'read'},
                               headers={'Authorization': 'Bearer ' + identity.tokens()['access_token']})
        assert response.status_code == 200
        page.evaluate("window.dispatchEvent(new Event('focus'))")
        expect(page.get_by_role('heading', name='Access unavailable', exact=True)).to_be_visible()
        expect(page.get_by_label('Allow managed copies and drive access')).to_have_count(0)
        browser.close()


def test_browser_lost_agent_key_requires_review_and_revoke(running_web):
    app, identity, public = running_web
    service = app.state.service
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        browser_sign_in(page, identity, public)
        page.goto(public + '/agents')

        def lose_reply(route):
            route.fetch()
            route.abort()

        page.route(public + '/ui/api/agents', lose_reply)
        page.get_by_text('Register a service', exact=True).click()
        page.get_by_label('Service name', exact=True).fill('Lost key helper')
        register = page.get_by_role('button', name='Register service', exact=True)
        register.click()
        expect(page.locator('#message')).to_contain_text('key was not received')
        expect(register).to_be_disabled()
        # Enter or another submit event must not make a duplicate either.
        page.locator('.manage-form').last.evaluate('(form) => form.requestSubmit()')
        assert len(service.state.agents('owner')) == 1
        page.get_by_role('link', name='Review agents', exact=True).click()
        expect(page.get_by_role('heading', name='Lost key helper', exact=True)).to_be_visible()
        page.on('dialog', lambda dialog: dialog.accept())
        page.get_by_role('button', name='Revoke Lost key helper', exact=True).click()
        page.locator("#confirm-apply").click()
        expect(page.locator('main')).to_contain_text('Revoked')
        assert service.state.agents('owner')[0]['revoked']
        page.unroute(public + '/ui/api/agents', lose_reply)
        page.get_by_text('Register a service', exact=True).click()
        page.get_by_label('Service name', exact=True).fill('Replacement helper')
        page.get_by_role('button', name='Register service', exact=True).click()
        expect(page.locator('#credential-dialog')).to_be_visible()
        assert len(service.state.agents('owner')) == 2
        assert not service.state.grants('starter')
        browser.close()


def test_browser_partial_profile_refresh_reports_directory_without_access_warning(running_web):
    app, identity, public = running_web
    service = app.state.service
    asyncio.run(service.share('owner', 'starter', 'reader', 'read'))
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        browser_sign_in(page, identity, public)
        page.goto(public + '/wikis/starter/access')
        identity.directory_down = True
        page.get_by_role('button', name='Refresh member names', exact=True).click()
        expect(page.locator('#message')).to_contain_text('Some member names could not be refreshed')
        expect(page.locator('#message')).to_contain_text('wiki access has not changed')
        expect(page.locator('#message')).not_to_contain_text('previous backend state')
        assert service.state.role('reader', 'starter') == 'read'
        identity.directory_down = False
        page.get_by_role('button', name='Refresh member names', exact=True).click()
        expect(page.locator('#message')).to_be_empty()
        expect(page.get_by_role('heading', name='Manage access', exact=True)).to_be_visible()
        browser.close()


@pytest.mark.surface("web:connections_devices")
@pytest.mark.parametrize('running_web', ['drive'], indirect=True)
def test_browser_device_lost_password_and_connected_revocation(running_web, monkeypatch):
    app, identity, public = running_web
    service, file_server = app.state.service, app.state.file_server
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={'width': 360, 'height': 800})
        browser_sign_in(page, identity, public)
        page.goto(public + '/connections')

        def lose_reply(route):
            route.fetch()
            route.abort()

        page.route(public + '/ui/api/devices', lose_reply)
        page.get_by_text('Connect macOS, Linux, or manually', exact=True).click()
        page.get_by_label('Device name', exact=True).fill('Lost password laptop')
        page.get_by_role('button', name='Create device credentials', exact=True).click()
        expect(page.locator('#message')).to_contain_text('password was not received')
        expect(page.get_by_role('button', name='Create device credentials')).to_be_disabled()
        assert len(service.state.drive_devices('owner')) == 1
        assert 'wd1' in file_server.passdb
        file_server.connected.add('wd1')
        page.get_by_role('link', name='Review devices', exact=True).click()
        expect(page.get_by_role('heading', name='Lost password laptop', exact=True)).to_be_visible()
        expect(page.locator('main')).to_contain_text('wd1')
        apply = file_server.apply
        monkeypatch.setattr(file_server, 'apply', lambda: None)
        page.on('dialog', lambda dialog: dialog.accept())
        page.get_by_role('button', name='Revoke Lost password laptop', exact=True).click()
        page.locator("#confirm-apply").click()
        expect(page.locator('#message')).to_contain_text('pending file-server confirmation')
        assert 'wd1' in file_server.passdb
        page.get_by_role('link', name='Refresh status', exact=True).click()
        expect(page.get_by_role('button', name='Retry revocation of Lost password laptop')).to_be_visible()
        monkeypatch.setattr(file_server, 'apply', apply)
        page.get_by_role('button', name='Retry revocation of Lost password laptop').click()
        page.locator("#confirm-apply").click()
        expect(page.get_by_role('button', name='Retry revocation of Lost password laptop')).to_have_count(0)
        assert 'wd1' not in file_server.passdb and 'wd1' not in file_server.connected
        expect(page.get_by_text('Revoked devices (1)', exact=True)).to_be_visible()
        page.unroute(public + '/ui/api/devices', lose_reply)
        page.get_by_text('Connect macOS, Linux, or manually', exact=True).click()
        page.get_by_label('Device name', exact=True).fill('Replacement laptop')
        page.get_by_role('button', name='Create device credentials', exact=True).click()
        expect(page.locator('#credential-dialog')).to_be_visible()
        secret = page.locator('#credential-values dd').last.inner_text()
        assert secret in file_server.passdb.values()
        page.get_by_role('button', name='I have saved them', exact=True).click()
        assert secret not in page.content()
        assert page.evaluate('localStorage.length + sessionStorage.length') == 0
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        browser.close()


@pytest.mark.surface("web:administration_accounts")
def test_browser_owner_suspension_pending_retry_and_existing_session(running_web, monkeypatch):
    app, identity, public = running_web
    service = app.state.service
    asyncio.run(service.share('owner', 'starter', 'reader', 'read'))
    # A workload bound to this person must be blocked along with its owner.
    owned_agent = asyncio.run(service.add_workload_agent('owner', 'Reader helper', 'synthetic-helper', 'reader'))
    asyncio.run(service.share('owner', 'starter', owned_agent['id'], 'read'))
    service.allowed(owned_agent['id'], 'starter')
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        owner = browser.new_page(viewport={'width': 360, 'height': 800})
        reader = browser.new_page()
        browser_sign_in(reader, identity, public, subject='reader')
        browser_sign_in(owner, identity, public)
        owner.goto(public + '/administration')
        assert owner.evaluate('document.documentElement.scrollWidth <= innerWidth')
        account = owner.locator('section.panel').filter(has=owner.locator('input[name=subject][value=reader]'))
        expect(account).to_have_count(1)
        owner.on('dialog', lambda dialog: dialog.accept())
        original = service.forgejo.revoke_copies
        monkeypatch.setattr(service.forgejo, 'revoke_copies',
                            lambda *_: (_ for _ in ()).throw(ForgejoError('Synthetic outage')))
        account.get_by_label('Suspend this account and its owned agents').check()
        account.get_by_role('button', name='Save account status', exact=True).click()
        owner.locator("#confirm-apply").click()
        expect(owner.locator('#message')).to_contain_text('account update is pending')
        assert service.state.user_status('reader')['pending']
        with pytest.raises(Denied):
            service.allowed(owned_agent['id'], 'starter')
        reader.evaluate("window.dispatchEvent(new Event('focus'))")
        expect(reader.get_by_role('heading', name='Access unavailable', exact=True)).to_be_visible()
        owner.get_by_role('link', name='Refresh status', exact=True).click()
        expect(account.get_by_role('button', name='Retry account update', exact=True)).to_be_visible()
        monkeypatch.setattr(service.forgejo, 'revoke_copies', original)
        account.get_by_role('button', name='Retry account update', exact=True).click()
        owner.locator("#confirm-apply").click()
        expect(account.get_by_role('button', name='Save account status', exact=True)).to_be_visible()
        assert not service.state.user_status('reader')['pending']
        assert service.state.user_status('reader')['suspended']
        account.get_by_label('Suspend this account and its owned agents').uncheck()
        with owner.expect_navigation():
            account.get_by_role('button', name='Save account status', exact=True).click()
            owner.locator("#confirm-apply").click()
        expect(account.get_by_label('Suspend this account and its owned agents')).not_to_be_checked()
        assert not service.state.user_status('reader')['suspended']
        assert service.state.role('reader', 'starter') == 'read'
        service.allowed(owned_agent['id'], 'starter')
        browser.close()


def test_browser_archive_pending_retry_seals_content(running_web, monkeypatch):
    app, identity, public = running_web
    service = app.state.service
    asyncio.run(service.share("owner", "starter", "reader", "write"))
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        browser_sign_in(page, identity, public)
        page.goto(public + "/wikis/starter/settings")
        original = service.forgejo.set_archived
        monkeypatch.setattr(service.forgejo, "set_archived",
                            lambda *_: (_ for _ in ()).throw(ForgejoError("Synthetic outage")))
        page.get_by_role("button", name="Archive wiki…", exact=True).click()
        page.locator("#confirm-apply").click()
        expect(page.locator("#message")).to_contain_text("Content stays sealed")
        with pytest.raises(Denied):
            service.allowed("reader", "starter")
        page.get_by_role("link", name="Refresh status", exact=True).click()
        expect(page.get_by_text("Archiving…", exact=True).first).to_be_visible()
        retry = page.get_by_role("button", name="Retry archive", exact=True)
        expect(retry).to_be_visible()
        monkeypatch.setattr(service.forgejo, "set_archived", original)
        retry.click()
        with page.expect_navigation():
            page.locator("#confirm-apply").click()
        assert service.state.wiki("starter")["status"] == "archived"
        with pytest.raises(Denied):
            service.allowed("reader", "starter")
        monkeypatch.setattr(service.forgejo, "set_archived",
                            lambda *_: (_ for _ in ()).throw(ForgejoError("Synthetic outage")))
        page.get_by_role("button", name="Reopen wiki…", exact=True).click()
        expect(page.locator("#confirm-description")).to_contain_text("Interrupted ingests are not retried")
        page.locator("#confirm-apply").click()
        expect(page.locator("#message")).to_contain_text("Content stays sealed")
        page.get_by_role("link", name="Refresh status", exact=True).click()
        expect(page.get_by_text("Reopening…", exact=True).first).to_be_visible()
        with pytest.raises(Denied):
            service.allowed("reader", "starter")
        monkeypatch.setattr(service.forgejo, "set_archived", original)
        page.get_by_role("button", name="Retry reopen", exact=True).click()
        with page.expect_navigation():
            page.locator("#confirm-apply").click()
        service.allowed("reader", "starter", "write")
        assert service.state.role("reader", "starter") == "write"
        browser.close()


def test_browser_lost_copy_setting_reply_refreshes_current_state(running_web):
    app, identity, public = running_web
    service = app.state.service
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        browser_sign_in(page, identity, public)
        page.goto(public + '/wikis/starter/settings')
        page.on('dialog', lambda dialog: dialog.accept())

        def lose_reply(route):
            route.fetch()
            route.abort()

        endpoint = public + '/ui/api/wikis/starter/settings'
        page.route(endpoint, lose_reply)
        page.get_by_label('Allow managed copies and drive access').uncheck()
        page.get_by_role('button', name='Save copy settings', exact=True).click()
        page.locator("#confirm-apply").click()
        expect(page.locator('#message')).to_contain_text('Refresh status before retrying')
        assert not service.state.copy_setting('wiki', 'starter')['local_copies']
        page.get_by_role('link', name='Refresh status', exact=True).click()
        expect(page.get_by_label('Allow managed copies and drive access')).not_to_be_checked()
        assert not service.state.copy_setting('wiki', 'starter')['pending']
        browser.close()


@pytest.mark.parametrize('snapshot_ok', [True, False])
@pytest.mark.parametrize('lost_reply', [False, True])
def test_browser_share_confirmation_waits_for_current_snapshot(running_web, snapshot_ok, lost_reply):
    app, identity, public = running_web
    service = app.state.service
    asyncio.run(service.share('owner', 'starter', 'reader', 'read'))
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        browser_sign_in(page, identity, public)
        page.goto(public + '/wikis/starter/access')
        member = page.locator('[data-member=reader]')
        expect(member.get_by_role('combobox')).to_have_value('read')
        held = []

        def hold_snapshot(route):
            if route.request.method == 'GET':
                held.append(route)
            elif lost_reply:
                route.fetch()
                route.abort()
            else:
                route.continue_()

        endpoint = public + '/ui/api/wikis/starter/access'
        page.route(endpoint, hold_snapshot)
        member.get_by_role('combobox').select_option('write')
        with page.expect_request(lambda request: request.url == endpoint and request.method == 'GET'):
            member.get_by_role('button', name='Save', exact=True).click()
        if not lost_reply:
            expect(page.locator('#message')).to_contain_text('Refreshing current access')
        expect(page.locator('#message')).not_to_contain_text('confirmed')
        assert service.state.role('reader', 'starter') == 'write'
        assert len(held) == 1
        route = held.pop()
        if snapshot_ok:
            route.continue_()
            expect(page.locator('#message')).to_contain_text('confirmed')
        else:
            route.fulfill(status=503, json={'error': 'Synthetic snapshot outage'})
            expect(page.locator('#message')).to_contain_text('Reload access to check')
            expect(page.locator('#message')).not_to_contain_text('confirmed')
        page.unroute(endpoint, hold_snapshot)
        if not snapshot_ok:
            page.get_by_role('button', name='Reload access', exact=True).click()
            expect(page.locator('#stale-notice')).not_to_be_visible()
        member.get_by_role('button', name='Remove access for Sam Rivera', exact=True).click()
        page.get_by_role('button', name='Remove access', exact=True).click()
        expect(member).to_have_count(0)
        assert not service.state.grants('starter')
        browser.close()


@pytest.mark.parametrize("subject", ["owner", "reader"])
def test_browser_create_first_source_recovery_and_private_mobile(running_web, subject, tmp_path):
    app, identity, public = running_web
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        context = browser.new_context(viewport={"width": 390, "height": 844})
        page = context.new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        browser_sign_in(page, identity, public, subject)
        page.get_by_role("button", name="Create wiki").click()
        expect(page.get_by_label("Wiki title")).to_be_focused()
        page.get_by_label("Wiki title").fill("Café plans")
        page.get_by_label("Purpose").fill("Keep our workshop plans together")
        slug = page.locator("#wiki-slug").input_value()
        assert re.fullmatch(r"cafe-plans-[0-9a-f]{8}", slug), slug
        expect(page.locator("#create-advanced")).not_to_have_attribute("open", "")
        page.get_by_role("button", name="Create wiki", exact=True).click()
        expect(page).to_have_url(public + f"/wikis/{slug}")
        expect(page.get_by_role("heading", name="Add your first source")).to_be_visible()
        expect(page.get_by_text("Only you have access", exact=True)).to_be_visible()
        assert app.state.service.state.wiki(slug)["owner"] == subject
        assert app.state.service.state.grants(slug) == []
        page.get_by_label("Paste text", exact=True).check()
        page.get_by_label("Source name").fill("Planning note")
        text = "Café workshop doors open at 09:30.\nBring a notebook.\n"
        page.get_by_label("Text", exact=True).fill(text)
        lost = False
        def lose_reply(route):
            nonlocal lost
            if route.request.method == "POST" and not lost:
                route.fetch()
                lost = True
                route.abort()
            else:
                route.continue_()
        page.route(public + f"/ui/api/wikis/{slug}/sources", lose_reply)
        page.get_by_role("button", name="Add source", exact=True).click()
        expect(page.locator("#source-message")).to_contain_text("could not be confirmed")
        expect(page.get_by_label("Text", exact=True)).to_have_value(text)
        edited = text + "New unsent idea: bring a camera."
        page.get_by_label("Text", exact=True).fill(edited)
        page.get_by_role("button", name="Check submission").click()
        expect(page.locator("#source-message")).to_contain_text("unsent source is still here")
        expect(page.get_by_label("Text", exact=True)).to_have_value(edited)
        expect(page.locator("#source-jobs")).to_contain_text("Saved automatically", timeout=15000)
        assert len(app.state.service.state.jobs(slug)) == 1
        original = app.state.service.git.original(app.state.service.state.wiki(slug),
                                                 "raw/unfiled/Planning note.txt").read_bytes()
        assert original.decode() == text
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.screenshot(path=str(tmp_path / "first-source-mobile.png"), full_page=True)
        assert not errors
        browser.close()


def test_browser_create_collision_advanced_unicode_and_file_upload(running_web):
    app, identity, public = running_web
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        browser_sign_in(page, identity, public)
        page.get_by_role("button", name="Create wiki").click()
        page.get_by_label("Wiki title").fill("Starter")
        page.locator("#create-advanced summary").click()
        page.get_by_label("Permanent wiki ID").fill("starter")
        page.get_by_role("button", name="Create wiki", exact=True).click()
        expect(page.locator("#create-error")).to_contain_text("That wiki ID is unavailable.")
        expect(page.get_by_label("Permanent wiki ID")).to_be_focused()
        page.get_by_label("Permanent wiki ID").fill("custom-notes")
        page.get_by_label("Wiki title").fill("旅行")
        expect(page.get_by_label("Permanent wiki ID")).to_have_value("custom-notes")
        page.get_by_role("button", name="Create wiki", exact=True).click()
        expect(page).to_have_url(public + "/wikis/custom-notes")
        page.get_by_label("File", exact=True).set_input_files({
            "name": "file-note.txt", "mimeType": "text/plain", "buffer": b"Workshop file source"})
        page.get_by_label("Folder (optional)").fill("raw/notes//")
        page.get_by_role("button", name="Add source", exact=True).click()
        expect(page.locator("#source-message")).to_contain_text("Use an exact path below raw/.")
        assert not app.state.service.state.jobs("custom-notes")
        page.get_by_label("Folder (optional)").fill("raw/notes/")
        page.get_by_role("button", name="Add source", exact=True).click()
        expect(page.locator("#source-jobs")).to_contain_text("Saved automatically", timeout=15000)
        expect(page.locator("#source-jobs")).to_contain_text("Filed as: raw/notes/file-note.txt")
        expect(page.locator("#source-folders option")).to_have_attribute("value", "raw/notes")
        assert len(app.state.service.state.jobs("custom-notes")) == 1
        browser.close()


def test_browser_source_failed_job_never_retries_and_connected_demotion_hides_form(running_web):
    app, identity, public = running_web
    service = app.state.service
    async def fail(*args):
        raise RuntimeError("Synthetic model unavailable")
    service.runner = fail
    asyncio.run(service.share("owner", "starter", "reader", "contribute"))
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        browser_sign_in(page, identity, public, "reader")
        page.locator('a.wiki-title[href="/wikis/starter"]').click()
        page.get_by_label("File", exact=True).set_input_files({
            "name": "failed-note.txt", "mimeType": "text/plain", "buffer": b"Workshop source"})
        page.get_by_role("button", name="Add source", exact=True).click()
        expect(page.locator("#source-jobs")).to_contain_text("Needs review · failed", timeout=15000)
        with page.expect_response(
            lambda resp: resp.url == public + "/ui/api/wikis/starter/sources" and resp.request.method == "GET"
        ) as refreshed:
            page.get_by_role("button", name="Refresh status").click()
        assert refreshed.value.status == 200
        expect(page.locator("#source-jobs")).to_contain_text("not be retried automatically")
        assert len(service.state.jobs("starter")) == 1
        identity.subject = "owner"
        owner_headers = {"Authorization": "Bearer " + identity.tokens()["access_token"]}
        response = httpx2.post(public + "/api/wikis/starter/share", json={"subject": "reader", "role": "read"},
                               headers=owner_headers)
        assert response.status_code == 200
        identity.subject = "reader"
        page.get_by_role("button", name="Refresh status").click()
        expect(page.locator("#source-form")).not_to_be_visible()
        response = httpx2.post(public + "/api/wikis/starter/unshare", json={"subject": "reader"},
                               headers=owner_headers)
        assert response.status_code == 200
        page.evaluate("window.dispatchEvent(new Event('focus'))")
        expect(page.get_by_role("heading", name="Access unavailable")).to_be_visible()
        browser.close()


def test_browser_reload_after_unreceived_source_retries_same_identity(running_web):
    app, identity, public = running_web
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        browser_sign_in(page, identity, public)
        page.get_by_role("link", name="Team handbook", exact=True).click()
        page.get_by_label("Paste text", exact=True).check()
        page.get_by_label("Source name").fill("Retry note")
        page.get_by_label("Text", exact=True).fill("Workshop source to retain")
        def refuse(route):
            if route.request.method == "POST":
                route.abort()  # The server never received this source.
            else:
                route.continue_()
        page.route(public + "/ui/api/wikis/starter/sources", refuse)
        page.get_by_role("button", name="Add source", exact=True).click()
        expect(page.locator("#source-message")).to_contain_text("could not be confirmed")
        page.unroute(public + "/ui/api/wikis/starter/sources", refuse)
        checks = []
        def hold_check(route):
            checks.append(route)
        page.route(public + "/ui/api/wikis/starter/submission?*", hold_check)
        page.reload()
        expect(page.get_by_role("button", name="Add source", exact=True)).to_be_disabled()
        expect(page.get_by_label("File", exact=True)).to_be_disabled()
        expect(page.get_by_role("button", name="Add a different source")).to_be_disabled()
        assert checks
        checks[0].continue_()
        page.unroute(public + "/ui/api/wikis/starter/submission?*", hold_check)
        expect(page.locator("#source-message")).to_contain_text("No saved submission found")
        page.get_by_label("Paste text", exact=True).check()
        page.get_by_label("Source name").fill("Retry note")
        page.get_by_label("Text", exact=True).fill("Different source")
        page.get_by_role("button", name="Add source", exact=True).click()
        expect(page.locator("#source-message")).to_contain_text("retry with the same name, source and folder")
        page.get_by_label("Text", exact=True).fill("Workshop source to retain")
        page.get_by_role("button", name="Add source", exact=True).click()
        expect(page.locator("#source-jobs")).to_contain_text("Saved automatically", timeout=15000)
        assert len(app.state.service.state.jobs("starter")) == 1
        browser.close()


@pytest.mark.parametrize("original_kind", ["file", "text"])
def test_browser_confirmed_source_preserves_and_reveals_other_mode_draft(running_web, original_kind):
    app, identity, public = running_web
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        browser_sign_in(page, identity, public)
        page.get_by_role("link", name="Team handbook", exact=True).click()
        if original_kind == "text":
            page.get_by_label("Paste text", exact=True).check()
            page.get_by_label("Source name").fill("Original note")
            page.get_by_label("Text", exact=True).fill("Original workshop source")
        else:
            page.get_by_label("File", exact=True).set_input_files({
                "name": "original.txt", "mimeType": "text/plain", "buffer": b"Original workshop source"})
        lost = False
        def lose_reply(route):
            nonlocal lost
            if route.request.method == "POST" and not lost:
                route.fetch()
                lost = True
                route.abort()
            else:
                route.continue_()
        page.route(public + "/ui/api/wikis/starter/sources", lose_reply)
        page.get_by_role("button", name="Add source", exact=True).click()
        expect(page.locator("#source-message")).to_contain_text("could not be confirmed")
        if original_kind == "file":
            page.get_by_label("Paste text", exact=True).check()
            page.get_by_label("Source name").fill("Unsent note")
            page.get_by_label("Text", exact=True).fill("Keep this unsent draft")
            page.get_by_label("Upload a file", exact=True).check()
        else:
            page.get_by_label("Upload a file", exact=True).check()
            page.get_by_label("File", exact=True).set_input_files({
                "name": "unsent.txt", "mimeType": "text/plain", "buffer": b"Keep this unsent file"})
            page.get_by_label("Paste text", exact=True).check()
        page.get_by_role("button", name="Check submission").click()
        expect(page.locator("#source-message")).to_contain_text("unsent source is still here")
        if original_kind == "file":
            expect(page.get_by_label("Paste text", exact=True)).to_be_checked()
            expect(page.get_by_label("Source name")).to_have_value("Unsent note")
            expect(page.get_by_label("Text", exact=True)).to_have_value("Keep this unsent draft")
            assert page.get_by_label("File", exact=True).input_value() == ""
        else:
            expect(page.get_by_label("Upload a file", exact=True)).to_be_checked()
            assert page.get_by_label("File", exact=True).input_value().endswith("unsent.txt")
            assert page.get_by_label("Source name").input_value() == ""
            assert page.get_by_label("Text", exact=True).input_value() == ""
        assert len(app.state.service.state.jobs("starter")) == 1
        browser.close()


def test_browser_archive_hides_content_and_retains_unconfirmed_submission(running_web):
    app, identity, public = running_web
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        browser_sign_in(page, identity, public)
        page.get_by_role("link", name="Team handbook", exact=True).click()
        expect(page.locator("#source-jobs")).to_contain_text("No sources submitted yet.")
        page.get_by_label("File", exact=True).set_input_files({
            "name": "archive-retry.txt", "mimeType": "text/plain", "buffer": b"Original workshop source"})
        submissions = []
        def lose_first_reply(route):
            if route.request.method == "POST":
                submissions.append(route.request.post_data_json["submission_id"])
                if len(submissions) == 1:
                    route.fetch()
                    route.abort()
                    return
            route.continue_()
        page.route(public + "/ui/api/wikis/starter/sources", lose_first_reply)
        page.get_by_role("button", name="Add source", exact=True).click()
        expect(page.locator("#source-message")).to_contain_text("could not be confirmed")
        expect(page.locator("#source-jobs")).to_contain_text("Saved automatically", timeout=15000)
        headers = {"Authorization": "Bearer " + identity.tokens()["access_token"]}
        result = httpx2.post(public + "/api/wikis/starter/archive", json={"archived": True}, headers=headers)
        assert result.status_code == 200
        page.get_by_role("button", name="Add source", exact=True).click()
        expect(page.get_by_role("heading", name="Access unavailable", exact=True)).to_be_visible()
        expect(page.locator("main")).to_contain_text("content is sealed")
        expect(page.locator("#sources-page")).to_have_count(0)
        assert page.evaluate("sessionStorage.getItem('wiki-submission:owner:starter') !== null")
        result = httpx2.post(public + "/api/wikis/starter/archive", json={"archived": False}, headers=headers)
        assert result.status_code == 200
        page.goto(public + "/wikis/starter")
        expect(page.locator("#source-message")).to_contain_text("Source received")
        assert len(submissions) == 2 and len(set(submissions)) == 1
        assert len(app.state.service.state.jobs("starter")) == 1
        browser.close()


def test_browser_lost_reply_queues_refresh_after_older_empty_snapshot(running_web):
    app, identity, public = running_web
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        browser_sign_in(page, identity, public)
        held = []
        reads = []
        submissions = []

        def requests(route):
            if route.request.method == 'GET':
                reads.append(route.request.url)
                if len(reads) == 1:
                    response = route.fetch()
                    assert response.json()['jobs'] == []
                    held.append((route, response))
                    return
            else:
                submissions.append(route.request.post_data_json['submission_id'])
                route.fetch()
                route.abort()
                return
            route.continue_()

        page.route(public + '/ui/api/wikis/starter/sources', requests)
        page.get_by_role('link', name='Team handbook', exact=True).click()
        deadline = time.monotonic() + 5
        while not held and time.monotonic() < deadline:
            page.wait_for_timeout(10)
        assert held
        page.get_by_label('File', exact=True).set_input_files({
            'name': 'held-refresh.txt', 'mimeType': 'text/plain', 'buffer': b'Synthetic workshop source'})
        page.get_by_role('button', name='Add source', exact=True).click()
        expect(page.locator('#source-message')).to_contain_text('could not be confirmed')
        expect(page.get_by_role('button', name='Add source', exact=True)).to_be_enabled()
        assert len(reads) == 1  # Recovery is queued behind the old response.
        assert page.evaluate("sessionStorage.getItem('wiki-submission:owner:starter') !== null")
        assert page.get_by_label('File', exact=True).input_value().endswith('held-refresh.txt')
        route, response = held[0]
        route.fulfill(response=response)
        expect(page.locator('#source-jobs')).to_contain_text('Saved automatically', timeout=15000)
        assert len(reads) >= 2
        assert len(submissions) == 1
        assert len(app.state.service.state.jobs('starter')) == 1
        assert page.evaluate("sessionStorage.getItem('wiki-submission:owner:starter') !== null")
        assert page.get_by_label('File', exact=True).input_value().endswith('held-refresh.txt')
        page.get_by_role('button', name='Check submission', exact=True).click()
        expect(page.locator('#source-message')).to_contain_text('Source received')
        assert page.evaluate("sessionStorage.getItem('wiki-submission:owner:starter') === null")
        browser.close()


@pytest.mark.parametrize("navigate_while_saving", [False, True])
def test_access_refresh_and_role_save_keep_keyboard_position(running_web, navigate_while_saving):
    app, identity, public = running_web
    asyncio.run(app.state.service.share("owner", "starter", "reader", "read"))
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        browser_sign_in(page, identity, public)
        page.get_by_role("link", name="Share", exact=True).click()
        member = page.locator('[data-member="reader"]')
        role = member.get_by_role("combobox")
        expect(role).to_have_value("read")
        role.focus()
        with page.expect_response(public + "/ui/api/wikis/starter/access"):
            page.evaluate("window.dispatchEvent(new Event('focus'))")
        expect(role).to_be_focused()
        page.keyboard.press("Tab")
        remove = member.get_by_role("button").filter(has_text="Remove")
        expect(remove).to_be_focused()
        page.keyboard.press("Shift+Tab")
        page.keyboard.press("ArrowDown")
        expect(role).to_have_value("contribute")
        page.keyboard.press("Tab")
        expect(member.get_by_role("button", name="Save", exact=True)).to_be_focused()
        if navigate_while_saving:
            def move_before_reply(route):
                if route.request.method == "POST":
                    response = route.fetch()
                    page.locator("#copy-link").focus()
                    route.fulfill(response=response)
                else:
                    route.continue_()

            page.route(public + "/ui/api/wikis/starter/access", move_before_reply)
        page.keyboard.press("Enter")
        expect(page.locator("#message")).to_contain_text("confirmed")
        expect(member.get_by_role("button", name="Save", exact=True)).to_be_hidden()
        if navigate_while_saving:
            expect(page.locator("#copy-link")).to_be_focused()
        else:
            expect(role).to_be_focused()
            page.keyboard.press("Tab")
            expect(remove).to_be_focused()
        assert app.state.service.state.role("reader", "starter") == "contribute"
        browser.close()


@pytest.mark.parametrize("pending", [False, True])
def test_remove_dialog_exposes_consequences_and_restores_keyboard_position(running_web, monkeypatch, pending):
    app, identity, public = running_web
    asyncio.run(app.state.service.share("owner", "starter", "reader", "read"))
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        browser_sign_in(page, identity, public)
        page.get_by_role("link", name="Share", exact=True).click()
        remove = page.get_by_role("button", name="Remove access for reader", exact=True)
        remove.focus()
        page.keyboard.press("Enter")
        dialog = page.get_by_role("dialog", name="Remove access?")
        expect(dialog).to_have_accessible_description(
            "Remove reader from this wiki? This also stops new managed copies. "
            "Previously downloaded content cannot be recalled.")
        expect(dialog.get_by_role("button", name="Cancel", exact=True)).to_be_focused()
        page.keyboard.press("Escape")
        expect(remove).to_be_focused()
        assert app.state.service.state.role("reader", "starter") == "read"
        page.keyboard.press("Enter")
        expect(dialog.get_by_role("button", name="Cancel", exact=True)).to_be_focused()
        page.keyboard.press("Tab")
        expect(dialog.get_by_role("button", name="Remove access", exact=True)).to_be_focused()
        if pending:
            original = app.state.service.forgejo.set_collaborator

            def unavailable(*_args):
                raise ForgejoError("Synthetic backend outage")

            monkeypatch.setattr(app.state.service.forgejo, "set_collaborator", unavailable)
        page.keyboard.press("Enter")
        if pending:
            retry = page.get_by_role("button", name="Retry update", exact=True)
            expect(retry).to_be_focused()
            expect(page.locator('[data-member="reader"]')).to_contain_text("Removal pending")
            monkeypatch.setattr(app.state.service.forgejo, "set_collaborator", original)
            page.keyboard.press("Enter")
        expect(page.locator('[data-member="reader"]')).to_have_count(0)
        expect(page.locator("#add-open")).to_be_focused()
        assert app.state.service.state.role("reader", "starter") is None
        browser.close()


@pytest.mark.parametrize("existing_member", [False, True])
def test_picker_status_reflects_selectable_results(running_web, existing_member):
    app, identity, public = running_web
    if existing_member:
        asyncio.run(app.state.service.share("owner", "starter", "reader", "read"))
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        browser_sign_in(page, identity, public)
        page.get_by_role("link", name="Share", exact=True).click()
        page.locator("#add-open").click()
        page.get_by_label("Name or account email").fill("Sam")
        if existing_member:
            expect(page.locator("#search-status")).to_have_text(
                "All matching people are already listed. Review their current access in the access list.")
            expect(page.locator("#people-results button")).to_have_count(0)
            expect(page.get_by_role("button", name="Add person", exact=True)).to_be_disabled()
        else:
            expect(page.locator("#search-status")).to_have_text("Select a person below.")
            page.keyboard.press("Tab")
            expect(page.get_by_role("button", name="Sam Rivera sam@example.com")).to_be_focused()
            page.keyboard.press("Enter")
            expect(page.get_by_label("Role", exact=True)).to_be_focused()
            expect(page.locator("#search-status")).to_have_text("Person selected.")
            expect(page.get_by_role("button", name="Add person", exact=True)).to_be_enabled()
        # Escape first clears an unselected native search input. Use Cancel here.
        if existing_member:
            page.keyboard.press("Tab")
            expect(page.get_by_label("Role", exact=True)).to_be_focused()
            page.keyboard.press("Tab")
            expect(page.get_by_role("button", name="Cancel", exact=True)).to_be_focused()
            page.keyboard.press("Enter")
        else:
            page.keyboard.press("Escape")
        expect(page.locator("#add-open")).to_be_focused()
        assert len(app.state.service.state.grants("starter")) == int(existing_member)
        browser.close()


def test_revoked_access_moves_focus_to_recovery_from_open_picker(running_web):
    app, identity, public = running_web
    asyncio.run(app.state.service.share("owner", "starter", "reader", "admin"))
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        browser_sign_in(page, identity, public, subject="reader")
        page.locator('a[href="/wikis/starter/access"]').click()
        page.locator("#add-open").click()
        expect(page.get_by_label("Name or account email")).to_be_focused()
        identity.subject = "owner"
        response = httpx2.post(public + "/api/wikis/starter/unshare", json={"subject": "reader"},
                               headers={"Authorization": "Bearer " + identity.tokens()["access_token"]})
        assert response.status_code == 200
        page.evaluate("window.dispatchEvent(new Event('focus'))")
        expect(page.get_by_role("heading", name="Access unavailable")).to_be_focused()
        expect(page.get_by_role("dialog")).to_have_count(0)
        page.keyboard.press("Tab")
        expect(page.get_by_role("link", name="Go to My wikis")).to_be_focused()
        browser.close()


def test_browser_rename_activity_shows_titles_without_implying_a_grant_change(running_web):
    app, identity, public = running_web
    title = "Planning <script>marker</script>"
    asyncio.run(app.state.service.rename("owner", "starter", title, "Team handbook", update_index=False))
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        browser_sign_in(page, identity, public)
        page.goto(public + "/wikis/starter/access")
        activity = page.locator("#activity-list")
        expect(activity).to_contain_text("Alex Morgan renamed “Team handbook” to “" + title + "”.")
        expect(activity).not_to_contain_text("set Manager access")
        assert activity.locator("script").count() == 0
        assert app.state.service.state.grants("starter") == []
        browser.close()


@pytest.mark.surface("web:catalog_filter")
@pytest.mark.parametrize("status,label,hidden", [
    ("ready", "Ready", False), ("initializing", "Setting up…", False),
    ("importing", "Importing…", False), ("archiving", "Archiving…", True),
    ("archived", "Archived", True), ("reopening", "Reopening…", True),
])
def test_browser_catalog_labels_each_wiki_state(running_web, status, label, hidden):
    app, identity, public = running_web
    with app.state.service.state.connect() as db:
        db.execute("UPDATE wikis SET status=? WHERE slug='starter'", (status,))
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        browser_sign_in(page, identity, public)
        row = page.locator(".wiki-card")
        if hidden:
            expect(row).to_be_hidden()
            expect(page.get_by_role("heading", name="All your wikis are archived.")).to_be_visible()
            page.get_by_role("button", name="Show archived", exact=True).click()
        else:
            expect(page.locator("#wiki-all-archived")).to_be_hidden()
        expect(row).to_be_visible()
        if status != "ready":
            expect(row.get_by_text(label, exact=True)).to_be_visible()
        if hidden:
            row.get_by_role("link", name="Team handbook", exact=True).click()
            expect(page.locator(".notice")).to_contain_text("Nobody, including you and agents")
            expect(page.locator("#sources-page")).to_have_count(0)
            expect(page.get_by_role("heading", name="Use this wiki")).to_have_count(0)
            expect(page.get_by_role("link", name="Settings", exact=True)).to_be_visible()
        browser.close()


def test_browser_archive_dialog_live_count_cancels_and_restores_focus(running_web):
    app, identity, public = running_web
    service = app.state.service
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        browser_sign_in(page, identity, public)
        page.goto(public + "/wikis/starter/settings")
        # These jobs arrive after rendering Settings, so the dialog must refresh the count.
        for identifier in ("queued-source", "running-source"):
            service.state.add_job(identifier, "starter", "owner", "private-source.txt", "private-path", "private text")
        with service.state.connect() as db:
            db.execute("UPDATE jobs SET status='running' WHERE id='running-source'")
        button = page.get_by_role("button", name="Archive wiki…", exact=True)
        button.click()
        dialog = page.get_by_role("dialog", name="Archive “Team handbook”?")
        expect(dialog).to_be_visible()
        expect(dialog).to_contain_text("2 queued or running ingests will be interrupted and not retried")
        expect(dialog).not_to_contain_text("private-source")
        expect(dialog.get_by_role("button", name="Cancel", exact=True)).to_be_focused()
        page.keyboard.press("Escape")
        expect(dialog).not_to_be_visible()
        expect(button).to_be_focused()
        assert service.state.wiki("starter")["status"] == "ready"
        button.click()
        with page.expect_navigation():
            dialog.get_by_role("button", name="Archive wiki", exact=True).click()
        assert {job["status"] for job in service.state.jobs("starter")} == {"interrupted"}
        assert service.state.wiki("starter")["status"] == "archived"
        browser.close()


@pytest.mark.parametrize("previous", ["ready", "archived", "initializing"])
def test_browser_trash_dialog_undo_restore_and_permanent_delete(running_web, monkeypatch, previous):
    from test_trash_interfaces import TrashStub

    app, identity, public = running_web
    stub = TrashStub(app.state.service, monkeypatch)
    stub.status(previous)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        browser_sign_in(page, identity, public)
        page.goto(public + "/wikis/starter/settings")
        button = page.get_by_role("button", name="Delete wiki…", exact=True)
        button.click()
        dialog = page.get_by_role("dialog", name="Delete “Team handbook”?")
        expect(dialog.get_by_role("button", name="Cancel", exact=True)).to_be_focused()
        expect(dialog).to_contain_text("30 days")
        expect(dialog).to_contain_text("ingests are interrupted")
        expect(dialog.locator("#confirm-name")).to_be_hidden()
        page.keyboard.press("Escape")
        expect(dialog).to_be_hidden()
        expect(button).to_be_focused()
        assert not stub.calls
        button.click()
        dialog.get_by_role("button", name="Cancel", exact=True).click()
        expect(button).to_be_focused()
        assert not stub.calls
        button.click()
        dialog.get_by_role("button", name="Move to Trash", exact=True).click()
        expect(page.get_by_role("heading", name="Moved to Trash", exact=True)).to_be_visible()
        page.get_by_role("button", name="Undo", exact=True).click()
        expect(page.get_by_text("Trash is empty.", exact=True)).to_be_visible()
        assert app.state.service.state.wiki("starter")["status"] == previous
        assert [call[0] for call in stub.calls] == ["trash", "restore"]
        page.goto(public + "/wikis/starter/settings")
        page.get_by_role("button", name="Delete wiki…", exact=True).click()
        page.get_by_role("button", name="Move to Trash", exact=True).click()
        page.get_by_role("link", name="Open Trash", exact=True).click()
        expect(page.locator(".trash-row h2")).to_have_text("Team handbook")
        from wiki_hub.web import trash_deadline
        expect(page.locator(".trash-row time")).to_have_text(trash_deadline(stub.purge_at)["purge_time"])
        expect(page.locator(".trash-row")).to_contain_text("30 days remaining")
        page.get_by_role("button", name="Restore", exact=True).click()
        expect(page.get_by_text("Trash is empty.", exact=True)).to_be_visible()
        assert app.state.service.state.wiki("starter")["status"] == previous
        # A fresh Trash entry, kept out of the normal catalog, is the only purge surface.
        stub.status("trashed")
        page.goto(public)
        expect(page.locator(".wiki-card")).to_have_count(0)
        page.get_by_role("link", name="Trash", exact=True).click()
        purge = page.get_by_role("button", name="Delete permanently…", exact=True)
        purge.click()
        dialog = page.get_by_role("dialog", name="Permanently delete “Team handbook”?")
        expect(dialog).to_contain_text("irreversible")
        expect(dialog).to_contain_text("every historical alias stay permanently reserved")
        expect(dialog.get_by_role("button", name="Cancel", exact=True)).to_be_focused()
        apply = dialog.get_by_role("button", name="Delete permanently", exact=True)
        expect(apply).to_be_disabled()
        dialog.get_by_label("Type the wiki slug to confirm").fill("Team handbook")
        expect(apply).to_be_disabled()
        page.keyboard.press("Escape")
        expect(purge).to_be_focused()
        purge.click()
        expect(dialog.get_by_label("Type the wiki slug to confirm")).to_have_value("")
        dialog.get_by_label("Type the wiki slug to confirm").fill("starter")
        expect(apply).to_be_enabled()
        apply.click()
        expect(page.get_by_text("Trash is empty.", exact=True)).to_be_visible()
        assert stub.calls[-1][0] == "purge"
        assert not errors
        browser.close()


@pytest.mark.parametrize("failure", ["pending", "uncertain", "blocked"])
def test_browser_trash_never_offers_undo_before_confirmed_completion(running_web, monkeypatch, failure):
    from test_trash_interfaces import TrashStub

    app, identity, public = running_web
    stub = TrashStub(app.state.service, monkeypatch)
    stub.pending = failure == "pending"
    if failure == "blocked":
        from wiki_hub.gitstore import ContentError
        stub.failure = ContentError("Unpublished edits held by Taylor block deletion. Publish or discard them first.")
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        browser_sign_in(page, identity, public)
        page.goto(public + "/wikis/starter/settings")
        if failure == "uncertain":
            page.route("**/ui/api/wikis/starter/trash", lambda route: route.abort("failed"))
        page.get_by_role("button", name="Delete wiki…", exact=True).click()
        page.get_by_role("button", name="Move to Trash", exact=True).click()
        if failure == "pending":
            expect(page.get_by_role("heading", name="Move to Trash pending or unconfirmed")).to_be_visible()
        else:
            expect(page.get_by_role("status")).to_contain_text("Taylor" if failure == "blocked" else "not be confirmed")
        expect(page.get_by_role("button", name="Undo", exact=True)).to_have_count(0)
        browser.close()


def test_browser_permanent_delete_uses_real_forgejo_adapter(running_web, monkeypatch):
    """End-to-end browser Trash -> Delete permanently through Service.purge and Forgejo.delete_repository."""
    import httpx

    from wiki_hub.forgejo import Forgejo
    from wiki_hub.lifecycle import safe_remove

    app, identity, public = running_web
    service = app.state.service
    wiki = service.state.wiki("starter")
    assert wiki is not None
    repo_owner = wiki["repo_owner"]
    repo_id = wiki["repo_id"]
    path = f"/api/v1/repos/{repo_owner}/starter"
    repositories = {path: {"id": repo_id}}
    calls = []

    def handle(request):
        calls.append((request.method, request.url.path))
        if request.method == "GET" and request.url.path == path:
            repo = repositories.get(path)
            return httpx.Response(200, json=repo) if repo else httpx.Response(404)
        if request.method == "DELETE" and request.url.path == path:
            repositories.pop(path, None)
            safe_remove(service.forgejo.directory, "starter.git")
            return httpx.Response(204)
        if request.method == "GET" and request.url.path == f"/api/v1/repositories/{repo_id}":
            observed = next((repo for repo in repositories.values() if repo["id"] == repo_id), None)
            return httpx.Response(200, json=observed) if observed else httpx.Response(404)
        raise AssertionError((request.method, request.url))

    adapter = Forgejo(
        service.settings,
        httpx.Client(base_url="https://git.example.test/api/v1", transport=httpx.MockTransport(handle)),
    )
    monkeypatch.setattr(service.forgejo, "delete_repository", adapter.delete_repository, raising=False)

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        browser_sign_in(page, identity, public)
        page.goto(public + "/wikis/starter/settings")
        page.get_by_role("button", name="Delete wiki…", exact=True).click()
        page.get_by_role("button", name="Move to Trash", exact=True).click()
        expect(page.get_by_role("heading", name="Moved to Trash", exact=True)).to_be_visible()
        page.get_by_role("link", name="Open Trash", exact=True).click()
        expect(page.locator(".trash-row h2")).to_have_text("Team handbook")
        page.get_by_role("button", name="Delete permanently…", exact=True).click()
        dialog = page.get_by_role("dialog", name="Permanently delete “Team handbook”?")
        dialog.get_by_label("Type the wiki slug to confirm").fill("starter")
        dialog.get_by_role("button", name="Delete permanently", exact=True).click()
        expect(page.get_by_text("Trash is empty.", exact=True)).to_be_visible()
        assert not errors
        browser.close()

    assert calls == [("GET", path), ("DELETE", path), ("GET", f"/api/v1/repositories/{repo_id}")]
    assert service.state.wiki("starter") is None
    assert service.state.purge_tombstone("starter") is not None
    assert not service.git.repo("starter").exists()
    assert not (service.forgejo.directory / "starter.git").exists()


def test_instance_owner_deleting_another_owners_wiki_never_offers_undo(running_web):
    app, identity, public = running_web
    service = app.state.service
    service.state.set_grant("starter", "owner", "admin")
    service.state.projected("starter", "owner")
    with service.state.connect() as db:
        db.execute("UPDATE wikis SET owner='reader' WHERE slug='starter'")
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        browser_sign_in(page, identity, public)
        page.goto(public + "/wikis/starter/settings")
        page.get_by_role("button", name="Delete wiki…", exact=True).click()
        dialog = page.get_by_role("dialog", name="Delete “Team handbook”?")
        expect(dialog).to_contain_text("Its owner can recover")
        dialog.get_by_role("button", name="Move to Trash", exact=True).click()
        expect(page.get_by_role("heading", name="Moved to Trash", exact=True)).to_be_visible()
        expect(page.get_by_role("button", name="Undo", exact=True)).to_have_count(0)
        expect(page.locator("#main")).to_contain_text("Only its owner can restore")
        assert service.state.wiki("starter")["status"] == "trashed"
        page.get_by_role("link", name="Open Trash", exact=True).click()
        expect(page.get_by_role("button", name="Restore", exact=True)).to_have_count(0)
        browser.close()


class ConversationBrowserFixture:
    """UI responses only; real Hub authentication and access revalidation remain active."""
    def __init__(self, page, *, lose_submit=False, hold_events=False):
        self.page = page
        self.session = "a" * 16
        self.conversation = "b" * 32
        self.turn = "c" * 32
        self.submissions = []
        self.active = False
        self.opened = False
        self.status = "running"
        self.cancelled = False
        self.lose_submit = lose_submit
        self.hold_events = hold_events
        self.held = []
        self.hostile = '<img src=x onerror="window.modelExecuted=true"><a href="javascript:alert(1)">link</a>\x1b[31m'
        page.route("**/ui/api/workspace-sessions**", self.route)

    def events(self, after=0):
        acceptance = {"origin": {"runtime": "wr1", "session": self.session, "epoch": 1, "generation": 1},
                      "accepted_at": 1805000000, "deadline_at": 1805000900}
        common = {"schema": "wiki-hub.runtime-event/1", "conversation": self.conversation, "turn": self.turn,
                  "created_at": 1805000000, "acceptance": acceptance}
        events = [{**common, "sequence": 1, "type": "state", "payload": {"state": "running", "reason": "none"}},
                  {**common, "sequence": 2, "type": "text", "payload": {"text": self.hostile}}]
        if self.cancelled:
            events.append({**common, "sequence": 3, "type": "state",
                           "payload": {"state": "cancelled", "reason": "none"}})
        selected = [event for event in events if event["sequence"] > after] if self.submissions else []
        return {"events": selected, "next": after + len(selected), "has_more": False}

    def route(self, route):
        import json
        request = route.request
        data = request.post_data_json if request.method == "POST" else {}
        suffix = request.url.split("/ui/api/workspace-sessions", 1)[1].strip("/").split("/")
        operation = suffix[-1]
        view = {"id": self.session, "wiki": "starter", "mode": "write", "status": self.status,
                "epoch": 1, "reasons": [], "unpublished_pages": 0}
        if request.method == "GET":
            value = [view] if self.opened else []
        elif not operation:
            self.opened = True
            value = view
        elif operation in ("conversation", "status"):
            value = {"conversation": self.conversation, "context_epoch": 1,
                     "active_turn": None, "last_sequence": len(self.events()["events"])}
        elif operation == "submit":
            self.submissions.append(data)
            self.active = True
            if self.lose_submit:
                self.lose_submit = False
                route.abort("failed")
                return
            value = {"conversation": self.conversation, "turn": self.turn, "state": "accepted", "reason": "none"}
        elif operation == "events":
            if self.hold_events and self.submissions:
                self.held.append((route, data["after"]))
                return
            value = self.events(data["after"])
        elif operation == "cancel":
            self.cancelled = True
            value = {"acknowledged": True}
        else:
            assert operation == "stop"
            self.opened = False
            value = {"acknowledged": True}
        route.fulfill(status=200, content_type="application/json", body=json.dumps(value))


def conversation_page(running_web, page, *, lose_submit=False, hold_events=False):
    app, identity, public = running_web
    app.state.web.templates.globals["hosted_sessions"] = True
    fixture = ConversationBrowserFixture(page, lose_submit=lose_submit, hold_events=hold_events)
    browser_sign_in(page, identity, public)
    page.goto(public + "/wikis/starter")
    expect(page.locator("#conversation-page")).to_be_visible()
    page.locator("#workspace-open").click()
    expect(page.locator("#conversation-resume")).to_be_enabled()
    page.locator("#conversation-resume").click()
    expect(page.locator("#conversation-prompt")).to_be_enabled()
    return fixture


@pytest.mark.surface("web:wiki_conversation")
def test_browser_conversation_open_submit_inert_output_cancel_stop(running_web):
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        fixture = conversation_page(running_web, page)
        page.locator("#conversation-prompt").fill("A synthetic prompt")
        page.locator("#conversation-send").click()
        expect(page.locator("#conversation-output")).to_contain_text(fixture.hostile)
        assert page.locator("#conversation-output img, #conversation-output a").count() == 0
        assert page.evaluate("window.modelExecuted === undefined")
        assert len(fixture.submissions) == 1
        page.locator("#conversation-cancel").click()
        expect(page.locator("#conversation-output")).to_contain_text("cancelled")
        page.locator("#workspace-stop").click()
        expect(page.locator("#conversation-status")).to_contain_text("Stop requested")
        expect(page.locator("#conversation-output")).to_be_empty()
        assert not errors
        browser.close()


def test_browser_lost_acceptance_reload_never_replays_and_explicit_retry_keeps_id(running_web):
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        fixture = conversation_page(running_web, page, lose_submit=True)
        page.locator("#conversation-prompt").fill("Synthetic retry input")
        page.locator("#conversation-send").click()
        expect(page.locator("#conversation-status")).to_contain_text("unconfirmed")
        assert len(fixture.submissions) == 1
        saved_id = fixture.submissions[0]["request_id"]
        page.reload()
        expect(page.locator("#conversation-output")).to_contain_text(fixture.hostile)
        assert len(fixture.submissions) == 1
        fixture.cancelled = True
        page.locator("#conversation-check").click()
        expect(page.locator("#conversation-prompt")).to_be_enabled()
        page.locator("#conversation-prompt").fill("Synthetic retry input")
        page.locator("#conversation-send").click()
        expect(page.locator("#conversation-status")).to_contain_text("Turn accepted")
        assert [call["request_id"] for call in fixture.submissions] == [saved_id, saved_id]
        assert "Synthetic retry input" not in page.evaluate("JSON.stringify({...sessionStorage})")
        browser.close()


@pytest.mark.parametrize("loss", ["logout", "read", "copy"])
def test_browser_workspace_revocation_discards_late_output(running_web, loss):
    app, _identity, _public = running_web
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        context = browser.new_context()
        page = context.new_page()
        fixture = conversation_page(running_web, page, hold_events=True)
        page.locator("#conversation-prompt").fill("Prompt with held response")
        page.locator("#conversation-send").click()
        page.wait_for_timeout(1700)
        assert fixture.held
        if loss == "logout":
            other = context.new_page()
            other.goto(running_web[2])
            other.get_by_role("button", name="Sign out", exact=True).click()
            expect(page.get_by_role("heading", name="Access unavailable")).to_be_visible()
        elif loss == "read":
            # The owner has implicit access, so suspend that principal to remove it.
            app.state.service.state.set_user_status("owner", True)
            page.evaluate("window.dispatchEvent(new Event('focus'))")
            expect(page.get_by_role("heading", name="Access unavailable")).to_be_visible()
        else:
            app.state.service.state.set_copy_setting("wiki", "starter", False)
            fixture.opened = False  # Server returns the opaque owner-cleanup view after copy loss.
            page.evaluate("window.dispatchEvent(new Event('focus'))")
        import json
        for route, after in fixture.held:
            route.fulfill(status=200, content_type="application/json", body=json.dumps(fixture.events(after)))
        if loss == "copy":
            expect(page.locator("#conversation-output")).to_be_empty()
        else:
            expect(page.locator("#conversation-output")).to_have_count(0)
        assert fixture.hostile not in page.locator("#main").inner_text()
        browser.close()


def test_new_person_can_open_their_private_starter_after_automatic_sign_in(running_web):
    app, identity, public = running_web
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        browser_sign_in(page, identity, public, subject="reader")
        own = page.get_by_role("link", name="General", exact=True)
        expect(own).to_have_count(1)
        own.click()
        expect(page.locator("#wiki-label")).to_have_text("General")
        expect(page.locator("#wiki-label")).to_be_visible()
        expect(page.get_by_role("heading", name="Add a source", exact=True)).to_be_visible()
        page.goto(public)
        page.reload()
        expect(page.get_by_role("link", name="General", exact=True)).to_have_count(1)
        rows = [row for row in app.state.service.state.all_wikis() if row["owner"] == "reader"]
        assert len(rows) == 1 and app.state.service.state.grants(rows[0]["slug"]) == []
        browser.close()


class Forgejo17Mock:
    """In-process Forgejo 17 REST mock backed by disposable local bare Git repositories."""

    def __init__(self, directory):
        self.directory = directory
        self.directory.mkdir(parents=True, exist_ok=True)
        self.users = {}
        self.repos = {}
        self.collaborators = {}
        self.tokens = {}
        self.next_repo_id = 100
        self.requests = []

    def repo_path(self, owner, slug):
        return self.directory / owner / f"{slug}.git"

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        method = request.method
        self.requests.append((method, path))
        if not path.startswith("/api/v1/"):
            raise AssertionError(f"Unexpected non-API Forgejo request: {method} {request.url}")
        parts = path.removeprefix("/api/v1/").split("/")

        # GET /users/{username}
        if method == "GET" and len(parts) == 2 and parts[0] == "users":
            user = self.users.get(parts[1])
            return httpx.Response(200, json=user) if user else httpx.Response(404)

        # POST /admin/users
        if method == "POST" and parts == ["admin", "users"]:
            body = json.loads(request.content)
            username = body["username"]
            user = {"id": len(self.users) + 1, "login": username, "username": username}
            self.users[username] = user
            return httpx.Response(201, json=user)

        # POST /admin/users/{owner}/repos
        if method == "POST" and len(parts) == 4 and parts[0] == "admin" and parts[1] == "users" and parts[3] == "repos":
            owner = parts[2]
            body = json.loads(request.content)
            slug = body["name"]
            if (owner, slug) in self.repos:
                return httpx.Response(409, json={"message": "repository already exists"})
            bare = self.repo_path(owner, slug)
            bare.parent.mkdir(parents=True, exist_ok=True)
            subprocess.run(["git", "init", "--bare", "--initial-branch=main", str(bare)],
                           capture_output=True, check=True)
            repo = {
                "id": self.next_repo_id,
                "name": slug,
                "private": bool(body.get("private", False)),
                "archived": False,
                "description": body.get("description", ""),
                "owner": {"login": owner},
            }
            self.next_repo_id += 1
            self.repos[(owner, slug)] = repo
            self.collaborators[(owner, slug)] = {}
            return httpx.Response(201, json=dict(repo))

        # GET/DELETE /admin/users/{username}/tokens[/{id}]
        if len(parts) >= 4 and parts[0] == "admin" and parts[1] == "users" and parts[3] == "tokens":
            username = parts[2]
            if len(parts) == 4 and method == "GET":
                if username not in self.users:
                    return httpx.Response(404)
                page = int(request.url.params.get("page", "1"))
                return httpx.Response(200, json=list(self.tokens.get(username, [])) if page == 1 else [])
            if len(parts) == 5 and method == "DELETE":
                token_id = int(parts[4])
                existing = self.tokens.get(username, [])
                self.tokens[username] = [t for t in existing if t.get("id") != token_id]
                return httpx.Response(204)

        # GET /repositories/{id}
        if method == "GET" and len(parts) == 2 and parts[0] == "repositories":
            target_id = int(parts[1])
            found = next((dict(r) for r in self.repos.values() if r["id"] == target_id), None)
            return httpx.Response(200, json=found) if found else httpx.Response(404)

        # /repos/{owner}/{slug}[/...]
        if len(parts) >= 3 and parts[0] == "repos":
            owner, slug = parts[1], parts[2]
            key = (owner, slug)
            if len(parts) == 3:
                if method == "GET":
                    repo = self.repos.get(key)
                    return httpx.Response(200, json=dict(repo)) if repo else httpx.Response(404)
                if method == "PATCH":
                    repo = self.repos.get(key)
                    if not repo:
                        return httpx.Response(404)
                    body = json.loads(request.content)
                    if "archived" in body:
                        repo["archived"] = bool(body["archived"])
                    return httpx.Response(200, json=dict(repo))
                if method == "DELETE":
                    if key not in self.repos:
                        return httpx.Response(404)
                    self.repos.pop(key, None)
                    self.collaborators.pop(key, None)
                    safe_remove(self.directory / owner, f"{slug}.git")
                    return httpx.Response(204)

            if len(parts) == 4 and parts[3] == "collaborators" and method == "GET":
                if key not in self.repos:
                    return httpx.Response(404)
                page = int(request.url.params.get("page", "1"))
                collabs = [{"login": u} for u in sorted(self.collaborators.get(key, {}))]
                return httpx.Response(200, json=collabs if page == 1 else [])

            if len(parts) == 5 and parts[3] == "collaborators":
                username = parts[4]
                if key not in self.repos:
                    return httpx.Response(404)
                if method == "PUT":
                    body = json.loads(request.content)
                    self.collaborators.setdefault(key, {})[username] = body["permission"]
                    return httpx.Response(204)
                if method == "DELETE":
                    if username not in self.users:
                        return httpx.Response(422, json={"message": f"user does not exist [name: {username}]"})
                    self.collaborators.get(key, {}).pop(username, None)
                    return httpx.Response(204)

            if len(parts) == 6 and parts[3] == "collaborators" and parts[5] == "permission" and method == "GET":
                username = parts[4]
                if key not in self.repos:
                    return httpx.Response(404)
                perm = self.collaborators.get(key, {}).get(username)
                return httpx.Response(200, json={"permission": perm}) if perm else httpx.Response(404)

        raise AssertionError(f"Unhandled Forgejo 17 REST request: {method} {request.url}")


@pytest.fixture
def running_web_real_forgejo(settings, tmp_path):
    """Run the synthetic web server wired to the real Forgejo HTTP adapter (no LocalForgejo/TrashStub)."""
    forgejo_mock = Forgejo17Mock(tmp_path / "forgejo")
    forgejo_settings = replace(
        settings,
        forgejo_url=str(forgejo_mock.directory),
        forgejo_public_url=str(forgejo_mock.directory),
        upload_limit=1024 * 1024,
    )
    forgejo_client = httpx.Client(
        base_url="https://git.example.test/api/v1",
        transport=httpx.MockTransport(forgejo_mock.handle),
    )
    real_forgejo = Forgejo(forgejo_settings, forgejo_client)

    async def runner(work, _job, raw, reference):
        source = (work / reference).read_text().replace(f"Source: {raw}\n", f"Source: `{raw}`\n")
        (work / "wiki/workshop.md").write_text(
            f"# Workshop\n\nThe workshop opens at 09:30.\n\nSource: [{raw}](../{quote(raw)})\n\n"
            f"Extracted reference: [{reference}](../{reference})\n\n{source}"
        )
        (work / "wiki/index.md").write_text("# Lifecycle\n\n[Workshop](workshop.md)\n")

    service = Service(forgejo_settings, real_forgejo, runner=runner)

    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    public = f"http://127.0.0.1:{listener.getsockname()[1]}"
    web_settings = replace(
        forgejo_settings,
        public_url=public,
        oidc_audience=public + "/mcp",
        web_client_id="wiki-web",
        web_client_secret="synthetic-web-client-secret",
        web_session_key="synthetic-browser-session-key-32",
        directory_url="https://id.example.test",
        directory_api_key="synthetic-directory-key",
    )
    identity = FakeIdentity(web_settings)
    verifier = create_verifier(web_settings)
    verifier._fetch_jwks = AsyncMock(return_value={"keys": [identity.key.as_dict(private=False)]})
    nonces = {}

    def identity_endpoint(request):
        if request.url.path == "/token":
            code = parse_qs(request.content.decode()).get("code", [""])[0]
            if code in nonces:
                identity.nonce = nonces.pop(code)
        response = identity.handle(request)
        if request.url.path == "/.well-known/openid-configuration":
            value = response.json()
            value["authorization_endpoint"] = public + "/synthetic-authorize"
            return httpx2.Response(200, json=value)
        return response

    async def authorize(request):
        code = "synthetic-code-" + request.query_params["state"]
        nonces[code] = request.query_params["nonce"]
        return RedirectResponse(public + "/auth/callback?" + urlencode({
            "state": request.query_params["state"], "code": code}), status_code=303)

    app = create_app(web_settings, service, verifier, web_transport=httpx2.MockTransport(identity_endpoint))
    app.router.routes.insert(0, Route("/synthetic-authorize", authorize))
    server = uvicorn.Server(uvicorn.Config(app, log_level="error", access_log=False))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        if not thread.is_alive() or time.monotonic() > deadline:
            raise RuntimeError("Synthetic web server did not start")
        time.sleep(.02)
    try:
        yield app, identity, public, forgejo_mock
    finally:
        server.should_exit = True
        thread.join(10)
        listener.close()
        forgejo_client.close()
        assert not thread.is_alive()


@pytest.mark.surface(
    "web:catalog_create_wiki",
    "web:wiki_upload_source",
    "web:wiki_access_manage",
    "web:wiki_settings_archive",
    "web:wiki_settings_trash",
    "web:trash_restore",
    "web:trash_purge",
)
def test_browser_full_lifecycle_real_forgejo_adapter(running_web_real_forgejo):
    """Full lifecycle in Chromium through the real Forgejo HTTP adapter with zero stub bypasses."""
    app, identity, public, forgejo_mock = running_web_real_forgejo
    service = app.state.service
    assert isinstance(service.forgejo, Forgejo)

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        browser_sign_in(page, identity, public)

        # 1. Create wiki with explicit custom permanent ID
        page.get_by_role("button", name="Create wiki").click()
        page.get_by_label("Wiki title").fill("Lifecycle handbook")
        page.locator("#create-advanced summary").click()
        page.get_by_label("Permanent wiki ID").fill("lifecycle-handbook")
        expect(page.locator("#wiki-slug")).to_have_value("lifecycle-handbook")
        page.get_by_role("button", name="Create wiki", exact=True).click()
        expect(page).to_have_url(public + "/wikis/lifecycle-handbook")

        wiki = service.state.wiki("lifecycle-handbook")
        assert wiki is not None
        repo_owner = wiki["repo_owner"]
        repo_id = wiki["repo_id"]
        repo_key = (repo_owner, "lifecycle-handbook")
        assert repo_key in forgejo_mock.repos
        assert forgejo_mock.repos[repo_key]["private"] is True
        assert forgejo_mock.repos[repo_key]["archived"] is False
        assert forgejo_mock.repo_path(repo_owner, "lifecycle-handbook").exists()

        # 2. Upload source
        page.get_by_label("File", exact=True).set_input_files({
            "name": "lifecycle-note.txt",
            "mimeType": "text/plain",
            "buffer": b"Real Forgejo adapter lifecycle source.\n",
        })
        page.get_by_role("button", name="Add source", exact=True).click()
        expect(page.locator("#source-jobs")).to_contain_text("Saved automatically", timeout=15000)
        assert len(service.state.jobs("lifecycle-handbook")) == 1

        # 3. Archive
        page.goto(public + "/wikis/lifecycle-handbook/settings")
        page.get_by_role("button", name="Archive wiki…", exact=True).click()
        with page.expect_navigation():
            page.locator("#confirm-apply").click()
        assert service.state.wiki("lifecycle-handbook")["status"] == "archived"
        assert forgejo_mock.repos[repo_key]["archived"] is True

        # 4. Reopen
        page.get_by_role("button", name="Reopen wiki…", exact=True).click()
        with page.expect_navigation():
            page.locator("#confirm-apply").click()
        assert service.state.wiki("lifecycle-handbook")["status"] == "ready"
        assert forgejo_mock.repos[repo_key]["archived"] is False

        # 5. Share
        page.goto(public + "/wikis/lifecycle-handbook/access")
        page.locator("#add-open").click()
        page.get_by_label("Name or account email").fill("Sam")
        page.get_by_role("button").filter(has_text="Sam Rivera").click()
        page.locator("#new-role").select_option("write")
        page.locator("#add-submit").click()
        member = page.locator('[data-member="reader"]')
        expect(member.get_by_role("combobox")).to_have_value("write")
        reader_login = Forgejo.username("reader")
        assert forgejo_mock.collaborators[repo_key][reader_login] == "write"

        # 6. Archive while shared
        page.goto(public + "/wikis/lifecycle-handbook/settings")
        page.get_by_role("button", name="Archive wiki…", exact=True).click()
        with page.expect_navigation():
            page.locator("#confirm-apply").click()
        assert service.state.wiki("lifecycle-handbook")["status"] == "archived"
        assert forgejo_mock.repos[repo_key]["archived"] is True

        # 7. Move to Trash
        page.get_by_role("button", name="Delete wiki…", exact=True).click()
        page.get_by_role("button", name="Move to Trash", exact=True).click()
        expect(page.get_by_role("heading", name="Moved to Trash", exact=True)).to_be_visible()
        assert service.state.wiki("lifecycle-handbook")["status"] == "trashed"
        assert forgejo_mock.repos[repo_key]["archived"] is True
        assert forgejo_mock.collaborators[repo_key] == {}

        # 8. Restore (stays archived and re-projects collaborator access)
        page.get_by_role("link", name="Open Trash", exact=True).click()
        expect(page.locator(".trash-row h2")).to_have_text("Lifecycle handbook")
        page.get_by_role("button", name="Restore", exact=True).click()
        expect(page.get_by_text("Trash is empty.", exact=True)).to_be_visible()
        assert service.state.wiki("lifecycle-handbook")["status"] == "archived"
        assert forgejo_mock.repos[repo_key]["archived"] is True
        assert forgejo_mock.collaborators[repo_key][reader_login] == "write"

        # 9. Move to Trash again
        page.goto(public + "/wikis/lifecycle-handbook/settings")
        expect(page.get_by_role("button", name="Reopen wiki…", exact=True)).to_be_visible()
        page.get_by_role("button", name="Delete wiki…", exact=True).click()
        page.get_by_role("button", name="Move to Trash", exact=True).click()
        expect(page.get_by_role("heading", name="Moved to Trash", exact=True)).to_be_visible()

        # 10. Delete permanently
        page.get_by_role("link", name="Open Trash", exact=True).click()
        expect(page.locator(".trash-row h2")).to_have_text("Lifecycle handbook")
        page.get_by_role("button", name="Delete permanently…", exact=True).click()
        dialog = page.get_by_role("dialog", name="Permanently delete “Lifecycle handbook”?")
        dialog.get_by_label("Type the wiki slug to confirm").fill("lifecycle-handbook")
        dialog.get_by_role("button", name="Delete permanently", exact=True).click()
        expect(page.get_by_text("Trash is empty.", exact=True)).to_be_visible()

        assert service.state.wiki("lifecycle-handbook") is None
        assert service.state.purge_tombstone("lifecycle-handbook") is not None
        assert repo_key not in forgejo_mock.repos
        assert not forgejo_mock.repo_path(repo_owner, "lifecycle-handbook").exists()
        assert not service.git.repo("lifecycle-handbook").exists()
        assert ("DELETE", f"/api/v1/repos/{repo_owner}/lifecycle-handbook") in forgejo_mock.requests
        assert ("GET", f"/api/v1/repositories/{repo_id}") in forgejo_mock.requests

        # 11. Verify slug remains permanently reserved
        requests_before_reuse = len(forgejo_mock.requests)
        page.goto(public)
        page.get_by_role("button", name="Create wiki").click()
        page.get_by_label("Wiki title").fill("Lifecycle handbook")
        page.locator("#create-advanced summary").click()
        page.get_by_label("Permanent wiki ID").fill("lifecycle-handbook")
        expect(page.locator("#wiki-slug")).to_have_value("lifecycle-handbook")
        page.get_by_role("button", name="Create wiki", exact=True).click()
        expect(page.locator("#create-error")).to_contain_text("That wiki ID is unavailable.")
        assert repo_key not in forgejo_mock.repos
        assert len(forgejo_mock.requests) == requests_before_reuse
        assert not errors
        browser.close()


@pytest.mark.surface("web:trash_purge")
def test_browser_permanent_delete_mismatched_repo_id_aborts_safely(running_web_real_forgejo):
    """Mismatched Forgejo repository ID aborts permanent delete with zero DELETE requests."""
    app, identity, public, forgejo_mock = running_web_real_forgejo
    service = app.state.service
    assert isinstance(service.forgejo, Forgejo)

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        browser_sign_in(page, identity, public)

        page.get_by_role("button", name="Create wiki").click()
        page.get_by_label("Wiki title").fill("Safety check")
        page.locator("#create-advanced summary").click()
        page.get_by_label("Permanent wiki ID").fill("safety-check")
        expect(page.locator("#wiki-slug")).to_have_value("safety-check")
        page.get_by_role("button", name="Create wiki", exact=True).click()
        expect(page).to_have_url(public + "/wikis/safety-check")

        wiki = service.state.wiki("safety-check")
        assert wiki is not None
        repo_owner = wiki["repo_owner"]
        repo_id = wiki["repo_id"]
        repo_key = (repo_owner, "safety-check")
        bare_repo = forgejo_mock.repo_path(repo_owner, "safety-check")
        assert bare_repo.exists()

        page.goto(public + "/wikis/safety-check/settings")
        page.get_by_role("button", name="Delete wiki…", exact=True).click()
        page.get_by_role("button", name="Move to Trash", exact=True).click()
        expect(page.get_by_role("heading", name="Moved to Trash", exact=True)).to_be_visible()
        page.get_by_role("link", name="Open Trash", exact=True).click()
        expect(page.locator(".trash-row h2")).to_have_text("Safety check")

        # Simulate a storage identity mismatch on Forgejo before permanent delete.
        forgejo_mock.repos[repo_key]["id"] = repo_id + 999
        requests_before_purge = len(forgejo_mock.requests)

        page.get_by_role("button", name="Delete permanently…", exact=True).click()
        dialog = page.get_by_role("dialog", name="Permanently delete “Safety check”?")
        dialog.get_by_label("Type the wiki slug to confirm").fill("safety-check")
        dialog.get_by_role("button", name="Delete permanently", exact=True).click()

        expect(page.locator("#message")).to_contain_text("not be confirmed")
        purge_requests = forgejo_mock.requests[requests_before_purge:]
        assert ("GET", f"/api/v1/repos/{repo_owner}/safety-check") in purge_requests
        assert not any(method == "DELETE" for method, _path in purge_requests)

        # Wiki state and Forgejo repository both remain intact.
        remaining = service.state.wiki("safety-check")
        assert remaining is not None
        assert remaining["status"] == "purging"
        assert service.state.purge_tombstone("safety-check") is None
        assert repo_key in forgejo_mock.repos
        assert bare_repo.exists()
        assert service.git.repo("safety-check").exists()
        assert not errors
        browser.close()


@pytest.mark.surface("web:agents_manage")
def test_browser_revoke_workload_agent_with_absent_forgejo_user(running_web_real_forgejo):
    """Revoking a workload agent with wiki grants succeeds when Forgejo 17 returns 422 for an absent user."""
    app, identity, public, forgejo_mock = running_web_real_forgejo
    service = app.state.service
    assert isinstance(service.forgejo, Forgejo)

    async def seed():
        await service.create("owner", "notes", "Notes")
        await service.create("owner", "travel", "Travel")
        agent = await service.add_workload_agent("owner", "Relay assistant", "relay-assistant")
        # Record active wiki grants without creating a Forgejo user for the workload agent
        # (matches pre-copy-projection grants or wikis where local copies were never enabled).
        for slug in ("notes", "travel"):
            service.state.set_grant(slug, agent["id"], "contribute")
            service.state.projected(slug, agent["id"])
        return agent

    agent = asyncio.run(seed())
    agent_login = service.forgejo.username(agent["id"])
    assert agent_login not in forgejo_mock.users

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        browser_sign_in(page, identity, public)

        page.goto(public + "/agents")
        expect(page.get_by_role("heading", name="Relay assistant", exact=True)).to_be_visible()
        requests_before_revoke = len(forgejo_mock.requests)

        page.get_by_role("button", name="Revoke Relay assistant", exact=True).click()
        dialog = page.get_by_role("dialog", name="Revoke Relay assistant?")
        expect(dialog).to_be_visible()
        dialog.get_by_role("button", name="Revoke service", exact=True).click()

        expect(page.get_by_text("Revoked services (1)", exact=True)).to_be_visible()
        expect(page.get_by_text("No active services registered to your account.", exact=True)).to_be_visible()
        expect(page.locator("#message")).not_to_contain_text("not be confirmed")

        assert service.state.agent(agent["id"])["revoked"]
        assert agent_login not in forgejo_mock.users
        revoke_requests = forgejo_mock.requests[requests_before_revoke:]
        for slug in ("notes", "travel"):
            repo_owner = service.state.wiki(slug)["repo_owner"]
            assert ("DELETE", f"/api/v1/repos/{repo_owner}/{slug}/collaborators/{agent_login}") in revoke_requests
        assert ("GET", f"/api/v1/users/{agent_login}") in revoke_requests
        assert not errors
        browser.close()


@pytest.mark.surface("web:agents_manage")
def test_browser_agent_revocation_pending_and_retry_flow(running_web_real_forgejo, monkeypatch):
    """A mid-revocation Forgejo outage surfaces Pending revocations with Retry until convergence."""
    app, identity, public, forgejo_mock = running_web_real_forgejo
    service = app.state.service
    assert isinstance(service.forgejo, Forgejo)

    async def seed():
        await service.create("owner", "notes", "Notes")
        await service.create("owner", "travel", "Travel")
        agent = await service.add_workload_agent("owner", "Retry assistant", "retry-assistant")
        for slug in ("notes", "travel"):
            await service.share("owner", slug, agent["id"], "contribute")
        return agent

    agent = asyncio.run(seed())
    agent_login = service.forgejo.username(agent["id"])
    assert agent_login in forgejo_mock.users

    fail_travel = True
    original_handle = forgejo_mock.handle

    def flaky_handle(request):
        if fail_travel and request.method == "DELETE" and "/travel/collaborators/" in request.url.path:
            return httpx.Response(503, json={"message": "temporary outage"})
        return original_handle(request)

    monkeypatch.setattr(service.forgejo.client, "_transport", httpx.MockTransport(flaky_handle))

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        browser_sign_in(page, identity, public)

        page.goto(public + "/agents")
        expect(page.get_by_role("heading", name="Retry assistant", exact=True)).to_be_visible()

        # First revoke hits transient 503 on second wiki -> 202 pending, not generic 503.
        page.get_by_role("button", name="Revoke Retry assistant", exact=True).click()
        dialog = page.get_by_role("dialog", name="Revoke Retry assistant?")
        expect(dialog).to_be_visible()
        dialog.get_by_role("button", name="Revoke service", exact=True).click()

        expect(page.locator("#message")).to_contain_text("Git copy revocation is still pending")
        assert service.state.agent(agent["id"])["revoked"]
        assert service.state.agent(agent["id"])["pending"]

        # Refreshing shows the service in Pending revocations with a Retry button (not collapsed).
        page.get_by_role("link", name="Refresh status", exact=True).click()
        expect(page.get_by_role("heading", name="Pending revocations (1)", exact=True)).to_be_visible()
        expect(page.get_by_text("Revocation pending", exact=True)).to_be_visible()
        expect(page.get_by_text("Revoked services", exact=False)).not_to_be_visible()

        # Clear the outage and retry from the Pending revocations panel.
        fail_travel = False
        page.get_by_role("button", name="Retry revocation of Retry assistant", exact=True).click()
        retry_dialog = page.get_by_role("dialog", name="Retry revocation of Retry assistant?")
        expect(retry_dialog).to_be_visible()
        retry_dialog.get_by_role("button", name="Retry revocation", exact=True).click()

        expect(page.get_by_text("Revoked services (1)", exact=True)).to_be_visible()
        expect(page.get_by_role("heading", name="Pending revocations", exact=False)).not_to_be_visible()
        assert service.state.agent(agent["id"])["revoked"]
        assert not service.state.agent(agent["id"])["pending"]
        assert not errors
        browser.close()


def test_browser_short_name_and_agent_share_forms_do_not_double_submit_undefined(running_web):
    app, identity, public = running_web
    agent = asyncio.run(app.state.service.add_agent("owner", "Share helper"))
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        errors = []
        mutations = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.on("request", lambda req: mutations.append((req.method, req.url))
                if req.method in ("POST", "PATCH", "DELETE") else None)
        browser_sign_in(page, identity, public)

        # #short-name-form on settings page must only send PATCH .../short-name, never POST .../undefined.
        page.goto(public + "/wikis/starter/settings")
        mutations.clear()
        page.get_by_label("Alias", exact=True).fill("handbook")
        with page.expect_navigation():
            page.get_by_role("button", name="Save alias", exact=True).click()
        expect(page.locator("#short-name-form")).to_have_attribute("data-expected-name", "handbook")
        assert mutations == [("PATCH", public + "/ui/api/wikis/starter/short-name")]

        # #agent-share-form on access page must only send POST .../access, never POST .../undefined.
        page.goto(public + "/wikis/starter/access")
        add_agent_btn = page.get_by_role("button", name="Add agent", exact=True)
        expect(add_agent_btn).to_be_enabled()
        mutations.clear()
        add_agent_btn.click()
        expect(page.locator(f'[data-member="{agent["id"]}"]')).to_be_visible()
        expect(page.locator("#message")).to_contain_text("Access change confirmed")
        assert mutations == [("POST", public + "/ui/api/wikis/starter/access")]
        assert not errors
        browser.close()


def test_browser_hosted_workspace_panel_no_false_error_and_clears_stale_storage(running_web):
    app, identity, public = running_web
    app.state.web.templates.globals["hosted_sessions"] = True
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        fixture = ConversationBrowserFixture(page)
        get_calls = []
        page.on("request", lambda req: get_calls.append(req.url)
                if req.method == "GET" and "/ui/api/workspace-sessions" in req.url else None)

        browser_sign_in(page, identity, public)

        # 1. Fresh load with no open workspace shows neutral prompt, not red access-denied error.
        page.goto(public + "/wikis/starter")
        expect(page.locator("#conversation-page")).to_be_visible()
        status = page.locator("#conversation-status")
        expect(status).to_have_text("Open a workspace to begin.")
        assert not status.evaluate("el => el.classList.contains('error')")

        # 2. Stale sessionStorage ID with no active workspace clears storage and stops polling.
        scope = page.locator('meta[name="conversation-scope"]').get_attribute("content")
        storage_key = f"wiki-conversation:{scope}:starter"
        stale_id = "f" * 16
        page.evaluate("([k, v]) => sessionStorage.setItem(k, v)", [storage_key, json.dumps({"session": stale_id})])
        get_calls.clear()
        page.reload()
        expect(page.locator("#conversation-page")).to_be_visible()
        expect(status).to_have_text("Open a workspace to begin.")
        assert not status.evaluate("el => el.classList.contains('error')")
        stored = page.evaluate("k => sessionStorage.getItem(k)", storage_key)
        assert stale_id not in (stored or "")
        page.wait_for_timeout(2200)
        assert len(get_calls) == 1

        # 3. Stale sessionStorage ID when a different active workspace exists attaches to the active row.
        fixture.opened = True
        page.evaluate("([k, v]) => sessionStorage.setItem(k, v)", [storage_key, json.dumps({"session": stale_id})])
        page.reload()
        expect(page.locator("#conversation-resume")).to_be_enabled()
        stored_after = json.loads(page.evaluate("k => sessionStorage.getItem(k)", storage_key))
        assert stored_after["session"] == fixture.session

        # 4. A closed session row is ignored: attaches to running row if present, or clears storage without polling.
        fixture.status = "closed"
        get_calls.clear()
        with page.expect_response(lambda r: "/ui/api/workspace-sessions" in r.url):
            page.reload()
        page.wait_for_function("([k, sid]) => !(sessionStorage.getItem(k) || '').includes(sid)",
                               arg=[storage_key, fixture.session])
        expect(status).to_have_text("Open a workspace to begin.")
        assert not status.evaluate("el => el.classList.contains('error')")
        stored_closed = page.evaluate("k => sessionStorage.getItem(k)", storage_key)
        assert fixture.session not in (stored_closed or "")
        page.wait_for_timeout(2200)
        assert len(get_calls) == 1
        assert not errors
        browser.close()


def test_browser_conversation_new_aborts_if_workspace_closes_during_confirm(running_web):
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        errors = []
        post_urls = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.on("request", lambda req: post_urls.append(req.url)
                if req.method == "POST" and "/ui/api/workspace-sessions" in req.url else None)

        fixture = conversation_page(running_web, page)
        scope = page.locator('meta[name="conversation-scope"]').get_attribute("content")
        storage_key = f"wiki-conversation:{scope}:starter"

        # Open the confirmation dialog for starting a new empty conversation.
        page.locator("#conversation-new").click()
        expect(page.locator("#confirm-apply")).to_be_visible()

        # Simulate the workspace closing while the confirmation dialog is open.
        fixture.status = "closed"
        fixture.opened = False
        expect(page.locator("#conversation-status")).to_have_text("Open a workspace to begin.")

        post_urls.clear()
        page.locator("#confirm-apply").click()
        expect(page.locator("#confirm-apply")).to_be_hidden()
        page.wait_for_timeout(300)

        assert post_urls == []
        stored = page.evaluate("k => sessionStorage.getItem(k)", storage_key)
        assert "openRequest" not in (stored or "")
        expect(page.locator("#conversation-status")).to_have_text("Open a workspace to begin.")
        assert not errors
        browser.close()


def test_browser_create_duplicate_titles_across_users_and_sharing(running_web):
    app, identity, public = running_web
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        owner_ctx = browser.new_context()
        owner_page = owner_ctx.new_page()
        errors = []
        owner_page.on("pageerror", lambda error: errors.append(str(error)))
        browser_sign_in(owner_page, identity, public, "owner")

        # Owner creates two wikis with the exact same title without opening Advanced.
        slugs = []
        for _ in range(2):
            owner_page.goto(public)
            owner_page.get_by_role("button", name="Create wiki").click()
            owner_page.get_by_label("Wiki title").fill("Project notes")
            slug = owner_page.locator("#wiki-slug").input_value()
            assert re.fullmatch(r"project-notes-[0-9a-f]{8}", slug), slug
            expect(owner_page.locator("#create-advanced")).not_to_have_attribute("open", "")
            owner_page.get_by_role("button", name="Create wiki", exact=True).click()
            expect(owner_page).to_have_url(public + f"/wikis/{slug}")
            slugs.append(slug)
        assert slugs[0] != slugs[1]

        # Homepage keeps disambiguated labels and removes redundant slug from subtitles.
        owner_page.goto(public)
        expect(owner_page.locator(f'a.wiki-title[href="/wikis/{slugs[0]}"]')).to_have_text(
            f"Project notes [{slugs[0]}]"
        )
        expect(owner_page.locator(f'a.wiki-title[href="/wikis/{slugs[1]}"]')).to_have_text(
            f"Project notes [{slugs[1]}]"
        )
        for card_text in owner_page.locator(".wiki-card .wiki-info p").all_text_contents():
            assert slugs[0] not in card_text and slugs[1] not in card_text and "starter" not in card_text

        # Second user creates a wiki with the same title and also receives a shared one.
        reader_ctx = browser.new_context()
        reader_page = reader_ctx.new_page()
        reader_page.on("pageerror", lambda error: errors.append(str(error)))
        browser_sign_in(reader_page, identity, public, "reader")
        reader_page.get_by_role("button", name="Create wiki").click()
        reader_page.get_by_label("Wiki title").fill("Project notes")
        reader_slug = reader_page.locator("#wiki-slug").input_value()
        assert re.fullmatch(r"project-notes-[0-9a-f]{8}", reader_slug), reader_slug
        assert reader_slug not in slugs
        reader_page.get_by_role("button", name="Create wiki", exact=True).click()
        expect(reader_page).to_have_url(public + f"/wikis/{reader_slug}")

        identity.subject = "owner"
        shared = httpx2.post(
            public + f"/api/wikis/{slugs[0]}/share",
            json={"subject": "reader", "role": "read"},
            headers={"Authorization": "Bearer " + identity.tokens()["access_token"]},
        )
        assert shared.status_code == 200
        identity.subject = "reader"
        reader_page.goto(public)
        expect(reader_page.locator(f'a.wiki-title[href="/wikis/{reader_slug}"]')).to_have_text("Project notes")
        expect(reader_page.locator(f'a.wiki-title[href="/wikis/{slugs[0]}"]')).to_have_text(
            "Project notes (Alex)"
        )
        for card_text in reader_page.locator(".wiki-card .wiki-info p").all_text_contents():
            assert reader_slug not in card_text and slugs[0] not in card_text

        assert not errors
        owner_ctx.close()
        reader_ctx.close()
        browser.close()


def test_browser_create_numeric_long_unicode_and_custom_slugs(running_web):
    _app, identity, public = running_web
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        browser_sign_in(page, identity, public)

        # 1. Numeric title gets wiki- prefix + stable 8-hex suffix across edits.
        page.get_by_role("button", name="Create wiki").click()
        page.get_by_label("Wiki title").fill("2026 Q3")
        numeric_slug = page.locator("#wiki-slug").input_value()
        assert re.fullmatch(r"wiki-2026-q3-[0-9a-f]{8}", numeric_slug), numeric_slug
        suffix = numeric_slug.rsplit("-", 1)[-1]
        page.get_by_label("Wiki title").fill("2026 Q4")
        expect(page.locator("#wiki-slug")).to_have_value(f"wiki-2026-q4-{suffix}")
        page.get_by_role("button", name="Create wiki", exact=True).click()
        expect(page).to_have_url(public + f"/wikis/wiki-2026-q4-{suffix}")

        # 2. Long title is bounded to 63 chars including -<8hex> with no trailing hyphen before suffix.
        page.goto(public)
        page.get_by_role("button", name="Create wiki").click()
        page.get_by_label("Wiki title").fill("Very long engineering handbook " * 4)
        long_slug = page.locator("#wiki-slug").input_value()
        assert len(long_slug) <= 63, (len(long_slug), long_slug)
        assert re.fullmatch(r"[a-z][a-z0-9-]*[a-z0-9]-[0-9a-f]{8}", long_slug), long_slug
        assert "--" not in long_slug
        page.get_by_role("button", name="Create wiki", exact=True).click()
        expect(page).to_have_url(public + f"/wikis/{long_slug}")

        # 3. Non-ASCII Unicode title falls back to wiki-<8hex>.
        page.goto(public)
        page.get_by_role("button", name="Create wiki").click()
        page.get_by_label("Wiki title").fill("日本語メモ")
        unicode_slug = page.locator("#wiki-slug").input_value()
        assert re.fullmatch(r"wiki-[0-9a-f]{8}", unicode_slug), unicode_slug
        page.get_by_role("button", name="Create wiki", exact=True).click()
        expect(page).to_have_url(public + f"/wikis/{unicode_slug}")

        # 4. Custom permanent ID override in Advanced is preserved across title edits.
        page.goto(public)
        page.get_by_role("button", name="Create wiki").click()
        page.get_by_label("Wiki title").fill("Initial title")
        page.locator("#create-advanced summary").click()
        page.get_by_label("Permanent wiki ID").fill("manual-override-id")
        page.get_by_label("Wiki title").fill("Updated title after override")
        expect(page.get_by_label("Permanent wiki ID")).to_have_value("manual-override-id")
        page.get_by_role("button", name="Create wiki", exact=True).click()
        expect(page).to_have_url(public + "/wikis/manual-override-id")

        assert not errors
        browser.close()


@pytest.mark.parametrize("failure_mode", ["500", "network", "malformed", "wrong-id"])
def test_browser_create_uncertain_outcomes_lock_submit_and_block_duplicates(running_web, failure_mode):
    _app, identity, public = running_web
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        browser_sign_in(page, identity, public)

        held = []
        post_count = 0

        def intercept_create(route):
            nonlocal post_count
            if route.request.method == "POST":
                post_count += 1
                if failure_mode == "500":
                    held.append(route)
                elif failure_mode == "network":
                    route.abort()
                elif failure_mode == "wrong-id":
                    route.fulfill(status=201, json={"slug": "unrelated", "status": "ready"})
                else:
                    route.fulfill(status=201, content_type="application/json", body="{}")
            else:
                route.continue_()

        page.route(public + "/ui/api/wikis", intercept_create)
        page.get_by_role("button", name="Create wiki").click()
        page.get_by_label("Wiki title").fill("Uncertain outcome wiki")
        submit_btn = page.locator('#create-form button[type="submit"]')
        submit_btn.click()

        if failure_mode == "500":
            deadline = time.monotonic() + 10
            while not held and time.monotonic() < deadline:
                page.wait_for_timeout(20)
            assert len(held) == 1
            expect(submit_btn).to_be_disabled()
            # Duplicate submit attempts (including closing & reopening while pending) must be blocked.
            page.evaluate("() => document.getElementById('create-form').requestSubmit()")
            page.locator("#create-dialog .close-dialog").first.click()
            expect(page.locator("#create-dialog")).not_to_be_visible()
            page.get_by_role("button", name="Create wiki").click()
            expect(page.locator("#create-dialog")).to_be_visible()
            expect(submit_btn).to_be_disabled()
            page.evaluate("() => document.getElementById('create-form').requestSubmit()")
            assert post_count == 1
            held[0].fulfill(status=500, content_type="application/json",
                            body='{"error": "Synthetic server error"}')

        expect(submit_btn).to_be_disabled()
        expect(page.locator("#create-error")).to_contain_text("could not be confirmed")
        expect(page.locator('#create-error a[href="/"]')).to_have_text("My wikis")
        expect(page.locator('#create-error a[href="/creation-attempts"]')).to_have_text("Creation attempts")
        expect(page).to_have_url(public + "/")
        # Reopening after uncertain lock keeps submit disabled and blocks any new POST.
        page.locator("#create-dialog .close-dialog").first.click()
        page.get_by_role("button", name="Create wiki").click()
        expect(submit_btn).to_be_disabled()
        page.evaluate("() => document.getElementById('create-form').requestSubmit()")
        assert post_count == 1
        assert not errors
        browser.close()
