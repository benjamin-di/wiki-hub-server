import asyncio
import sqlite3
import subprocess
import threading
import time
from types import SimpleNamespace

import httpx
import pytest
from fastmcp import Client

from wiki_hub.forgejo import Forgejo, ForgejoError
from wiki_hub.gitstore import ContentError, GitError
from wiki_hub.mcp import READ_BUDGET, create_mcp
from wiki_hub.search import Query, SearchIndex, outline, summary
from wiki_hub.service import Denied

HANDBOOK = {
    "wiki/index.md": "# Handbook\n\nSynthetic travel preferences and documents for retrieval tests.\n\n"
                     "- [Travel](travel.md): seats and meals\n",
    "wiki/travel.md": "# Travel\n\n## Seats\n\nPrefers an aisle seat on long flights.\n\n"
                      "## Meals\n\nOrders vegetarian meals when flying.\n",
    "wiki/passport.md": "# Passport\n\nThe synthetic passport expires in March 2031.\n",
    "reference/visa.txt": "Visa notes\n\nA tourist visa is not required for short stays.\n",
}


def push(service, slug, files, message="Synthetic edit"):
    writer = service.forgejo.directory / (slug + "-writer")
    if not writer.exists():
        service.git.run(service.forgejo.directory, "clone", str(service.forgejo.directory / (slug + ".git")),
                        str(writer))
        service.git.run(writer, "config", "user.name", "Test Writer")
        service.git.run(writer, "config", "user.email", "writer@example.invalid")
    service.git.run(writer, "pull", "--ff-only", "origin", "main")
    for name, content in files.items():
        target = writer / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        service.git.run(writer, "add", "--", name)
    service.git.run(writer, "commit", "-m", message)
    service.git.run(writer, "push", "origin", "HEAD:main")
    return service.git.revision(writer)


async def handbook(service, slug="handbook"):
    await service.create("owner", slug, slug.title())
    return push(service, slug, HANDBOOK)


def test_query_compiles_terms_phrases_and_exclusions_without_operators():
    query = Query('aisle "long flights" -window NEAR( DEC-0054 a')
    # A filler word such as "a" is ignored beside real terms, but still searchable on its own.
    assert [query.expression(*clause) for clause in query.include] == [
        '"aisle"*', '"long flights"', '"NEAR("*', '"DEC-0054"']
    assert query.required == {1}
    assert [query.expression(*clause, prefix=False) for clause in query.exclude] == ['"window"']
    assert not Query("-only -negative").include
    for text, expression in (('"unbalanced', '"""unbalanced"*'), ('say"hi', '"say""hi"'), ("the", '"the"')):
        parsed = Query(text)
        assert [parsed.expression(*clause) for clause in parsed.include] == [expression]
    # Unspaced scripts match by overlapping character pairs; a quoted run stays whole.
    assert [clause[0] for clause in Query("東京駅 bar").include] == ["東京", "京駅", "bar"]
    assert [clause[1] for clause in Query('"東京駅"').include] == [["東", "京", "駅"]]


def test_outline_ignores_fenced_headings_and_summary_reads_the_overview():
    text = "# Title\n\nIntro.\n\n```\n# not a heading\n```\n\n## Section ##\n~~~\n## also code\n~~~\n### Deep\n"
    assert outline(text) == [{"line": 1, "level": 1, "heading": "Title"},
                             {"line": 9, "level": 2, "heading": "Section"},
                             {"line": 13, "level": 3, "heading": "Deep"}]
    assert summary(HANDBOOK["wiki/index.md"]) == "Synthetic travel preferences and documents for retrieval tests."
    assert summary("# Only a title\n\n- a list\n") == ""
    metadata = ("---\ntitle: Synthetic index\ntags:\n  - reference\n---\n# Index\n\n"
                "Recorded preferences and documents.\n")
    assert summary(metadata) == "Recorded preferences and documents."
    assert summary("---\ntitle: Incomplete metadata\n") == ""


async def test_search_ranks_complete_matches_first_and_names_missing_terms(service):
    revision = await handbook(service)
    result = await service.search("owner", "handbook", "vegetarian flying")
    assert result["match"] == "all" and result["revision"] == revision
    hit = result["results"][0]
    assert (hit["wiki"], hit["path"], hit["heading"]) == ("handbook", "wiki/travel.md", "Meals")
    assert hit["match_line"] == 9 and "vegetarian" in hit["snippet"] and hit["revision"] == revision
    stemmed = await service.search("owner", "handbook", "flight seats")
    assert stemmed["results"][0]["path"] == "wiki/travel.md" and "missing" not in stemmed["results"][0]
    assert all(h["missing"] for h in stemmed["results"][1:])
    question = await service.search("owner", "handbook", "what are the vegetarian meals when I am flying?")
    assert question["match"] == "all" and question["results"][0]["heading"] == "Meals"
    loose = await service.search("owner", "handbook", "passport submarine")
    assert loose["match"] == "any" and [h["path"] for h in loose["results"]] == ["wiki/passport.md"]
    assert loose["results"][0]["missing"] == ["submarine"]
    assert (await service.search("owner", "handbook", "travel -vegetarian"))["results"][0]["path"] != "wiki/travel.md"
    phrase = await service.search("owner", "handbook", '"tourist visa"')
    assert [h["path"] for h in phrase["results"]] == ["reference/visa.txt"]
    assert (await service.search("owner", "handbook", "-negative"))["results"] == []


