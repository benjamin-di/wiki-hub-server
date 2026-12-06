"""Viewer-relative display metadata and guarded title changes, using synthetic identities."""

import asyncio
import json
import sqlite3
import threading
from dataclasses import replace

import httpx
import pytest
from fastmcp import Client
from fastmcp.server.auth import AccessToken, TokenVerifier

from wiki_hub import cli
from wiki_hub.gitstore import ContentError, GitError
from wiki_hub.mcp import create_mcp
from wiki_hub.server import create_app
from wiki_hub.service import Denied
from wiki_hub.state import AccessConflict, State


def catalog_wiki(service, slug, title="Notes", owner="owner", viewer=None):
    service.state.add_wiki(slug, title, owner, "storage", 1)
    service.state.ready(slug)
    if viewer and viewer != owner:
        service.state.set_grant(slug, viewer, "contribute")
        service.state.projected(slug, viewer)
    return service.state.wiki(slug)


async def test_labels_resolve_logical_agent_owner_without_inheriting_access(service):
    catalog_wiki(service, "mine")
    catalog_wiki(service, "shared", owner="person", viewer="owner")
    catalog_wiki(service, "hidden", owner="person")
    await service.update_owner_profile("person", "Alex Vale")
    assert service.wiki_label("owner", "mine") == {"title": "Notes", "owner": None, "shared_count": 0, "label": "Notes"}
    assert service.wiki_label("owner", "shared") == {
        "title": "Notes",
        "owner": {"name": "Alex Vale"},
        "shared_count": 1,
        "label": "Notes (Alex)",
    }
    agent = await service.add_agent("owner", "Research")
    await service.share("owner", "mine", agent["id"], "read")
    assert service.wiki_label(agent["id"], "mine")["owner"] is None
    assert service.wiki_label("owner", "mine")["shared_count"] == 0
    with pytest.raises(Denied):
        service.wiki_label(agent["id"], "shared")
    with pytest.raises(Denied):
        service.wiki_label("owner", "hidden")
    service.state.set_user_status("owner", True)
    service.state.user_projected("owner")
    with pytest.raises(Denied):
        service.wiki_label(agent["id"], "mine")


async def test_collision_escalation_and_only_accessible_wikis_participate(service):
    for slug, owner in (("first", "person-a"), ("second", "person-b")):
        catalog_wiki(service, slug, owner=owner, viewer="owner")
    await service.update_owner_profile("person-a", "Alex Vale")
    await service.update_owner_profile("person-b", "Alex Reed")
    assert service.wiki_label("owner", "first")["label"] == "Notes (Alex Vale)"
    assert service.wiki_label("owner", "second")["label"] == "Notes (Alex Reed)"
    catalog_wiki(service, "private", owner="person-c")
    await service.update_owner_profile("person-c", "Alex Vale")
    assert service.wiki_label("owner", "first")["label"] == "Notes (Alex Vale)"
    await service.update_owner_profile("person-b", "Alex Vale")
    assert service.wiki_label("owner", "first")["label"] == "Notes (Alex Vale) [first]"
    assert service.wiki_label("owner", "second")["label"] == "Notes (Alex Vale) [second]"
    service.state.set_grant("second", "owner", "none")
    service.state.projected("second", "owner")
    assert service.wiki_label("owner", "first")["label"] == "Notes (Alex)"


async def test_unknown_names_duplicate_own_titles_and_generated_label_collisions(service):
    for slug in ("first", "second"):
        catalog_wiki(service, slug, owner="unknown-" + slug, viewer="owner")
    catalog_wiki(service, "mine")
    catalog_wiki(service, "mine-too")
    for slug in ("first", "second"):
        label = service.wiki_label("owner", slug)
        assert label["owner"] == {"name": "another person"}
        assert label["label"] == f"Notes (another person) [{slug}]"
    assert service.wiki_label("owner", "mine")["label"] == "Notes [mine]"
    assert service.wiki_label("owner", "mine-too")["label"] == "Notes [mine-too]"
    catalog_wiki(service, "special", "Notes [mine]")
    labels = [service.wiki_label("owner", row)["label"] for row in service.state.list_wikis("owner")]
    assert len(labels) == len({label.casefold() for label in labels})


