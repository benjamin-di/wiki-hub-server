import asyncio
import base64
import sqlite3
import tracemalloc

import pytest
from test_gitstore import remote_edit

from wiki_hub.gitstore import GitError
from wiki_hub.search import SearchIndex
from wiki_hub.service import Denied


def test_search_memory_does_not_grow_with_all_matching_bodies():
    from wiki_hub.search import DOCUMENTS, Query

    text = "# Source\nneedle\n" + "Quiet synthetic source. " * 5000
    with sqlite3.connect(":memory:") as db:
        db.execute(DOCUMENTS)
        SearchIndex.populate(db, ((f"reference/source-{n:02}.txt", text) for n in range(30)))
        tracemalloc.start()
        try:
            results = SearchIndex.select(db, "a" * 40, Query("needle"), 30)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
    assert len(results) == 30
    assert all(hit["match_line"] == 2 and "needle" in hit["snippet"] for hit in results)
    assert peak < 8 * len(text), f"Search retained {peak} bytes for {len(text)}-character documents"


async def populated(service):
    await service.create("owner", "starter", "Starter")
    job = await service.ingest("owner", "starter", "source.txt", base64.b64encode(b"Opens 09:30").decode())
    await asyncio.gather(*service.tasks)
    return await service.job("owner", job["id"])


async def test_index_reuses_revision_and_tracks_direct_git_push_and_rollback(service, monkeypatch):
    job = await populated(service)
    texts = service.git.texts
    builds = []

    def counted(*args):
        builds.append(args[2])
        return texts(*args)

    monkeypatch.setattr(service.git, "texts", counted)
    first = await service.search("owner", "starter", "workshop")
    assert first["results"] and first["revision"] == job["revision"]
    assert (await service.search("owner", "starter", "workshop")) == first
    assert builds == [job["revision"]]
    remote = service.forgejo.directory / "starter.git"
    revision = remote_edit(service.git, remote, "wiki/workshop.md", "# Workshop\n\nNow opens 10:00.\n")
    changed = await service.search("owner", "starter", "10:00")
    assert changed["results"] and changed["revision"] == revision
    assert all(hit["revision"] == revision for hit in changed["results"])
    rollback = await service.rollback("owner", "starter", job["revision"])
    restored = await service.search("owner", "starter", "09:30")
    assert restored["results"] and restored["revision"] == rollback["revision"]
    assert builds == [job["revision"], revision, rollback["revision"]]


async def test_corrupt_index_falls_back_without_mislabelling_revision_and_rebuilds(service):
    job = await populated(service)
    assert (await service.search("owner", "starter", "09:30"))["results"]
    index = SearchIndex(service.settings, "starter")
    index.path.write_bytes(b"A synthetic damaged derived database")
    fallback = await service.search("owner", "starter", "09:30")
    assert fallback["results"] and fallback["revision"] == job["revision"]
    assert not index.path.exists()
    rebuilt = await service.search("owner", "starter", "09:30")
    assert rebuilt["results"] and rebuilt["revision"] == job["revision"]
    with sqlite3.connect(index.path) as db:
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert db.execute("SELECT revision FROM indexed_revision").fetchone()[0] == job["revision"]


async def test_rebuild_failure_cannot_undo_accepted_job_or_git_data(service, monkeypatch):
    job = await populated(service)

    def unavailable(*args):
        raise GitError("Synthetic batch read failure")

    monkeypatch.setattr(service.git, "texts", unavailable)
    result = await service.search("owner", "starter", "09:30")
    assert result["results"] and result["revision"] == job["revision"]
    assert (await service.job("owner", job["id"]))["status"] == "completed"
    assert (await service.history("owner", "starter"))[0]["revision"] == job["revision"]


async def test_warm_index_never_bypasses_current_permissions_or_wiki_isolation(service):
    await populated(service)
    await service.share("owner", "starter", "reader", "read")
    assert (await service.search("reader", "starter", "09:30"))["results"]
    await service.share("owner", "starter", "reader", "none")
    with pytest.raises(Denied):
        await service.search("reader", "starter", "09:30")
    await service.create("owner", "other", "Other")
    assert not SearchIndex(service.settings, "other").path.exists()
    with pytest.raises(Denied):
        await service.search("reader", "other", "09:30")
    assert not SearchIndex(service.settings, "other").path.exists()


async def test_batch_index_preserves_utf8_and_unusual_git_filenames(service):
    await service.create("owner", "starter", "Starter")
    repo = service.git.repo("starter")
    paths = ["wiki/space name.md", "reference/new\nline.txt", "wiki/café.md"]
    for name in paths:
        (repo / name).write_text("A café opens at 09:30.\n", encoding="utf-8")
    service.git.run(repo, "add", "--", *paths)
    service.git.run(repo, "commit", "-m", "Preserve synthetic unusual names")
    service.git.run(repo, "push", "origin", "HEAD:main")
    result = await service.search("owner", "starter", "café")
    assert {hit["path"] for hit in result["results"]} == set(paths)
    assert all("café opens" in hit["snippet"] for hit in result["results"])
    assert SearchIndex(service.settings, "starter").path.exists()


