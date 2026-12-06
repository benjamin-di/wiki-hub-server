"""Drive intake and writable output behavior without a privileged file server."""

import asyncio
import json
import os
import stat
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest
from test_drive import commit, person, prepare, view

from wiki_hub import drive, drive_drops
from wiki_hub.drive import HISTORY_SECONDS, PERMISSION_DENIED, EditBuffer, read_acl_groups
from wiki_hub.drive_drops import accepted_digests
from wiki_hub.gitstore import ContentError
from wiki_hub.service import Denied

pytest_plugins = ("test_drive",)


def report(drive_service, files):
    drive = drive_service.drive
    (drive.control / "observed.tsv").write_text("generation\t1\nagent\tdrive-agent/3\t" + "a" * 64 + "\n")
    (drive.control / "open-files.json").write_text(json.dumps({"contract": "drive-agent/3", "files": [
        {"view": "wp1", "path": f"starter/{path}", "inode": info.st_ino} for path, info in files.items()
    ]}))


def make_drop(monkeypatch, file, content, *, uid=600001):
    paths = {entry for entry in file.parents if not entry.exists()}
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_bytes(content)
    paths.add(file)
    inodes = {entry.stat().st_ino for entry in paths}
    original = drive_drops.entry_stat

    def client_owned(descriptor, name):
        info = original(descriptor, name)
        if info.st_ino in inodes:
            return SimpleNamespace(**{key: uid if key == "st_uid" else getattr(info, key)
                                      for key in dir(info) if key.startswith("st_")})
        return info

    monkeypatch.setattr(drive_drops, "entry_stat", client_owned)
    return inodes


async def setup(service, agent, role="contribute"):
    await prepare(service, agent)
    await service.share("owner", "starter", "reader", role)
    return (view(service.settings, service, "reader") / "starter",
            EditBuffer(service.drive, person(service, "reader"), "reader"))


async def test_sticky_projection_and_generated_guides(drive_service, agent):
    directory, buffer = await setup(drive_service, agent)
    commit(drive_service, "starter", "raw/trips/accepted.txt", "Accepted source.")
    commit(drive_service, "starter", "AGENTS.md", "# Accepted\n\nPreserve this text.\n")
    await drive_service.refresh_drive("starter")
    for raw in (directory / "raw", directory / "raw/trips"):
        assert stat.S_IMODE(raw.stat().st_mode) == 0o3770 and raw.stat().st_uid == os.getuid()
        assert read_acl_groups(raw) == {buffer.number}
    original = directory / "raw/trips/accepted.txt"
    shared = drive_service.drive.shared / "starter/raw/trips/accepted.txt"
    assert stat.S_IMODE(original.stat().st_mode) == 0o444 and original.samefile(shared)
    assert stat.S_IMODE((directory / "output").stat().st_mode) == 0o755
    assert stat.S_IMODE((directory / "wiki").stat().st_mode) == 0o755
    guide = (directory / "AGENTS.md").read_text()
    assert "**contribute**" in guide and "Saved edits" not in guide
    assert guide.endswith("# Accepted\n\nPreserve this text.\n")
    assert "Starter handbook (another person) (contribute)" in (directory.parent / "AGENTS.md").read_text()
    for path in (directory / "AGENTS.md", directory.parent / "AGENTS.md", directory.parent / "Wiki status.html"):
        assert path.stat().st_uid == os.getuid() and stat.S_IMODE(path.stat().st_mode) == 0o444
    await drive_service.share("owner", "starter", "reader", "read")
    assert stat.S_IMODE((directory / "raw").stat().st_mode) == 0o755
    assert "**read**" in (directory / "AGENTS.md").read_text()
    assert not (directory / "CLAUDE.md").exists() and not (directory.parent / "CLAUDE.md").exists()