@pytest.mark.parametrize("name", [None, "", "person", "person@example.com", "Alex <person@example.com>"])
async def test_profile_never_falls_back_to_subject_or_email(service, name):
    catalog_wiki(service, "shared", owner="person", viewer="owner")
    await service.update_owner_profile("person", name)
    assert service.state.owner_profile("person") == "another person"
    assert service.wiki_label("owner", "shared")["owner"] == {"name": "another person"}
    assert service.state.role("person", "shared") is None


async def test_profile_changes_persist_and_schedule_all_potential_collision_refreshes(service, monkeypatch):
    catalog_wiki(service, "first", owner="person", viewer="owner")
    catalog_wiki(service, "second")
    scheduled = []
    monkeypatch.setattr(service, "_schedule_drive", scheduled.append)
    assert await service.update_owner_profile("person", "  Alex  Vale\x00 ")
    assert scheduled == ["first", "second"]
    scheduled.clear()
    assert not await service.update_owner_profile("person", "Alex Vale")
    assert scheduled == []
    assert State(service.settings.state_dir).owner_profile("person") == "Alex Vale"
    assert service.wiki_label("owner", "first")["label"] == "Notes (Alex)"


async def test_rename_owner_and_manager_publish_attributed_index_commit_and_activity(service):
    await service.create("owner", "starter", "Starter")
    await service.share("owner", "starter", "manager", "admin")
    before = await service.history("owner", "starter")
    result = await service.rename("manager", "starter", "Field guide", "Starter")
    assert result["slug"] == "starter" and result["title"] == "Field guide" and result["index_updated"]
    page = await service.read_page("owner", "starter", "wiki/index.md")
    assert page["content"].startswith("# Field guide\n")
    repo = service.git.repo("starter")
    message = service.git.run(repo, "log", "-1", "--format=%B").decode()
    assert "Principal: manager" in message and f"Job: {result['job_id']}" in message
    assert len(await service.history("owner", "starter")) == len(before) + 1
    event = service.state.access_activity("starter")[0]
    assert (event["kind"], event["old_title"], event["new_title"], event["actor"]) == (
        "rename",
        "Starter",
        "Field guide",
        "manager",
    )
    result = await service.rename("owner", "starter", "Manual", "Field guide", update_index=False)
    assert not result["index_updated"] and result["revision"] is None
    assert (await service.read_page("owner", "starter", "wiki/index.md"))["content"] == page["content"]


@pytest.mark.parametrize("role", ["read", "contribute", "write"])
async def test_rename_needs_owner_or_admin_role(service, role):
    catalog_wiki(service, "starter")
    service.state.set_grant("starter", "editor", role)
    service.state.projected("starter", "editor")
    with pytest.raises(Denied):
        await service.rename("editor", "starter", "New", "Notes", False)
    with pytest.raises(AccessConflict):
        service.state.rename("starter", "editor", "New", "Notes")
    assert service.state.wiki("starter")["title"] == "Notes"


@pytest.mark.parametrize("title", ["", " ", "a\nb", "a\rb", "a\x00b", "a\u2028b", "x" * 201, None, 4])
async def test_rename_validates_both_titles_and_index_flag(service, title):
    catalog_wiki(service, "starter")
    with pytest.raises(ContentError):
        await service.rename("owner", "starter", title, "Notes", False)
    with pytest.raises(AccessConflict if isinstance(title, str) else ContentError):
        await service.rename("owner", "starter", "Valid", title, False)
    with pytest.raises(ContentError):
        await service.rename("owner", "starter", "Valid", "Notes", "true")


@pytest.mark.parametrize("status", ["initializing", "archived", "archiving", "reopening", "provisioning"])
async def test_rename_refuses_incomplete_and_archived_wikis(service, status):
    catalog_wiki(service, "starter")
    with service.state.connect() as db:
        db.execute("UPDATE wikis SET status=? WHERE slug='starter'", (status,))
    with pytest.raises((AccessConflict, Denied)):
        await service.rename("owner", "starter", "New", "Notes", False)


