"""Browser boundary checks against the independently implemented #44 contracts."""

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest
from bs4 import BeautifulSoup
from starlette.testclient import TestClient
from test_drive import commit
from test_web import browser_app as browser_app
from test_web import csrf_headers, sign_in

from wiki_hub.gitstore import ContentError
from wiki_hub.service import Denied
from wiki_hub.state import AccessConflict


@pytest.fixture
def label_browser(browser_app, monkeypatch):
    app, identity = browser_app
    service = app.state.service
    # Return predetermined contract values: label resolution belongs to service.py.
    monkeypatch.setattr(service, "wiki_label", Mock(return_value={
        "title": "Handbook", "owner": None, "shared_count": 2, "label": "Handbook [starter]",
    }), raising=False)
    monkeypatch.setattr(service, "update_owner_profile", AsyncMock(), raising=False)
    monkeypatch.setattr(service, "rename", AsyncMock(return_value={"slug": "starter", "title": "New handbook"}),
                        raising=False)
    asyncio.run(service.create("owner", "starter", "Handbook"))
    return app, identity


def test_summary_preserves_common_label_contract(label_browser):
    app, _ = label_browser
    web, service = app.state.web, app.state.service
    summary = web.summarize("owner", "starter")
    assert {key: summary[key] for key in ("title", "owner", "label", "shared_count", "is_owner")} == {
        "title": "Handbook", "owner": None, "label": "Handbook [starter]", "shared_count": 2, "is_owner": True,
    }
    service.wiki_label.assert_called_once_with("owner", service.state.wiki("starter"))


def test_owned_labels_counts_filters_and_inline_rename(label_browser):
    app, identity = label_browser
    with TestClient(app, base_url=identity.settings.public_url) as client:
        assert sign_in(client, app, identity).status_code == 303
        home = BeautifulSoup(client.get("/").text, "html.parser")
        assert home.select_one(".wiki-title").text == "Handbook [starter]"
        assert "Owned by you · shared with 2" in home.text
        assert home.select_one("[data-owned]")["data-owned"] == "true"
        assert [item.text for item in home.select("#wiki-filter option")] == [
            "All", "Owned by me", "Shared with me",
        ]
        overview = BeautifulSoup(client.get("/wikis/starter").text, "html.parser")
        assert overview.select_one("#wiki-label").text == "Handbook [starter]"
        assert overview.select_one("#rename-form")["data-expected-title"] == "Handbook"
        assert overview.select_one("#rename-title")["value"] == "Handbook"
        assert overview.select_one("#rename-index").has_attr("checked")
        assert overview.select_one("#rename-editor").name == "details"
        access = client.get("/ui/api/wikis/starter/sources").json()["access"]
        assert access["owner"] is None and access["is_owner"] is True and access["shared_count"] == 2


@pytest.mark.parametrize("name,label", [
    ("Alex Morgan", "Handbook (Alex Morgan) [starter]"),
    ("another person", "Handbook (another person)"),
    ("<script>synthetic</script>", "Handbook (<script>synthetic</script>)"),
])
def test_shared_manager_surfaces_use_server_labels(label_browser, name, label):
    app, identity = label_browser
    service = app.state.service
    asyncio.run(service.share("owner", "starter", "reader", "admin"))
    service.wiki_label.return_value = {"title": "Handbook", "owner": {"name": name},
                                       "shared_count": 1, "label": label}
    with TestClient(app, base_url=identity.settings.public_url) as client:
        assert sign_in(client, app, identity, "reader").status_code == 303
        home = BeautifulSoup(client.get("/").text, "html.parser")
        shared = home.select_one('.wiki-title[href="/wikis/starter"]')
        assert shared.text == label
        assert shared.find_parent("article")["data-owned"] == "false"
        assert "Shared by " + name in home.text
        assert home.select_one("#create-dialog") is not None
        for path in ("/wikis/starter", "/wikis/starter/access", "/wikis/starter/settings"):
            response = client.get(path)
            assert response.status_code == 200
            page = BeautifulSoup(response.text, "html.parser")
            assert label in page.title.text
            assert page.find("script", string="synthetic") is None
            assert label in page.text
        overview = BeautifulSoup(client.get("/wikis/starter").text, "html.parser")
        assert overview.select_one("#overview-access").text == "Manager"
        assert overview.select_one("#rename-form")["data-expected-title"] == "Handbook"
        access = client.get("/ui/api/wikis/starter/sources").json()["access"]
        assert access["owner"] == {"name": name} and access["is_owner"] is False