async def test_open_handle_and_stat_gate_for_binary_output(drive_service, agent, monkeypatch):
    directory, buffer = await setup(drive_service, agent, "write")
    monkeypatch.setattr(agent, "running", False)
    monkeypatch.setattr("wiki_hub.drive.time.time", lambda: clock[0])
    clock = [os.stat(drive_service.drive.control).st_mtime + 1]
    output = directory / "output/model.xlsx"
    output.write_bytes(b"\x00v1")
    report(drive_service, {"output/model.xlsx": output.stat()})
    assert await drive_service.publish_edits(buffer, "starter", force=True) is None
    output.write_bytes(b"\x00v2")
    clock[0] += 21
    report(drive_service, {"output/model.xlsx": output.stat()})
    os.utime(drive_service.drive.control / "open-files.json", (clock[0], clock[0]))
    assert await drive_service.publish_edits(buffer, "starter", force=True) is None
    report(drive_service, {})
    os.utime(drive_service.drive.control / "open-files.json", (clock[0], clock[0]))
    assert await drive_service.publish_edits(buffer, "starter", force=True) is None
    older = output.stat()
    clock[0] += 21
    output.write_bytes(b"\x00v3")
    os.utime(output, ns=(older.st_atime_ns, older.st_mtime_ns))
    os.utime(drive_service.drive.control / "open-files.json", (clock[0], clock[0]))
    assert await drive_service.publish_edits(buffer, "starter", force=True) is None
    clock[0] += 21
    os.utime(drive_service.drive.control / "observed.tsv", (clock[0], clock[0]))
    os.utime(drive_service.drive.control / "open-files.json", (clock[0], clock[0]))
    published = await drive_service.publish_edits(buffer, "starter")
    assert published["published"] == ["output/model.xlsx"]
    repo = drive_service.git.repo("starter")
    assert drive_service.git.run(repo, "show", "HEAD:output/model.xlsx") == b"\x00v3"
    await asyncio.gather(*drive_service.tasks)


async def test_exact_drop_status_attribution_dedup_and_cap(drive_service, agent, monkeypatch):
    directory, buffer = await setup(drive_service, agent)
    monkeypatch.setattr(agent, "running", False)
    settings = replace(drive_service.settings, drive_edit_quiet_seconds=0, drive_daily_ingests=1)
    monkeypatch.setattr(drive_service, "settings", settings)
    monkeypatch.setattr(drive_service.drive, "settings", settings)
    commit(drive_service, "starter", "raw/trips/accepted.txt", "Accepted source.")
    await drive_service.refresh_drive("starter")
    file = directory / "raw/trips/notes.txt"
    mocked = make_drop(monkeypatch, file, b"Synthetic new notes.\n")
    report(drive_service, {"raw/trips/notes.txt": file.stat()})
    await drive_service.drive_drop_cycle(buffer, "starter")
    assert drive_service.drive_drop_rows("reader")[0]["state"] == "Copying"
    report(drive_service, {})
    await drive_service.drive_drop_cycle(buffer, "starter")
    await asyncio.gather(*drive_service.tasks)
    await drive_service.drive_drop_cycle(buffer, "starter")
    assert not file.exists()
    await asyncio.gather(*drive_service.tasks)
    [row] = drive_service.drive_drop_rows("reader")
    assert row["state"] == "Done" and row["filed_path"] == "raw/trips/notes.txt"
    assert row["changed_pages"] == ["wiki/workshop.md"]
    job = drive_service.state.job(row["job"])
    message = drive_service.git.run(drive_service.git.repo("starter"), "show", "-s", "--format=%B", job["revision"])
    assert b"Principal: reader" in message and b"Client: drive:" in message
    duplicate = directory / "raw/duplicate.txt"
    duplicate.write_bytes(b"Synthetic new notes.\n")
    mocked.add(duplicate.stat().st_ino)
    next_drop = directory / "raw/next.txt"
    next_drop.write_bytes(b"Another synthetic source.\n")
    mocked.add(next_drop.stat().st_ino)
    with monkeypatch.context() as blocked:
        def forbid(*_args, **_kwargs):
            pytest.fail("An over-cap drop must not read bytes or fetch Git.")
        blocked.setattr(drive_drops, "capture", forbid)
        blocked.setattr(drive_service.git, "sync", forbid)
        for _ in range(3):
            report(drive_service, {})
            await drive_service.drive_drop_cycle(buffer, "starter")
    rows = {entry["path"]: entry for entry in drive_service.drive_drop_rows("reader")}
    assert rows["raw/duplicate.txt"]["state"] == "Waiting" and duplicate.exists()
    held = buffer.drive._drop_retirements(buffer.number, "hold")
    before = set(held.iterdir())
    report(drive_service, {})
    result = await drive_service.drive_ingest_now("reader", rows["raw/duplicate.txt"]["selector"])
    assert result["state"] == "Duplicate" and not duplicate.exists()
    assert set(held.iterdir()) == before
    assert not list(buffer.drive._drop_retirements(buffer.number, "recovery").iterdir())
    assert rows["raw/next.txt"]["state"] == "Waiting" and rows["raw/next.txt"]["can_ingest"]
    with pytest.raises((Denied, ValueError)):
        await drive_service.drive_ingest_now("owner", rows["raw/next.txt"]["selector"])
    report(drive_service, {})
    await drive_service.drive_ingest_now("reader", r"W:\starter\raw\next.txt")
    await asyncio.gather(*drive_service.tasks)
    await drive_service.drive_drop_cycle(buffer, "starter")
    assert drive_service.state.drive_ingest_count("reader") == 2
    assert drive_service.drive_drop_rows("reader")[0]["state"] == "Done"


