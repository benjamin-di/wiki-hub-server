"""Round-4 probe (synthetic): Drive page edits during a reference backfill."""
import asyncio
import time

from test_drive import agent, drive_service, drive_settings, view, writer  # noqa: F401
from test_reference_backfill import accept


async def test_drive_edit_publishes_during_backfill(drive_service, agent, drive_settings):  # noqa: F811
    service = drive_service
    await writer(service, agent)
    count = 5
    files = {f"raw/archive/legacy-{i:02d}.txt": f"Synthetic legacy note {i}.".encode() for i in range(count)}
    accept(service, files)
    extractor = service.extractor

    def slow(request):
        time.sleep(0.2)  # Stands in for OCR of one scanned PDF (real: seconds to minutes).
        return extractor(request)

    service.extractor = slow
    page = view(drive_settings, service, "reader") / "starter" / "wiki" / "index.md"
    started = time.monotonic()
    parent = await service.maintain("owner", "starter", "Backfill.", "drive-starve", True)
    await asyncio.sleep(0.1)
    page.write_text("# Starter handbook\n\nEdited in Explorer during backfill.\n")
    published_at, attempts, locked = None, 0, 0
    while service.state.job(parent["id"])["status"] in {"queued", "running"}:
        attempts += 1
        locked += service.write_lock("starter").locked()
        if await service.drive_edit_cycle(force=True):
            published_at = time.monotonic() - started
            done_then = service.state.backfill_summary(parent["id"]).get("completed", 0)
            print(f"\nDRIVE EDIT published at {published_at:.1f}s after {done_then} of {count} files completed")
            break
        await asyncio.sleep(0.05)
    backfill_done = time.monotonic() - started
    while service.state.job(parent["id"])["status"] in {"queued", "running"}:
        await asyncio.sleep(0.05)
    backfill_done = time.monotonic() - started
    summary = (await service.job("owner", parent["id"]))["backfill"]
    print(f"\nBACKFILL {summary} finished at {backfill_done:.1f}s")
    print(f"DRIVE EDIT attempts during backfill={attempts} published_during_backfill_at={published_at}")
    if published_at is None:
        result = await service.drive_edit_cycle(force=True)
        print(f"DRIVE EDIT after backfill: published={result and result[0]['published']}")
    assert published_at is not None and done_then < count, "a saved Drive page must publish between per-file jobs"