@pytest.mark.parametrize("role", ["read", "contribute", "write"])
def test_non_managers_have_no_rename_form(label_browser, role):
    app, identity = label_browser
    asyncio.run(app.state.service.share("owner", "starter", "reader", role))
    app.state.service.wiki_label.return_value = {
        "title": "Handbook", "owner": {"name": "Alex"}, "shared_count": 1, "label": "Handbook (Alex)",
    }
    with TestClient(app, base_url=identity.settings.public_url) as client:
        sign_in(client, app, identity, "reader")
        page = client.get("/wikis/starter")
        assert page.status_code == 200 and 'id="rename-form"' not in page.text


def test_archived_owner_has_no_rename_form(label_browser):
    app, identity = label_browser
    asyncio.run(app.state.service.archive("owner", "starter", True))
    with TestClient(app, base_url=identity.settings.public_url) as client:
        sign_in(client, app, identity)
        page = client.get("/wikis/starter")
        assert page.status_code == 200 and 'id="rename-form"' not in page.text


@pytest.mark.parametrize("unavailable", [False, True])
def test_custom_or_unavailable_index_heading_does_not_default_to_content_edit(label_browser, monkeypatch, unavailable):
    app, identity = label_browser
    if unavailable:
        monkeypatch.setattr(app.state.service, "read_page", AsyncMock(side_effect=ContentError("No index page")))
    else:
        commit(app.state.service, "starter", "wiki/index.md", "# A customized heading\n\nKeep this title.\n")
    with TestClient(app, base_url=identity.settings.public_url) as client:
        sign_in(client, app, identity)
        response = client.get("/wikis/starter")
        assert response.status_code == 200
        checkbox = BeautifulSoup(response.text, "html.parser").select_one("#rename-index")
        assert not checkbox.has_attr("checked")


@pytest.mark.parametrize("update_index", [None, False, True])
def test_rename_patch_forwards_cas_and_explicit_heading_choice(label_browser, update_index):
    app, identity = label_browser
    with TestClient(app, base_url=identity.settings.public_url) as client:
        sign_in(client, app, identity)
        data = {"title": "New handbook", "expected_title": "Handbook"}
        if update_index is not None:
            data["update_index"] = update_index
        response = client.patch("/ui/api/wikis/starter", json=data, headers=csrf_headers(client, app))
        assert response.status_code == 200
        assert response.json() == {"slug": "starter", "title": "New handbook"}
        app.state.service.rename.assert_awaited_once_with(
            "owner", "starter", "New handbook", "Handbook", update_index=True if update_index is None else update_index)
        assert response.headers["cache-control"] == "no-store"


def test_rename_requires_authenticated_session_origin_and_csrf(label_browser):
    app, identity = label_browser
    data = {"title": "New handbook", "expected_title": "Handbook"}
    with TestClient(app, base_url=identity.settings.public_url) as client:
        assert client.patch("/ui/api/wikis/starter", json=data).status_code == 401
        sign_in(client, app, identity)
        headers = csrf_headers(client, app)
        for invalid in ({}, {**headers, "Origin": "https://other.example.test"},
                        {**headers, "X-CSRF-Token": "incorrect"}):
            assert client.patch("/ui/api/wikis/starter", json=data, headers=invalid).status_code == 403
        assert client.post("/ui/api/wikis/starter", json=data, headers=headers).status_code == 404
        assert client.patch("/ui/api/wikis/starter", json={"title": "Missing CAS"}, headers=headers).status_code == 400
        assert client.patch("/ui/api/wikis/starter", json={**data, "update_index": "false"},
                            headers=headers).status_code == 400
        app.state.service.rename.assert_not_awaited()


@pytest.mark.parametrize("error,status", [(AccessConflict("The title changed; reload."), 409),
                                         (Denied("Only owners and Managers can rename."), 403)])