@pytest.mark.parametrize("filler_count", [0, 6])
async def test_title_matches_rank_above_body_mentions(service, filler_count):
    await service.create("owner", "ranking", "Ranking")
    # Ranking must survive both tiny collections and corpora where the term is rare.
    filler = {f"wiki/topic-{n}.md": f"# Topic {n}\n\nUnrelated synthetic notes.\n" for n in range(filler_count)}
    push(service, "ranking", {"wiki/passport.md": "# Passport\n\nDetails.\n",
                              "wiki/notes.md": "# Notes\n\nMentions a passport once among other words.\n", **filler})
    paths = [h["path"] for h in (await service.search("owner", "ranking", "passport"))["results"]]
    assert paths == ["wiki/passport.md", "wiki/notes.md"]


async def test_cross_wiki_search_covers_only_current_grants(service):
    await handbook(service)
    await service.create("owner", "private", "Private")
    push(service, "private", {"wiki/secret.md": "# Secret\n\nThe aisle preference is private here.\n"})
    owner = await service.search("owner", None, "aisle")
    assert {h["wiki"] for h in owner["results"]} == {"handbook", "private"}
    assert set(owner["revisions"]) == {"handbook", "private", "starter"} - {"starter"}
    await service.share("owner", "handbook", "reader", "read")
    reader = await service.search("reader", None, "aisle")
    assert {h["wiki"] for h in reader["results"]} == {"handbook"} and "private" not in reader["revisions"]
    await service.share("owner", "handbook", "reader", "none")
    assert (await service.search("reader", None, "aisle"))["results"] == []


async def test_cross_wiki_search_reports_one_failing_wiki_without_hiding_others(service, monkeypatch, caplog):
    await handbook(service)
    await service.create("owner", "broken", "Broken")
    search_wiki = service._search_wiki

    failure = GitError("Synthetic backend failure containing private query text")

    async def failing(subject, wiki, *args):
        if wiki == "broken":
            raise failure
        return await search_wiki(subject, wiki, *args)

    monkeypatch.setattr(service, "_search_wiki", failing)
    result = await service.search("owner", None, "aisle")
    assert result["unavailable"] == ["broken"] and result["results"][0]["wiki"] == "handbook"
    assert "Global search unavailable for broken (GitError)" in caplog.text
    assert "private query text" not in caplog.text
    with pytest.raises(GitError):
        await service.search("owner", "broken", "aisle")
    failure = Denied("Synthetic revocation during search")
    result = await service.search("owner", None, "aisle")
    assert "unavailable" not in result and "broken" not in result["revisions"]


async def test_old_index_schema_is_rebuilt_and_fallback_scan_honours_the_query(service):
    await handbook(service)
    index = SearchIndex(service.settings, "handbook")
    index.path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(index.path) as db:
        db.execute("CREATE TABLE indexed_revision (revision TEXT NOT NULL)")
        db.execute("CREATE VIRTUAL TABLE documents USING fts5(path UNINDEXED, content)")
    assert (await service.search("owner", "handbook", "aisle"))["results"][0]["path"] == "wiki/travel.md"
    index.path.write_bytes(b"A synthetic damaged derived database")
    fallback = await service.search("owner", "handbook", "vegetarian flying -aisle")
    assert fallback["results"] == []
    fallback = await service.search("owner", "handbook", "vegetarian flying")
    assert [h["path"] for h in fallback["results"]] == ["wiki/travel.md"]
    assert fallback["results"][0]["heading"] == "Meals"


async def test_pages_lists_titles_and_references_and_wikis_describe_themselves(service):
    revision = await handbook(service)
    pages = await service.pages("owner", "handbook")
    assert pages["revision"] == revision and "reference/visa.txt" not in pages["pages"]
    files = {f["path"]: f for f in pages["files"]}
    assert files["wiki/travel.md"] == {"path": "wiki/travel.md", "title": "Travel", "lines": 9}
    assert files["reference/visa.txt"]["title"] == "Visa notes"
    described = {w["slug"]: w for w in await service.list_wikis("owner")}
    assert described["handbook"]["description"].startswith("Synthetic travel preferences")


