"""Index work must not make another reader report a healthy wiki unavailable."""

import asyncio
import threading

import pytest
from test_retrieval import handbook, push

from wiki_hub.search import SearchIndex


@pytest.mark.parametrize("first_operation", ["search", "pages"])
async def test_global_search_waits_for_a_cold_index_without_omitting_the_wiki(
    service, monkeypatch, first_operation,
):
    revision = await handbook(service)
    other_revision = await handbook(service, "other")
    monkeypatch.setattr("wiki_hub.service.SEARCH_LOCK_WAIT", 0.05)
    entered, release = threading.Event(), threading.Event()
    populate = SearchIndex.populate
    builds = 0

    def blocked(db, documents):
        nonlocal builds
        if db.execute("PRAGMA database_list").fetchone()[2].endswith("/handbook.db"):
            builds += 1
            entered.set()
            assert release.wait(10), "The test did not release its index builder"
        return populate(db, documents)

    monkeypatch.setattr(SearchIndex, "populate", staticmethod(blocked))
    first = asyncio.create_task(service.pages("owner", "handbook") if first_operation == "pages"
                                else service.search("owner", "handbook", "aisle"))
    second = None
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        second = asyncio.create_task(service.search("owner", None, "aisle"))
        # Keep real indexing paused beyond the repository lock budget. A queued
        # reader must wait for that work, rather than turn it into unavailability.
        await asyncio.wait({second}, timeout=0.2)
    finally:
        release.set()
        await first
        if second is not None:
            result = await second
    assert result["revisions"] == {"handbook": revision, "other": other_revision}
    assert not result.get("unavailable")
    assert {hit["wiki"] for hit in result["results"]} == {"handbook", "other"}
    assert builds == 1


async def test_indexing_keeps_its_accepted_revision_while_the_checkout_advances(service, monkeypatch):
    revision = await handbook(service)
    entered, release = threading.Event(), threading.Event()
    populate = SearchIndex.populate

    def blocked(db, documents):
        entered.set()
        assert release.wait(10)
        return populate(db, documents)

    monkeypatch.setattr(SearchIndex, "populate", staticmethod(blocked))
    request = asyncio.create_task(service.search("owner", "handbook", "aisle"))
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        updated = push(service, "handbook", {"wiki/travel.md": "# Travel\n\nPrefers a window seat.\n"})
        history = await asyncio.wait_for(service.history("owner", "handbook"), 2)
        assert history[0]["revision"] == updated
    finally:
        release.set()
        result = await request
    assert result["revision"] == revision
    assert result["results"][0]["path"] == "wiki/travel.md"
    assert "aisle" in result["results"][0]["snippet"]
    current = await service.search("owner", "handbook", "window")
    assert current["revision"] == updated and current["results"]


async def test_revocation_during_index_work_prevents_returning_its_content(service, monkeypatch):
    await handbook(service)
    await service.share("owner", "handbook", "reader", "read")
    entered, release = threading.Event(), threading.Event()
    populate = SearchIndex.populate

    def blocked(db, documents):
        entered.set()
        assert release.wait(10)
        return populate(db, documents)

    monkeypatch.setattr(SearchIndex, "populate", staticmethod(blocked))
    request = asyncio.create_task(service.search("reader", None, "aisle"))
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        await asyncio.wait_for(service.share("owner", "handbook", "reader", "none"), 2)
    finally:
        release.set()
        result = await request
    assert result == {"revisions": {}, "match": "all", "results": [], "search_modes": {}}


async def test_cancelling_an_index_waiter_keeps_the_running_reader_and_capacity_intact(service, monkeypatch):
    await handbook(service)
    entered, release, snapshot = threading.Event(), threading.Event(), threading.Event()
    populate, revision = SearchIndex.populate, service.git.revision

    def blocked(db, documents):
        entered.set()
        assert release.wait(10)
        return populate(db, documents)

    def observed(repo):
        value = revision(repo)
        if entered.is_set():
            snapshot.set()
        return value

    monkeypatch.setattr(SearchIndex, "populate", staticmethod(blocked))
    monkeypatch.setattr(service.git, "revision", observed)
    first = asyncio.create_task(service.search("owner", "handbook", "aisle"))
    second = None
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        second = asyncio.create_task(service.search("owner", "handbook", "aisle"))
        assert await asyncio.to_thread(snapshot.wait, 5)
        second.cancel()
        with pytest.raises(asyncio.CancelledError):
            await second
        assert service.index_lock("handbook").locked() and not first.done()
        assert service.search_slots.free == 2
    finally:
        release.set()
        await asyncio.gather(first, *([second] if second else []), return_exceptions=True)
    assert service.search_slots.free == 3
    assert (await service.search("owner", "handbook", "aisle"))["results"]


async def test_waiting_on_one_index_does_not_starve_other_wikis(service, monkeypatch):
    await handbook(service)
    await handbook(service, "other")
    entered, release, queued = threading.Event(), threading.Event(), threading.Event()
    populate, revision = SearchIndex.populate, service.git.revision
    snapshots = 0

    def blocked(db, documents):
        if db.execute("PRAGMA database_list").fetchone()[2].endswith("/handbook.db"):
            entered.set()
            assert release.wait(10)
        return populate(db, documents)

    def observed(repo):
        nonlocal snapshots
        value = revision(repo)
        if repo.name == "handbook" and entered.is_set():
            snapshots += 1
            if snapshots == 2:
                queued.set()
        return value

    monkeypatch.setattr(SearchIndex, "populate", staticmethod(blocked))
    monkeypatch.setattr(service.git, "revision", observed)
    readers = [asyncio.create_task(service.search("owner", "handbook", "aisle"))]
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        readers.extend(asyncio.create_task(service.search("owner", "handbook", "aisle")) for _ in range(2))
        assert await asyncio.to_thread(queued.wait, 5)
        result = await asyncio.wait_for(service.search("owner", "other", "aisle"), 2)
        assert result["results"] and not release.is_set()
    finally:
        release.set()
        await asyncio.gather(*readers)


