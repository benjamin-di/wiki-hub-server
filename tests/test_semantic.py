"""Similarity search is optional: it adds pages by meaning and never gates or outlives access."""

import asyncio
import base64
import json
import threading

import httpx
import numpy
import pytest
from test_retrieval import push

from wiki_hub import embedder
from wiki_hub.search import SearchIndex
from wiki_hub.semantic import EmbedderClient

TOPICS = ("dentist zahnarzt teeth", "passport reisepass travel", "boiler heizung heating")


def fake_model(kind, texts):
    """A transparent stand-in: one axis per topic, and one for pages or questions about none of them."""
    rows = []
    for text in texts:
        row = [100 * any(word in text.lower() for word in topic.split()) for topic in TOPICS] + [0] * 13
        row[3 if kind == "query" else 4] = 0 if any(row) else 100
        rows.append(numpy.array(row, dtype=numpy.int8).tobytes())
    return rows


def client(calls=None, model=fake_model):
    app = embedder.create_app(model)

    async def recorded(scope, receive, send):
        if calls is not None:
            calls.append(scope["path"])
        await app(scope, receive, send)

    return EmbedderClient("http://embedder.example", transport=httpx.ASGITransport(app=recorded))


PAGES = {"wiki/index.md": "# Family\n\nSynthetic records.\n",
         "wiki/dentist.md": "# Example Studio\n\nThe family's dentist, for teeth.\n",
         "wiki/passport.md": "# Passport\n\nExpires in March 2031.\n",
         "wiki/unrelated.md": "# Garden\n\nPrune roses in winter.\n",
         "reference/scan.txt": "Dentist invoice scan.\n"}


async def drained(service):
    while service.tasks:
        await asyncio.gather(*service.tasks)


async def family(service):
    service.embedder = client()
    await service.create("owner", "family", "Family")
    push(service, "family", PAGES)
    await service.search("owner", "family", "garden")
    await drained(service)


async def test_a_question_in_another_language_finds_the_page_by_meaning(service):
    await family(service)
    result = await service.search("owner", None, "Zahnarzt")
    assert result["match"] == "similar"
    assert [hit["path"] for hit in result["results"]] == ["wiki/dentist.md"]
    assert result["results"][0]["missing"] == ["Zahnarzt"] and "similarity" not in result["results"][0]
    assert (await service.search("owner", None, "zeppelin"))["results"] == []
    assert (await service.search("owner", None, "Zahnarzt -teeth"))["results"] == []
    phrase = await service.search("owner", None, '"Zahnarzt"')
    assert phrase["results"] == []


async def test_only_changed_pages_are_embedded_again_and_deleted_ones_are_forgotten(service):
    await family(service)
    index = SearchIndex(service.settings, "family")
    db = index.existing()
    assert db.execute("SELECT count(*) FROM vectors").fetchone()[0] == 3  # Not the index page or raw text.
    db.close()
    push(service, "family", {"wiki/unrelated.md": "# Cellar\n\nThe boiler is in the cellar.\n"})
    await service.search("owner", "family", "cellar")
    assert [text.split(" (")[0] for _, _, text, _ in index.pending(embedder.MODEL, 10)] in ([], ["Cellar"])
    await drained(service)
    assert index.pending(embedder.MODEL, 10) == [] and len(index.pending("another-model", 10)) == 3
    assert [h["path"] for h in (await service.search("owner", "family", "Heizung"))["results"]] == ["wiki/unrelated.md"]


async def test_search_matches_words_while_the_service_fails_and_does_not_wait_for_it_each_time(service, caplog):
    calls = []
    service.embedder = client(calls, model=lambda kind, texts: [b"short"] * (len(texts) + 1))
    await service.create("owner", "family", "Family")
    push(service, "family", PAGES)
    for _ in range(3):
        result = await service.search("owner", "family", "dentist")
        assert result["results"][0]["path"] == "wiki/dentist.md"
    await drained(service)
    assert calls == ["/v1/embed"] and "matching words only" in caplog.text
    assert "dentist" not in caplog.text