async def test_ranged_reads_validate_lines_and_suggest_close_paths(service):
    revision = await handbook(service)
    page = await service.read_page("owner", "handbook", "wiki/travel.md", None, 3, 5)
    assert page["content"] == "## Seats\n\nPrefers an aisle seat on long flights.\n"
    assert (page["start_line"], page["end_line"], page["total_lines"], page["revision"]) == (3, 5, 9, revision)
    assert (await service.read_page("owner", "handbook", "wiki/travel.md", None, 8))["end_line"] == 9
    for start, end in ((0, None), (5, 4), (10, None), ("2", None),
                       (None, 0), (1, False), (1, 0.0), (1, "")):
        with pytest.raises(ContentError):
            await service.read_page("owner", "handbook", "wiki/travel.md", None, start, end)
    with pytest.raises(ContentError, match="Close matches: wiki/travel.md"):
        await service.read_page("owner", "handbook", "wiki/travle.md")
    whole = await service.read_page("owner", "handbook", "wiki/travel.md")
    assert whole == {"wiki": "handbook", "path": "wiki/travel.md", "revision": revision,
                     "content": HANDBOOK["wiki/travel.md"]}


async def test_missing_path_suggestions_exclude_legacy_non_utf8_names(service, monkeypatch):
    import json

    await handbook(service)
    real_list = service.git.list_files

    def list_with_legacy(repo, revision="HEAD"):
        return [*real_list(repo, revision), "wiki/travle\udce9.md", "raw/notes\udce9.pdf"]

    monkeypatch.setattr(service.git, "list_files", list_with_legacy)
    for query in ("wiki/travle.md", "raw/notes.pdf"):
        with pytest.raises(ContentError) as error:
            await service.read_page("owner", "handbook", query)
        encoded = json.dumps({"error": str(error.value)}, ensure_ascii=False).encode("utf-8")
        assert b"No file" in encoded and "\udce9" not in str(error.value)


async def test_mcp_tools_number_lines_and_return_an_outline_for_long_files(service):
    await handbook(service)
    body = "# Long\n\n" + "".join(f"## Part {n}\n\n" + "filler text\n" * 200 for n in range(20))
    push(service, "handbook", {"wiki/long.md": body}, "Long page")
    server = create_mcp(service, subject_provider=lambda: "owner")
    assert "Consult it whenever" in server.instructions
    async with Client(server) as client:
        search = (await client.call_tool("wiki_search", {"query": "aisle"})).structured_content
        assert search["results"][0]["snippet"].startswith("     3\t## Seats")
        ranged = (await client.call_tool("wiki_read", {"wiki": "handbook", "path": "wiki/travel.md",
                                                       "start_line": 5, "end_line": 5})).structured_content
        assert ranged["content"] == "     5\tPrefers an aisle seat on long flights.\n" and "truncated" not in ranged
        long = (await client.call_tool("wiki_read", {"wiki": "handbook", "path": "wiki/long.md"})).structured_content
        assert long["truncated"] and len(long["content"]) < READ_BUDGET + 8 * (long["end_line"] + 1)
        assert long["outline"][1] == {"line": 3, "level": 2, "heading": "Part 0"}
        follow = (await client.call_tool("wiki_read", {"wiki": "handbook", "path": "wiki/long.md",
                                                       "start_line": long["next_start_line"]})).structured_content
        assert follow["start_line"] == long["end_line"] + 1 and "outline" not in follow
        pages = (await client.call_tool("wiki_pages", {"wiki": "handbook"})).structured_content
        assert "pages" not in pages and {"path": "wiki/long.md", "title": "Long", "lines": 4042} in pages["files"]


def test_rest_api_serves_cross_wiki_search_and_line_ranges(settings, service):
    from starlette.testclient import TestClient
    from test_http_mcp import FixtureVerifier

    from wiki_hub.server import create_app

    with TestClient(create_app(settings, service, FixtureVerifier())) as client:
        headers = {"Authorization": "Bearer owner-token"}
        client.portal.call(handbook, service)
        found = client.get("/api/search", params={"q": "aisle"}, headers=headers).json()
        assert found["results"][0]["wiki"] == "handbook"
        page = client.get("/api/wikis/handbook/page", params={"path": "wiki/travel.md", "start_line": "5",
                                                             "end_line": "5"}, headers=headers).json()
        assert page["content"] == "Prefers an aisle seat on long flights.\n"
        bad = client.get("/api/wikis/handbook/page", params={"path": "wiki/travel.md", "start_line": "x"},
                         headers=headers)
        assert bad.status_code == 400 and "whole line number" in bad.json()["error"]


