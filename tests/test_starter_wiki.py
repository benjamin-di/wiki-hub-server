"""Human sign-in provisions one private wiki, retaining uncertain outcomes."""

import asyncio
import hashlib
import json
import shutil
import sqlite3
from types import SimpleNamespace

import httpx
import pytest
from starlette.testclient import TestClient
from test_web import browser_app as browser_app
from test_web import sign_in

from wiki_hub import state as state_module
from wiki_hub.drive import DriveError
from wiki_hub.forgejo import Forgejo, ForgejoError
from wiki_hub.gitstore import ContentError
from wiki_hub.service import Denied, Service
from wiki_hub.state import State


@pytest.mark.parametrize("phase,body", [
    ("repository", b"invalid-json"), ("repository", b"{}"),
    ("repository", b'{"id":true}'), ("repository", b'{"id":9223372036854775808}'),
    ("repository", b'{"id":1}'), ("repository", b'{"id":1,"private":false}'),
    ("repository", b'{"id":1,"private":1}'), ("repository", b'{"id":1,"private":"true"}'),
    ("projection", b"<html>invalid-json</html>"),
    ("tokens", b"<html>invalid-json</html>"), ("tokens", b"[null]"),
    ("tokens", b'[{"name":null}]'), ("tokens", b"[{}]"),
    ("tokens", b'[{"name":"wiki-copy-fixture","repositories":[null]}]'),
    ("tokens", b'[{"name":"wiki-copy-fixture","repositories":{}}]'),
    ("tokens", b'[{"name":"wiki-copy-fixture","repositories":[{"owner":null}]}]'),
    ("tokens", b'[{"name":"wiki-copy-fixture","repositories":[{"owner":"","name":""}]}]'),
    *[pytest.param(phase, b"[" * 10000 + b"null" + b"]" * 10000, id=f"{phase}-excessive-json-depth")
      for phase in ("repository", "projection", "tokens")],
])
def test_malformed_backend_replies_preserve_repeated_sign_in(browser_app, phase, body):
    app, identity = browser_app
    service = app.state.service
    local = service.forgejo
    creations = []
    response_body = [body]
    if phase == "tokens":
        service.state.set_copy_setting("user", "reader", False)
        service.state.copy_projected("user", "reader")

    def handle(request):
        if request.method == "GET" and request.url.path.endswith("/tokens"):
            return httpx.Response(200, content=response_body[0])
        if request.method == "GET" and "/users/" in request.url.path:
            return httpx.Response(200, json={"login": "synthetic"})
        if request.method == "GET" and "/repos/" in request.url.path:
            return httpx.Response(404)
        if request.method == "POST" and request.url.path.endswith("/repos"):
            slug = json.loads(request.content)["name"]
            creations.append(slug)
            repo = {**local.create_repository("storage", slug), "private": True}
            return httpx.Response(201, content=body) if phase == "repository" else httpx.Response(201, json=repo)
        if request.method == "PUT" and "/collaborators/" in request.url.path:
            return httpx.Response(200, content=response_body[0])
        if request.method == "DELETE" and "/collaborators/" in request.url.path:
            return httpx.Response(204)
        raise AssertionError((request.method, request.url.path))

    service.forgejo = Forgejo(service.settings, httpx.Client(
        base_url="https://git.example.test/api/v1", transport=httpx.MockTransport(handle)))
    with TestClient(app, base_url=identity.settings.public_url) as client:
        for _ in range(3):
            assert sign_in(client, app, identity, "reader").status_code == 303
            assert client.get("/ui/api/creation-attempts").status_code == 200
            home = client.get("/")
            assert home.status_code == 200 and "Starter wiki setup is incomplete" in home.text
        assert len(creations) == 1
        if phase == "repository":
            assert service.state.all_wikis() == []
            assert service.state.creation_claims()[0]["backend_outcome"] == "repository_pending"
        else:
            assert [row["status"] for row in service.state.all_wikis()] == ["initializing"]
        if phase == "tokens":
            response_body[0] = b"[]"
            assert sign_in(client, app, identity, "reader").status_code == 303
            assert [row["status"] for row in service.state.all_wikis()] == ["ready"]
            assert len(creations) == 1