@pytest.mark.parametrize("pending", ["share", "ownership", "copies", "publication"])
async def test_rename_refuses_pending_access_and_uncertain_publication(service, pending):
    catalog_wiki(service, "starter")
    if pending == "share":
        service.state.begin_share("starter", "owner", "reader", "read", "pending-share-0001")
    elif pending == "ownership":
        service.state.begin_ownership("pending-transfer-0001", "starter", "owner", "other", "owner", 0, "storage")
    elif pending == "copies":
        service.state.set_copy_setting("wiki", "starter", False)
    else:
        service.state.add_job("rename-job", "starter", "owner", "wiki/index.md", "", "", kind="rename")
        service.state.update_job("rename-job", "uncertain", candidate_revision="a" * 40)
    with pytest.raises((AccessConflict, Denied)):
        await service.rename("owner", "starter", "New", "Notes", False)
    assert service.state.wiki("starter")["title"] == "Notes"


async def test_concurrent_renames_and_storage_cas(service):
    catalog_wiki(service, "starter")
    results = await asyncio.gather(
        service.rename("owner", "starter", "First", "Notes", False),
        service.rename("owner", "starter", "Second", "Notes", False),
        return_exceptions=True,
    )
    assert sum(isinstance(result, AccessConflict) for result in results) == 1
    with pytest.raises(AccessConflict):
        State(service.settings.state_dir).rename("starter", "owner", "Third", "Notes")
    assert len(service.state.access_activity("starter")) == 1


@pytest.mark.parametrize(
    "content,changed",
    [
        ("# Unrelated\n\n# Starter\n", False),
        ("```md\n# Starter\n```\n\n# Unrelated\n", False),
        ("```md\n# Unrelated\n```\n\n# Starter\n\nBody\n", True),
        ("Starter\n=======\n\nBody\n", True),
        ("# Starter ###\r\n\r\nBody\r\n", True),
        ("Before\u2028a separator\n\n# Starter\n\nBody\n", True),
        ("Starter\nMore title\n=======\n", False),
    ],
)
async def test_only_matching_first_index_heading_changes(service, content, changed):
    await service.create("owner", "starter", "Starter")
    repo = service.git.sync(service.state.wiki("starter"))
    (repo / "wiki/index.md").write_bytes(content.encode())
    service.git.run(repo, "add", "wiki/index.md")
    service.git.run(repo, "commit", "-m", "Set synthetic index")
    service.git.run(repo, "push", "origin", "HEAD:main")
    result = await service.rename("owner", "starter", "Guide", "Starter")
    assert result["index_updated"] is changed
    expected = content.replace("# Starter ###", "# Guide").replace("# Starter\n\nBody", "# Guide\n\nBody")
    expected = expected.replace("Starter\n=======", "Guide\n=======") if changed else content
    assert service.git.run(repo, "show", "HEAD:wiki/index.md").decode() == expected


async def test_git_failure_preserves_title_and_records_failed_job(service, monkeypatch):
    await service.create("owner", "starter", "Starter")

    def fail(*args, **kwargs):
        raise GitError("Synthetic publication unavailable")

    monkeypatch.setattr(service.git, "_push_commit", fail)
    with pytest.raises(GitError):
        await service.rename("owner", "starter", "Guide", "Starter")
    assert service.state.wiki("starter")["title"] == "Starter"
    assert service.state.access_activity("starter") == []
    assert service.state.jobs("starter")[0]["status"] == "failed"


async def test_lost_push_reply_stays_visible_and_blocks_further_rename(service, monkeypatch):
    await service.create("owner", "starter", "Starter")

    def uncertain(wiki, repo, work, base, *, prepared, **kwargs):
        prepared(service.git.revision(work))
        raise GitError("Synthetic lost reply")

    monkeypatch.setattr(service.git, "_push_commit", uncertain)
    with pytest.raises(GitError, match="title rename did not complete"):
        await service.rename("owner", "starter", "Guide", "Starter")
    assert service.state.wiki("starter")["title"] == "Starter"
    assert service.state.jobs("starter")[0]["status"] == "uncertain"
    with pytest.raises(AccessConflict):
        await service.rename("owner", "starter", "Other", "Starter", False)


async def test_cancelled_publication_drains_and_completes_title_and_activity(service, monkeypatch):
    await service.create("owner", "starter", "Starter")
    started, release = threading.Event(), threading.Event()
    publish = service.git._push_commit

    def blocked(*args, **kwargs):
        started.set()
        assert release.wait(10)
        return publish(*args, **kwargs)

    monkeypatch.setattr(service.git, "_push_commit", blocked)
    task = asyncio.create_task(service.rename("owner", "starter", "Guide", "Starter"))
    assert await asyncio.to_thread(started.wait, 10)
    task.cancel()
    await asyncio.sleep(0)
    assert not task.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert service.state.wiki("starter")["title"] == "Guide"
    assert service.state.jobs("starter")[0]["status"] == "completed"
    assert service.state.access_activity("starter")[0]["new_title"] == "Guide"