async def test_dedup_reads_lfs_oid_without_fetching(drive_service):
    await drive_service.create("owner", "starter", "Starter handbook")
    commit(drive_service, "starter", "raw/legacy.txt", "Synthetic LFS content.")
    repo = drive_service.git.repo("starter")
    digest = drive_service.git.run(repo, "show", "HEAD:raw/legacy.txt").split(b"sha256:")[1].split(b"\n")[0].decode()
    assert accepted_digests(drive_service.git, repo, "HEAD", {})[digest] == "raw/legacy.txt"


async def test_folder_drop_blocks_projection_until_retired(drive_service, agent, monkeypatch):
    directory, buffer = await setup(drive_service, agent)
    settings = replace(drive_service.settings, drive_edit_quiet_seconds=0)
    monkeypatch.setattr(drive_service, "settings", settings)
    monkeypatch.setattr(buffer.drive, "settings", settings)
    bundle = directory / "raw/group"
    member = bundle / "nested/first.txt"
    make_drop(monkeypatch, member, b"Synthetic bundle member.")
    actual_lstat = type(bundle).lstat
    inode = bundle.stat().st_ino

    def device_lstat(path):
        info = actual_lstat(path)
        if info.st_ino == inode:
            return SimpleNamespace(**{key: 600001 if key == "st_uid" else getattr(info, key)
                                      for key in dir(info) if key.startswith("st_")})
        return info

    monkeypatch.setattr(type(bundle), "lstat", device_lstat)
    commit(drive_service, "starter", "raw/group/existing.txt", "Synthetic accepted original.")
    await drive_service.refresh_drive("starter")
    assert not (bundle / "existing.txt").exists()
    await drive_service.drive_drop_cycle(buffer, "starter")
    await asyncio.gather(*drive_service.tasks)
    await drive_service.drive_drop_cycle(buffer, "starter")
    await drive_service.refresh_drive("starter")
    [row] = drive_service.drive_drop_rows("reader")
    assert row["state"] == "Done" and row["filed_path"] == "raw/unfiled/group"
    assert (directory / "raw/unfiled/group/nested/first.txt").read_bytes() == b"Synthetic bundle member."
    assert (bundle / "existing.txt").exists()
    assert stat.S_IMODE(bundle.stat().st_mode) == 0o3770 and not member.exists()