async def test_unicode_terms_match_the_index_tokenizer_and_exclusions_are_exact(service):
    await service.create("owner", "words", "Words")
    push(service, "words", {"wiki/street.md": "# Street\n\nLives on Hauptstraße in İstanbul.\n",
                            "wiki/pets.md": "# Pets\n\nOne dog and a category list of toys.\n"})
    assert [h["path"] for h in (await service.search("owner", "words", "Hauptstraße"))["results"]] == [
        "wiki/street.md"]
    assert (await service.search("owner", "words", "İstanbul"))["results"]
    assert [h["path"] for h in (await service.search("owner", "words", "dog -cat"))["results"]] == ["wiki/pets.md"]


async def test_undecodable_or_odd_git_entries_do_not_disable_listing_or_search(service):
    await handbook(service)
    writer = service.forgejo.directory / "handbook-writer"
    (writer / "wiki/latin1.md").write_bytes("# Caf\xe9\n\naisle\n".encode("latin-1"))
    service.git.run(writer, "add", "wiki/latin1.md")
    blob = service.git.run(writer, "rev-parse", "HEAD").decode().strip()
    # A gitlink (submodule entry) under wiki/ has no blob to read.
    service.git.run(writer, "update-index", "--add", "--cacheinfo", f"160000,{blob},wiki/module.md")
    service.git.run(writer, "commit", "-m", "Direct push with odd entries")
    service.git.run(writer, "push", "origin", "HEAD:main")
    paths = {f["path"] for f in (await service.pages("owner", "handbook"))["files"]}
    assert "wiki/travel.md" in paths and "wiki/latin1.md" not in paths
    assert [h["path"] for h in (await service.search("owner", None, "aisle"))["results"]] == ["wiki/travel.md"]
    SearchIndex(service.settings, "handbook").path.write_bytes(b"A synthetic damaged derived database")
    assert [h["path"] for h in (await service.search("owner", "handbook", "aisle"))["results"]] == [
        "wiki/travel.md"]


async def test_cross_wiki_search_drops_revoked_results_and_reports_busy_wikis(service, monkeypatch):
    await handbook(service)
    await handbook(service, "second")
    await service.share("owner", "handbook", "reader", "read")
    await service.share("owner", "second", "reader", "read")
    search_wiki = service._search_wiki

    async def revoke_after(subject, wiki, *args):
        result = await search_wiki(subject, wiki, *args)
        if wiki == "handbook":
            await service.share("owner", "handbook", "reader", "none")
        return result

    monkeypatch.setattr(service, "_search_wiki", revoke_after)
    result = await service.search("reader", None, "aisle")
    assert {h["wiki"] for h in result["results"]} == {"second"} and "handbook" not in result["revisions"]
    assert "unavailable" not in result
    monkeypatch.setattr(service, "_search_wiki", search_wiki)
    monkeypatch.setattr("wiki_hub.service.SEARCH_LOCK_WAIT", 0.05)
    async with service.lock("second"):
        busy = await service.search("owner", None, "aisle")
    assert busy["unavailable"] == ["second"] and {h["wiki"] for h in busy["results"]} == {"handbook"}


async def test_ranges_keep_the_artifact_limit_and_mcp_marks_an_overlong_line(service):
    await handbook(service)
    push(service, "handbook", {"wiki/capture.json": "[" + "1," * 1_000_001 + "1]\n",
                               "reference/blob.txt": "x" * (READ_BUDGET + 10) + "\nnext\n"}, "Large inputs")
    with pytest.raises(ContentError, match="authorized local copy"):
        await service.read_page("owner", "handbook", "wiki/capture.json", None, 1, 1)
    async with Client(create_mcp(service, subject_provider=lambda: "owner")) as client:
        read = (await client.call_tool("wiki_read", {"wiki": "handbook", "path": "reference/blob.txt"})
                ).structured_content
    assert read["line_truncated"] == 1 and read["next_start_line"] == 2 and read["truncated"]


async def test_ingest_refuses_a_symlinked_source_folder(service, tmp_path):
    import base64
    await service.create("owner", "linked", "Linked")
    writer = service.forgejo.directory / "linked-writer"
    service.git.run(service.forgejo.directory, "clone", str(service.forgejo.directory / "linked.git"), str(writer))
    service.git.run(writer, "config", "user.name", "Test Writer")
    service.git.run(writer, "config", "user.email", "writer@example.invalid")
    outside = tmp_path / "outside"
    outside.mkdir()
    (writer / "raw").symlink_to(outside)
    service.git.run(writer, "add", "raw")
    service.git.run(writer, "commit", "-m", "Link raw elsewhere")
    service.git.run(writer, "push", "origin", "HEAD:main")
    job = await service.ingest("owner", "linked", "note.txt", base64.b64encode(b"Synthetic").decode())
    import asyncio
    await asyncio.gather(*service.tasks)
    assert (await service.job("owner", job["id"]))["status"] == "failed"
    assert not any(outside.iterdir())