def test_owner_profiles_and_activity_migration_rehearsed_on_database_copy(tmp_path):
    original = tmp_path / "original.db"
    with sqlite3.connect(original) as db:
        db.executescript("""
            CREATE TABLE wikis(slug TEXT PRIMARY KEY, title TEXT NOT NULL, owner TEXT NOT NULL,
                repo_owner TEXT NOT NULL,repo_id INTEGER NOT NULL,status TEXT NOT NULL,created TEXT NOT NULL);
            INSERT INTO wikis VALUES('starter','Starter','owner','storage',1,'ready','then');
            CREATE TABLE access_operations(id TEXT PRIMARY KEY,wiki TEXT NOT NULL,actor TEXT NOT NULL,
                subject TEXT NOT NULL,before_role TEXT,role TEXT NOT NULL,status TEXT NOT NULL,
                created TEXT NOT NULL,updated TEXT NOT NULL);
            INSERT INTO access_operations VALUES('old-share','starter','owner','reader',NULL,
                'read','completed','then','then');
        """)
    before = original.read_bytes()
    copied = tmp_path / "rehearsal"
    copied.mkdir()
    with sqlite3.connect(original) as source, sqlite3.connect(copied / "wiki-hub.db") as target:
        source.backup(target)
    state = State(copied)
    assert state.wiki("starter")["title"] == "Starter"
    assert state.access_activity("starter")[0]["kind"] == "share"
    state.update_owner_profile("owner", "Alex Vale")
    state.rename("starter", "owner", "Guide", "Starter")
    reopened = State(copied)
    assert reopened.owner_profile("owner") == "Alex Vale"
    assert len(reopened.access_activity("starter")) == 2
    assert original.read_bytes() == before


async def test_list_access_and_inbox_share_one_label_contract(service, monkeypatch):
    catalog_wiki(service, "shared", owner="person", viewer="owner")
    await service.update_owner_profile("person", "Alex Vale")
    monkeypatch.setattr(service, "describe", lambda *args: "")
    monkeypatch.setattr(service, "settings", replace(service.settings, drive_inbox_share="inbox"))
    monkeypatch.setattr(service.drive, "enabled", True)
    monkeypatch.setattr(service.drive, "prepare_inbox", lambda number: f"wp{number}")
    label = service.wiki_label("owner", "shared")
    for row in ((await service.list_wikis("owner"))[0], (await service.effective_access("owner"))["wikis"][0]):
        assert {key: row[key] for key in label} == label
    inbox = await service.inbox("owner")
    assert inbox["wikis"] == ["shared"]
    assert inbox["wiki_details"] == [{"slug": "shared", **label}]


async def test_drive_projection_uses_each_persons_label_and_share_changes_relabel_collisions(service, monkeypatch):
    catalog_wiki(service, "first", owner="person-a", viewer="viewer")
    catalog_wiki(service, "second", owner="person-b")
    await service.update_owner_profile("person-a", "Alex Vale")
    await service.update_owner_profile("person-b", "Alex Reed")
    service.state.add_drive_device("viewer-device", "viewer", "Synthetic laptop")
    service.state.add_drive_device("owner-device", "person-a", "Synthetic desktop")
    numbers = {person["subject"]: person["number"] for person in service.state.drive_people()}
    labels, roles = {}, {}

    def materialize(number, wiki, mode, *, label, role):
        key = number, wiki["slug"]
        labels[key], roles[key] = label, role

    monkeypatch.setattr(service.drive, "enabled", True)
    monkeypatch.setattr(service.drive, "view_people", list)
    monkeypatch.setattr(service.drive, "view_state", lambda *args: None)
    monkeypatch.setattr(service.drive, "materialize", materialize)
    monkeypatch.setattr(service.drive, "observed", lambda: None)
    monkeypatch.setattr(service, "describe", lambda *args: "")
    await service._project_drive("first")
    assert labels[numbers["person-a"], "first"] == "Notes"
    assert labels[numbers["viewer"], "first"] == "Notes (Alex)"
    assert roles[numbers["person-a"], "first"] == "admin"
    assert roles[numbers["viewer"], "first"] == "contribute"
    await service.share("person-b", "second", "viewer", "read")
    assert labels[numbers["viewer"], "first"] == "Notes (Alex Vale)"
    assert labels[numbers["viewer"], "second"] == "Notes (Alex Reed)"
    assert roles[numbers["viewer"], "second"] == "read"
    status = await service.drive_status("viewer")
    assert [row["label"] for row in status["wikis"]] == ["Notes (Alex Vale)", "Notes (Alex Reed)"]