async def test_raw_failure_oversize_ignore_and_open_report_rollout(drive_service, agent, monkeypatch):
    directory, buffer = await setup(drive_service, agent)
    agent.running = False
    clock = [drive_service.drive.control.stat().st_mtime + 1]
    monkeypatch.setattr("wiki_hub.drive.time.time", lambda: clock[0])
    commit(drive_service, "starter", ".gitignore", "raw/ignored.txt\n")
    await drive_service.refresh_drive("starter")
    file = directory / "raw/source.txt"
    inodes = make_drop(monkeypatch, file, b"Synthetic drop to retain.")
    for name in ("ignored.txt", "Thumbs.db", "large.txt"):
        other = directory / "raw" / name
        other.write_bytes(b"fixture")
        if name == "large.txt":
            with other.open("r+b") as stream:
                stream.truncate(32 * 1024 * 1024 + 1)
        inodes.add(other.stat().st_ino)
    report(drive_service, {})
    (drive_service.drive.control / "open-files.json").unlink()
    await drive_service.drive_drop_cycle(buffer, "starter")
    clock[0] += 45
    await drive_service.drive_drop_cycle(buffer, "starter")
    assert {row["state"] for row in drive_service.drive_drop_rows("reader")} == {"Waiting"}
    observed = drive_service.drive.control / "observed.tsv"
    observed.write_text("generation\t1\nagent\tdrive-agent/2\t" + "a" * 64 + "\n")
    os.utime(observed, (clock[0], clock[0]))
    clock[0] += drive_service.settings.drive_edit_quiet_seconds + 1
    await drive_service.drive_drop_cycle(buffer, "starter")
    assert not drive_service.state.jobs("starter")

    async def fail(*args, **kwargs):
        raise ContentError("Synthetic extraction failure.")

    assert {row["reason"] for row in drive_service.drive_drop_rows("reader")} == {
        "Waiting for the drive agent upgrade"}
    monkeypatch.setattr(drive_service, "extract_sources", fail)
    clock[0] += drive_service.settings.drive_edit_quiet_seconds + 1
    report(drive_service, {})
    for name in ("observed.tsv", "open-files.json"):
        os.utime(buffer.drive.control / name, (clock[0], clock[0]))
    await drive_service.drive_drop_cycle(buffer, "starter")
    await asyncio.gather(*drive_service.tasks)
    rows = {row["path"]: row for row in drive_service.drive_drop_rows("reader")}
    assert set(rows) == {"raw/large.txt", "raw/source.txt"}
    assert rows["raw/large.txt"]["state"] == "Skipped"
    assert rows["raw/source.txt"]["state"] == "Failed"
    assert "Synthetic extraction failure" in rows["raw/source.txt"]["reason"]
    await drive_service.drive_drop_cycle(buffer, "starter")
    assert file.exists() and len(drive_service.state.jobs("starter")) == 1


async def test_output_text_merge_binary_conflict_and_downgrade(drive_service, agent, monkeypatch):
    directory, buffer = await setup(drive_service, agent, "write")
    commit(drive_service, "starter", "output/report.txt", "one\ntwo\nthree\nfour\n")
    commit(drive_service, "starter", "output/chart.xlsx", "base\0")
    await drive_service.refresh_drive("starter")
    settings = replace(drive_service.settings, drive_edit_quiet_seconds=0)
    monkeypatch.setattr(buffer.drive, "settings", settings)
    (directory / "output/report.txt").write_text("ONE\ntwo\nthree\nfour\n")
    (directory / "output/chart.xlsx").write_bytes(b"local\0")
    commit(drive_service, "starter", "output/report.txt", "one\ntwo\nthree\nFOUR\n")
    commit(drive_service, "starter", "output/chart.xlsx", "accepted\0")
    result = await drive_service.publish_edits(buffer, "starter")
    assert result["published"] == ["output/report.txt"]
    [conflict] = result["conflicts"]
    assert conflict.startswith("output/chart (your file, conflict ") and conflict.endswith(").xlsx")
    assert (directory / conflict).read_bytes() == b"local\0"
    assert (directory / "output/chart.xlsx").read_bytes() == b"accepted\0"
    assert (directory / "output/report.txt").read_text() == "ONE\ntwo\nthree\nFOUR\n"
    (directory / "output/unpublished.txt").write_text("Synthetic private output.")
    await drive_service.share("owner", "starter", "reader", "contribute")
    assert not (directory / "output/unpublished.txt").exists()
    assert stat.S_IMODE((directory / "output").stat().st_mode) == 0o755
    assert not await drive_service.publish_edits(buffer, "starter", force=True)


