"""Round-5 probe (synthetic): a writer's edit on a large wiki during a backfill (real edit loop, no force)."""
import asyncio
import time
from dataclasses import replace

import pytest
from test_drive import FakeAgent, LocalForgejo, prepare, view  # noqa: F401
from test_reference_backfill import accept

from wiki_hub.service import Service

PAGES = int(__import__("os").environ.get("R5_PAGES", "100"))
FILES = 5


@pytest.fixture
async def setup(settings, tmp_path):
    s = replace(settings, upload_limit=1024 * 1024, drive_dir=tmp_path / "drive",
                drive_control_dir=tmp_path / "control", drive_server="files.example.test",
                drive_confirm_seconds=1, drive_inbox_share="inbox", drive_edit_scan_seconds=0.3,
                drive_edit_quiet_seconds=0.2)

    async def runner(work, _job, raw, reference):
        (work / "wiki/workshop.md").write_text("# Workshop\n")

    service = Service(s, LocalForgejo(tmp_path), runner=runner)
    fake = FakeAgent(s.drive_control_dir)
    task = asyncio.create_task(fake.run())
    await prepare(service, fake)
    files = {f"wiki/topics/t{i // 100:02d}/page-{i:05d}.md": f"# Page {i}\n\nSynthetic.\n".encode()
             for i in range(PAGES)}
    files.update({f"raw/archive/legacy-{i:02d}.txt": f"Synthetic note {i}.".encode() for i in range(FILES)})
    accept(service, files)
    await service.share("owner", "starter", "reader", "write")
    await service.refresh_drive("starter")
    extractor = service.extractor

    def slow(request):
        time.sleep(0.35)  # one OCR'd scan
        return extractor(request)

    service.extractor = slow
    yield service, s
    fake.running = False
    await task


async def test_writer_edit_on_large_wiki_publishes_during_backfill(setup):
    service, s = setup
    number = next(p["number"] for p in service.state.drive_people() if p["subject"] == "reader")
    state = service.drive.view_state(number, "starter")
    t = time.monotonic()
    await asyncio.to_thread(service.drive.scan, number, "starter", state)
    t1 = time.monotonic()
    await asyncio.to_thread(service.drive.scan, number, "starter", state)
    print(f"\nSCAN of {PAGES} pages: first {t1 - t:.3f}s, warm {time.monotonic() - t1:.3f}s")
    page = view(s, service, "reader") / "starter" / "wiki" / "index.md"
    loop = asyncio.create_task(service.drive_edit_loop())
    started = time.monotonic()
    parent = await service.maintain("owner", "starter", "Backfill.", "bigview", True)
    while not service.write_lock("starter").locked():
        await asyncio.sleep(0.01)
    page.write_text("# Starter handbook\n\nEdited in Explorer during backfill.\n")
    published = None
    while service.state.job(parent["id"])["status"] in {"queued", "running"}:
        page_now = (await service.read_page("owner", "starter", "wiki/index.md"))["content"]
        if published is None and "Edited in Explorer" in page_now:
            published = time.monotonic() - started
            done = service.state.backfill_summary(parent["id"]).get("completed", 0)
        await asyncio.sleep(0.1)
    total = time.monotonic() - started
    loop.cancel()
    print(f"BACKFILL done in {total:.1f}s; edit published_at={published} "
          f"after {done if published else '-'} of {FILES} files")
    assert published is not None and done < FILES