async def test_unreadable_git_paths_cannot_disable_search_or_pollute_file_maps(service):
    await handbook(service)
    unsupported = {"wiki/.hidden.md": "aisle", "wiki/colon:name.md": "aisle",
                   "wiki/back\\slash.md": "aisle", "reference/.private/note.txt": "aisle"}
    push(service, "handbook", unsupported)
    for damaged in (False, True):
        if damaged:
            SearchIndex(service.settings, "handbook").path.write_bytes(b"Synthetic damaged index")
        result = await service.search("owner", "handbook", "aisle")
        assert [hit["path"] for hit in result["results"]] == ["wiki/travel.md"]
        pages = await service.pages("owner", "handbook")
        assert not set(unsupported).intersection(pages["pages"])
        assert not set(unsupported).intersection(f["path"] for f in pages["files"])


async def test_wiki_overview_tracks_direct_git_push_without_an_intervening_read(service):
    await handbook(service)
    before = service.git.revision(service.git.repo("handbook"))
    # Listing alone must discover the accepted map; no pages/search call warms the checkout.
    description = {row["slug"]: row for row in await service.list_wikis("owner")}["handbook"]["description"]
    assert description.startswith("Synthetic travel preferences")
    push(service, "handbook", {"wiki/index.md": "# Handbook\n\nUpdated synthetic overview.\n"})
    description = {row["slug"]: row for row in await service.list_wikis("owner")}["handbook"]["description"]
    assert description == "Updated synthetic overview."
    assert service.git.revision(service.git.repo("handbook")) == before


async def test_busy_or_unavailable_overview_does_not_hide_the_wiki(service, monkeypatch):
    await handbook(service)
    monkeypatch.setattr("wiki_hub.service.OVERVIEW_BUDGET", 0.01)
    async with service.lock("handbook"):
        assert await service.list_wikis("owner") == [
            {**{k: v for k, v in service.state.wiki("handbook").items()
                if k in ("slug", "short_name", "name_version", "status", "created")},
             "title": "Handbook", "label": "Handbook", "owner": None, "shared_count": 0}]

    def unavailable(*args, **kwargs):
        raise GitError("Synthetic unavailable backend")

    monkeypatch.setattr(service.git, "run", unavailable)
    assert "description" not in (await service.list_wikis("owner"))[0]


async def test_stalled_overview_fetch_is_bounded_and_healthy_wikis_remain_discoverable(service, monkeypatch):
    await service.create("owner", "a-stalled", "Stalled")
    await service.create("owner", "z-healthy", "Healthy")
    calls = []

    def bounded_backend(repo, *args, **kwargs):
        calls.append((repo.name, args[0]))
        assert 0 < kwargs.get("timeout", 120) <= 2
        if repo.name == "a-stalled":
            raise GitError("Synthetic fetch deadline expired")
        return b"# Healthy\n\nSynthetic healthy overview.\n" if args[0] == "show" else b""

    monkeypatch.setattr(service.git, "run", bounded_backend)
    listed = {wiki["slug"]: wiki for wiki in await service.list_wikis("owner")}
    assert set(listed) == {"a-stalled", "z-healthy"}
    assert "description" not in listed["a-stalled"]
    assert listed["z-healthy"]["description"] == "Synthetic healthy overview."
    assert ("a-stalled", "fetch") in calls and ("z-healthy", "show") in calls


