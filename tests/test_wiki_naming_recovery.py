"""Publication recovery must finish the catalog and heading as one durable intent."""

import asyncio

import pytest
from starlette.testclient import TestClient
from test_web import browser_app as browser_app
from test_web import csrf_headers, sign_in

from wiki_hub.drive import desktop_ini
from wiki_hub.gitstore import GitError
from wiki_hub.service import Service
from wiki_hub.state import AccessConflict, State


async def test_accepted_rename_with_lost_reply_completes_catalog_and_activity(service, monkeypatch):
    await service.create("owner", "starter", "Starter")
    publish = service.git._push_commit

    def lost_reply(*args, **kwargs):
        publish(*args, **kwargs)
        raise GitError("Synthetic accepted push with lost reply")

    monkeypatch.setattr(service.git, "_push_commit", lost_reply)
    result = await service.rename("owner", "starter", "Guide", "Starter")
    assert result["title"] == "Guide" and result["index_updated"] is True
    job = await service.job("owner", result["job_id"])
    assert job["status"] == job["rename"]["status"] == "completed"
    assert service.state.access_activity("starter")[0]["new_title"] == "Guide"
    monkeypatch.setattr(service.git, "_push_commit", publish)
    next_result = await service.rename("owner", "starter", "Final", "Guide")
    assert next_result["index_updated"] is True
    assert (await service.read_page("owner", "starter", "wiki/index.md"))["content"].startswith("# Final\n")


async def test_restart_after_push_finishes_catalog_once_even_after_actor_revoked(service, monkeypatch):
    await service.create("owner", "starter", "Starter")
    await service.share("owner", "starter", "manager", "admin")
    job_id = "accepted-rename-before-crash"
    service.state.add_job(job_id, "starter", "manager", "wiki/index.md", "", "", kind="rename")
    service.state.update_job(job_id, "running")
    service.state.begin_rename(job_id, "starter", "manager", "Guide", "Starter")
    result = service._rename_index(service.state.wiki("starter"), "manager", "Guide", job_id)
    assert service.state.job(job_id)["status"] == "publishing"
    # Completing an already accepted intent after restart is not a fresh grant.
    await service.share("owner", "starter", "manager", "none")
    restarted = Service(service.settings, forgejo=service.forgejo, git=service.git)
    job = await restarted.job("owner", job_id)
    assert job["status"] == "completed" and job["revision"] == result["revision"]
    assert restarted.state.wiki("starter")["title"] == "Guide"
    events = [row for row in restarted.state.access_activity("starter") if row["kind"] == "rename"]
    assert len(events) == 1 and events[0]["actor"] == "manager"
    await restarted.job("owner", job_id)
    assert len([row for row in restarted.state.access_activity("starter") if row["kind"] == "rename"]) == 1


async def test_catalog_conflict_retains_accepted_heading_intent_and_fence(service):
    await service.create("owner", "starter", "Starter")
    job_id = "accepted-conflicting-rename"
    service.state.add_job(job_id, "starter", "owner", "wiki/index.md", "", "", kind="rename")
    service.state.update_job(job_id, "running")
    service.state.begin_rename(job_id, "starter", "owner", "Guide", "Starter")
    service._rename_index(service.state.wiki("starter"), "owner", "Guide", job_id)
    with service.state.connect() as db:
        db.execute("UPDATE wikis SET title='Out of band' WHERE slug='starter'")
    service.state.update_job(job_id, "uncertain")
    job = await service.job("owner", job_id)
    assert job["status"] == "uncertain" and job["rename"]["status"] == "pending"
    assert "conflicting catalog" in job["error"]
    with pytest.raises(AccessConflict):
        await service.rename("owner", "starter", "Next", "Out of band", False)


async def test_unpublished_rename_intent_is_abandoned_safely_on_restart(service):
    await service.create("owner", "starter", "Starter")
    job_id = "unpublished-rename"
    service.state.add_job(job_id, "starter", "owner", "wiki/index.md", "", "", kind="rename")
    service.state.update_job(job_id, "running")
    service.state.begin_rename(job_id, "starter", "owner", "Guide", "Starter")
    # Rehearse restart recovery on copied SQLite state, preserving original bytes.
    import sqlite3

    copied = service.settings.state_dir / "copied"
    copied.mkdir()
    with service.state.connect() as source, sqlite3.connect(copied / "wiki-hub.db") as target:
        source.backup(target)
    state = State(copied)
    state.recover()
    assert state.public_job(job_id)["rename"]["status"] == "failed"
    assert state.wiki("starter")["title"] == "Starter"
    state.rename("starter", "owner", "Next", "Starter")
    assert service.state.wiki("starter")["title"] == "Starter"


async def test_explorer_normalization_precedes_collision_resolution_for_existing_titles(service):
    for slug, title in (("first", "Notes"), ("second", "Notes "), ("third", "\tNotes\n")):
        service.state.add_wiki(slug, title, "owner", "storage", 1)
        service.state.ready(slug)
    labels = [service.wiki_label("owner", slug)["label"] for slug in ("first", "second", "third")]
    assert labels == ["Notes [first]", "Notes [second]", "Notes [third]"]
    assert len(set(desktop_ini(label) for label in labels)) == 3


def test_browser_patch_isolated_from_all_other_mutations(browser_app):
    app, identity = browser_app
    service = app.state.service
    asyncio.run(service.create("owner", "starter", "Starter"))
    with TestClient(app, base_url=identity.settings.public_url) as client:
        assert sign_in(client, app, identity).status_code == 303
        data = {"version": 0, "operation_id": "forbidden-patch", "subject": "reader", "role": "read"}
        for path in ("wikis/starter/access", "wikis/starter/archive", "accounts/reader", "wikis/starter/sources"):
            response = client.patch("/ui/api/" + path, headers=csrf_headers(client, app), json=data)
            assert response.status_code == 405
        assert service.state.grants("starter") == []
        response = client.patch("/ui/api/wikis/starter", headers=csrf_headers(client, app),
                                json={"title": "Guide", "expected_title": "Starter", "update_index": False})
        assert response.status_code == 200 and service.state.wiki("starter")["title"] == "Guide"
