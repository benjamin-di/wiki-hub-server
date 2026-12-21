"""Headless browser behavior with intercepted synthetic responses and actual packaged UI."""

import json
import os
import re
from importlib.resources import files
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect, sync_playwright
from test_web import browser_app as browser_app
from test_web_wiki_labels import label_browser as label_browser

pytestmark = [
    pytest.mark.skipif(not os.environ.get("WIKI_TEST_BROWSER"),
                       reason="Set WIKI_TEST_BROWSER=chromium to exercise the inline controls"),
    pytest.mark.soak,
]


@pytest.fixture
def label_ui(label_browser):
    app, identity = label_browser
    web = app.state.web
    calls, replies, errors = [], {}, []
    own = web.summarize("owner", "starter")
    shared = {**own, "slug": "shared", "label": "Handbook (Sam)", "owner": {"name": "Sam"},
              "is_owner": False, "private": False, "role": "read", "manage": False}
    common = {"person": {"subject": "owner", "name": "Alex Morgan"}, "csrf": "synthetic-csrf",
              "instance_owner": True, "current": "wikis", "drive_enabled": False}

    def respond(route):
        request = route.request
        path = urlsplit(request.url).path
        if path.startswith("/ui/assets/"):
            asset = path.rsplit("/", 1)[-1]
            media = {"app.js": "text/javascript", "app.css": "text/css", "logo.svg": "image/svg+xml"}[asset]
            route.fulfill(body=files("wiki_hub").joinpath("web/static", asset).read_bytes(), content_type=media)
        elif path.startswith("/ui/api/"):
            data = request.post_data_json if request.method != "GET" else None
            calls.append((request.method, path, data, request.headers))
            default = {"has_sources": True, "access": own, "jobs": [], "next_before": None}
            status, body = replies.get(path, (200, default))
            if status is None:
                route.abort()
            else:
                route.fulfill(status=status, content_type="application/json", body=json.dumps(body))
        else:
            response = (web.render("home", wikis=[own, shared], **common) if path == "/" else
                        web.render("wiki", wiki=own, upload_limit=1024 * 1024, **common))
            route.fulfill(status=response.status_code, headers=dict(response.headers), body=response.body)

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        page.route(identity.settings.public_url + "/**", respond)
        page.on("pageerror", lambda error: errors.append(str(error)))
        yield page, identity.settings.public_url, calls, replies
        browser.close()
    assert not errors


@pytest.mark.surface("web:wiki_rename")
def test_inline_rename_uses_patch_stored_title_and_explicit_heading_choice(label_ui):
    page, public, calls, replies = label_ui
    replies["/ui/api/wikis/starter"] = (200, {"slug": "starter", "title": "New handbook"})
    page.goto(public + "/wikis/starter")
    expect(page.locator("#wiki-label")).to_have_text("Handbook [starter]")
    page.get_by_text("Rename wiki", exact=True).click()
    expect(page.locator("#rename-editor")).to_contain_text("permanent wiki ID and folder path stay starter")
    page.get_by_label("Title", exact=True).fill("New handbook")
    page.get_by_label("Also update the wiki/index.md heading", exact=False).uncheck()
    page.get_by_role("button", name="Save title").click()
    page.wait_for_load_state("networkidle")
    mutations = [call for call in calls if call[0] != "GET"]
    assert len(mutations) == 1
    method, path, data, headers = mutations[0]
    assert method == "PATCH" and path == "/ui/api/wikis/starter"
    assert data == {"title": "New handbook", "expected_title": "Handbook", "update_index": False}
    assert headers["x-csrf-token"] == "synthetic-csrf" and headers["origin"] == public


@pytest.mark.parametrize("status", [409, None])
def test_rename_conflict_or_lost_reply_requires_review_without_resubmission(label_ui, status):
    page, public, calls, replies = label_ui
    replies["/ui/api/wikis/starter"] = (status, {"error": "The title changed; reload."})
    page.goto(public + "/wikis/starter")
    page.get_by_text("Rename wiki", exact=True).click()
    expect(page.locator("#rename-editor")).to_contain_text("permanent wiki ID and folder path stay starter")
    page.get_by_label("Title", exact=True).fill("New handbook")
    page.get_by_role("button", name="Save title").click()
    expect(page.get_by_role("link", name="Reload current title")).to_be_visible()
    expect(page.get_by_role("button", name="Save title")).to_be_disabled()
    assert len([call for call in calls if call[0] == "PATCH"]) == 1