async def test_similarity_respects_grants_archive_and_purge(service):
    await family(service)
    assert (await service.search("stranger", None, "Zahnarzt"))["results"] == []
    index = SearchIndex(service.settings, "family")
    await service.archive("owner", "family", True)
    push_calls = []
    service.embedder = client(push_calls)
    service._schedule_vectors("family")
    await drained(service)
    assert push_calls == []
    index.discard()
    assert index.pending(None, 10) == []
    index.store([(1, "oid", "wiki/dentist.md", b"\x01" * 16)], embedder.MODEL)
    assert not index.path.exists()


async def test_startup_rebuilds_an_outdated_index_in_the_background(service):
    await family(service)
    index = SearchIndex(service.settings, "family")
    db = index.existing()
    db.execute("PRAGMA user_version = 5")
    db.close()
    assert index.outdated()
    service.start()
    await service.refresh_task
    await drained(service)
    assert not index.outdated() and index.pending(embedder.MODEL, 10) == []


@pytest.mark.parametrize("body", [b"[]", b"{}", b'{"kind":"other","texts":["a"]}', b'{"kind":"query","texts":[]}',
                                  b'{"kind":"query","texts":[1]}', b'{"kind":"query","texts":[""]}', b"\xff",
                                  json.dumps({"kind": "query", "texts": ["a"] * 33}).encode()])
async def test_embedder_refuses_malformed_requests(body):
    transport = httpx.ASGITransport(app=embedder.create_app(fake_model))
    async with httpx.AsyncClient(transport=transport, base_url="http://embedder.example") as http:
        assert (await http.post("/v1/embed", content=body)).status_code == 400
        assert (await http.post("/v1/embed", content=b" " * (embedder.MAX_BODY + 1))).status_code == 413
        good = (await http.post("/v1/embed", json={"kind": "query", "texts": ["dentist"]})).json()
        assert base64.b64decode(good["vectors"][0])[0] == 100 and good["model"] == embedder.MODEL
        assert (await http.get("/health")).json()["status"] == "healthy"


@pytest.mark.parametrize("seal", ["archive", "trash"])
async def test_a_wiki_sealed_while_embedding_waits_is_never_sent(service, seal):
    await service.create("owner", "family", "Family")
    push(service, "family", PAGES)
    await service.search("owner", "family", "garden")
    calls = []
    service.embedder = client(calls)
    async with service.index_lock("family"):
        service._schedule_vectors("family")
        await asyncio.sleep(0.05)
        if seal == "archive":
            await service.archive("owner", "family", True)
        else:
            with service.state.connect() as db:
                db.execute("UPDATE wikis SET status='trashed' WHERE slug='family'")
    await drained(service)
    assert calls == []


async def test_a_reorganization_interrupted_by_archiving_stays_interrupted(service):
    await service.create("owner", "family", "Family")
    push(service, "family", PAGES)
    entered, release = asyncio.Event(), asyncio.Event()

    async def paused(work, job, raw, reference):
        entered.set()
        await release.wait()

    service.runner = paused
    job = await service.maintain("owner", "family", "Check for duplicates.", "weekly")
    await asyncio.wait_for(entered.wait(), 10)
    with service.state.connect() as db:
        db.execute("UPDATE jobs SET status='interrupted' WHERE id=?", (job["id"],))
    release.set()
    await drained(service)
    assert service.state.job(job["id"])["status"] == "interrupted"


async def test_a_renamed_page_is_embedded_again(service):
    await family(service)
    index = SearchIndex(service.settings, "family")
    (page, oid, _, path), = [row for row in index.pending("next-model", 10) if row[3] == "wiki/passport.md"]
    db = index.existing()
    db.execute("UPDATE pages SET path='wiki/renamed.md' WHERE id=?", (page,))
    db.commit()
    db.close()
    index.store([(page, oid, path, b"\x01" * 16)], "next-model")
    assert "wiki/renamed.md" in {row[3] for row in index.pending("next-model", 10)}


