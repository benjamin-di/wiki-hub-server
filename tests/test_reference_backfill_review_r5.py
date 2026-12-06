"""Synthetic local review probes for PR 82, round five."""

import asyncio
import time

from test_drive import agent, drive_service, drive_settings, view, writer  # noqa: F401
from test_reference_backfill import accept


async def test_deferred_edit_survives_scan_longer_than_yield_tick(
    drive_service, agent, drive_settings, monkeypatch,  # noqa: F811
):
    service = drive_service
    await writer(service, agent)
    count = 4
    accept(service, {f"raw/archive/legacy-{i:02d}.txt": f"Synthetic note {i}.".encode()
                     for i in range(count)})
    extractor, scan = service.extractor, service.drive.scan

    def slow_extract(request):
        time.sleep(0.35)
        return extractor(request)

    def slow_scan(*args, **kwargs):
        # Simulate a filesystem scan of a larger managed wiki, without private data.
        time.sleep(0.4)
        return scan(*args, **kwargs)

    monkeypatch.setattr(service, "extractor", slow_extract)
    monkeypatch.setattr(service.drive, "scan", slow_scan)
    parent = await service.maintain("owner", "starter", "Backfill.", "slow-scan", True)
    await asyncio.sleep(0.1)
    page = view(drive_settings, service, "reader") / "starter/wiki/index.md"
    page.write_text("# Starter handbook\n\nEdited in Explorer during backfill.\n")
    published_after = None
    scanned = 0
    while service.state.job(parent["id"])["status"] in {"queued", "running"}:
        results = await service.drive_edit_cycle(force=True)
        scanned += 1
        if results:
            published_after = service.state.backfill_summary(parent["id"]).get("completed", 0)
            break
        await asyncio.sleep(0.05)
    while service.state.job(parent["id"])["status"] in {"queued", "running"}:
        await asyncio.sleep(0.05)
    summary = (await service.job("owner", parent["id"]))["backfill"]
    print("BACKFILL:", summary)
    print("EDIT_SCAN_ATTEMPTS:", scanned)
    print("EDIT_PUBLISHED_AFTER_COMPLETED_FILES:", published_after)
    if published_after is None:
        results = await service.drive_edit_cycle(force=True)
        print("EDIT_PUBLISHED_ONLY_AFTER_BACKFILL:", bool(results))
    assert published_after is not None and published_after < count
