"""Round-5 probe (synthetic): the backfill's yield to deferred edits."""
import asyncio
import time
from dataclasses import replace

import pytest
from test_drive import FakeAgent, LocalForgejo, prepare  # noqa: F401
from test_reference_backfill import accept

from wiki_hub.service import Service

FILES = 4


@pytest.fixture
async def setup(settings, tmp_path):
    drive_settings = replace(settings, upload_limit=1024 * 1024, drive_dir=tmp_path / "drive",
                             drive_control_dir=tmp_path / "control", drive_server="files.example.test",
                             drive_confirm_seconds=1, drive_inbox_share="inbox", drive_edit_scan_seconds=0.5)

    async def runner(work, _job, raw, reference):
        (work / "wiki/workshop.md").write_text("# Workshop\n")

    service = Service(drive_settings, LocalForgejo(tmp_path), runner=runner)
    fake = FakeAgent(drive_settings.drive_control_dir)
    task = asyncio.create_task(fake.run())
    await prepare(service, fake)  # "reader" gets a READ-ONLY Drive view of starter.
    accept(service, {f"raw/archive/legacy-{i:02d}.txt": f"Synthetic note {i}.".encode() for i in range(FILES)})
    extractor = service.extractor

    def slow(request):
        time.sleep(0.15)
        return extractor(request)

    service.extractor = slow
    yield service
    fake.running = False
    await task


async def run_backfill(service, name, during=None):
    started = time.monotonic()
    parent = await service.maintain("owner", "starter", "Backfill.", name, True)
    hook_done = False
    while service.state.job(parent["id"])["status"] in {"queued", "running"}:
        if during and not hook_done and service.write_lock("starter").locked():
            await during()
            hook_done = True
        await asyncio.sleep(0.02)
    summary = (await service.job("owner", parent["id"]))["backfill"]
    return summary, time.monotonic() - started


async def test_reader_only_view_slows_every_file(setup):
    """No edits exist anywhere; a read-only Drive viewer still makes every file wait for an edit cycle."""
    service = setup
    loop = asyncio.create_task(service.drive_edit_loop())
    try:
        summary, elapsed = await run_backfill(service, "reader-view")
    finally:
        loop.cancel()
    print(f"\nREADER-ONLY VIEW + edit loop: {summary} in {elapsed:.1f}s; deferred={service.edits_deferred}")


async def test_baseline_without_edit_loop(setup):
    summary, elapsed = await run_backfill(setup, "baseline")
    print(f"\nBASELINE (no edit loop): {summary} in {elapsed:.1f}s")


async def test_stale_deferral_after_view_withdrawn(setup):
    """The only viewer is unshared while the first file runs; its deferral is never cleared."""
    service = setup

    async def during():
        await service.drive_edit_cycle()          # lock held -> starter marked deferred
        await service.share("owner", "starter", "reader", "none")  # viewer leaves; no cycle visits starter again

    loop = asyncio.create_task(service.drive_edit_loop())
    try:
        summary, elapsed = await run_backfill(service, "stale", during)
    finally:
        loop.cancel()
    print(f"\nSTALE DEFERRAL: {summary} in {elapsed:.1f}s; deferred after={service.edits_deferred}")
    assert not service.edits_deferred.get("starter")