async def test_purge_drains_a_cancelled_index_worker_before_deleting_accepted_storage(service, monkeypatch):
    await handbook(service)
    entered, release, deleted = threading.Event(), threading.Event(), threading.Event()
    populate = SearchIndex.populate

    def blocked(db, documents):
        entered.set()
        assert release.wait(10)
        return populate(db, documents)

    monkeypatch.setattr(SearchIndex, "populate", staticmethod(blocked))
    monkeypatch.setattr(service.forgejo, "delete_repository", lambda *_: deleted.set(), raising=False)
    reader = asyncio.create_task(service.search("owner", "handbook", "aisle"))
    purge = None
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        await asyncio.wait_for(service.trash("owner", "handbook"), 2)
        purge = asyncio.create_task(service.purge("owner", "handbook", "handbook"))
        reader.cancel()
        await asyncio.sleep(0)
        reader.cancel()
        await asyncio.wait({purge}, timeout=0.1)
        assert not purge.done() and not deleted.is_set()
        assert service.git.repo("handbook").is_dir()
    finally:
        release.set()
        await asyncio.gather(reader, *([purge] if purge else []), return_exceptions=True)
    assert reader.cancelled()
    assert purge.result()["status"] == "purged" and deleted.is_set()
    assert not service.git.repo("handbook").exists()
    assert not SearchIndex(service.settings, "handbook").path.exists()
    assert service.search_slots.free == 3


async def test_page_listings_and_searches_share_the_same_memory_capacity(service, monkeypatch):
    for number in range(4):
        await handbook(service, f"book-{number}")
    guard, release, saturated, overflow = threading.Lock(), threading.Event(), threading.Event(), threading.Event()
    connect = SearchIndex.connect
    active = peak = 0

    def blocked(*args):
        nonlocal active, peak
        with guard:
            active += 1
            peak = max(peak, active)
            if active == 3:
                saturated.set()
            if active > 3:
                overflow.set()
        try:
            assert release.wait(10)
            return connect(*args)
        finally:
            with guard:
                active -= 1

    monkeypatch.setattr(SearchIndex, "connect", blocked)
    requests = [asyncio.create_task(service.pages("owner", f"book-{number}")) for number in range(4)]
    requests.append(asyncio.create_task(service.search("owner", None, "aisle")))
    try:
        assert await asyncio.to_thread(saturated.wait, 5)
        assert not await asyncio.to_thread(overflow.wait, 0.2)
    finally:
        release.set()
        results = await asyncio.gather(*requests)
    assert peak == 3 and all(result["files"] for result in results[:4])
    assert set(results[-1]["revisions"]) == {f"book-{number}" for number in range(4)}
    assert not results[-1].get("unavailable")


@pytest.mark.parametrize("loss", ["revoke", "archive", "failure"])
async def test_a_wiki_lost_during_a_search_leaves_no_trace_in_the_ranking(service, monkeypatch, loss):
    """The large wiki makes "orchid" common everywhere, which changes which small page is best."""
    for slug, files in (("small", {**{f"wiki/orchid-{n}.md": "# Plant\n\norchid\n" for n in range(11)},
                                   **{f"wiki/daisy-{n}.md": "# Plant\n\ndaisy\n" for n in range(14)}}),
                        ("large", {"wiki/orchids.md": "".join(f"## Bed {n}\n\norchid\n\n" for n in range(200))})):
        await service.create("owner", slug, slug.title())
        push(service, slug, files)
        await service.share("owner", slug, "reader", "read")

    async def first():
        result = await service.search("reader", None, "orchid daisy", 1)
        return [hit["path"][:10] for hit in result["results"]], set(result["revisions"])

    assert await first() == (["wiki/daisy"], {"small", "large"})
    search_wiki, calls = service._search_wiki, []

    async def lost(subject, wiki, *args):
        calls.append(wiki)
        if wiki == "large":
            if loss == "revoke":
                await service.share("owner", "large", "reader", "none")
            elif loss == "archive":
                await service.archive("owner", "large", True)
            else:
                raise TimeoutError
        return await search_wiki(subject, wiki, *args)

    monkeypatch.setattr(service, "_search_wiki", lost)
    during = await first()
    monkeypatch.setattr(service, "_search_wiki", search_wiki)
    assert during == (["wiki/orchi"], {"small"}) and calls.count("small") == 2
    if loss != "failure":
        assert during == await first()


async def test_ranking_is_the_same_when_one_wiki_counts_or_searches_without_its_index(service, monkeypatch):
    for slug, files in (("small", {**{f"wiki/orchid-{n}.md": "# Plant\n\norchid\n" for n in range(11)},
                                   **{f"wiki/daisy-{n}.md": "# Plant\n\ndaisy\n" for n in range(14)}}),
                        ("large", {"wiki/orchids.md": "".join(f"## Bed {n}\n\norchid\n\n" for n in range(200))})):
        await service.create("owner", slug, slug.title())
        push(service, slug, files)
    expected = (await service.search("owner", None, "orchid daisy", 1))["results"]
    connect = SearchIndex.connect
    for broken in ("small", "large"):
        def failing(index, *args, broken=broken):
            if index.path.stem == broken:
                raise OSError("Synthetic cache failure")
            return connect(index, *args)

        monkeypatch.setattr(SearchIndex, "connect", failing)
        result = await service.search("owner", None, "orchid daisy", 1)
        assert result["results"] == expected and result["search_modes"][broken] == "memory"
        monkeypatch.setattr(SearchIndex, "connect", connect)