async def test_nested_folder_drop_is_one_exact_bundle(drive_service, agent, monkeypatch):
    directory, buffer = await setup(drive_service, agent)
    settings = replace(drive_service.settings, drive_edit_quiet_seconds=0)
    monkeypatch.setattr(drive_service, "settings", settings)
    monkeypatch.setattr(buffer.drive, "settings", settings)
    commit(drive_service, "starter", "raw/trips/accepted.txt", "Accepted source.")
    await drive_service.refresh_drive("starter")
    bundle = directory / "raw/trips/Visit.2026"
    member = bundle / "notes/first.txt"
    owned = make_drop(monkeypatch, member, b"Synthetic nested bundle member.")
    first_inode = member.stat().st_ino
    second = bundle / "second.txt"
    second.write_bytes(b"Another original in the same folder.")
    owned.add(second.stat().st_ino)
    await drive_service.drive_drop_cycle(buffer, "starter")
    await asyncio.gather(*drive_service.tasks)
    await drive_service.drive_drop_cycle(buffer, "starter")
    await drive_service.refresh_drive("starter")
    [row] = drive_service.drive_drop_rows("reader")
    assert row["state"] == "Done" and row["filed_path"] == "raw/trips/Visit.2026"
    job = drive_service.state.public_job(row["job"])
    assert job["placement"] == {"mode": "exact", "folder": "raw/trips"}
    assert member.read_bytes() == b"Synthetic nested bundle member."
    assert second.read_bytes() == b"Another original in the same folder."
    assert member.stat().st_ino != first_inode
    for folder in (bundle, member.parent):
        assert stat.S_IMODE(folder.stat().st_mode) == 0o3770
    assert member.samefile(buffer.drive.shared / "starter/raw/trips/Visit.2026/notes/first.txt")


async def test_static_status_shows_live_phases_and_links(drive_service, agent, monkeypatch):
    directory, buffer = await setup(drive_service, agent)
    settings = replace(drive_service.settings, drive_edit_quiet_seconds=0)
    monkeypatch.setattr(drive_service, "settings", settings)
    monkeypatch.setattr(buffer.drive, "settings", settings)
    drop = directory / "raw/source & notes.txt"
    make_drop(monkeypatch, drop, b"Synthetic new source.")
    reading, finish_reading, filing, finish_filing = (asyncio.Event() for _ in range(4))
    extract, run = drive_service.extract_sources, drive_service.runner

    async def extract_paused(*args, **kwargs):
        reading.set()
        await finish_reading.wait()
        return await extract(*args, **kwargs)

    async def run_paused(*args):
        filing.set()
        await finish_filing.wait()
        return await run(*args)

    monkeypatch.setattr(drive_service, "extract_sources", extract_paused)
    monkeypatch.setattr(drive_service, "runner", run_paused)
    await drive_service.drive_drop_cycle(buffer, "starter")
    page = directory.parent / "Wiki status.html"
    try:
        await asyncio.wait_for(reading.wait(), 10)
        await drive_service._write_drive_status(buffer.drive, buffer.number, buffer.subject)
        assert "Reading" in page.read_text()
        finish_reading.set()
        await asyncio.wait_for(filing.wait(), 10)
        await drive_service._write_drive_status(buffer.drive, buffer.number, buffer.subject)
        assert "Filing and updating pages" in page.read_text()
    finally:
        finish_reading.set()
        finish_filing.set()
        await asyncio.gather(*drive_service.tasks)
    await drive_service.drive_drop_cycle(buffer, "starter")
    def forbid_diff(*_args):
        pytest.fail("A completed drop already has its changed pages.")
    monkeypatch.setattr(drive_service, "_drive_changed_pages", forbid_diff)
    for _ in range(2):
        await drive_service._write_drive_status(buffer.drive, buffer.number, buffer.subject)
    content = page.read_text()
    assert "Done" in content and "source &amp; notes.txt" in content
    assert './starter/raw/unfiled/source%20%26%20notes.txt' in content
    assert './starter/wiki/workshop.md' in content
    assert "/drive/job?id=" in content