def test_rename_leaves_authority_and_conflict_decisions_to_service(label_browser, error, status):
    app, identity = label_browser
    app.state.service.rename.side_effect = error
    with TestClient(app, base_url=identity.settings.public_url) as client:
        sign_in(client, app, identity)
        response = client.patch("/ui/api/wikis/starter", headers=csrf_headers(client, app),
                                json={"title": "New handbook", "expected_title": "Handbook"})
        assert response.status_code == status and response.json()["error"] == str(error)


def test_verified_login_and_directory_updates_feed_owner_metadata(label_browser):
    app, identity = label_browser
    hook = app.state.service.update_owner_profile
    identity.id_changes["preferred_username"] = "alex"
    with TestClient(app, base_url=identity.settings.public_url) as client:
        sign_in(client, app, identity)
        hook.assert_awaited_once_with("owner", "Alex Morgan")
        asyncio.run(app.state.web.resolve_person("reader"))
        assert hook.await_args.args == ("reader", "Sam Rivera")
        identity.users["owner"]["displayName"] = "Alexandra Morgan"
        response = client.post("/ui/api/wikis/starter/profiles", json={}, headers=csrf_headers(client, app))
        assert response.status_code == 200
        assert hook.await_args.args == ("owner", "Alexandra Morgan")
        assert app.state.web.store.profile(identity.settings.oidc_issuer, "owner")["name"] == "Alexandra Morgan"


def test_rejected_login_does_not_update_owner_metadata(label_browser):
    app, identity = label_browser
    identity.id_changes["nonce"] = "wrong-nonce"
    with TestClient(app, base_url=identity.settings.public_url) as client:
        assert sign_in(client, app, identity).status_code == 400
    app.state.service.update_owner_profile.assert_not_awaited()


async def test_profile_refresh_rechecks_authority_before_metadata_hook(label_browser, monkeypatch):
    app, _ = label_browser
    web = app.state.web
    authorized = True

    async def display(subject):
        nonlocal authorized
        authorized = False
        return {"subject": subject, "name": "New name", "email": "", "username": "new"}

    def authorize():
        if not authorized:
            raise Denied("Access ended during lookup")

    monkeypatch.setattr(web.directory, "display", display)
    with pytest.raises(Denied):
        await web.refresh_profiles(["owner"], authorize)
    app.state.service.update_owner_profile.assert_not_awaited()


@pytest.mark.parametrize("username,suffix_taken,expected", [
    ("alex", False, "starter-alex"), ("alex", True, None), ("", False, None),
    ("Álex.Example", False, "starter-alex-example"),
])
def test_optional_username_variant_is_offered_only_after_collision(label_browser, username, suffix_taken, expected):
    app, identity = label_browser
    identity.id_changes["preferred_username"] = username
    if suffix_taken:
        asyncio.run(app.state.service.create("owner", "starter-alex", "Another handbook"))
    with TestClient(app, base_url=identity.settings.public_url) as client:
        sign_in(client, app, identity)
        assert app.state.web.creation_slug_suggestion("owner", "unused") is None
        response = client.post("/ui/api/wikis", headers=csrf_headers(client, app),
                               json={"slug": "starter", "title": "Another handbook"})
        assert response.status_code == 409 and response.json()["suggested_slug"] == expected
        assert app.state.service.state.wiki("starter")["title"] == "Handbook"
        assert len(expected or "") <= 63


def test_person_can_choose_an_available_name_after_collision(label_browser):
    app, identity = label_browser
    identity.id_changes["preferred_username"] = "sam"
    with TestClient(app, base_url=identity.settings.public_url) as client:
        sign_in(client, app, identity, "reader")
        assert 'id="create-dialog"' in client.get("/").text
        response = client.post("/ui/api/wikis", headers=csrf_headers(client, app),
                               json={"slug": "starter", "title": "Another handbook"})
        assert response.status_code == 409 and "suggested_slug" in response.json()
        assert response.json()["suggested_slug"] == "starter-sam"
        created = client.post("/ui/api/wikis", headers=csrf_headers(client, app),
                              json={"slug": response.json()["suggested_slug"], "title": "Another handbook"})
        assert created.status_code == 201
        assert app.state.service.state.wiki(created.json()["slug"])["owner"] == "reader"
        assert app.state.service.state.wiki("starter")["owner"] == "owner"