async def test_known_ownership_is_recorded_before_first_browser_onboarding(service):
    await service.create("owner", "notebook", "Notebook", owner="reader")
    assert service.state.starter_wiki("reader") == {"wiki": None}
    await service.transfer_ownership("reader", "notebook", "other-person", operation_id="known-transfer-01",
                                     expected_owner="reader", expected_version=0)
    assert service.state.starter_wiki("other-person") == {"wiki": None}
    service.state = State(service.settings.state_dir)
    assert service.state.starter_wiki("reader") == service.state.starter_wiki("other-person") == {"wiki": None}


async def test_startup_adopts_current_ownership_before_transfer_or_browser_onboarding(service):
    await service.create("reader", "notebook", "Notebook")
    with service.state.connect() as db:
        db.execute("DROP TABLE starter_wikis")
    service.state = State(service.settings.state_dir)
    assert service.state.starter_wiki("reader") == {"wiki": None}


async def test_explicit_creation_and_transfer_preserve_the_real_starter_receipt(service):
    await service.ensure_starter_wiki("reader")
    retained = service.state.starter_wiki("reader")
    await service.create("reader", "notebook", "Notebook")
    await service.transfer_ownership("reader", "notebook", "other-person", operation_id="after-starter-01",
                                     expected_owner="reader", expected_version=0)
    service.state = State(service.settings.state_dir)
    assert service.state.starter_wiki("reader") == retained
    await service.ensure_starter_wiki("reader")
    assert len([row for row in service.state.all_wikis() if row["owner"] == "reader"]) == 1


def test_drive_projection_failure_preserves_sign_in_and_initializing_recovery(browser_app, monkeypatch):
    app, identity = browser_app
    service = app.state.service

    def unavailable():
        raise DriveError("Synthetic unavailable drive view")

    monkeypatch.setattr(service.drive, "enabled", True)
    monkeypatch.setattr(service.drive, "view_people", unavailable)
    with TestClient(app, base_url=identity.settings.public_url) as client:
        assert sign_in(client, app, identity, "reader").status_code == 303
        home = client.get("/")
        assert home.status_code == 200 and "Starter wiki setup is incomplete" in home.text
        wiki = service.state.all_wikis()[0]
        assert wiki["status"] == "initializing"
        monkeypatch.setattr(service.drive, "enabled", False)
        assert client.get("/").status_code == 200
        assert service.state.wiki(wiki["slug"])["status"] == "ready"
        assert len(service.state.all_wikis()) == 1


@pytest.mark.parametrize("error", [httpx.ConnectError, httpx.ReadTimeout])
@pytest.mark.parametrize("method,outcome", [
    ("ensure_storage", "storage_pending"), ("create_repository", "repository_pending"),
])
def test_backend_transport_failure_preserves_sign_in_and_never_replays(
        browser_app, monkeypatch, error, method, outcome):
    app, identity = browser_app
    service = app.state.service
    calls = []

    def unavailable(*args):
        calls.append(args)
        raise error("Synthetic backend transport failure")

    monkeypatch.setattr(service.forgejo, method, unavailable)
    with TestClient(app, base_url=identity.settings.public_url) as client:
        assert sign_in(client, app, identity, "reader").status_code == 303
        for _ in range(2):
            home = client.get("/")
            assert home.status_code == 200
            assert "Starter wiki setup is incomplete" in home.text
        attempts = client.get("/ui/api/creation-attempts")
        assert attempts.status_code == 200
        assert [row["backend_outcome"] for row in attempts.json()] == [outcome]
        assert len(calls) == 1