def test_status_links_keep_selector_through_sign_in():
    from wiki_hub.web import local_return

    path = "/drive/status?path=wp1%2Fstarter%2Fraw%2Fsource+%26+notes.txt"
    assert local_return(path) == path
    assert local_return("/drive/job?id=synthetic") == "/drive/job?id=synthetic"
    assert local_return("//example.test/drive/status?path=here") == "/"
    assert local_return("/drive/status?path=a&path=b") == "/drive/status"


async def test_permission_denials_stay_visible_without_retrying_unchanged_files(drive_service, agent, monkeypatch):
    directory, buffer = await setup(drive_service, agent, "write")
    agent.running = False
    settings = replace(drive_service.settings, drive_edit_quiet_seconds=0)
    monkeypatch.setattr(drive_service, "settings", settings)
    monkeypatch.setattr(buffer.drive, "settings", settings)
    raw = directory / "raw/blocked.txt"
    page = directory / "wiki/blocked.md"
    make_drop(monkeypatch, raw, b"Synthetic source")
    page.write_text("# Synthetic page\n")
    (directory / "wiki/working.md").write_text("# This page still publishes\n")
    report(drive_service, {})
    attempts = []

    def forbid_capture(*_args):
        attempts.append("raw")
        raise PermissionError

    read = drive.read_beneath

    def deny_page(root, path, *args, **kwargs):
        if path == "wiki/blocked.md":
            attempts.append("wiki")
            raise PermissionError
        return read(root, path, *args, **kwargs)

    monkeypatch.setattr(drive_drops, "capture", forbid_capture)
    monkeypatch.setattr(drive, "read_beneath", deny_page)
    result = await drive_service.drive_edit_cycle(force=True)
    assert result[0]["published"] == ["wiki/working.md"]
    await asyncio.gather(*drive_service.tasks)
    before = list(attempts)
    for _ in range(2):
        await drive_service.drive_edit_cycle(force=True)
    assert attempts == before
    status = await drive_service.drive_status("reader")
    assert status["drops"][0]["state"] == "Failed"
    assert status["drops"][0]["reason"] == PERMISSION_DENIED
    assert status["wikis"][0]["pages_needing_attention"] == {"wiki/blocked.md": PERMISSION_DENIED}
    html = (directory.parent / "Wiki status.html").read_text()
    assert html.count(PERMISSION_DENIED) == 2
    assert raw.exists() and page.exists()


async def test_retirement_expires_only_while_the_verified_bytes_remain_unchanged(drive_service, agent, monkeypatch):
    directory, buffer = await setup(drive_service, agent)
    agent.running = False
    settings = replace(drive_service.settings, drive_edit_quiet_seconds=0)
    monkeypatch.setattr(drive_service, "settings", settings)
    monkeypatch.setattr(buffer.drive, "settings", settings)
    first = directory / "raw/first.txt"
    inodes = make_drop(monkeypatch, first, b"First synthetic source.")
    second = directory / "raw/second.txt"
    second.write_bytes(b"Second synthetic source.")
    inodes.add(second.stat().st_ino)
    for _ in range(3):
        report(drive_service, {})
        await drive_service.drive_drop_cycle(buffer, "starter")
        await asyncio.gather(*drive_service.tasks)
    hold = buffer.drive._drop_retirements(buffer.number, "hold")
    contents = {path.read_bytes(): path for path in hold.glob("*/incoming")}
    assert set(contents) == {b"First synthetic source.", b"Second synthetic source."}
    buffer.drive.prune_drop_retirements(buffer.number, time.time() + HISTORY_SECONDS - 60)
    assert len(list(hold.iterdir())) == 2
    contents[b"Second synthetic source."].write_bytes(b"A later write through the retired inode.")
    buffer.drive.prune_drop_retirements(buffer.number, time.time() + HISTORY_SECONDS + 60)
    assert not list(hold.iterdir())
    [recovery] = buffer.drive._drop_retirements(buffer.number, "recovery").glob("*/incoming")
    assert recovery.read_bytes() == b"A later write through the retired inode."