def test_filter_and_optional_collision_variant_work_with_title_based_slug(label_ui):
    page, public, calls, replies = label_ui
    page.goto(public + "/")
    expect(page.locator(".wiki-card:visible")).to_have_count(2)
    expect(page.locator(".wiki-card").first.locator(".wiki-info p")).not_to_contain_text("starter ·")
    expect(page.locator(".wiki-card").nth(1).locator(".wiki-info p")).not_to_contain_text("shared ·")
    page.get_by_label("Show", exact=True).select_option("owned")
    expect(page.locator(".wiki-card:visible .wiki-title")).to_have_text("Handbook [starter]")
    page.get_by_label("Show", exact=True).select_option("shared")
    expect(page.locator(".wiki-card:visible .wiki-title")).to_have_text("Handbook (Sam)")
    page.get_by_label("Show", exact=True).select_option("all")
    page.get_by_label("Find a wiki", exact=True).fill("Sam")
    expect(page.locator(".wiki-card:visible")).to_have_count(1)
    page.get_by_role("button", name="Create wiki").click()
    page.get_by_label("Wiki title", exact=True).fill("Team café handbook")
    generated = page.locator("#wiki-slug").input_value()
    assert re.fullmatch(r"team-cafe-handbook-[0-9a-f]{8}", generated), generated
    suffix = generated.rsplit("-", 1)[-1]
    page.get_by_label("Wiki title", exact=True).fill("Team café guide")
    expect(page.locator("#wiki-slug")).to_have_value(f"team-cafe-guide-{suffix}")
    expect(page.locator("#slug-suggestion")).to_be_hidden()
    # Confirmed 409 on generated ID allows explicit new generated ID without auto-resubmitting.
    replies["/ui/api/wikis"] = (409, {"error": "Taken", "suggested_slug": "team-cafe-guide-alex"})
    page.get_by_role("button", name="Create wiki", exact=True).click()
    expect(page.get_by_role("button", name="Generate a new ID", exact=True)).to_be_visible()
    expect(page.locator("#slug-suggestion")).to_be_hidden()
    expect(page.locator("#wiki-slug")).to_have_value(f"team-cafe-guide-{suffix}")
    page.get_by_role("button", name="Generate a new ID", exact=True).click()
    regenerated = page.locator("#wiki-slug").input_value()
    assert re.fullmatch(r"team-cafe-guide-[0-9a-f]{8}", regenerated), regenerated
    assert regenerated != f"team-cafe-guide-{suffix}"
    expect(page.get_by_role("button", name="Generate a new ID", exact=True)).to_be_hidden()
    assert len([call for call in calls if call[0] == "POST"]) == 1
    # Explicit custom collision keeps #slug-suggestion and never auto-resubmits.
    page.get_by_label("Permanent wiki ID", exact=True).fill("team-cafe-handbook")
    replies["/ui/api/wikis"] = (409, {"error": "Taken", "suggested_slug": "team-cafe-handbook-alex"})
    page.get_by_role("button", name="Create wiki", exact=True).click()
    expect(page.get_by_role("button", name="Use team-cafe-handbook-alex")).to_be_visible()
    expect(page.locator("#wiki-slug")).to_have_value("team-cafe-handbook")
    page.get_by_role("button", name="Use team-cafe-handbook-alex").click()
    expect(page.locator("#wiki-slug")).to_have_value("team-cafe-handbook-alex")
    expect(page.locator("#slug-suggestion")).to_be_hidden()
    assert len([call for call in calls if call[0] == "POST"]) == 2


def test_source_refresh_uses_owner_object_for_ownership_and_role(label_ui):
    page, public, _, replies = label_ui
    replies["/ui/api/wikis/starter/sources"] = (200, {
        "has_sources": True, "jobs": [], "next_before": None,
        "access": {"label": "Handbook (Alexandra)", "owner": {"name": "Alexandra"},
                   "is_owner": False, "shared_count": 1, "role": "admin", "private": False,
                   "manage": True, "read_only": False},
    })
    page.goto(public + "/wikis/starter")
    expect(page.locator("#wiki-label")).to_have_text("Handbook (Alexandra)")
    expect(page.locator("#wiki-ownership")).to_have_text("Shared by Alexandra")
    expect(page.locator("#overview-access")).to_have_text("Manager")
    expect(page).to_have_title("Handbook (Alexandra) · Wiki Hub")
    # The stale-edit comparison keeps the title from when the form was loaded.
    expect(page.locator("#rename-form")).to_have_attribute("data-expected-title", "Handbook")