def test_failed_starter_does_not_lock_person_out_of_creation_recovery(browser_app, monkeypatch):
    app, identity = browser_app
    service = app.state.service

    def interrupted(*args):
        raise ForgejoError("Synthetic lost repository reply")

    monkeypatch.setattr(service.forgejo, "create_repository", interrupted)
    with TestClient(app, base_url=identity.settings.public_url) as client:
        assert sign_in(client, app, identity, "reader").status_code == 303
        attempts = client.get("/ui/api/creation-attempts")
        assert attempts.status_code == 200, attempts.text
        assert len(attempts.json()) == 1
        assert attempts.json()[0]["backend_outcome"] == "repository_pending"
        assert "Starter wiki setup is incomplete" in client.get("/").text


def test_first_browser_sign_in_creates_one_private_usable_wiki(browser_app):
    app, identity = browser_app
    service = app.state.service
    with TestClient(app, base_url=identity.settings.public_url) as client:
        assert sign_in(client, app, identity, "reader").status_code == 303
        rows = service.state.all_wikis()
        assert len(rows) == 1
        wiki = rows[0]
        assert (wiki["title"], wiki["owner"], wiki["status"]) == ("General", "reader", "ready")
        assert service.state.grants(wiki["slug"]) == []
        assert "reader" not in wiki["slug"]
        assert client.get(f'/wikis/{wiki["slug"]}').status_code == 200
        content = asyncio.run(service.read_page("reader", wiki["slug"], "wiki/index.md"))["content"]
        assert "# General" in content and "Add a source" in content
        for _ in range(3):
            assert sign_in(client, app, identity, "reader").status_code == 303
            assert client.get("/").status_code == 200
        assert [row["slug"] for row in service.state.all_wikis()] == [wiki["slug"]]
        assert sign_in(client, app, identity, "owner").status_code == 303
        assert client.get(f'/wikis/{wiki["slug"]}').status_code == 403


async def test_concurrent_onboarding_across_services_creates_one_repository(service, monkeypatch):
    sibling = Service(service.settings, forgejo=service.forgejo, git=service.git, runner=service.runner)
    calls = []
    original = service.forgejo.create_repository

    def record(owner, slug):
        calls.append(slug)
        return original(owner, slug)

    monkeypatch.setattr(service.forgejo, "create_repository", record)
    await asyncio.gather(*(instance.ensure_starter_wiki("person") for instance in (service, sibling) * 4))
    assert len(service.state.all_wikis()) == len(calls) == 1
    wiki = service.state.all_wikis()[0]
    assert wiki["owner"] == "person" and wiki["status"] == "ready"


async def test_shared_wiki_does_not_replace_own_starter(service):
    await service.create("owner", "handbook", "Handbook")
    await service.share("owner", "handbook", "reader", "read")
    await service.ensure_starter_wiki("reader")
    rows = service.state.list_wikis("reader")
    owned = [row for row in rows if row["owner"] == "reader"]
    assert len(rows) == 2 and len(owned) == 1
    assert owned[0]["title"] == "General" and service.state.grants(owned[0]["slug"]) == []


@pytest.mark.parametrize("purged", [False, True])
async def test_pre_upgrade_transfer_history_permanently_suppresses_starter(service, monkeypatch, purged):
    await service.create("reader", "notebook", "Notebook")
    await service.transfer_ownership("reader", "notebook", "other-person", operation_id="before-onboarding",
                                     expected_owner="reader", expected_version=0)
    # Rehearse an upgrade from the released catalog, before any onboarding decision.
    with service.state.connect() as db:
        db.execute("DROP TABLE starter_wikis")
    restarted = Service(service.settings, forgejo=service.forgejo, git=service.git, runner=service.runner)
    if purged:
        monkeypatch.setattr(service.forgejo, "delete_repository", lambda *args: None, raising=False)
        await restarted.trash("other-person", "notebook")
        await restarted.purge("other-person", "notebook", "notebook")
        assert restarted.state.ownership_operation("before-onboarding") is None
    for _ in range(2):
        await restarted.ensure_starter_wiki("reader")
        assert restarted.state.list_wikis("reader") == []
        assert restarted.state.starter_wiki("reader") == {"wiki": None}
        restarted.state = State(service.settings.state_dir)