@pytest.mark.parametrize("after_rename", [False, True])
async def test_late_bundle_members_remain_in_a_new_drop(drive_service, agent, monkeypatch, after_rename):
    directory, buffer = await setup(drive_service, agent)
    agent.running = False
    settings = replace(drive_service.settings, drive_edit_quiet_seconds=0)
    monkeypatch.setattr(drive_service, "settings", settings)
    monkeypatch.setattr(buffer.drive, "settings", settings)
    bundle = directory / "raw/bundle"
    member = bundle / "nested/accepted.txt"
    inodes = make_drop(monkeypatch, member, b"First synthetic original.")
    report(drive_service, {})
    await drive_service.drive_drop_cycle(buffer, "starter")
    await asyncio.gather(*drive_service.tasks)
    late_name = "late.txt"

    def add_late(folder):
        late = folder / late_name
        late.write_bytes(b"Late synthetic original.")
        inodes.add(late.stat().st_ino)

    if after_rename:
        verify = drive_drops.retired_matches

        def verify_with_addition(retired, drop, digests):
            if drop.bundle:
                add_late(retired)
            return verify(retired, drop, digests)

        monkeypatch.setattr(drive_drops, "retired_matches", verify_with_addition)
    else:
        add_late(bundle)
    report(drive_service, {})
    await drive_service.drive_drop_cycle(buffer, "starter")
    assert (bundle / late_name).read_bytes() == b"Late synthetic original."
    assert not member.exists()
    if after_rename:
        monkeypatch.setattr(drive_drops, "retired_matches", verify)
    for _ in range(2):
        report(drive_service, {})
        await drive_service.drive_drop_cycle(buffer, "starter")
        await asyncio.gather(*drive_service.tasks)
    assert {row["state"] for row in drive_service.drive_drop_rows("reader")} == {"Done"}
    repo = drive_service.git.sync(drive_service.state.wiki("starter"))
    raw = drive_service.git.run(repo, "ls-tree", "-r", "--name-only", "HEAD", "--", "raw")
    assert raw.count(b"/accepted.txt\n") == 1 and raw.count(b"/late.txt\n") == 1


async def test_legacy_agent_waits_for_fresh_open_file_report_and_publishes_text(drive_service, agent, monkeypatch):
    directory, buffer = await setup(drive_service, agent, "write")
    commit(drive_service, "starter", "output/old.bin", "Original\0")
    await drive_service.refresh_drive("starter")
    agent.running = False
    settings = replace(drive_service.settings, drive_edit_quiet_seconds=0)
    monkeypatch.setattr(drive_service, "settings", settings)
    monkeypatch.setattr(buffer.drive, "settings", settings)
    (directory / "output/new.bin").write_bytes(b"New binary\0")
    (directory / "output/old.bin").unlink()
    (directory / "output/notes.txt").write_text("Text output.\n")
    drop = directory / "raw/pending.txt"
    make_drop(monkeypatch, drop, b"Synthetic source.")
    report(drive_service, {})
    observed = buffer.drive.control / "observed.tsv"
    observed.write_text(observed.read_text().replace("drive-agent/3", "drive-agent/2"))
    result = await drive_service.drive_edit_cycle(force=True)
    assert result[0]["published"] == ["output/notes.txt"]
    await asyncio.gather(*drive_service.tasks)
    status = await drive_service.drive_status("reader")
    assert status["drops"][0]["reason"] == "Waiting for the drive agent upgrade"
    assert status["wikis"][0]["pages_needing_attention"] == {
        "output/new.bin": "Waiting for the drive agent upgrade",
        "output/old.bin": "Waiting for the drive agent upgrade",
    }
    locks = buffer.drive.control / "open-files.json"
    report(drive_service, {})
    os.utime(locks, (time.time() - 20,) * 2)
    assert await drive_service.drive_edit_cycle() == []
    assert drop.exists()
    report(drive_service, {})
    result = await drive_service.publish_edits(buffer, "starter")
    assert result["published"] == ["output/new.bin", "output/old.bin"]
    report(drive_service, {})
    await drive_service.drive_drop_cycle(buffer, "starter")
    await asyncio.gather(*drive_service.tasks)
    assert drive_service.state.drive_ingest_count("reader") == 1