async def test_overview_refreshes_share_a_discovery_budget(service, monkeypatch):
    for slug in ("one", "two", "three", "four"):
        await service.create("owner", slug, slug.title())
    now, calls = [0.0], []
    monkeypatch.setattr("wiki_hub.service.time", SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr("wiki_hub.service.DISCOVERY_BUDGET", 2.0)
    monkeypatch.setattr("wiki_hub.service.OVERVIEW_BUDGET", 1.0)
    monkeypatch.setattr("wiki_hub.service.OVERVIEW_CONCURRENCY", 1)

    def consume_budget(slug, deadline):
        calls.append(slug)
        assert 0 < deadline - now[0] <= 1
        now[0] = deadline
        return "Synthetic bounded overview."

    monkeypatch.setattr(service, "describe", consume_budget)
    listed = await service.list_wikis("owner")
    assert len(listed) == 4 and len(calls) == 2
    assert sum("description" in wiki for wiki in listed) == 2


async def test_list_wikis_without_descriptions_skips_git_and_preserves_access_control(service, monkeypatch):
    await handbook(service)
    await service.create("owner", "private-wiki", "Private")
    await service.share("owner", "handbook", "reader", "read")

    def forbid_git(*args, **kwargs):
        raise AssertionError(f"git must not run for grant-only listing: {args}")

    monkeypatch.setattr(service.git, "run", forbid_git)
    owner_wikis = await service.list_wikis("owner", include_descriptions=False)
    assert [row["slug"] for row in owner_wikis] == ["handbook", "private-wiki"]
    assert all("description" not in row for row in owner_wikis)

    reader_wikis = await service.list_wikis("reader", include_descriptions=False)
    assert [row["slug"] for row in reader_wikis] == ["handbook"]

    await service.share("owner", "handbook", "reader", "none")
    assert await service.list_wikis("reader", include_descriptions=False) == []

    access = await service.effective_access("owner")
    assert [row["slug"] for row in access["wikis"]] == ["handbook", "private-wiki"]


async def test_mcp_wiki_list_accepts_include_descriptions_false(service, monkeypatch):
    from fastmcp import Client

    from wiki_hub.mcp import create_mcp

    await handbook(service)

    def forbid_git(*args, **kwargs):
        raise AssertionError(f"git must not run for grant-only MCP listing: {args}")

    monkeypatch.setattr(service.git, "run", forbid_git)
    app = create_mcp(service, subject_provider=lambda: "owner")
    async with Client(app) as client:
        rows = (await client.call_tool("wiki_list", {"include_descriptions": False})).data
    assert len(rows) == 1 and rows[0]["slug"] == "handbook"
    assert "description" not in rows[0]


async def test_cross_wiki_search_does_not_report_revoked_unavailable_wikis(service, monkeypatch):
    await handbook(service)
    await service.share("owner", "handbook", "reader", "read")

    async def revoked_failure(*args):
        await service.share("owner", "handbook", "reader", "none")
        raise GitError("Synthetic failed search")

    monkeypatch.setattr(service, "_search_wiki", revoked_failure)
    result = await service.search("reader", None, "aisle")
    assert result == {"revisions": {}, "match": "all", "results": [], "search_modes": {}}


async def test_overlapping_searches_bound_fetches_and_account_for_every_wiki(service, monkeypatch):
    slugs = {f"wiki-{number}" for number in range(8)}
    for slug in sorted(slugs):
        await service.create("owner", slug, slug)
    sync = service.git.sync
    guard, release = threading.Lock(), threading.Event()
    saturated, overflow = threading.Event(), threading.Event()
    active = peak = 0

    def blocked(row):
        nonlocal active, peak
        with guard:
            active += 1
            peak = max(peak, active)
            if active == 3:
                saturated.set()
            if active > 3:
                overflow.set()
        try:
            if not release.wait(10):
                raise GitError("Synthetic fetch timeout")
            if row["slug"] == "wiki-7":
                raise GitError("Synthetic unavailable wiki")
            return sync(row)
        finally:
            with guard:
                active -= 1

    monkeypatch.setattr(service.git, "sync", blocked)
    searches = [asyncio.create_task(service.search("owner", None, "synthetic")) for _ in range(2)]
    try:
        assert await asyncio.to_thread(saturated.wait, 5)
        assert not await asyncio.to_thread(overflow.wait, 0.2)
    finally:
        release.set()
        results = await asyncio.gather(*searches)
    assert peak == 3
    for result in results:
        assert set(result["revisions"]) == slugs - {"wiki-7"}
        assert result["unavailable"] == ["wiki-7"]


@pytest.mark.parametrize("stage", ["search", "fallback"])
async def test_overlapping_searches_bound_memory_work_after_fetch(service, monkeypatch, stage):
    slugs = {f"wiki-{number}" for number in range(8)}
    for slug in sorted(slugs):
        await service.create("owner", slug, slug)
    original = getattr(SearchIndex, stage)
    guard, release = threading.Lock(), threading.Event()
    saturated, overflow = threading.Event(), threading.Event()
    active = peak = 0

    def blocked(*args, **kwargs):
        nonlocal active, peak
        with guard:
            active += 1
            peak = max(peak, active)
            if active == 3:
                saturated.set()
            if active > 3:
                overflow.set()
        try:
            if not release.wait(10):
                raise GitError("Synthetic search timeout")
            return original(*args, **kwargs)
        finally:
            with guard:
                active -= 1

    if stage == "fallback":
        def unavailable(*args):
            raise OSError("Synthetic unavailable derived index")
        monkeypatch.setattr(SearchIndex, "connect", unavailable)
    monkeypatch.setattr(SearchIndex, stage, blocked)
    searches = [asyncio.create_task(service.search("owner", None, "synthetic")) for _ in range(2)]
    try:
        assert await asyncio.to_thread(saturated.wait, 5)
        assert not await asyncio.to_thread(overflow.wait, 0.3)
    finally:
        release.set()
        results = await asyncio.gather(*searches)
    assert peak == 3
    assert all(set(result["revisions"]) == slugs and not result.get("unavailable") for result in results)


async def test_fallback_scan_matches_filenames_and_honours_exclusions_in_them(service):
    await service.create("owner", "names", "Names")
    push(service, "names", {"wiki/passport.md": "# Identity\n\nExpires in 2031.\n",
                            "wiki/notes.md": "# Notes\n\nPassport mentioned here.\n"})
    index = SearchIndex(service.settings, "names")
    for query in ("passport 2031", "passport", "2031 -passport"):
        indexed = await service.search("owner", "names", query)
        index.path.write_bytes(b"Synthetic damaged index")
        fallback = await service.search("owner", "names", query)
        assert fallback["match"] == indexed["match"]
        assert {h["path"] for h in fallback["results"]} == {h["path"] for h in indexed["results"]}


@pytest.mark.parametrize("damaged", [False, True])
async def test_short_search_terms_do_not_select_longer_word_prefixes(service, damaged):
    await service.create("owner", "notes", "Notes")
    exact = "# Articles\n\n" + "Unrelated context.\n" * 12 + "The art is on display.\n"
    revision = push(service, "notes", {
        "wiki/exact.md": exact,
        "wiki/prefix.md": "# Articles\n\nArtificial lighting is available.\n",
    })
    expected_line = exact.splitlines().index("The art is on display.") + 1
    index = SearchIndex(service.settings, "notes")
    if damaged:
        index.path.parent.mkdir(parents=True, exist_ok=True)
        index.path.write_bytes(b"Synthetic damaged search cache")
    result = await service.search("owner", "notes", "art")
    assert result["revision"] == revision
    assert [hit["path"] for hit in result["results"]] == ["wiki/exact.md"]
    hit = result["results"][0]
    assert hit["match_line"] == expected_line
    assert "The art is on display." in hit["snippet"]


@pytest.mark.parametrize("identifier,unrelated", [("record000123", "record000999"), ("12345678", "12345999")])
async def test_corrupt_index_fallback_preserves_identifier_prefix_matches(service, identifier, unrelated):
    await service.create("owner", "identifiers", "Identifiers")
    push(service, "identifiers", {"wiki/exact.md": f"# Exact\n\nRecorded {identifier}.\n",
                                  "wiki/longer.md": f"# Longer\n\nRecorded {identifier}suffix.\n",
                                  "wiki/unrelated.md": f"# Other\n\nRecorded {unrelated}.\n"})
    expected = {"wiki/exact.md", "wiki/longer.md"}
    indexed = await service.search("owner", "identifiers", identifier)
    assert {hit["path"] for hit in indexed["results"]} == expected
    SearchIndex(service.settings, "identifiers").path.write_bytes(b"Synthetic corrupt index")
    fallback = await service.search("owner", "identifiers", identifier)
    assert fallback["revision"] == indexed["revision"]
    assert {hit["path"] for hit in fallback["results"]} == expected


def test_identifier_passage_points_to_the_matching_record():
    text = "# Records\n\nrecord000999 is unrelated.\n\nrecord000123 is the requested record.\n"
    assert Query("record000123").scan_line(text) == 5


async def test_fetch_queue_does_not_consume_another_searchs_wiki_lock_budget(service, monkeypatch):
    slugs = {f"wiki-{number}" for number in range(8)}
    for slug in sorted(slugs):
        await service.create("owner", slug, slug)
    # One fetch fits the lock budget; three queued waves of fetches do not.
    monkeypatch.setattr("wiki_hub.service.SEARCH_LOCK_WAIT", 0.8)
    repos = {slug: service.git.repo(slug) for slug in slugs}
    revisions = {repo: service.git.revision(repo) for repo in repos.values()}
    monkeypatch.setattr(service.git, "revision", revisions.__getitem__)

    def slow(row):
        time.sleep(0.4)
        return repos[row["slug"]]

    monkeypatch.setattr(service.git, "sync", slow)
    results = await asyncio.gather(*(service.search("owner", None, "-absent") for _ in range(2)))
    assert all(set(result["revisions"]) == slugs and not result.get("unavailable") for result in results)

async def test_busy_wiki_lock_does_not_hold_fetch_capacity_from_other_searches(service, monkeypatch):
    for slug in ("busy", "healthy"):
        await service.create("owner", slug, slug)
    monkeypatch.setattr("wiki_hub.service.SEARCH_LOCK_WAIT", 0.5)
    entered, release, history = threading.Event(), threading.Event(), service.git.history

    def slow(row):
        if row["slug"] == "busy":
            entered.set()
            release.wait(10)
        return history(row)

    monkeypatch.setattr(service.git, "history", slow)
    holder = asyncio.create_task(service.history("owner", "busy"))
    assert await asyncio.to_thread(entered.wait, 5)
    waiting = [asyncio.create_task(service.search("owner", "busy", "synthetic")) for _ in range(3)]
    try:
        await asyncio.sleep(0.1)
        scoped = await asyncio.wait_for(service.search("owner", "healthy", "synthetic"), 2)
        unscoped = await asyncio.wait_for(service.search("owner", None, "synthetic"), 2)
    finally:
        release.set()
        await asyncio.gather(holder, *waiting)
    assert scoped["wiki"] == "healthy"
    assert set(unscoped["revisions"]) == {"healthy"} and unscoped["unavailable"] == ["busy"]


async def test_list_wikis_uses_bounded_sqlite_connections(service, monkeypatch):
    for index in range(10):
        slug = f"wiki-{index:02d}"
        await service.create("owner", slug, f"Wiki {index:02d}")
        await service.share("owner", slug, "reader", "read")
    connects = 0
    original_connect = service.state.connect

    def counted_connect():
        nonlocal connects
        connects += 1
        return original_connect()

    monkeypatch.setattr(service.state, "connect", counted_connect)
    listed = await service.list_wikis("owner", include_descriptions=False)
    assert len(listed) == 10
    assert all(row["shared_count"] == 1 for row in listed)
    assert connects <= 15, f"expected bounded SQLite connections for 10 wikis, got {connects}"


async def test_overview_uses_cached_description_when_forgejo_tip_sha_is_unchanged(service, monkeypatch):
    await handbook(service)
    tip_calls = []
    git_fetches = []
    original_run = service.git.run

    def branch_tip(owner, slug, branch="main", *, timeout=None):
        tip_calls.append((owner, slug, branch))
        remote = service.forgejo.directory / f"{slug}.git"
        return subprocess.run(
            ["git", "rev-parse", f"refs/heads/{branch}"],
            cwd=remote,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()

    def counted_run(repo, *args, **kwargs):
        if args and args[0] == "fetch":
            git_fetches.append(repo.name)
        return original_run(repo, *args, **kwargs)

    monkeypatch.setattr(service.forgejo, "branch_tip", branch_tip, raising=False)
    monkeypatch.setattr(service.git, "run", counted_run)

    first = {row["slug"]: row for row in await service.list_wikis("owner")}["handbook"]["description"]
    assert first.startswith("Synthetic travel preferences")
    assert len(git_fetches) == 1

    git_fetches.clear()
    second = {row["slug"]: row for row in await service.list_wikis("owner")}["handbook"]["description"]
    assert second == first
    assert git_fetches == []
    assert len(tip_calls) >= 2

    push(service, "handbook", {"wiki/index.md": "# Handbook\n\nFreshly pushed overview.\n"})
    third = {row["slug"]: row for row in await service.list_wikis("owner")}["handbook"]["description"]
    assert third == "Freshly pushed overview."
    assert git_fetches == ["handbook"]


async def test_overview_refreshes_run_concurrently_within_bound(service, monkeypatch):
    for slug in ("alpha", "beta", "gamma", "delta"):
        await service.create("owner", slug, slug.title())
    monkeypatch.setattr("wiki_hub.service.OVERVIEW_CONCURRENCY", 2)
    barrier = threading.Barrier(2, timeout=2.0)
    active = 0
    peak = 0
    guard = threading.Lock()

    def parallel_describe(slug, deadline):
        nonlocal active, peak
        with guard:
            active += 1
            peak = max(peak, active)
        try:
            barrier.wait()
            return f"Overview for {slug}"
        finally:
            with guard:
                active -= 1

    monkeypatch.setattr(service, "describe", parallel_describe)
    listed = {row["slug"]: row for row in await service.list_wikis("owner")}
    assert peak == 2
    assert {slug: row["description"] for slug, row in listed.items()} == {
        slug: f"Overview for {slug}" for slug in ("alpha", "beta", "gamma", "delta")
    }


def test_forgejo_branch_tip_uses_branch_endpoint_and_handles_missing_or_error(settings):
    seen = []

    def handler(request):
        seen.append((request.method, request.url.path))
        if request.url.path == "/api/v1/repos/storage/handbook/branches/main":
            return httpx.Response(200, json={"name": "main", "commit": {"id": "a" * 40}})
        if request.url.path == "/api/v1/repos/storage/empty/branches/main":
            return httpx.Response(404, json={"message": "Branch does not exist"})
        return httpx.Response(503, text="unavailable")

    client = httpx.Client(base_url=settings.forgejo_url + "/api/v1", transport=httpx.MockTransport(handler))
    forgejo = Forgejo(settings, client=client)
    assert forgejo.branch_tip("storage", "handbook", "main", timeout=1.5) == "a" * 40
    assert forgejo.branch_tip("storage", "empty", "main", timeout=1.5) is None
    with pytest.raises(ForgejoError):
        forgejo.branch_tip("storage", "broken", "main", timeout=1.5)
    assert seen == [
        ("GET", "/api/v1/repos/storage/handbook/branches/main"),
        ("GET", "/api/v1/repos/storage/empty/branches/main"),
        ("GET", "/api/v1/repos/storage/broken/branches/main"),
    ]