async def test_initializing_starter_resumes_after_restart(service, monkeypatch):
    original = service.git.seed

    def interrupted(*args):
        raise ForgejoError("Synthetic seed interruption")

    monkeypatch.setattr(service.git, "seed", interrupted)
    await service.ensure_starter_wiki("reader")
    wiki = service.state.all_wikis()[0]
    assert wiki["status"] == "initializing"
    monkeypatch.setattr(service.git, "seed", original)
    restarted = Service(service.settings, forgejo=service.forgejo, git=service.git, runner=service.runner)
    await restarted.ensure_starter_wiki("reader")
    assert restarted.state.wiki(wiki["slug"])["status"] == "ready"
    assert len(restarted.state.all_wikis()) == 1


async def test_lost_backend_reply_is_inspectable_and_never_replayed(service, monkeypatch):
    calls = []
    original = service.forgejo.create_repository

    def lost(owner, slug):
        calls.append(slug)
        original(owner, slug)
        raise ForgejoError("Synthetic lost repository reply")

    monkeypatch.setattr(service.forgejo, "create_repository", lost)
    await service.ensure_starter_wiki("reader")
    restarted = Service(service.settings, forgejo=service.forgejo, git=service.git, runner=service.runner)
    for _ in range(3):
        await restarted.ensure_starter_wiki("reader")
    assert len(calls) == 1 and restarted.state.all_wikis() == []
    attempt = (await restarted.creation_attempts("reader"))[0]
    assert attempt["wiki"] == calls[0] and attempt["backend_outcome"] == "repository_pending"
    await restarted.retire_creation("reader", calls[0])
    await restarted.ensure_starter_wiki("reader")
    assert len(calls) == 1
    monkeypatch.setattr(service.forgejo, "create_repository", original)
    assert (await restarted.create("reader", "notebook", "Notebook"))["status"] == "ready"


@pytest.mark.parametrize("status", ["ready", "initializing", "archived", "trashed", "purging", "provisioning"])
async def test_existing_owner_is_permanently_skipped(service, monkeypatch, status):
    service.state.add_wiki("notebook", "Notebook", "reader", "storage", 1)
    service.state.lifecycle_status("notebook", status)

    def unexpected(*args):
        pytest.fail("Existing ownership must not provision a starter")

    monkeypatch.setattr(service.forgejo, "ensure_storage", unexpected)
    monkeypatch.setattr(service.git, "seed", unexpected)
    await service.ensure_starter_wiki("reader")
    # Losing ownership after the onboarding decision must not create a new wiki.
    with service.state.connect() as db:
        db.execute("UPDATE wikis SET owner='other-person' WHERE slug='notebook'")
    service.state = State(service.settings.state_dir)
    await service.ensure_starter_wiki("reader")
    assert len(service.state.all_wikis()) == 1


@pytest.mark.parametrize("subject", ["agent:fixture", "client-fixture", "storage:fixture"])
async def test_nonhumans_do_not_trigger_starter_provisioning(service, subject):
    with pytest.raises((Denied, ContentError)):
        await service.ensure_starter_wiki(subject)
    assert service.state.all_wikis() == service.state.creation_claims() == []


@pytest.mark.parametrize("suspended", [False, True])
async def test_pending_or_suspended_human_is_excluded(service, suspended):
    service.state.set_user_status("reader", suspended)
    with pytest.raises(Denied):
        await service.ensure_starter_wiki("reader")
    assert service.state.all_wikis() == service.state.creation_claims() == []


async def test_suspension_while_waiting_for_onboarding_prevents_creation(service):
    async with service.copy_lock:
        pending = asyncio.create_task(service.ensure_starter_wiki("reader"))
        await asyncio.sleep(0)
        service.state.set_user_status("reader", True)
    with pytest.raises(Denied):
        await pending
    assert service.state.all_wikis() == service.state.creation_claims() == []