async def test_cycle_isolates_drop_scan_and_status_errors_per_person(drive_service, agent, monkeypatch, caplog):
    directory, buffer = await setup(drive_service, agent, "write")
    await drive_service.add_drive_device("owner", "Synthetic desktop")
    owner = person(drive_service, "owner")
    await drive_service.refresh_drive("private")
    first = directory / "wiki/first.md"
    second = view(drive_service.settings, drive_service, "owner") / "private/wiki/second.md"
    first.write_text("# First person\n")
    second.write_text("# Second person\n")
    cycle, status = drive_service.drive_drop_cycle, drive_service._write_drive_status

    async def drop_scan(edit_buffer, slug, **kwargs):
        if edit_buffer.number == buffer.number:
            raise OSError("Synthetic drop error")
        await cycle(edit_buffer, slug, **kwargs)

    async def write_status(drive, number, subject):
        if number != owner:
            raise OSError("Synthetic status error")
        await status(drive, number, subject)

    monkeypatch.setattr(drive_service, "drive_drop_cycle", drop_scan)
    monkeypatch.setattr(drive_service, "_write_drive_status", write_status)
    results = await drive_service.drive_edit_cycle(force=True)
    assert {path for result in results for path in result["published"]} == {"wiki/first.md", "wiki/second.md"}
    assert {"Drop scan", "Status page write"} <= {
        row["path"] for row in drive_service.drive_attention_rows("reader")}
    assert "Drive Drop scan failed" in caplog.text and "Drive Status page write failed" in caplog.text
    await asyncio.gather(*drive_service.tasks)


async def test_joint_deletion_of_last_output_file_allows_page_publication(drive_service, agent, monkeypatch):
    directory, buffer = await setup(drive_service, agent, "write")
    commit(drive_service, "starter", "output/report.txt", "Only output file.\n")
    await drive_service.refresh_drive("starter")
    monkeypatch.setattr(buffer.drive, "settings", replace(drive_service.settings, drive_edit_quiet_seconds=0))
    (directory / "output/report.txt").unlink()
    (directory / "wiki/index.md").write_text("# Edited on the drive\n")

    repo = drive_service.git.sync(drive_service.state.wiki("starter"))
    drive_service.git.run(repo, "rm", "--", "output/report.txt")
    drive_service.git.run(repo, "commit", "-m", "Remove the last output file")
    drive_service.git.run(repo, "push", "origin", "HEAD:main")

    await drive_service.publish_edits(buffer, "starter")
    page = await drive_service.read_page("owner", "starter", "wiki/index.md")
    assert page["content"] == "# Edited on the drive\n"
    assert not (directory / "output/report.txt").exists()
    assert "output/report.txt" not in buffer.drive.view_state(buffer.number, "starter")["base"]


async def test_eight_hex_char_folder_drop_is_discovered_while_eight_hex_file_is_ignored(
    drive_service, agent, monkeypatch
):
    directory, buffer = await setup(drive_service, agent)
    dated_file = directory / "raw/20260405/notes.txt"
    inodes = make_drop(monkeypatch, dated_file, b"Synthetic dated folder drop.\n")
    nested_dir = directory / "raw/trip/20260407"
    nested_dir.mkdir(parents=True, exist_ok=True)
    nested_file = nested_dir / "receipt.txt"
    nested_file.write_bytes(b"Synthetic nested dated folder drop.\n")
    inodes.update({(directory / "raw/trip").stat().st_ino, nested_dir.stat().st_ino, nested_file.stat().st_ino})
    hex_file = directory / "raw/20260406"
    hex_file.write_bytes(b"Synthetic Office temp file.\n")
    inodes.add(hex_file.stat().st_ino)
    revision = drive_service.git.revision(drive_service.git.repo("starter"))
    drops = drive_drops.discover(buffer.drive, buffer.number, "starter", revision)
    assert "raw/20260405" in drops
    assert drops["raw/20260405"].bundle is True
    assert drops["raw/20260405"].problem is None
    assert "raw/20260405/notes.txt" in drops["raw/20260405"].entries
    assert "raw/trip" in drops
    assert drops["raw/trip"].problem is None
    assert "raw/trip/20260407/receipt.txt" in drops["raw/trip"].entries
    assert "raw/20260406" not in drops
