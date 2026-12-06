import asyncio
import base64
import hashlib
import threading
import tracemalloc

import pytest

from wiki_hub import service as module


def test_preserving_large_sources_does_not_retain_a_whole_file(tmp_path):
    raw = tmp_path / "raw"
    raw.mkdir()
    chunk = b"synthetic original\n" * 4096
    expected = hashlib.sha256()
    with (raw / "large.bin").open("wb") as stream:
        for _ in range(128):
            stream.write(chunk)
            expected.update(chunk)
    tracemalloc.start()
    try:
        result = module.preserved_sources(tmp_path)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert result == {"raw/large.bin": expected.digest()}
    assert peak < 2 * 1024 * 1024, f"Preserving one source retained {peak} bytes"


@pytest.mark.parametrize("scan", [1, 2], ids=["before-model", "after-model"])
async def test_catalogue_is_available_while_ingestion_hashes_sources(service, monkeypatch, scan):
    await service.create("owner", "starter", "Starter")
    entered, release, observed = threading.Event(), threading.Event(), threading.Event()
    preserve = module.preserved_sources
    calls = 0

    def blocked(work):
        nonlocal calls
        calls += 1
        if calls == scan:
            entered.set()
            release.wait(10)
        return preserve(work)

    def watchdog():
        if entered.wait(30):
            observed.wait(3)
        release.set()

    monkeypatch.setattr(module, "preserved_sources", blocked)
    monkeypatch.setattr(service, "describe", lambda *_: "Synthetic overview")
    watcher = threading.Thread(target=watchdog, daemon=True)
    watcher.start()
    job = await service.ingest("owner", "starter", "note.txt", base64.b64encode(b"synthetic note").decode())
    try:
        assert await asyncio.to_thread(entered.wait, 30)
        available_before_release = not release.is_set()
        catalogue = await service.list_wikis("owner")
        available_before_release = available_before_release and not release.is_set()
        observed.set()
        assert available_before_release, "Ingest hashing blocked the catalogue event loop"
        assert [row["slug"] for row in catalogue] == ["starter"]
    finally:
        release.set()
        await asyncio.gather(*service.tasks)
        await asyncio.to_thread(watcher.join, 5)
    assert (await service.job("owner", job["id"]))["status"] == "completed"
