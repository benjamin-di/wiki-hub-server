"""Round-6 probe (synthetic): two writers share a large wiki; the first (by drive number) has no edit."""
import asyncio
import os
import time
from dataclasses import replace

import pytest
from test_drive import FakeAgent, LocalForgejo, prepare, view  # noqa: F401
from test_reference_backfill import accept

from wiki_hub.service import Service

PAGES = int(os.environ.get("R6_PAGES", "100"))
FILES = 5


@pytest.fixture(params=["both-write", "editor-only"])
async def setup(settings, tmp_path, request):
    s = replace(settings, upload_limit=1024 * 1024, drive_dir=tmp_path / "drive",
                drive_control_dir=tmp_path / "control", drive_server="files.example.test",
                drive_confirm_seconds=1, drive_inbox_share="inbox", drive_edit_scan_seconds=0.3,
                drive_edit_quiet_seconds=0.2)

    async def runner(work, _job, raw, reference):
        (work / "wiki/workshop.md").write_text("# Workshop\n")

    service = Service(s, LocalForgejo(tmp_path), runner=runner)
    fake = FakeAgent(s.drive_control_dir)
    task = asyncio.create_task(fake.run())
    await prepare(service, fake)  # "reader" gets drive number 1
    files = {f"wiki/topics/t{i // 100:02d}/page-{i:05d}.md": f"# Page {i}\n\nSynthetic.\n".encode()
             for i in range(PAGES)}
    files.update({f"raw/archive/legacy-{i:02d}.txt": f"Synthetic note {i}.".encode() for i in range(FILES)})
    accept(service, files)
    if request.param == "both-write":
        await service.share("owner", "starter", "reader", "write")   # writer 1: no edits
    await service.share("owner", "starter", "editor", "write")   # writer 2: saves a page
    await service.add_drive_device("editor", "Desktop")
    await service.refresh_drive("starter")
    extractor = service.extractor

    def slow(request):
        time.sleep(0.35)  # one OCR'd scan
        return extractor(request)

    service.extractor = slow
    delay = float(os.environ.get("R6_SCAN_DELAY", "0"))
    if delay:
        scan = service.drive.scan

        def slow_scan(*args, **kwargs):
            time.sleep(delay)  # a large view's scan
            return scan(*args, **kwargs)

        service.drive.scan = slow_scan
    print(f"\nCASE {request.param} pages={PAGES} scan_delay={delay}")
    yield service, s
    fake.running = False
    await task


async def test_second_writer_edit_publishes_during_backfill(setup):
    service, s = setup
    print("\nPEOPLE", service.state.drive_people())
    page = view(s, service, "editor") / "starter" / "wiki" / "index.md"
    loop = asyncio.create_task(service.drive_edit_loop())
    started = time.monotonic()
    parent = await service.maintain("owner", "starter", "Backfill.", "twowriters", True)
    while not service.write_lock("starter").locked():
        await asyncio.sleep(0.01)
    page.write_text("# Starter handbook\n\nEdited in Explorer during backfill.\n")
    published = done = None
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