def test_wiki_pages_outrank_reference_files_and_index_frontmatter():
    from wiki_hub.search import DOCUMENTS, Query, frontmatter, outline, title

    entity = (
        "---\n"
        "# YAML comment should not become a heading\n"
        'title: "Dr. Clara Vance"\n'
        "aliases: [Dr. Vance, Clara Vance]\n"
        "tags:\n"
        "  - dentist\n"
        "  - orthodontics\n"
        "---\n"
        "\n"
        "# Dr. Clara Vance\n"
        "\n"
        "Synthetic dental specialist in Harbor District.\n"
    )
    mention = (
        "---\n"
        "title: Clinic Notes\n"
        "---\n"
        "\n"
        "Visited Dr. Vance for an annual checkup.\n"
    )
    dump = '{"creditor": {"name": "Vance Dental"}, "note": "Vance Vance Vance"}\n'

    meta, body_start = frontmatter(entity)
    assert meta == {"title": "Dr. Clara Vance", "aliases": ["Dr. Vance", "Clara Vance"],
                    "tags": ["dentist", "orthodontics"]}
    assert body_start == 9
    assert title("wiki/entities/dr-clara-vance.md", entity) == "Dr. Clara Vance"
    assert outline(entity) == [{"line": 10, "level": 1, "heading": "Dr. Clara Vance"}]

    with sqlite3.connect(":memory:") as db:
        db.execute(DOCUMENTS)
        SearchIndex.populate(db, [
            ("reference/backfill-0001.txt", dump),
            ("wiki/notes.md", mention),
            ("wiki/entities/dr-clara-vance.md", entity),
        ])
        hits = SearchIndex.select(db, "a" * 40, Query("vance"), 10)
        assert [h["path"] for h in hits] == [
            "wiki/entities/dr-clara-vance.md",
            "wiki/notes.md",
            "reference/backfill-0001.txt",
        ]
        top = hits[0]
        assert top["title"] == "Dr. Clara Vance"
        assert top["match_line"] == 10
        assert not top["snippet"].lstrip().startswith("---")
        assert "Synthetic dental specialist" in top["snippet"]

        # Frontmatter-only tag match still returns the opening prose instead of YAML metadata.
        tag_hits = SearchIndex.select(db, "a" * 40, Query("orthodontics"), 10)
        assert [h["path"] for h in tag_hits] == ["wiki/entities/dr-clara-vance.md"]
        assert tag_hits[0]["match_line"] == 10
        assert not tag_hits[0]["snippet"].lstrip().startswith("---")
        assert "Synthetic dental specialist" in tag_hits[0]["snippet"]


async def test_cross_wiki_search_ranks_curated_wiki_pages_ahead_of_reference_dumps(service):
    await service.create("owner", "health", "Health")
    await service.create("owner", "ledger", "Ledger")
    for slug, files in [
        ("health", {
            "wiki/entities/dr-clara-vance.md": (
                "---\n"
                "title: Dr. Clara Vance\n"
                "aliases: [Dr. Vance]\n"
                "---\n\n"
                "# Dr. Clara Vance\n\n"
                "Primary dental provider.\n"
            ),
            "wiki/visit-1.md": "# Visit 1\n\nSaw Vance for cleaning.\n",
            "wiki/visit-2.md": "# Visit 2\n\nSaw Vance for checkup.\n",
        }),
        ("ledger", {
            "reference/backfill-aaaa.txt": '{"creditor": "Vance Dental"}\n',
            "wiki/index.md": "# Ledger\n\nSynthetic financial ledger.\n",
            **{f"reference/other-{n}.txt": f"Unrelated receipt {n}\n" for n in range(10)},
        }),
    ]:
        repo = service.git.repo(slug)
        for rel, body in files.items():
            target = repo / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(body, encoding="utf-8")
        service.git.run(repo, "add", *files.keys())
        service.git.run(repo, "commit", "-m", "Add synthetic search ranking fixture")
        service.git.run(repo, "push", "origin", "HEAD:main")

    result = await service.search("owner", None, "vance")
    paths = [(h["wiki"], h["path"]) for h in result["results"]]
    assert paths[:3] == [
        ("health", "wiki/entities/dr-clara-vance.md"),
        ("health", "wiki/visit-1.md"),
        ("health", "wiki/visit-2.md"),
    ]
    assert paths[-1] == ("ledger", "reference/backfill-aaaa.txt")
    assert result["results"][0]["title"] == "Dr. Clara Vance"
    assert not result["results"][0]["snippet"].lstrip().startswith("---")


def test_frontmatter_unicode_line_separators_keep_body_start_aligned():
    from wiki_hub.search import DOCUMENTS, Query, frontmatter, outline, title

    doc = (
        "---\n"
        'title: "Dr.\u2028Clara\u2029Vance"\n'
        "---\n"
        "# Heading\n"
        "\n"
        "Body text mentioning Vance.\n"
    )
    meta, body_start = frontmatter(doc)
    assert meta == {"title": "Dr.\u2028Clara\u2029Vance"}
    assert body_start == 4
    assert outline(doc) == [{"line": 4, "level": 1, "heading": "Heading"}]

    untitled = '---\ntags: ["a\u2028b\u2029c"]\n---\nActual body first line\n'
    assert title("wiki/page.md", untitled) == "Actual body first line"

    with sqlite3.connect(":memory:") as db:
        db.execute(DOCUMENTS)
        SearchIndex.populate(db, [("wiki/page.md", doc)])
        hits = SearchIndex.select(db, "a" * 40, Query("heading"), 10)
        assert len(hits) == 1
        assert hits[0]["match_line"] == 4


def test_frontmatter_parses_unindented_yaml_block_lists():
    from wiki_hub.search import frontmatter

    doc = (
        "---\n"
        "title: Router Notes\n"
        "tags:\n"
        "- router\n"
        "- wan\n"
        "aliases:\n"
        "- Gateway X1\n"
        "---\n"
        "# Body\n"
    )
    meta, body_start = frontmatter(doc)
    assert meta == {"title": "Router Notes", "tags": ["router", "wan"], "aliases": ["Gateway X1"]}
    assert body_start == 9