@pytest.mark.parametrize("action", ["archive", "trash", "purge"])
async def test_deliberate_starter_removal_never_recreates_it(service, monkeypatch, action):
    await service.ensure_starter_wiki("reader")
    wiki = service.state.all_wikis()[0]
    slug = wiki["slug"]
    if action == "archive":
        await service.archive("reader", slug, True)
    else:
        await service.trash("reader", slug)
        if action == "purge":
            # Disposable backend only; production purge still requires its existing receipt.
            monkeypatch.setattr(service.forgejo, "delete_repository", lambda *args: None, raising=False)
            await service.purge("reader", slug, slug)
    service.state = State(service.settings.state_dir)
    for _ in range(2):
        await service.ensure_starter_wiki("reader")
    rows = service.state.all_wikis()
    assert [row["slug"] for row in rows] == ([] if action == "purge" else [slug])
    if rows:
        assert rows[0]["status"] == ("archived" if action == "archive" else "trashed")


def test_existing_empty_browser_session_is_onboarded_on_home(browser_app, monkeypatch):
    app, identity = browser_app
    service = app.state.service
    onboard = service.ensure_starter_wiki

    async def before_upgrade(subject):
        pass

    with TestClient(app, base_url=identity.settings.public_url) as client:
        monkeypatch.setattr(service, "ensure_starter_wiki", before_upgrade)
        assert sign_in(client, app, identity, "reader").status_code == 303
        assert service.state.all_wikis() == []
        monkeypatch.setattr(service, "ensure_starter_wiki", onboard)
        assert client.get("/").status_code == 200
        assert service.state.all_wikis()[0]["owner"] == "reader"
        assert len(service.state.all_wikis()) == 1


async def test_random_name_collision_does_not_reveal_or_adopt_another_persons_wiki(service, monkeypatch):
    occupied = "general-" + "a" * 32
    await service.create("owner", occupied, "Private notebook")
    candidates = iter([SimpleNamespace(hex="a" * 32), SimpleNamespace(hex="b" * 32)])
    monkeypatch.setattr(state_module, "uuid4", lambda: next(candidates))
    await service.ensure_starter_wiki("reader")
    own = [row for row in service.state.all_wikis() if row["owner"] == "reader"]
    assert len(own) == 1 and own[0]["slug"] == "general-" + "b" * 32
    assert own[0]["title"] == "General"
    assert service.state.wiki(occupied)["owner"] == "owner"
    with pytest.raises(Denied):
        await service.read_page("reader", occupied, "wiki/index.md")


async def test_manual_creation_wins_before_onboarding_decision(service):
    await asyncio.gather(service.create("reader", "notebook", "Notebook"), service.ensure_starter_wiki("reader"))
    assert [row["slug"] for row in service.state.all_wikis()] == ["notebook"]


def test_additive_upgrade_on_copied_catalog_preserves_existing_state_and_receipts(tmp_path):
    original = tmp_path / "original"
    before = State(original)
    before.add_wiki("notebook", "Notebook", "reader", "storage", 1)
    before.ready("notebook")
    before.set_grant("notebook", "viewer", "read")
    with before.connect() as db:
        # The released schema has no onboarding table. Only a synthetic copy is upgraded.
        db.execute("DROP TABLE starter_wikis")
        tables = [row[0] for row in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
        rows = {table: [tuple(row) for row in db.execute(f'SELECT * FROM "{table}"')] for table in tables}
    original_hash = hashlib.sha256(before.path.read_bytes()).hexdigest()
    copied = tmp_path / "copied"
    shutil.copytree(original, copied)
    upgraded = State(copied)
    with upgraded.connect() as db:
        assert {table: [tuple(row) for row in db.execute(f'SELECT * FROM "{table}"')] for table in tables} == rows
    assert upgraded.claim_starter_wiki("reader", "General", "Synthetic purpose") == ({"wiki": None}, None)
    restarted = State(copied)
    assert restarted.starter_wiki("reader") == {"wiki": None}
    with restarted.connect() as db:
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        for action in ("DELETE FROM starter_wikis", "UPDATE starter_wikis SET wiki=NULL"):
            with pytest.raises(sqlite3.IntegrityError, match="permanent"):
                db.execute(action)
    assert hashlib.sha256(before.path.read_bytes()).hexdigest() == original_hash