async def test_mcp_and_api_me_expose_safe_display_metadata_with_current_access(service, settings, monkeypatch):
    catalog_wiki(service, "shared", owner="person-identifier", viewer="owner")
    await service.update_owner_profile("person-identifier", "Alex Vale")
    monkeypatch.setattr(service, "describe", lambda *args: "")
    async with Client(create_mcp(service, subject_provider=lambda: "owner")) as client:
        listed = (await client.call_tool("wiki_list")).data
    assert listed[0]["owner"] == {"name": "Alex Vale"}
    assert listed[0]["label"] == "Notes (Alex)"
    assert "person-identifier" not in json.dumps(listed)

    class Humans(TokenVerifier):
        async def verify_token(self, token):
            if token == "synthetic-owner-token":
                return AccessToken(token=token, client_id="fixture", scopes=["wiki:access"], claims={"sub": "owner"})
            return None

    app = create_app(settings, service, Humans())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=settings.public_url) as client:
        assert (await client.get("/api/me")).status_code == 401
        response = await client.get("/api/me", headers={"Authorization": "Bearer synthetic-owner-token"})
        assert response.status_code == 200 and response.headers["Cache-Control"] == "no-store"
        assert response.json()["wikis"] == listed


@pytest.mark.parametrize("skip_index", [False, True])
def test_cli_rename_sends_cas_and_optional_heading_flag(monkeypatch, capsys, skip_index):
    class Store:
        def agent(self):
            return None

        def server(self):
            return "https://wiki.example.test"

    calls = []

    class Client:
        def request(self, *args, **kwargs):
            calls.append((args, kwargs))
            return {"slug": "starter", "title": "Guide"}

    monkeypatch.setattr(cli, "CredentialStore", Store)
    monkeypatch.setattr(cli, "APIClient", lambda *args: Client())
    arguments = ["rename", "starter", "Guide", "--expected-title", "Starter"]
    assert cli.main(arguments + (["--no-update-index"] if skip_index else [])) == 0
    assert calls == [
        (
            ("PATCH", "/api/wikis/starter"),
            {"json": {"title": "Guide", "expected_title": "Starter", "update_index": not skip_index}},
        )
    ]
    assert json.loads(capsys.readouterr().out)["title"] == "Guide"


async def test_resource_title_normalization_precedes_viewer_collision_handling(service):
    raw = "@resource.dll,-1"
    catalog_wiki(service, "resource", raw)
    catalog_wiki(service, "literal", "Wiki " + raw)
    assert service.wiki_label("owner", "resource")["label"] == "Wiki " + raw + " [resource]"
    assert service.wiki_label("owner", "literal")["label"] == "Wiki " + raw + " [literal]"
    assert service.state.wiki("resource")["title"] == raw


@pytest.mark.parametrize(
    "title", ["", "   ", "\t", "a\tb", "a\nb", "a\rb", "a\x00b", "a\u2028b", "a\u2029b", "x" * 201, None, 4]
)
async def test_create_rejects_invalid_titles_matching_rename_validation(service, title):
    with pytest.raises(ContentError):
        await service.create("owner", "bad-title", title)
    assert service.state.wiki("bad-title") is None


@pytest.mark.parametrize("legacy_title", ["   ", "Old\tTitle", "Legacy\rTitle", "Bad\x00Title"])
async def test_rename_allows_renaming_legacy_invalid_titles(service, legacy_title):
    catalog_wiki(service, "legacy", legacy_title)
    result = await service.rename("owner", "legacy", "Clean Title", legacy_title, update_index=False)
    assert result["title"] == "Clean Title"
    assert service.state.wiki("legacy")["title"] == "Clean Title"
