"""How a wiki describes and lists itself: a lasting description, a short index and bounded page lists."""

import json

import pytest
from fastmcp import Client
from starlette.testclient import TestClient
from test_maintenance import finish, seeded
from test_retrieval import handbook, push
from test_web import browser_app as browser_app
from test_web import csrf_headers, sign_in

from wiki_hub.gitstore import ContentError
from wiki_hub.mcp import READ_BUDGET, create_mcp
from wiki_hub.service import INDEX_BYTES, Denied, index_rules


async def listed(service, subject="owner"):
    return {wiki["slug"]: wiki.get("description") for wiki in await service.list_wikis(subject)}


async def test_a_managers_description_replaces_the_index_opening_and_survives_ingests(service):
    await handbook(service)
    assert (await listed(service))["handbook"].startswith("Synthetic travel preferences")
    saved = await service.describe_wiki("owner", "handbook", "  Seats,\nmeals and documents.  ")
    assert saved["description"] == "Seats, meals and documents." and saved["local_copies"] is True
    push(service, "handbook", {"wiki/index.md": "# Handbook\n\nNewest ingest: a synthetic menu.\n"})
    await service.share("owner", "handbook", "reader", "read")
    assert (await listed(service))["handbook"] == (await listed(service, "reader"))["handbook"] == saved["description"]
    with pytest.raises(Denied):
        await service.describe_wiki("reader", "handbook", "Changed")
    for invalid in ("x" * 501, "nul\x00", None, 5):
        with pytest.raises(ContentError):
            await service.describe_wiki("owner", "handbook", invalid)
    await service.describe_wiki("owner", "handbook", "")
    assert (await listed(service))["handbook"].startswith("Newest ingest")


async def test_a_new_wikis_purpose_is_its_description(service):
    await service.create("owner", "garden", "Garden", "What grows\n\nin the synthetic garden.")
    assert (await listed(service))["garden"] == "What grows in the synthetic garden."


async def test_page_lists_are_bounded_continue_and_filter_by_folder(service):
    await handbook(service)
    push(service, "handbook", {f"wiki/people/person-{n:03}.md": f"# Person {n} {'long title ' * 8}\n"
                               for n in range(400)})
    async with Client(create_mcp(service, subject_provider=lambda: "owner")) as client:
        async def pages(**arguments):
            return json.loads((await client.call_tool("wiki_pages", {"wiki": "handbook", **arguments})).content[0].text)

        first = await pages()
        assert first["total"] == 404 and len(json.dumps(first["files"])) < READ_BUDGET * 1.2
        assert first["folders"]["wiki/people"] == 400 and first["files"][0]["path"].startswith("wiki/")
        seen, start = [], 0
        while start is not None:
            page = await pages(start=start)
            seen += [item["path"] for item in page["files"]]
            start = page.get("next_start")
        assert len(seen) == len(set(seen)) == 404 and seen[-1] == "reference/visa.txt"
        people = await pages(folder="/wiki/people/")
        assert people["total"] == 400
        push(service, "handbook", {f"wiki/{'long-folder-name-' * 5}{n}/page.md": "# Page\n" for n in range(120)})
        assert len(json.dumps(await pages(), ensure_ascii=False)) < READ_BUDGET * 1.1
        small = await pages(folder="reference")
        assert [item["path"] for item in small["files"]] == ["reference/visa.txt"]
        assert "folders" not in small and "next_start" not in small


async def test_session_tools_are_listed_only_where_sessions_are_offered(service):
    async with Client(create_mcp(service, subject_provider=lambda: "owner")) as client:
        names = {tool.name for tool in await client.list_tools()}
    assert "wiki_search" in names and not any("session" in name for name in names)


def test_index_rules_keep_the_index_short_and_warn_about_an_oversized_one(tmp_path):
    (tmp_path / "wiki").mkdir()
    assert "short map" in index_rules(tmp_path) and " KB" not in index_rules(tmp_path)
    (tmp_path / "wiki/index.md").write_text("x" * (INDEX_BYTES + 1024))
    assert "index is 65 KB" in index_rules(tmp_path)


async def test_reorganizing_without_a_change_completes_and_cannot_be_undone(service):
    await seeded(service)
    before = (await service.history("owner", "starter"))[0]["revision"]

    async def nothing(work, job, raw, reference):
        return None

    service.runner = nothing
    submitted = await service.maintain("owner", "starter", "Check for duplicate pages.", "weekly-check")
    await finish(service)
    job = await service.job("owner", submitted["id"])
    assert job["status"] == "completed" and not job["revision"] and not job["error"]
    assert job["note"] == "The run finished without changing any page."
    assert (await service.history("owner", "starter"))[0]["revision"] == before
    assert not (service.settings.workspace_dir / submitted["id"]).exists()
    with pytest.raises(Denied, match="Only your completed"):
        await service.undo_ingest("owner", submitted["id"])


def test_the_bundled_worker_accepts_no_edits_only_when_reorganizing(tmp_path):
    from wiki_hub.runner import edits

    assert edits(tmp_path, {"edits": []}, 1000, {}, kind="maintenance") == []
    with pytest.raises(ContentError):
        edits(tmp_path, {"edits": []}, 1000, {})


def test_a_manager_edits_the_description_in_settings(browser_app):
    app, identity = browser_app
    state = app.state.service.state
    state.add_wiki("atlas", "Atlas", "owner", "storage", 1)
    state.ready("atlas")
    with TestClient(app, base_url=identity.settings.public_url) as client:
        sign_in(client, app, identity)
        path, change = "/ui/api/wikis/atlas/settings", {"description": "Maps & <plans>."}
        assert client.post(path, json=change).status_code == 403
        saved = client.post(path, headers=csrf_headers(client, app), json=change)
        assert saved.status_code == 200 and saved.json()["description"] == change["description"]
        assert client.post(path, headers=csrf_headers(client, app), json={}).status_code == 400
        page = client.get("/wikis/atlas/settings").text
        assert "Maps &amp; &lt;plans&gt;.</textarea>" in page
        assert "Maps &amp; &lt;plans&gt;." in client.get("/").text
        with state.connect() as db:
            db.execute("UPDATE wikis SET status='archived' WHERE slug='atlas'")
        assert "Maps &amp;" not in client.get("/").text