@pytest.mark.parametrize("url,reply", [
    ("http://embedder.example:notaport", b"{}"),
    ("http://embedder.example", b'{"model":"m","floor":1e999,"vectors":["AAAA"]}'),
    ("http://embedder.example", b'{"model":"m","floor":' + b"9" * 400 + b',"vectors":["AAAA"]}'),
    ("http://embedder.example", b"[" * 200_000),
    ("http://embedder.example", b'{"model":"\\ud800","floor":0.5,"vectors":["' + b"A" * 64 + b'"]}'),
    ("http://embedder.example", b" " * (2 * 1024 * 1024)),
])
async def test_no_service_answer_can_break_word_search(url, reply):
    embedder_client = EmbedderClient(url, transport=httpx.MockTransport(lambda _: httpx.Response(200, content=reply)))
    assert await embedder_client.embed("query", ["dentist"]) is None


async def test_a_trickling_answer_meets_one_overall_deadline(monkeypatch):
    monkeypatch.setattr("wiki_hub.semantic.QUERY_SECONDS", 0.2)

    async def trickle():
        while True:
            await asyncio.sleep(0.05)
            yield b" "

    slow = EmbedderClient("http://embedder.example",
                          transport=httpx.MockTransport(lambda _: httpx.Response(200, content=trickle())))
    assert await asyncio.wait_for(slow.embed("query", ["dentist"]), 2) is None


def test_identifiers_never_ask_for_similar_pages():
    from wiki_hub.search import Query

    assert not Query("PX-300417").descriptive and not Query('"home insurance"').descriptive
    assert not any(Query(text).descriptive for text in ("TP421 2031", "AB-CD", "foo_bar", "abc.def"))
    assert Query("餐廳").descriptive and Query("東京").descriptive and Query("insurance PX-300417").descriptive


async def test_an_empty_page_never_breaks_similarity_search(service):
    service.embedder = client()
    await service.create("owner", "family", "Family")
    push(service, "family", {**PAGES, "wiki/empty-passport.md": "", "wiki/blank-passport.md": "\n\n"})
    await service.search("owner", "family", "garden")
    await drained(service)
    for question in ("Reisepass", "passport"):
        for wiki in ("family", None):
            paths = [hit["path"] for hit in (await service.search("owner", wiki, question))["results"]]
            assert "wiki/passport.md" in paths and "wiki/empty-passport.md" not in paths


async def test_stopping_the_server_keeps_a_finished_reorganization_completed(service, monkeypatch):
    await service.create("owner", "family", "Family")

    async def nothing(work, job, raw, reference):
        return None

    service.runner = nothing
    cleaning, release = threading.Event(), threading.Event()
    cleanup = service.git.cleanup

    def paused(*args, **kwargs):
        cleaning.set()
        release.wait(10)
        return cleanup(*args, **kwargs)

    monkeypatch.setattr(service.git, "cleanup", paused)
    job = await service.maintain("owner", "family", "Check for duplicates.", "weekly")
    assert await asyncio.to_thread(cleaning.wait, 10)
    stopping = asyncio.create_task(service.shutdown())
    await asyncio.sleep(0.05)
    release.set()
    await stopping
    assert service.state.job(job["id"])["status"] == "completed"


async def test_a_wiki_without_a_working_index_is_searched_once_per_round(service, monkeypatch):
    await family(service)
    fallback, calls = SearchIndex.fallback, []

    def counted(*args):
        calls.append(1)
        return fallback(*args)

    def unavailable(*args):
        raise OSError("Synthetic cache failure")

    monkeypatch.setattr(SearchIndex, "fallback", counted)
    monkeypatch.setattr(SearchIndex, "connect", unavailable)
    result = await service.search("owner", None, "dentist")
    assert result["results"][0]["path"] == "wiki/dentist.md" and result["search_modes"] == {"family": "memory"}
    assert len(calls) == 2  # Once without shared statistics, once with them.


async def test_a_busy_wiki_uses_up_only_one_wait(service, monkeypatch):
    await family(service)
    monkeypatch.setattr("wiki_hub.service.SEARCH_LOCK_WAIT", 0.3)
    async with service.lock("family"):
        started = asyncio.get_running_loop().time()
        result = await service.search("owner", None, "dentist")
        assert asyncio.get_running_loop().time() - started < 0.55
    assert result["unavailable"] == ["family"] and result["results"] == []
