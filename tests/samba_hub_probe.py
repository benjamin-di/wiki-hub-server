"""Run the Hub against SMB-created files as its unprivileged container user."""

import asyncio
import os
import sys
from pathlib import Path

from conftest import LocalForgejo
from test_drive import commit

from wiki_hub import drive_drops
from wiki_hub.config import Settings
from wiki_hub.drive import EditBuffer, blob_oid
from wiki_hub.service import Service

ROOT = Path("/hub-state")
SLUG = "starter"
READER = "reader"
OUTPUT = "output/model.xlsx"
PAGE = "wiki/new.md"
ORIGINAL = "raw/accepted/source.txt"
SOURCE_BYTES = b"Synthetic new source\n"
OUTPUT_BYTES = b"\x00new model\n"
PAGE_BYTES = b"# New synthetic page\n"


async def run(phase):
    assert os.getuid() == 5000
    settings = Settings(state_dir=ROOT / "catalog", workspace_dir=ROOT / "workspaces",
                        owner_subject="owner", extraction_url="https://extract.example.test",
                        drive_dir=Path("/shares"),
                        drive_control_dir=ROOT / "control", drive_server="files.example.test",
                        drive_observed_file=Path("/state/observed/observed.tsv"))
    service = Service(settings, LocalForgejo(ROOT))
    drive = service.drive
    buffer = EditBuffer(drive, 1, READER)
    if phase == "prepare":
        for number in (1, 2):
            device = service.state.add_drive_device(f"fixture-{number}", READER, f"Device {number}")
            service.state.drive_observed(device["number"], confirmed=True)
        for slug, role in ((SLUG, "write"), ("contributor", "contribute"), ("reader", "read")):
            await service.create("owner", slug, slug.title())
            await service.share("owner", slug, READER, role)
        commit(service, SLUG, ORIGINAL, "original\n")
        commit(service, SLUG, OUTPUT, "old model\n")
        for slug in (SLUG, "contributor", "reader"):
            await service.refresh_drive(slug)
    elif phase == "inspect":
        view = drive.view_state(buffer.number, SLUG)
        assert (drive.person_root(buffer.number) / SLUG / ORIGINAL).read_bytes() == b"original\n"
        for slug, expected in ((SLUG, {"raw/moved.txt", "raw/bundle"}), ("contributor", {"raw/allowed.txt"})):
            revision = drive.view_state(buffer.number, slug)["revision"]
            drops = drive_drops.discover(drive, buffer.number, slug, revision)
            assert drops.keys() == expected
            for drop in drops.values():
                assert drop.uid == 600001
                files, bundle, _ = drive_drops.capture(drive, buffer.number, slug, drop, revision)
                assert [data for _, data in files] == [SOURCE_BYTES]
                if drop.bundle:
                    assert list(bundle["paths"].values()) == ["member.txt"]
        scan = drive.scan(buffer.number, SLUG, view)
        assert scan["edits"] == {OUTPUT: blob_oid(OUTPUT_BYTES), PAGE: blob_oid(PAGE_BYTES)}
        assert OUTPUT in scan["binary"] and isinstance(scan["open_files"], dict)
    elif phase == "held":
        assert OUTPUT in drive.open_files(buffer.number).get(SLUG, {})
        assert (await service.publish_edits(buffer, SLUG, force=True))["published"] == [PAGE]
        assert service.git.run(service.git.repo(SLUG), "show", "HEAD:" + OUTPUT) == b"old model\n"
    else:
        assert phase == "closed"
        assert OUTPUT not in drive.open_files(buffer.number).get(SLUG, {})
        assert await service.publish_edits(buffer, SLUG, force=True) is None
        view = drive.view_state(buffer.number, SLUG)
        view["pending"][OUTPUT][1] -= settings.drive_edit_quiet_seconds + 1
        drive.save_view_state(buffer.number, SLUG, view)
        assert (await service.publish_edits(buffer, SLUG))["published"] == [OUTPUT]
        repo = service.git.repo(SLUG)
        assert service.git.run(repo, "show", "HEAD:" + OUTPUT) == OUTPUT_BYTES
        assert service.git.run(repo, "show", "HEAD:" + PAGE) == PAGE_BYTES
    await asyncio.gather(*service.tasks)


if __name__ == "__main__":
    asyncio.run(run(sys.argv[1]))
