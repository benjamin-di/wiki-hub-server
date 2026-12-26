"""Network drive: per-person views, editable pages, attributed publication and device accounts."""
import asyncio
import base64
import json
import os
import stat
import time
from dataclasses import replace

import pytest
from conftest import LocalForgejo

from wiki_hub.drive import BUILD_XATTR, PERSON_GID_BASE, DriveError, DriveUnavailable, EditBuffer, read_acl_groups
from wiki_hub.service import Denied, Service

pytestmark = pytest.mark.skipif(not hasattr(os, "setxattr"), reason="Linux ACL support is required")


class FakeAgent:
    """Applies accounts.tsv like the Samba agent: consumes secrets and reports state."""

    def __init__(self, control):
        self.control = control
        self.passdb = {}
        self.connected = set()
        self.running = True

    def apply(self):
        desired = self.control / "accounts.tsv"
        if not desired.exists():
            return
        generation, wanted = None, {}
        for line in desired.read_text().splitlines():
            fields = line.split("\t")
            if fields[0] == "generation":
                generation = int(fields[1])
            elif fields[0] == "device":
                wanted[fields[2]] = fields[4]
        for account, state in wanted.items():
            secret = self.control / "secrets" / account
            if secret.exists():
                self.passdb[account] = secret.read_text().strip()
                secret.unlink()
            if account in self.passdb and state == "disabled":
                self.connected.discard(account)
        for account in set(self.passdb) - set(wanted):
            del self.passdb[account]
            self.connected.discard(account)
        lines = [f"generation\t{generation}", "agent\tdrive-agent/3\t" + "a" * 64] + [
            f"device\t{account}\t1\t{int(wanted.get(account) == 'active')}\t{int(account in self.connected)}"
            for account in sorted(self.passdb)]
        temporary = self.control / ".observed"
        temporary.write_text("\n".join(lines) + "\n")
        temporary.replace(self.control / "observed.tsv")
        locks = self.control / ".open-files"
        locks.write_text('{"contract": "drive-agent/3", "files": []}')
        locks.replace(self.control / "open-files.json")

    async def run(self):
        while self.running:
            self.apply()
            await asyncio.sleep(0.02)


@pytest.fixture
def drive_settings(settings, tmp_path):
    return replace(settings, upload_limit=1024 * 1024, drive_dir=tmp_path / "drive",
                   drive_control_dir=tmp_path / "control", drive_server="files.example.test",
                   drive_confirm_seconds=1, drive_inbox_share="inbox")


@pytest.fixture
def drive_service(drive_settings, tmp_path):
    async def runner(work, _job, raw, reference):
        (work / "wiki/workshop.md").write_text(
            f"# Workshop\n\nOpens at 09:30.\n\nSource: [{raw}](../{raw})\n\nReference: [{reference}](../{reference})\n")

    return Service(drive_settings, LocalForgejo(tmp_path), runner=runner)


@pytest.fixture
async def agent(drive_settings):
    fake = FakeAgent(drive_settings.drive_control_dir)
    task = asyncio.create_task(fake.run())
    yield fake
    fake.running = False
    await task


def person(service, subject):
    return next(p["number"] for p in service.state.drive_people() if p["subject"] == subject)


def view(settings, service, subject):
    return settings.drive_dir / "views" / f"wp{person(service, subject)}"


def commit(service, slug, path, text, message="Accepted change"):
    """An accepted change made outside the drive (another writer's Git copy)."""
    repo = service.git.sync(service.state.wiki(slug))
    (repo / path).parent.mkdir(parents=True, exist_ok=True)
    (repo / path).write_text(text)
    service.git.run(repo, "add", "--all")
    service.git.run(repo, "commit", "-m", message)
    service.git.run(repo, "push", "origin", "HEAD:main")


async def accepted(service, slug, path):
    return (await service.read_page("owner", slug, path))["content"]


async def prepare(service, agent):
    await service.create("owner", "starter", "Starter handbook")
    await service.create("owner", "private", "Private")
    await service.share("owner", "starter", "reader", "read")
    credential = await service.add_drive_device("reader", "Laptop")
    for slug in ("starter", "private"):
        await service.refresh_drive(slug)
    return credential


async def test_people_see_only_readable_wikis_as_read_only_links(drive_service, agent, drive_settings):
    credential = await prepare(drive_service, agent)
    assert credential["username"] == "wd1" and len(credential["password"]) >= 40
    assert agent.passdb["wd1"] == credential["password"]
    assert not list((drive_settings.drive_control_dir / "secrets").iterdir())
    root = view(drive_settings, drive_service, "reader")
    assert sorted(p.name for p in root.iterdir()) == ["AGENTS.md", "Wiki status.html", "starter"]
    assert read_acl_groups(root) == {person(drive_service, "reader")}
    assert stat.S_IMODE(os.stat(root).st_mode) & 0o007 == 0
    index = root / "starter" / "wiki" / "index.md"
    shared = drive_settings.drive_dir / "shared" / "starter" / "wiki" / "index.md"
    assert index.read_text().startswith("# Starter handbook")
    assert stat.S_IMODE(index.stat().st_mode) == 0o444 and index.stat().st_ino == shared.stat().st_ino
    assert "Starter handbook" in (root / "starter" / "desktop.ini").read_bytes().decode("utf-16-le")
    assert stat.S_IMODE((root / "starter" / "AGENTS.md").stat().st_mode) == 0o444
    status = await drive_service.drive_status("reader")
    assert [(w["slug"], w["pages"]) for w in status["wikis"]] == [("starter", "read")]
    # Shared trees are never served directly.
    assert stat.S_IMODE(os.stat(drive_settings.drive_dir / "shared").st_mode) == 0o700


async def test_unshare_withdraws_the_wiki_and_held_folders_stop_resolving(drive_service, agent, drive_settings):
    await prepare(drive_service, agent)
    live = view(drive_settings, drive_service, "reader") / "starter"
    handle = os.open(live / "wiki", os.O_RDONLY | os.O_DIRECTORY)
    try:
        await drive_service.share("owner", "starter", "reader", "none")
        assert not live.exists()
        assert os.fstat(handle).st_nlink == 0
        with pytest.raises(FileNotFoundError):
            os.open("index.md", os.O_RDONLY, dir_fd=handle)
    finally:
        os.close(handle)
    await drive_service.share("owner", "starter", "reader", "read")
    assert (live / "wiki" / "index.md").exists()


async def test_copy_policy_and_suspension_control_the_drive(drive_service, agent, drive_settings):
    await prepare(drive_service, agent)
    live = view(drive_settings, drive_service, "reader") / "starter"
    reader = person(drive_service, "reader")
    await drive_service.user_settings("owner", "reader", False)
    assert not live.exists()
    await drive_service.user_settings("owner", "reader", True)
    assert live.exists()
    await drive_service.wiki_settings("owner", "starter", False)
    assert not live.exists()
    await drive_service.wiki_settings("owner", "starter", True)
    await drive_service.user_status("owner", "reader", True)
    assert not live.exists()
    accounts = (drive_settings.drive_control_dir / "accounts.tsv").read_text()
    assert f"device\t600001\twd1\t{PERSON_GID_BASE + reader}\tdisabled" in accounts
    await drive_service.user_status("owner", "reader", False)
    assert live.exists() and "\tactive" in (drive_settings.drive_control_dir / "accounts.tsv").read_text()


async def test_failed_drive_revocation_keeps_changes_pending(drive_service, agent, monkeypatch):
    await prepare(drive_service, agent)

    def broken(*_args):
        raise OSError("synthetic filesystem failure")

    monkeypatch.setattr(drive_service.drive, "withdraw", broken)
    for change in (drive_service.share("owner", "starter", "reader", "none"),
                   drive_service.wiki_settings("owner", "starter", False),
                   drive_service.user_settings("owner", "reader", False),
                   drive_service.user_status("owner", "reader", True)):
        with pytest.raises(DriveError):
            await change
    assert (await drive_service.access("owner", "starter"))["grants"][0]["pending"] == 1
    assert (await drive_service.wiki_settings("owner", "starter"))["pending"] is True
    assert (await drive_service.user_settings("owner", "reader"))["pending"] is True
    assert (await drive_service.user_status("owner", "reader"))["pending"] is True
    with pytest.raises(Denied):
        await drive_service.pages("reader", "starter")


async def test_revoking_last_device_removes_account_and_view(drive_service, agent, drive_settings):
    credential = await prepare(drive_service, agent)
    second = await drive_service.add_drive_device("reader", "Desktop")
    root = view(drive_settings, drive_service, "reader")
    first = await drive_service.revoke_drive_device("reader", credential["device"]["id"])
    assert first == {"id": credential["device"]["id"], "revoked": True, "pending": False}
    assert "wd1" not in agent.passdb and (root / "starter").exists()
    with pytest.raises(Denied):
        await drive_service.revoke_drive_device("someone", second["device"]["id"])
    assert (await drive_service.revoke_drive_device("owner", second["device"]["id"]))["pending"] is False
    assert not (root / "starter").exists() and agent.passdb == {}
    await drive_service._prune_drive_people()
    assert not root.exists()


async def test_new_revision_projects_originals_and_relinks_views(drive_service, agent, drive_settings):
    await prepare(drive_service, agent)
    await drive_service.share("owner", "starter", "reader", "contribute")
    shared = drive_settings.drive_dir / "shared" / "starter"
    index_inode = os.stat(shared / "wiki" / "index.md").st_ino
    original = b"Synthetic workshop schedule: opens at 09:30.\n"
    job = await drive_service.ingest("reader", "starter", "schedule.txt", base64.b64encode(original).decode())
    await asyncio.gather(*drive_service.tasks)
    await drive_service.refresh_drive("starter")
    live = view(drive_settings, drive_service, "reader") / "starter"
    raw = live / (await drive_service.job("reader", job["id"]))["filed_path"]
    assert raw.read_bytes() == original and stat.S_IMODE(raw.stat().st_mode) == 0o444
    assert (live / "wiki" / "workshop.md").exists()
    assert os.stat(shared / "wiki" / "index.md").st_ino == index_inode
    store = [p for p in (drive_settings.drive_dir / "lfs" / "starter").rglob("*") if p.is_file()]
    assert len(store) == 1 and store[0].stat().st_ino == raw.stat().st_ino


async def test_inconsistent_manifest_forces_a_complete_rebuild(drive_service, agent, drive_settings):
    await prepare(drive_service, agent)
    shared = drive_settings.drive_dir / "shared" / "starter"
    os.setxattr(shared, BUILD_XATTR, b"unrelated")
    inode = os.stat(shared / "wiki" / "index.md").st_ino
    await drive_service.refresh_drive("starter")
    assert os.stat(shared / "wiki" / "index.md").st_ino != inode
    live = view(drive_settings, drive_service, "reader") / "starter" / "wiki" / "index.md"
    assert live.stat().st_ino == (shared / "wiki" / "index.md").stat().st_ino


async def test_files_explorer_would_act_on_are_not_projected(drive_service, agent, drive_settings, caplog):
    await prepare(drive_service, agent)
    for name in ("wiki/Desktop.INI", "wiki/notes/shortcut.lnk", "wiki/site.url", "wiki/ok.md"):
        commit(drive_service, "starter", name, "[.ShellClassInfo]\nIconResource=\\\\host.example.test\\x\n")
    await drive_service.refresh_drive("starter")
    live = view(drive_settings, drive_service, "reader") / "starter" / "wiki"
    assert (live / "ok.md").exists()
    assert not any((live / name).exists() for name in ("Desktop.INI", "notes/shortcut.lnk", "site.url"))
    # A periodic refresh at the same revision neither lists the tree again nor repeats warnings.
    caplog.clear()
    await drive_service.refresh_drive("starter")
    assert "Explorer would act on" not in caplog.text


# Editable pages -------------------------------------------------------------


async def writer(service, agent, role="write"):
    await prepare(service, agent)
    await service.share("owner", "starter", "reader", role)
    return person(service, "reader")


async def test_only_writers_get_a_private_writable_copy_of_pages(drive_service, agent, drive_settings):
    number = await writer(drive_service, agent, role="contribute")
    live = view(drive_settings, drive_service, "reader") / "starter"
    assert stat.S_IMODE((live / "wiki" / "index.md").stat().st_mode) == 0o444
    await drive_service.share("owner", "starter", "reader", "write")
    page = live / "wiki" / "index.md"
    shared = drive_settings.drive_dir / "shared" / "starter" / "wiki" / "index.md"
    assert page.stat().st_ino != shared.stat().st_ino
    assert read_acl_groups(page) == {number} and read_acl_groups(live / "wiki") == {number}
    assert os.getxattr(live / "wiki", "system.posix_acl_default")
    # The wiki folder is read-only and originals are in a sticky drop folder.
    assert read_acl_groups(live) == set() and stat.S_IMODE(os.stat(live).st_mode) == 0o755
    assert stat.S_IMODE(os.stat(live / "raw").st_mode) == 0o3770
    assert (await drive_service.drive_status("reader"))["wikis"][0]["pages"] == "write"
    # Archiving withdraws all content views, including existing readers.
    await drive_service.archive("owner", "starter", True)
    assert not live.exists()
    assert (await drive_service.drive_status("reader"))["wikis"] == []


async def test_saved_page_is_published_as_the_writer_after_a_quiet_period(drive_service, agent, drive_settings):
    await writer(drive_service, agent)
    page = view(drive_settings, drive_service, "reader") / "starter" / "wiki" / "index.md"
    page.write_text("# Starter handbook\n\nEdited in Explorer.\n")
    assert await drive_service.drive_edit_cycle() == []
    status = await drive_service.drive_status("reader")
    assert status["wikis"][0]["unpublished_pages"] == ["wiki/index.md"]
    [result] = await drive_service.drive_edit_cycle(force=True)
    assert result["published"] == ["wiki/index.md"] and result["revision"]
    assert "Edited in Explorer." in await accepted(drive_service, "starter", "wiki/index.md")
    history = await drive_service.history("owner", "starter")
    assert history[0]["message"] == "Edit wiki pages from the network drive"
    repo = drive_service.git.sync(drive_service.state.wiki("starter"))
    assert b"Principal: reader" in drive_service.git.run(repo, "log", "-1", "--format=%B")
    job = drive_service.state.job(result["job"])
    assert job["kind"] == "drive-edit" and job["status"] == "completed" and job["subject"] == "reader"
    await asyncio.gather(*drive_service.tasks)
    assert await drive_service.drive_edit_cycle(force=True) == []


async def test_non_page_files_in_wiki_do_not_ingest(drive_service, agent, drive_settings):
    await writer(drive_service, agent)
    live = view(drive_settings, drive_service, "reader") / "starter"
    (live / "wiki" / "report.pdf").write_bytes(b"%PDF-1.4 synthetic")
    (live / "wiki" / "~$draft.md").write_text("lock file")
    (live / "wiki" / ".index.md.swp").write_text("swap")
    assert await drive_service.drive_edit_cycle(force=True) == []
    status = (await drive_service.drive_status("reader"))["wikis"][0]
    assert status["not_published"] == ["wiki/report.pdf"] and status["unpublished_pages"] == []
    assert not drive_service.state.jobs("starter")
    assert "report.pdf" not in str(drive_service.git.list_files(drive_service.git.sync(
        drive_service.state.wiki("starter"))))


async def test_non_overlapping_edits_merge_with_newer_accepted_changes(drive_service, agent, drive_settings):
    await writer(drive_service, agent)
    commit(drive_service, "starter", "wiki/notes.md", "one\ntwo\nthree\nfour\nfive\n")
    await drive_service.refresh_drive("starter")
    page = view(drive_settings, drive_service, "reader") / "starter" / "wiki" / "notes.md"
    assert page.read_text().startswith("one")
    page.write_text("ONE\ntwo\nthree\nfour\nfive\n")
    commit(drive_service, "starter", "wiki/notes.md", "one\ntwo\nthree\nfour\nFIVE\n")
    [result] = await drive_service.drive_edit_cycle(force=True)
    assert result["conflicts"] == []
    assert await accepted(drive_service, "starter", "wiki/notes.md") == "ONE\ntwo\nthree\nfour\nFIVE\n"
    assert page.read_text() == "ONE\ntwo\nthree\nfour\nFIVE\n"


async def test_conflicting_edit_is_kept_as_a_copy_and_never_published(drive_service, agent, drive_settings):
    await writer(drive_service, agent)
    commit(drive_service, "starter", "wiki/notes.md", "status: draft\n")
    await drive_service.refresh_drive("starter")
    folder = view(drive_settings, drive_service, "reader") / "starter" / "wiki"
    (folder / "notes.md").write_text("status: mine\n")
    commit(drive_service, "starter", "wiki/notes.md", "status: theirs\n")
    [result] = await drive_service.drive_edit_cycle(force=True)
    assert result["revision"] is None and len(result["conflicts"]) == 1
    copy = folder.parent / result["conflicts"][0]
    assert copy.read_text() == "status: mine\n" and (folder / "notes.md").read_text() == "status: theirs\n"
    assert await accepted(drive_service, "starter", "wiki/notes.md") == "status: theirs\n"
    job = drive_service.state.job(result["job"])
    assert job["status"] == "failed" and "conflict" in job["error"]
    kept = list((drive_settings.state_dir / "drive-unpublished").rglob("*conflict*"))
    assert kept and kept[0].read_text() == "status: mine\n"
    assert await drive_service.drive_edit_cycle(force=True) == []
    status = (await drive_service.drive_status("reader"))["wikis"][0]
    assert status["conflict_copies"] == result["conflicts"]
    assert status["recent_publications"][0]["id"] == result["job"]
    assert status["recent_publications"][0]["error"] == job["error"]


async def test_deleting_a_page_publishes_and_accepted_changes_follow(drive_service, agent, drive_settings):
    await writer(drive_service, agent)
    commit(drive_service, "starter", "wiki/old.md", "old\n")
    commit(drive_service, "starter", "wiki/keep.md", "keep\n")
    await drive_service.refresh_drive("starter")
    folder = view(drive_settings, drive_service, "reader") / "starter" / "wiki"
    (folder / "old.md").unlink()
    (folder / "keep.md").write_text("keep, edited\n")
    commit(drive_service, "starter", "wiki/other.md", "accepted elsewhere\n")
    await drive_service.refresh_drive("starter")
    # Accepted changes arrive while the person's unpublished edits stay.
    assert (folder / "other.md").read_text() == "accepted elsewhere\n"
    assert (folder / "keep.md").read_text() == "keep, edited\n" and not (folder / "old.md").exists()
    [result] = await drive_service.drive_edit_cycle(force=True)
    assert result["published"] == ["wiki/keep.md", "wiki/old.md"]
    files = drive_service.git.list_files(drive_service.git.sync(drive_service.state.wiki("starter")))
    assert "wiki/old.md" not in files and await accepted(drive_service, "starter", "wiki/keep.md") == "keep, edited\n"


async def test_losing_write_access_keeps_unpublished_edits(drive_service, agent, drive_settings):
    await writer(drive_service, agent)
    page = view(drive_settings, drive_service, "reader") / "starter" / "wiki" / "index.md"
    page.write_text("# Unpublished\n")
    await drive_service.share("owner", "starter", "reader", "read")
    assert stat.S_IMODE(page.stat().st_mode) == 0o444 and page.read_text().startswith("# Starter handbook")
    kept = [p for p in (drive_settings.state_dir / "drive-unpublished").rglob("index.md")]
    assert kept and kept[0].read_text() == "# Unpublished\n"
    assert await drive_service.drive_edit_cycle(force=True) == []
    assert (await accepted(drive_service, "starter", "wiki/index.md")).startswith("# Starter handbook")


async def test_unconfirmed_device_is_revoked_and_its_secret_removed(drive_service, drive_settings):
    await drive_service.create("owner", "starter", "Starter")
    with pytest.raises(DriveUnavailable):
        await drive_service.add_drive_device("owner", "Desktop")
    assert not list((drive_settings.drive_control_dir / "secrets").iterdir())
    device = drive_service.state.drive_devices("owner")[0]
    assert device["revoked"] == 1
    assert "device\t" not in (drive_settings.drive_control_dir / "accounts.tsv").read_text()


async def test_agents_and_disabled_servers_have_no_drive(drive_service, service, agent):
    await drive_service.create("owner", "starter", "Starter")
    for operation in (drive_service.drive_status("agent:abc"), drive_service.add_drive_device("agent:abc", "x")):
        with pytest.raises(Denied):
            await operation
    with pytest.raises(Exception, match="does not offer a network drive"):
        await service.drive_status("owner")
    with pytest.raises(Denied):
        await drive_service.drive_devices("reader", "owner")


async def test_device_count_is_bounded(drive_service, agent, monkeypatch):
    import wiki_hub.service as module

    monkeypatch.setattr(module, "MAX_DRIVE_DEVICES", 1)
    await drive_service.add_drive_device("owner", "One")
    with pytest.raises(Exception, match="limit is 1"):
        await drive_service.add_drive_device("owner", "Two")


async def test_restart_revokes_devices_whose_enrolment_never_finished(drive_settings, tmp_path):
    first = Service(drive_settings, LocalForgejo(tmp_path))
    device = first.state.add_drive_device("drive-unfinished", "owner", "Laptop")
    first.drive.write_secret(device["number"], "x" * 43)
    second = Service(drive_settings, LocalForgejo(tmp_path))
    assert second.state.drive_device("drive-unfinished")["revoked"] == 1
    assert not (drive_settings.drive_control_dir / "secrets" / "wd1").exists()


async def test_status_reports_an_agent_that_stopped_applying_changes(drive_service, agent, drive_settings):
    await prepare(drive_service, agent)
    assert (await drive_service.drive_status("reader"))["file_server"] == "available"
    agent.running = False
    await asyncio.sleep(0.1)
    drive_service.state.drive_generation(bump=True)
    assert (await drive_service.drive_status("reader"))["file_server"] == "lagging"


async def test_inbox_is_partitioned_by_owner_and_revoked_agent_is_refused(drive_service, agent):
    service = drive_service
    await service.create("owner", "starter", "Starter")
    await service.share("owner", "starter", "reader", "contribute")
    intake = await service.add_workload_agent("owner", "Intake", "intake-reader", owner="reader")
    await service.share("owner", "starter", intake["id"], "contribute")
    own = await service.inbox("owner")
    other = await service.inbox(intake["id"])
    assert own["folder"] != other["folder"]
    assert other["wikis"] == ["starter"]
    path = service.drive.inbox / other["folder"]
    number = int(other["folder"][2:])
    assert read_acl_groups(path) == {number}
    assert os.getxattr(path, "system.posix_acl_default") == os.getxattr(path, "system.posix_acl_access")
    await service.revoke_agent("reader", intake["id"])
    with pytest.raises(Denied):
        await service.inbox(intake["id"])


async def test_inbox_is_offered_only_when_the_file_server_serves_it(drive_settings, tmp_path):
    service = Service(replace(drive_settings, drive_inbox_share=""), LocalForgejo(tmp_path))
    fake = FakeAgent(drive_settings.drive_control_dir)
    task = asyncio.create_task(fake.run())
    try:
        assert "inbox_unc" not in await service.drive_status("owner")
        await service.add_drive_device("owner", "Laptop")
        with pytest.raises(Exception, match="does not offer an inbox share"):
            await service.inbox("owner")
        assert not list((drive_settings.drive_dir / "inbox").iterdir())
    finally:
        fake.running = False
        await task


# Audit regressions ----------------------------------------------------------


async def test_a_save_during_publication_is_kept_and_published_next(drive_service, agent, drive_settings,
                                                                    monkeypatch):
    await writer(drive_service, agent)
    page = view(drive_settings, drive_service, "reader") / "starter" / "wiki" / "index.md"
    page.write_text("first save\n")
    push = drive_service.git._push_commit

    def save_while_pushing(*args, **kwargs):
        page.write_text("second save\n")
        return push(*args, **kwargs)

    monkeypatch.setattr(drive_service.git, "_push_commit", save_while_pushing)
    [first] = await drive_service.drive_edit_cycle(force=True)
    monkeypatch.undo()
    assert page.read_text() == "second save\n"
    assert await accepted(drive_service, "starter", "wiki/index.md") == "first save\n"
    [second] = await drive_service.drive_edit_cycle(force=True)
    assert second["revision"] and await accepted(drive_service, "starter", "wiki/index.md") == "second save\n"


async def test_invalid_pages_do_not_block_other_edits_or_repeat_jobs(drive_service, agent, drive_settings):
    await writer(drive_service, agent)
    folder = view(drive_settings, drive_service, "reader") / "starter" / "wiki"
    (folder / ".trash").mkdir()
    (folder / ".trash" / "old.md").write_text("deleted elsewhere\n")
    (folder / "latin.md").write_bytes("caf\xe9\n".encode("cp1252"))
    (folder / "good.md").write_text("good\n")
    (folder / os.fsdecode(b"caf\xe9.md")).write_text("name is not UTF-8\n")
    [result] = await drive_service.drive_edit_cycle(force=True)
    assert result["published"] == ["wiki/good.md"]
    assert await drive_service.drive_edit_cycle(force=True) == []
    assert len(drive_service.state.jobs("starter")) == 1
    status = (await drive_service.drive_status("reader"))["wikis"][0]
    assert sorted(status["pages_needing_attention"]) == ["wiki/caf\ufffd.md", "wiki/latin.md"]
    json.dumps(status, ensure_ascii=False).encode("utf-8")
    files = drive_service.git.list_files(drive_service.git.sync(drive_service.state.wiki("starter")))
    assert "wiki/latin.md" not in files and not any(".trash" in f for f in files)


async def test_a_link_swapped_in_for_a_page_is_never_read_or_published(drive_service, agent, drive_settings):
    await writer(drive_service, agent)
    secret = drive_settings.state_dir / "secret.txt"
    secret.write_text("STATE SECRET\n")
    page = view(drive_settings, drive_service, "reader") / "starter" / "wiki" / "index.md"
    page.unlink()
    page.symlink_to(secret)
    assert await drive_service.drive_edit_cycle(force=True) == []
    assert "STATE SECRET" not in await accepted(drive_service, "starter", "wiki/index.md")
    with pytest.raises(OSError):
        drive_service.drive.read_page(person(drive_service, "reader"), "starter", "wiki/index.md")


@pytest.mark.parametrize("linked", ["page", "wiki_folder"])
async def test_a_git_pushed_link_cannot_redirect_drive_publication(
        drive_service, agent, drive_settings, tmp_path, linked):
    import shutil

    await writer(drive_service, agent)
    outside = tmp_path / "outside-job"
    outside.mkdir()
    protected = outside / "draft.md"
    protected.write_text("Protected server file\n")
    if linked == "page":
        # Git blobs do not include the mode: a regular file and a symlink
        # can share an object ID, making the remote change look unchanged.
        commit(drive_service, "starter", "wiki/draft.md", str(protected))
        await drive_service.refresh_drive("starter")
    page = view(drive_settings, drive_service, "reader") / "starter/wiki/draft.md"
    page.write_text("Unpublished page edit\n")
    repo = drive_service.git.sync(drive_service.state.wiki("starter"))
    target = repo / ("wiki/draft.md" if linked == "page" else "wiki")
    if linked == "page":
        target.unlink()
        target.symlink_to(protected)
    else:
        shutil.rmtree(target)
        target.symlink_to(outside, target_is_directory=True)
    drive_service.git.run(repo, "add", "--all")
    drive_service.git.run(repo, "commit", "-m", "Direct Git push replaces content with a link")
    drive_service.git.run(repo, "push", "origin", "HEAD:main")
    revision = drive_service.git.revision(repo)

    assert await drive_service.drive_edit_cycle(force=True) == []
    assert protected.read_text() == "Protected server file\n"
    assert page.read_text() == "Unpublished page edit\n"
    assert drive_service.git.revision(drive_service.git.sync(drive_service.state.wiki("starter"))) == revision
    job = drive_service.state.jobs("starter")[0]
    assert job["status"] == "failed" and not job["candidate_revision"]


@pytest.mark.parametrize("blocked", ["wiki", "wiki/guides"])
async def test_unreadable_drive_folders_are_not_deletions(drive_service, agent, drive_settings, monkeypatch, blocked):
    await writer(drive_service, agent)
    commit(drive_service, "starter", "wiki/guides/keep.md", "Keep this accepted page.\n")
    await drive_service.refresh_drive("starter")
    number = person(drive_service, "reader")
    state = drive_service.drive.view_state(number, "starter")
    root = view(drive_settings, drive_service, "reader") / "starter"
    blocked_path = root / blocked
    if blocked != "wiki":
        (root / "wiki/index.md").unlink()
        (root / "wiki/new.md").write_text("An independent save.\n")
    scandir = os.scandir

    def unavailable(path):
        if os.fspath(path) == str(blocked_path):
            raise PermissionError(13, "Synthetic unreadable folder", str(blocked_path))
        return scandir(path)

    monkeypatch.setattr(os, "scandir", unavailable)
    scan = drive_service.drive.scan(number, "starter", state)
    if blocked == "wiki":
        assert scan["edits"] == {}
    else:
        assert set(scan["edits"]) == {"wiki/index.md", "wiki/new.md"}
        assert scan["edits"]["wiki/index.md"] is None and scan["edits"]["wiki/new.md"]
    assert blocked in scan["invalid"]
    assert state["base"]["wiki/guides/keep.md"]
    monkeypatch.undo()
    recovered = drive_service.drive.scan(number, "starter", state)
    assert not recovered["invalid"] and "wiki/guides/keep.md" not in recovered["edits"]


async def test_a_persons_file_where_a_folder_arrives_is_set_aside(drive_service, agent, drive_settings):
    await writer(drive_service, agent)
    folder = view(drive_settings, drive_service, "reader") / "starter" / "wiki"
    (folder / "guides").write_text("my notes without an extension\n")
    commit(drive_service, "starter", "wiki/guides/a.md", "accepted guide\n")
    await drive_service.refresh_drive("starter")
    assert (folder / "guides" / "a.md").read_text() == "accepted guide\n"
    kept = [p for p in folder.iterdir() if p.name.startswith("guides (your file, conflict")]
    assert kept and kept[0].read_text() == "my notes without an extension\n"
    await drive_service.share("owner", "starter", "someone", "read")


async def test_publication_waits_for_a_running_ingest_instead_of_blocking(drive_service, agent, drive_settings):
    await writer(drive_service, agent)
    (view(drive_settings, drive_service, "reader") / "starter" / "wiki" / "index.md").write_text("edit\n")
    async with drive_service.write_lock("starter"):
        assert await asyncio.wait_for(drive_service.drive_edit_cycle(force=True), 5) == []
    assert len(await drive_service.drive_edit_cycle(force=True)) == 1


async def test_uncertain_push_does_not_deadlock_and_cleans_its_worktree(drive_service, agent, drive_settings,
                                                                        monkeypatch):
    from wiki_hub.gitstore import GitError
    await writer(drive_service, agent)
    (view(drive_settings, drive_service, "reader") / "starter" / "wiki" / "index.md").write_text("edit\n")

    def lost_reply(wiki, repo, work, base, prepared=None, **_kwargs):
        prepared("0" * 40)
        raise GitError("synthetic lost push reply")

    monkeypatch.setattr(drive_service.git, "_push_commit", lost_reply)
    assert await asyncio.wait_for(drive_service.drive_edit_cycle(force=True), 20) == []
    job = drive_service.state.jobs("starter")[0]
    assert job["kind"] == "drive-edit" and job["status"] == "uncertain"
    status = (await drive_service.drive_status("reader"))["wikis"][0]
    assert status["recent_publications"][0]["status"] == "uncertain"
    assert status["recent_publications"][0]["candidate_revision"] == "0" * 40
    assert not [p for p in drive_settings.workspace_dir.iterdir() if p.name.startswith("drive-")]
    async with drive_service.lock("starter"):
        pass  # Not left held.


async def test_refused_content_waits_until_the_page_changes(drive_service, agent, drive_settings, monkeypatch):
    from wiki_hub.gitstore import ContentError
    await writer(drive_service, agent)
    page = view(drive_settings, drive_service, "reader") / "starter" / "wiki" / "index.md"
    page.write_text("refused\n")

    def refuse(_work):
        raise ContentError("synthetic validation refusal")

    monkeypatch.setattr(drive_service.git, "validate", refuse)
    assert await drive_service.drive_edit_cycle(force=True) == []
    assert await drive_service.drive_edit_cycle(force=True) == []
    assert len(drive_service.state.jobs("starter")) == 1
    status = (await drive_service.drive_status("reader"))["wikis"][0]
    assert status["recent_publications"][0]["status"] == "failed"
    assert status["recent_publications"][0]["error"] == "synthetic validation refusal"
    monkeypatch.undo()
    page.write_text("changed\n")
    [result] = await drive_service.drive_edit_cycle(force=True)
    assert result["revision"]


def test_conflict_copies_never_overwrite_each_other(drive_service, tmp_path):
    drive = drive_service.drive
    drive._ensure_person(1)
    (drive.person_root(1) / "starter" / "wiki").mkdir(parents=True)
    first = drive.conflict_copy(1, "starter", "wiki/page.md", b"one\n", "2026-10-29 120000")
    second = drive.conflict_copy(1, "starter", "wiki/page.md", b"two\n", "2026-10-29 120000")
    assert first != second
    assert drive.read_page(1, "starter", first) == b"one\n" and drive.read_page(1, "starter", second) == b"two\n"


async def test_a_save_during_a_merged_publish_merges_on_the_next_cycle(drive_service, agent, drive_settings,
                                                                       monkeypatch):
    await writer(drive_service, agent)
    commit(drive_service, "starter", "wiki/notes.md", "one\ntwo\nthree\nfour\nfive\n")
    await drive_service.refresh_drive("starter")
    page = view(drive_settings, drive_service, "reader") / "starter" / "wiki" / "notes.md"
    page.write_text("ONE\ntwo\nthree\nfour\nfive\n")
    commit(drive_service, "starter", "wiki/notes.md", "one\ntwo\nthree\nfour\nFIVE\n")
    push = drive_service.git._push_commit

    def save_while_pushing(*args, **kwargs):
        page.write_text("ONE\ntwo\nTHREE\nfour\nfive\n")
        return push(*args, **kwargs)

    monkeypatch.setattr(drive_service.git, "_push_commit", save_while_pushing)
    [first] = await drive_service.drive_edit_cycle(force=True)
    monkeypatch.undo()
    assert first["revision"]
    [second] = await drive_service.drive_edit_cycle(force=True)
    assert second["revision"] and not second["conflicts"]
    assert await accepted(drive_service, "starter", "wiki/notes.md") == "ONE\ntwo\nTHREE\nfour\nFIVE\n"


async def test_a_long_page_name_conflict_keeps_a_copy_within_name_limits(drive_service, agent, drive_settings):
    await writer(drive_service, agent)
    name = "x" * 240 + ".md"
    commit(drive_service, "starter", "wiki/" + name, "status: draft\n")
    await drive_service.refresh_drive("starter")
    folder = view(drive_settings, drive_service, "reader") / "starter" / "wiki"
    (folder / name).write_text("status: mine\n")
    commit(drive_service, "starter", "wiki/" + name, "status: theirs\n")
    [result] = await drive_service.drive_edit_cycle(force=True)
    [copy] = result["conflicts"]
    assert len(copy.rsplit("/", 1)[-1].encode()) <= 255
    assert (folder.parent / copy).read_text() == "status: mine\n"
    assert (folder / name).read_text() == "status: theirs\n"


async def test_a_save_during_a_conflict_reset_is_not_published_over_the_accepted_change(
        drive_service, agent, drive_settings, monkeypatch):
    await writer(drive_service, agent)
    commit(drive_service, "starter", "wiki/notes.md", "status: draft\n")
    await drive_service.refresh_drive("starter")
    folder = view(drive_settings, drive_service, "reader") / "starter" / "wiki"
    (folder / "notes.md").write_text("status: mine\n")
    commit(drive_service, "starter", "wiki/notes.md", "status: theirs\n")
    copy = drive_service.drive.conflict_copy

    def save_meanwhile(number, slug, path, data, stamp):
        result = copy(number, slug, path, data, stamp)
        (folder / "notes.md").write_text("status: mine again\n")
        return result

    monkeypatch.setattr(drive_service.drive, "conflict_copy", save_meanwhile)
    await drive_service.drive_edit_cycle(force=True)
    monkeypatch.undo()
    [second] = await drive_service.drive_edit_cycle(force=True)
    assert second["conflicts"] and not second["revision"]
    assert await accepted(drive_service, "starter", "wiki/notes.md") == "status: theirs\n"


async def test_a_large_file_in_a_view_is_hashed_in_chunks_not_read_whole(drive_service, agent, drive_settings,
                                                                          monkeypatch):
    from wiki_hub import drive as drive_module

    await writer(drive_service, agent)
    folder = view(drive_settings, drive_service, "reader") / "starter" / "wiki"
    (folder / "video.bin").write_bytes(b"x" * (drive_settings.upload_limit + 10))
    (folder / "big.md").write_bytes(b"y" * (drive_settings.upload_limit + 10))
    assert isinstance(drive_module.read_beneath(folder.parent, "wiki/video.bin", limit=drive_settings.upload_limit),
                      drive_module.LargeFile)
    assert await drive_service.drive_edit_cycle(force=True) == []
    number = person(drive_service, "reader")
    scan = drive_service.drive.scan(number, "starter", drive_service.drive.view_state(number, "starter"))
    assert "wiki/big.md" in scan["invalid"] and "wiki/video.bin" in scan["unpublishable"]


async def test_losing_write_access_keeps_every_unpublished_file(drive_service, agent, drive_settings):
    await writer(drive_service, agent)
    folder = view(drive_settings, drive_service, "reader") / "starter" / "wiki"
    (folder / "latin.md").write_bytes("caf\xe9 notes\n".encode("cp1252"))  # Not UTF-8: never publishable
    (folder / "report.pdf").write_bytes(b"%PDF-1.4 synthetic")
    (folder / "good.md").write_text("good unpublished\n")
    await drive_service.archive("owner", "starter", True)
    kept = {p.name for p in (drive_settings.state_dir / "drive-unpublished").rglob("*") if p.is_file()}
    assert {"latin.md", "report.pdf", "good.md", "REASON.txt"} <= kept


async def test_keeping_or_widening_write_access_keeps_the_writers_folder(drive_service, agent, drive_settings):
    await writer(drive_service, agent)
    folder = view(drive_settings, drive_service, "reader") / "starter" / "wiki"
    (folder / "index.md").write_text("# Saved moments ago\n")
    (folder / "draft.pdf").write_bytes(b"%PDF-1.4 my attachment")
    await drive_service.share("owner", "starter", "reader", "admin")
    await drive_service.wiki_settings("owner", "starter", True)
    await drive_service.user_settings("owner", "reader", True)
    assert (folder / "index.md").read_text() == "# Saved moments ago\n" and (folder / "draft.pdf").exists()
    assert not list((drive_settings.state_dir / "drive-unpublished").rglob("*.md"))
    await drive_service.drive_edit_cycle(force=True)
    assert await accepted(drive_service, "starter", "wiki/index.md") == "# Saved moments ago\n"


async def test_parked_pages_are_retained_when_access_does_not_return(drive_service, agent, drive_settings,
                                                                      monkeypatch):
    await writer(drive_service, agent)
    folder = view(drive_settings, drive_service, "reader") / "starter" / "wiki"
    (folder / "index.md").write_text("# Saved before the unshare\n")
    await drive_service.share("owner", "starter", "reader", "none")
    assert not folder.exists()
    monkeypatch.setattr("wiki_hub.service.PARK_SECONDS", 0)
    await drive_service.drive_cycle()
    kept = list((drive_settings.state_dir / "drive-unpublished").rglob("index.md"))
    assert kept and kept[0].read_text() == "# Saved before the unshare\n"
    assert not drive_service.drive.parked_views() and not any(drive_service.drive.parked.iterdir())
    # Access granted later starts from accepted content, never the old edits.
    await drive_service.share("owner", "starter", "reader", "write")
    assert folder.joinpath("index.md").read_text().startswith("# Starter handbook")


async def test_a_save_after_the_first_look_restarts_the_quiet_period(drive_settings, tmp_path, agent):
    service = Service(replace(drive_settings, drive_edit_quiet_seconds=1), LocalForgejo(tmp_path))
    await writer(service, agent)
    page = view(drive_settings, service, "reader") / "starter" / "wiki" / "index.md"
    page.write_text("# Starter handbook\n\nComplete first save.\n")
    await service.drive_edit_cycle()
    await asyncio.sleep(1.2)
    scan = service.drive.scan
    calls = []

    def scan_then_save(*args):
        result = scan(*args)
        if not calls:
            calls.append(1)
            page.write_text("# Starter handbook\n\nHALF WRIT")
        return result

    service.drive.scan = scan_then_save
    assert await service.drive_edit_cycle() == []
    assert "HALF WRIT" not in await accepted(service, "starter", "wiki/index.md")


async def test_partial_write_with_restored_mtime_restarts_quiet_period(drive_service, agent, drive_settings):
    await writer(drive_service, agent)
    page = view(drive_settings, drive_service, "reader") / "starter" / "wiki" / "preallocated.md"
    page.write_bytes(b" " * 128)
    assert await drive_service.drive_edit_cycle(force=True)
    assert await drive_service.drive_edit_cycle() == []
    before = page.stat()
    with page.open("r+b") as stream:
        stream.write(b"Partial")
    os.utime(page, ns=(before.st_atime_ns, before.st_mtime_ns))
    after = page.stat()
    assert (after.st_size, after.st_mtime_ns, after.st_ino) == (before.st_size, before.st_mtime_ns, before.st_ino)
    assert await drive_service.drive_edit_cycle() == []
    assert "Partial" not in await accepted(drive_service, "starter", "wiki/preallocated.md")
    assert await drive_service.drive_edit_cycle(force=True)
    assert "Partial" in await accepted(drive_service, "starter", "wiki/preallocated.md")


async def test_drive_stat_cache_remains_readable_by_530(drive_service, agent, drive_settings):
    await writer(drive_service, agent)
    drive = drive_service.drive
    number = person(drive_service, "reader")
    live = view(drive_settings, drive_service, "reader") / "starter" / "wiki"
    state = drive.view_state(number, "starter")
    scan = drive.scan(number, "starter", state, live)
    path = "wiki/index.md"
    info = (live / "index.md").stat()
    entry = state["stat"][path]
    assert entry[:3] == [info.st_size, info.st_mtime_ns, info.st_ino]
    assert (entry[3], entry[4]) == (scan["files"][path], None)
    assert entry[5:] == [info.st_ctime_ns, False]
    state["stat"][path] = entry[:5]
    assert drive.scan(number, "starter", state, live)["files"][path] == entry[3]
    assert state["stat"][path] == entry


async def test_drive_ignores_junk_and_accepted_gitignore_rules(drive_service, agent, drive_settings):
    await writer(drive_service, agent)
    for name in ("wiki/generated.md", "wiki/manual.md", "wiki/Thumbs.db", "wiki/8A3F2B10", "wiki/20241105/page.md"):
        commit(drive_service, "starter", name, "Synthetic workspace file\n")
    commit(drive_service, "starter", ".gitignore", "/wiki/generated.md\n")
    commit(drive_service, "starter", "wiki/.gitignore", "*.scratch.md\n!kept.scratch.md\n")
    await drive_service.refresh_drive("starter")
    live = view(drive_settings, drive_service, "reader") / "starter" / "wiki"
    assert (live / "manual.md").is_file()
    assert not (live / "generated.md").exists()
    assert all((live / name).is_file() for name in ("Thumbs.db", "8A3F2B10", "20241105/page.md"))
    for name in ("generated.md", "new.scratch.md", "kept.scratch.md", "~$draft.md", "archive.part", "20241105/page.md"):
        (live / name).write_text("Synthetic drive edit\n")
    result, = await drive_service.drive_edit_cycle(force=True)
    assert result["published"] == ["wiki/20241105/page.md", "wiki/kept.scratch.md"]
    assert "Synthetic workspace file" in await accepted(drive_service, "starter", "wiki/generated.md")


async def test_unchanged_drive_scans_do_not_spawn_git(drive_service, agent, drive_settings, monkeypatch):
    await writer(drive_service, agent)
    commit(drive_service, "starter", ".gitignore", "*.scratch.md\n")
    await drive_service.refresh_drive("starter")
    live = view(drive_settings, drive_service, "reader") / "starter" / "wiki"
    (live / "local.scratch.md").write_text("Not published\n")
    number = person(drive_service, "reader")
    drive, git = drive_service.drive, drive_service.git
    state = drive.view_state(number, "starter")
    assert drive.scan(number, "starter", state)["ignored"] == ["wiki/local.scratch.md"]
    run, calls = git.run, []

    def observed(repo, *args, **kwargs):
        calls.append(args[0])
        return run(repo, *args, **kwargs)

    monkeypatch.setattr(git, "run", observed)
    for _ in range(3):
        assert drive.scan(number, "starter", state)["ignored"] == ["wiki/local.scratch.md"]
    assert not calls
    (live / "other.scratch.md").write_text("Also excluded\n")
    assert drive.scan(number, "starter", state)["ignored"] == ["wiki/local.scratch.md", "wiki/other.scratch.md"]
    assert calls == ["init", "check-ignore"]

    commit(drive_service, "starter", ".gitignore", "*.other.md\n")
    await drive_service.refresh_drive("starter")
    state = drive.view_state(number, "starter")
    assert sorted(drive.scan(number, "starter", state)["edits"]) == ["wiki/local.scratch.md", "wiki/other.scratch.md"]


async def test_busy_files_do_not_delay_a_quiet_page_or_deletion(drive_service, agent, drive_settings, monkeypatch):
    await writer(drive_service, agent)
    folder = view(drive_settings, drive_service, "reader") / "starter" / "wiki"
    clock = [time.time()]
    monkeypatch.setattr("wiki_hub.drive.time.time", lambda: clock[0])
    (folder / "index.md").unlink()
    (folder / "done.md").write_text("Finished page\n")
    (folder / "busy.md").write_text("First draft\n")
    assert await drive_service.drive_edit_cycle() == []
    clock[0] += drive_settings.drive_edit_quiet_seconds + 1
    (folder / "busy.md").write_text("Still editing\n")
    (folder / "attachment.bin").write_bytes(b"Not a page")
    [result] = await drive_service.drive_edit_cycle()
    assert result["published"] == ["wiki/done.md", "wiki/index.md"]
    assert await accepted(drive_service, "starter", "wiki/done.md") == "Finished page\n"
    files = drive_service.git.list_files(drive_service.git.sync(drive_service.state.wiki("starter")))
    assert "wiki/index.md" not in files and "wiki/busy.md" not in files
    clock[0] += drive_settings.drive_edit_quiet_seconds + 1
    [result] = await drive_service.drive_edit_cycle()
    assert result["published"] == ["wiki/busy.md"]


@pytest.mark.parametrize("metadata", [None, "{broken", "{}"])
async def test_rebuilding_without_view_metadata_retains_files_for_manual_recovery(
        drive_service, agent, drive_settings, tmp_path, metadata):
    await writer(drive_service, agent)
    folder = view(drive_settings, drive_service, "reader") / "starter" / "wiki"
    (folder / "index.md").write_text("Unpublished correction\n")
    (folder / "draft.pdf").write_bytes(b"%PDF-1.4 pending source")
    (folder / ".draft.md").write_text("Hidden draft\n")
    secret = tmp_path / "outside.txt"
    secret.write_text("Must not be copied\n")
    (folder / "link.md").symlink_to(secret)
    state_path = drive_service.drive._state_path(person(drive_service, "reader"), "starter")
    if metadata is None:
        state_path.unlink()
    else:
        state_path.write_text(metadata)
    await drive_service.refresh_drive("starter")
    retained = list(drive_service.drive.unpublished.rglob("index.md"))
    assert len(retained) == 1 and retained[0].read_text() == "Unpublished correction\n"
    recovery = retained[0].parent.parent
    assert (recovery / "wiki/draft.pdf").read_bytes() == b"%PDF-1.4 pending source"
    assert (recovery / "wiki/.draft.md").read_text() == "Hidden draft\n"
    assert not (recovery / "wiki/link.md").exists()
    assert "manual recovery" in (recovery / "REASON.txt").read_text()
    assert json.loads((recovery / "STATE.json").read_text()) is None
    assert folder.joinpath("index.md").read_text().startswith("# Starter handbook")
    assert await drive_service.drive_edit_cycle(force=True) == []


async def test_missing_parked_metadata_is_discovered_and_retained(drive_service, agent, drive_settings):
    await writer(drive_service, agent)
    folder = view(drive_settings, drive_service, "reader") / "starter" / "wiki"
    (folder / "index.md").write_text("Parked correction\n")
    await drive_service.share("owner", "starter", "reader", "none")
    number = person(drive_service, "reader")
    drive_service.drive._park_state_path(number, "starter").unlink()
    assert (number, "starter") in drive_service.drive.parked_views()
    await drive_service.drive_cycle()
    retained = list(drive_service.drive.unpublished.rglob("index.md"))
    assert len(retained) == 1 and retained[0].read_text() == "Parked correction\n"
    assert not drive_service.drive.parked_views()
    await drive_service.share("owner", "starter", "reader", "write")
    assert folder.joinpath("index.md").read_text().startswith("# Starter handbook")


async def test_restart_keeps_pending_edits_and_their_base(drive_service, agent, drive_settings, tmp_path):
    await writer(drive_service, agent)
    folder = view(drive_settings, drive_service, "reader") / "starter" / "wiki"
    (folder / "index.md").write_text("Pending across restart\n")
    await drive_service.drive_edit_cycle()
    number = person(drive_service, "reader")
    before = drive_service.drive.view_state(number, "starter")
    restarted = Service(drive_settings, LocalForgejo(tmp_path))
    await restarted.refresh_drive("starter")
    assert folder.joinpath("index.md").read_text() == "Pending across restart\n"
    after = restarted.drive.view_state(number, "starter")
    assert after["base"] == before["base"] and after["pending"] == before["pending"]
    assert (await accepted(restarted, "starter", "wiki/index.md")).startswith("# Starter handbook")
    [result] = await restarted.drive_edit_cycle(force=True)
    assert result["published"] == ["wiki/index.md"]


async def test_recovery_copies_never_overwrite_an_earlier_attempt(drive_service, agent, drive_settings, monkeypatch):
    await writer(drive_service, agent)
    number = person(drive_service, "reader")
    page = view(drive_settings, drive_service, "reader") / "starter" / "wiki" / "index.md"
    monkeypatch.setattr("wiki_hub.drive.time.strftime", lambda *_args: "2026-10-30 120000")
    for text in ("First retained save\n", "Second retained save\n"):
        page.write_text(text)
        drive_service.drive.retain(number, "starter", "Recovery test")
    retained = list(drive_service.drive.unpublished.rglob("index.md"))
    assert {p.read_text() for p in retained} == {"First retained save\n", "Second retained save\n"}


async def test_retention_records_pending_deletions_and_their_base(drive_service, agent, drive_settings):
    await writer(drive_service, agent)
    number = person(drive_service, "reader")
    folder = view(drive_settings, drive_service, "reader") / "starter" / "wiki"
    base = drive_service.drive.view_state(number, "starter")["base"]
    folder.joinpath("index.md").unlink()
    drive_service.drive.retain(number, "starter", "Retain a deletion")
    [snapshot] = list(drive_service.drive.unpublished.rglob("STATE.json"))
    state = json.loads(snapshot.read_text())
    assert state["base"] == base and state["pending"]["wiki/index.md"][0] is None


async def test_restart_retains_a_writer_left_in_staging(drive_service, agent, drive_settings, tmp_path):
    await writer(drive_service, agent)
    number = person(drive_service, "reader")
    folder = view(drive_settings, drive_service, "reader") / "starter" / "wiki"
    folder.joinpath("index.md").write_text("Only copy during interrupted restoration\n")
    await drive_service.share("owner", "starter", "reader", "none")
    staged = drive_service.drive.staging / f"view-{number}-starter-{'a' * 32}"
    staged.mkdir()
    (drive_service.drive._park_path(number, "starter") / "wiki").rename(staged / "wiki")
    drive_service.drive._park_state_path(number, "starter").unlink()
    restarted = Service(drive_settings, LocalForgejo(tmp_path))
    [retained] = list(restarted.drive.unpublished.rglob("index.md"))
    assert retained.read_text() == "Only copy during interrupted restoration\n"
    assert not staged.exists()
    assert "manual recovery" in retained.parent.parent.joinpath("REASON.txt").read_text()


async def test_failed_retention_does_not_discard_an_unknown_view(drive_service, agent, drive_settings, monkeypatch):
    from wiki_hub import drive as drive_module

    await writer(drive_service, agent)
    number = person(drive_service, "reader")
    page = view(drive_settings, drive_service, "reader") / "starter" / "wiki" / "index.md"
    page.write_text("Only copy of this work\n")
    drive_service.drive._state_path(number, "starter").unlink()
    original = drive_module.open_beneath

    def fail_retention(root, relative):
        if relative == "wiki/index.md":
            raise OSError("Synthetic read failure")
        return original(root, relative)

    monkeypatch.setattr(drive_module, "open_beneath", fail_retention)
    with pytest.raises(DriveError, match="could not be retained"):
        drive_service.drive.materialize(number, drive_service.state.wiki("starter"), "write")
    assert page.read_text() == "Only copy of this work\n"


async def test_drive_status_only_reports_the_callers_publications(drive_service, agent, drive_settings):
    await writer(drive_service, agent)
    reader_folder = view(drive_settings, drive_service, "reader") / "starter" / "wiki"
    reader_folder.joinpath("index.md").write_text("Reader's page\n")
    [reader_result] = await drive_service.drive_edit_cycle(force=True)
    await drive_service.add_drive_device("owner", "Owner desktop")
    owner_folder = view(drive_settings, drive_service, "owner") / "starter" / "wiki"
    owner_folder.joinpath("owner.md").write_text("Owner's page\n")
    [owner_result] = await drive_service.drive_edit_cycle(force=True)
    await asyncio.gather(*drive_service.tasks)
    for subject, result in (("reader", reader_result), ("owner", owner_result)):
        status = await drive_service.drive_status(subject)
        wiki = next(row for row in status["wikis"] if row["slug"] == "starter")
        assert [job["id"] for job in wiki["recent_publications"]] == [result["job"]]
        assert wiki["recent_publications"][0]["revision"] == result["revision"]
        assert "subject" not in wiki["recent_publications"][0]
        assert wiki["revision"] == drive_service.drive.view_state(person(drive_service, subject), "starter")["revision"]


@pytest.mark.parametrize("change", ["grant", "copies"])
async def test_drive_status_rechecks_access_after_scanning(drive_service, agent, change):
    await writer(drive_service, agent)
    original = drive_service._thread

    async def scan_then_revoke(function, *args):
        result = await original(function, *args)
        if function == drive_service.drive.scan:
            if change == "grant":
                drive_service.state.set_grant("starter", "reader", "none")
            else:
                drive_service.state.set_copy_setting("wiki", "starter", False)
        return result

    drive_service._thread = scan_then_revoke
    assert (await drive_service.drive_status("reader"))["wikis"] == []


async def test_a_page_whose_folder_became_a_link_is_not_deleted(drive_service, agent, drive_settings):
    await writer(drive_service, agent)
    commit(drive_service, "starter", "wiki/topic/a.md", "accepted page a\n")
    await drive_service.refresh_drive("starter")
    topic = view(drive_settings, drive_service, "reader") / "starter" / "wiki" / "topic"
    for entry in topic.iterdir():
        entry.unlink()
    topic.rmdir()
    topic.symlink_to(drive_settings.state_dir)
    assert await drive_service.drive_edit_cycle(force=True) == []
    assert await accepted(drive_service, "starter", "wiki/topic/a.md") == "accepted page a\n"


async def test_a_folder_that_becomes_a_file_does_not_block_publication(drive_service, agent, drive_settings):
    await writer(drive_service, agent)
    commit(drive_service, "starter", "wiki/topic/a.md", "accepted page a\n")
    await drive_service.refresh_drive("starter")
    folder = view(drive_settings, drive_service, "reader") / "starter" / "wiki"
    (folder / "topic" / "a.md").write_text("my edit of a\n")
    repo = drive_service.git.sync(drive_service.state.wiki("starter"))
    drive_service.git.run(repo, "rm", "-r", "-q", "wiki/topic")
    (repo / "wiki" / "topic").write_text("now a file\n")
    drive_service.git.run(repo, "add", "--all")
    drive_service.git.run(repo, "commit", "-m", "folder becomes file")
    drive_service.git.run(repo, "push", "origin", "HEAD:main")
    await drive_service.refresh_drive("starter")
    assert (folder / "topic").read_text() == "now a file\n"
    aside = [p for p in folder.iterdir() if p.name.startswith("topic (your file, conflict")]
    assert len(aside) == 1 and (aside[0] / "a.md").read_text() == "my edit of a\n"
    (folder / "index.md").write_text("# An unrelated edit\n")
    [result] = await drive_service.drive_edit_cycle(force=True)
    assert result["published"] == ["wiki/index.md"] and result["revision"]
    files = drive_service.git.list_files(drive_service.git.sync(drive_service.state.wiki("starter")))
    assert "wiki/topic" in files and "wiki/topic/a.md" not in files


def test_a_page_saved_between_the_check_and_the_swap_is_put_back(drive_settings, monkeypatch, tmp_path):
    from wiki_hub import drive as drive_module

    folder = tmp_path / "view"
    folder.mkdir()
    page = folder / "notes.md"
    page.write_bytes(b"checked\n")
    checked = drive_module.blob_oid(b"checked\n")
    real = drive_module.exchange
    calls = []

    def save_first(source, target):
        if not calls:
            page.write_bytes(b"saved meanwhile\n")
        calls.append(source)
        real(source, target)

    monkeypatch.setattr(drive_module, "exchange", save_first)
    drive = drive_module.Drive(drive_settings, None)
    drive.prepare()
    drive.unpublished = tmp_path / "unpublished"
    states = iter([checked])
    monkeypatch.setattr(drive, "page_oid", lambda *_args: next(states, None) or drive_module.current_oid(
        folder, "notes.md"), raising=False)
    monkeypatch.setattr(drive, "person_root", lambda _number: tmp_path, raising=False)
    monkeypatch.setattr(drive, "_make_parents", lambda *_args: None, raising=False)
    monkeypatch.setattr(drive, "_set_writable", lambda *_args: None, raising=False)
    assert drive.write_page(1, "view", "notes.md", b"published\n", expected=checked) is False
    assert page.read_bytes() == b"saved meanwhile\n" and len(calls) == 2
    assert drive.write_page(1, "view", "notes.md", b"published\n", expected=drive_module.blob_oid(
        b"saved meanwhile\n")) is True
    assert page.read_bytes() == b"published\n"
    [conflict] = [p for p in folder.iterdir() if p.name != "notes.md"]
    assert " (your edit, conflict " in conflict.name and conflict.read_bytes() == b"published\n"
    assert not list(folder.glob(".drive-*"))


def test_a_new_page_saved_while_an_absent_page_is_staged_is_kept(drive_service, monkeypatch):
    drive = drive_service.drive
    drive._ensure_person(1)
    folder = drive.person_root(1) / "view" / "wiki"
    folder.mkdir(parents=True)
    page = folder / "notes.md"
    writable = drive._set_writable

    def save_while_staging(*args):
        writable(*args)
        page.write_bytes(b"saved meanwhile\n")

    monkeypatch.setattr(drive, "_set_writable", save_while_staging)
    assert drive.write_page(1, "view", "wiki/notes.md", b"accepted\n", expected=None) is False
    assert page.read_bytes() == b"saved meanwhile\n"
    assert sorted(p.name for p in folder.iterdir()) == ["notes.md"]
    monkeypatch.undo()
    page.unlink()
    assert drive.write_page(1, "view", "wiki/notes.md", b"accepted\n", expected=None) is True
    assert page.read_bytes() == b"accepted\n"


@pytest.mark.parametrize("existing", [False, True])
def test_accepted_page_refresh_keeps_a_save_during_staging(drive_service, monkeypatch, existing):
    from wiki_hub.drive import blob_oid

    drive = drive_service.drive
    drive._ensure_person(1)
    folder = drive.person_root(1) / "view" / "wiki"
    folder.mkdir(parents=True)
    page = folder / "notes.md"
    base = {}
    if existing:
        page.write_bytes(b"original\n")
        base["wiki/notes.md"] = blob_oid(b"original\n")
    shared = drive.shared / "view" / "wiki"
    shared.mkdir(parents=True)
    (shared / "notes.md").write_bytes(b"accepted\n")
    state = {"base": dict(base)}
    writable = drive._set_writable

    def save_while_staging(*args):
        writable(*args)
        page.write_bytes(b"saved meanwhile\n")

    monkeypatch.setattr(drive, "_set_writable", save_while_staging)
    drive._sync_writable(1, "view", state, {"wiki/notes.md": blob_oid(b"accepted\n")})
    assert page.read_bytes() == b"saved meanwhile\n"
    assert state["base"] == base
    if existing:
        [conflict] = [p for p in folder.iterdir() if p.name != "notes.md"]
        assert " (your edit, conflict " in conflict.name and conflict.read_bytes() == b"accepted\n"
    else:
        assert sorted(p.name for p in folder.iterdir()) == ["notes.md"]


def test_conflict_copy_retries_a_name_taken_while_staging(drive_service, monkeypatch):
    drive = drive_service.drive
    drive._ensure_person(1)
    folder = drive.person_root(1) / "view" / "wiki"
    folder.mkdir(parents=True)
    first = folder / "notes (your edit, conflict 2026-10-31 120000).md"
    writable = drive._set_writable

    def save_while_staging(*args):
        writable(*args)
        first.write_bytes(b"saved meanwhile\n")

    monkeypatch.setattr(drive, "_set_writable", save_while_staging)
    kept = drive.conflict_copy(1, "view", "wiki/notes.md", b"conflicted\n", "2026-10-31 120000")
    assert first.read_bytes() == b"saved meanwhile\n"
    assert kept.endswith(" 1).md")
    assert drive.read_page(1, "view", kept) == b"conflicted\n"
    assert not [p for p in folder.iterdir() if p.name.startswith(".drive-")]


@pytest.mark.parametrize("refresh", [False, True])
@pytest.mark.parametrize("rollback_fails", [False, True])
@pytest.mark.parametrize("retirement", ["withdraw", "settle", "read"])
def test_two_saves_during_exchange_are_kept(drive_service, monkeypatch, request, refresh, rollback_fails,
                                           retirement):
    from wiki_hub import drive as module

    drive = drive_service.drive
    drive._ensure_person(1)
    folder = drive.person_root(1) / "view" / "wiki"
    folder.mkdir(parents=True)
    page = folder / "notes.md"
    page.write_bytes(b"original\n")
    expected = module.blob_oid(b"original\n")
    shared = drive.shared / "view" / "wiki"
    shared.mkdir(parents=True)
    (shared / "notes.md").write_bytes(b"accepted\n")
    state = {"base": {"wiki/notes.md": expected}}
    writable, oid, exchange = drive._set_writable, module.current_oid, module.exchange

    def first_save(*args):
        writable(*args)
        page.write_bytes(b"first save\n")

    held = []

    def second_save(root, relative):
        result = oid(root, relative)
        if str(relative).rsplit("/", 1)[-1].startswith(".drive-"):
            stream = page.open("r+b")
            request.addfinalizer(stream.close)
            held.append(stream)
            stream.write(b"second save\n")
            stream.truncate()
            stream.flush()
        return result

    calls = []

    def fail_rollback(source, target):
        calls.append(source)
        if rollback_fails and len(calls) == 2:
            raise module.DriveError("Synthetic rollback failure")
        exchange(source, target)

    monkeypatch.setattr(drive, "_set_writable", first_save)
    monkeypatch.setattr(module, "current_oid", second_save)
    monkeypatch.setattr(module, "exchange", fail_rollback)

    def install():
        if refresh:
            drive._sync_writable(1, "view", state, {"wiki/notes.md": module.blob_oid(b"accepted\n")})
        else:
            assert drive.write_page(1, "view", "wiki/notes.md", b"accepted\n", expected=expected) is False

    if rollback_fails:
        with pytest.raises(module.DriveError, match="rollback failure"):
            install()
    else:
        install()
    contents = [p.read_bytes() for p in folder.iterdir()]
    assert b"first save\n" in contents and b"second save\n" in contents
    assert state["base"] == {"wiki/notes.md": expected}
    [conflict] = [p for p in folder.iterdir() if p != page]
    assert " (your edit, conflict " in conflict.name
    [retained] = list(drive.unpublished.rglob(conflict.name))
    assert retained.read_bytes() == conflict.read_bytes()
    assert not list(folder.glob(".drive-*"))
    # The retained visible version keeps the displaced inode, so later writes
    # through an already-open editor handle are not silently unlinked.
    assert retained.stat().st_mode & 0o777 == 0o600
    [stream] = held
    stream.seek(0)
    stream.write(b"third save through held handle\n")
    stream.truncate()
    stream.flush()
    assert b"third save through held handle\n" in [p.read_bytes() for p in folder.iterdir()]
    stream.close()
    _retire_synthetic_view(drive, monkeypatch, state, retirement)
    assert b"third save through held handle\n" in [p.read_bytes() for p in drive.unpublished.rglob("*.md")]


@pytest.mark.parametrize("retirement", ["withdraw", "settle", "read"])
def test_failed_exchange_retention_keeps_unchecked_staging_file(drive_service, monkeypatch, retirement):
    from wiki_hub import drive as module

    drive = drive_service.drive
    drive._ensure_person(1)
    folder = drive.person_root(1) / "view" / "wiki"
    folder.mkdir(parents=True)
    page = folder / "notes.md"
    page.write_bytes(b"original\n")
    writable, oid = drive._set_writable, module.current_oid

    def first_save(*args):
        writable(*args)
        page.write_bytes(b"first save\n")

    def second_save(root, relative):
        result = oid(root, relative)
        if str(relative).startswith(".drive-"):
            page.write_bytes(b"second save\n")
        return result

    def unavailable(*_args):
        raise OSError("Synthetic retention unavailable")

    monkeypatch.setattr(drive, "_set_writable", first_save)
    monkeypatch.setattr(module, "current_oid", second_save)
    monkeypatch.setattr(drive, "_keep_staged", unavailable)
    with pytest.raises(OSError, match="retention unavailable"):
        drive.write_page(1, "view", "wiki/notes.md", b"accepted\n", expected=module.blob_oid(b"original\n"))
    assert page.read_bytes() == b"first save\n"
    [staged] = list(folder.glob(".drive-*"))
    assert staged.read_bytes() == b"second save\n"
    state = {"base": {"wiki/notes.md": module.blob_oid(b"original\n")}}
    _retire_synthetic_view(drive, monkeypatch, state, retirement)
    assert b"second save\n" in [p.read_bytes() for p in drive.unpublished.rglob(".drive-*")]


def _retire_synthetic_view(drive, monkeypatch, state, retirement):
    state.update(mode="write", build="synthetic", revision="a" * 40)
    drive.save_view_state(1, "view", state)
    if retirement == "withdraw":
        drive.withdraw(1, "view", park=False)
    elif retirement == "settle":
        drive.withdraw(1, "view")
        drive.settle(1, "view")
    else:
        monkeypatch.setattr(drive, "manifest", lambda _slug: {
            "build": "synthetic", "revision": "b" * 40, "files": {}})
        assert drive.materialize(1, {"slug": "view"}, "read") is True


@pytest.mark.parametrize("refresh", [False, True])
@pytest.mark.parametrize("separate_filesystems", [False, True])
def test_successful_exchange_keeps_saves_through_displaced_handle(drive_service, monkeypatch, request,
                                                                 refresh, separate_filesystems):
    import errno

    from wiki_hub import drive as module

    drive = drive_service.drive
    drive._ensure_person(1)
    folder = drive.person_root(1) / "view" / "wiki"
    folder.mkdir(parents=True)
    page = folder / "notes.md"
    page.write_bytes(b"original\n")
    stream = page.open("r+b")
    request.addfinalizer(stream.close)
    original_inode = page.stat().st_ino
    expected = module.blob_oid(b"original\n")
    shared = drive.shared / "view" / "wiki"
    shared.mkdir(parents=True)
    (shared / "notes.md").write_bytes(b"accepted\n")
    state = {"base": {"wiki/notes.md": expected}}
    oid, link = module.current_oid, os.link

    def save_after_hash(root, relative):
        result = oid(root, relative)
        if str(relative).startswith(".drive-"):
            stream.seek(0)
            stream.write(b"held editor saved after hash\n")
            stream.truncate()
            stream.flush()
        return result

    def cross_device(source, target, **kwargs):
        if separate_filesystems and str(target).endswith("/HELD"):
            raise OSError(errno.EXDEV, "Synthetic separate filesystems")
        return link(source, target, **kwargs)

    monkeypatch.setattr(module, "current_oid", save_after_hash)
    monkeypatch.setattr(os, "link", cross_device)
    if refresh:
        drive._sync_writable(1, "view", state, {"wiki/notes.md": module.blob_oid(b"accepted\n")})
        assert state["base"]["wiki/notes.md"] == module.blob_oid(b"accepted\n")
    else:
        assert drive.write_page(1, "view", "wiki/notes.md", b"accepted\n", expected=expected) is True
    assert page.read_bytes() == b"accepted\n"
    candidates = [p for p in folder.iterdir() if p != page] + list(drive.unpublished.rglob("HELD"))
    [held] = [p for p in candidates if p.stat().st_ino == original_inode]
    assert held.read_bytes() == b"held editor saved after hash\n"
    stream.seek(0)
    stream.write(b"later held write\n")
    stream.truncate()
    stream.flush()
    assert held.read_bytes() == b"later held write\n"
    stream.close()
    assert held.read_bytes() == b"later held write\n"
    assert not list(folder.glob(".drive-*"))
    if separate_filesystems:
        assert " (your edit, conflict " in held.name
        assert list(drive.unpublished.rglob(held.name))
    else:
        assert list(folder.iterdir()) == [page]
        assert held.parent.stat().st_mode & 0o777 == 0o700
        assert (held.parent / "PAGE.txt").read_text() == "view/wiki/notes.md\n"


@pytest.mark.parametrize("retirement", ["withdraw", "settle", "read"])
def test_recovery_failure_blocks_destroying_ignored_files(drive_service, monkeypatch, tmp_path, retirement):
    from wiki_hub import drive as module

    drive = drive_service.drive
    drive._ensure_person(1)
    folder = drive.person_root(1) / "view" / "wiki"
    folder.mkdir(parents=True)
    (folder / "notes.md").write_bytes(b"original\n")
    (folder / ".drive-unchecked").write_bytes(b"unchecked saved inode\n")
    conflict = "notes (your edit, conflict 2026-10-31 120000).md"
    (folder / conflict).write_bytes(b"latest conflict save\n")
    (folder / ".drafts").mkdir()
    (folder / ".drafts/draft.md").write_bytes(b"hidden draft\n")
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"outside secret\n")
    (folder / ".drafts/link.md").symlink_to(outside)
    state = {"base": {"wiki/notes.md": module.blob_oid(b"original\n")}}
    assert drive.scan(1, "view", state)["edits"] == {}
    safe_open = module.open_beneath

    def failed_copy(root, relative):
        if str(relative).endswith(".drive-unchecked"):
            raise OSError("Synthetic recovery read failure")
        return safe_open(root, relative)

    monkeypatch.setattr(module, "open_beneath", failed_copy)
    with pytest.raises(module.DriveError, match="could not be retained"):
        _retire_synthetic_view(drive, monkeypatch, state, retirement)
    remaining = drive._park_path(1, "view") / "wiki" if retirement == "settle" else folder
    assert (remaining / ".drive-unchecked").read_bytes() == b"unchecked saved inode\n"
    assert (remaining / conflict).read_bytes() == b"latest conflict save\n"
    monkeypatch.setattr(module, "open_beneath", safe_open)
    if retirement == "settle":
        drive.settle(1, "view")
    else:
        _retire_synthetic_view(drive, monkeypatch, state, retirement)
    recovered = [p.read_bytes() for p in drive.unpublished.rglob("*") if p.is_file()]
    assert b"unchecked saved inode\n" in recovered
    assert b"latest conflict save\n" in recovered
    assert b"hidden draft\n" in recovered
    assert b"outside secret\n" not in recovered


@pytest.mark.parametrize("retirement", ["withdraw", "settle", "read"])
@pytest.mark.parametrize("origin", ["conflict", "unchecked", "crossfs"])
@pytest.mark.parametrize("close_before_removal", [False, True])
def test_save_after_recovery_copy_survives_removal(drive_service, monkeypatch, request, retirement, origin,
                                                 close_before_removal):
    import errno

    from wiki_hub import drive as module

    drive = drive_service.drive
    drive._ensure_person(1)
    folder = drive.person_root(1) / "view" / "wiki"
    folder.mkdir(parents=True)
    page = folder / "notes.md"
    page.write_bytes(b"original\n")
    expected = module.blob_oid(b"original\n")
    writable, oid, link, keep = drive._set_writable, module.current_oid, os.link, drive._keep_staged
    held = []
    if origin == "crossfs":
        held.append(page.open("r+b"))
        request.addfinalizer(held[0].close)

    def first(*args):
        writable(*args)
        if origin != "crossfs":
            page.write_bytes(b"first save\n")

    def second(root, relative):
        result = oid(root, relative)
        if str(relative).startswith(".drive-"):
            if not held:
                held.append(page.open("r+b"))
                request.addfinalizer(held[0].close)
            held[0].seek(0)
            held[0].write(b"second save\n")
            held[0].truncate()
            held[0].flush()
        return result

    def cross_device(source, target, **kwargs):
        if origin == "crossfs" and str(target).endswith("/HELD"):
            raise OSError(errno.EXDEV, "Synthetic separate filesystems")
        return link(source, target, **kwargs)

    def unavailable(*_args):
        raise OSError("Synthetic retention unavailable")

    monkeypatch.setattr(drive, "_set_writable", first)
    monkeypatch.setattr(module, "current_oid", second)
    monkeypatch.setattr(os, "link", cross_device)
    if origin == "unchecked":
        monkeypatch.setattr(drive, "_keep_staged", unavailable)
        with pytest.raises(OSError, match="retention unavailable"):
            drive.write_page(1, "view", "wiki/notes.md", b"accepted\n", expected=expected)
        monkeypatch.setattr(drive, "_keep_staged", keep)
    else:
        assert drive.write_page(1, "view", "wiki/notes.md", b"accepted\n", expected=expected) is (origin == "crossfs")
    monkeypatch.setattr(module, "current_oid", oid)
    monkeypatch.setattr(drive, "_set_writable", writable)
    [editor] = held
    inode = os.fstat(editor.fileno()).st_ino
    directory = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    request.addfinalizer(lambda: os.close(directory))
    copied, fired = module.shutil.copyfileobj, []
    final = b"saved after recovery copy and closed before removal\n"

    def save_after_copy(source, output, *args, **kwargs):
        copied(source, output, *args, **kwargs)
        if not fired and os.fstat(source.fileno()).st_ino == inode:
            editor.seek(0)
            editor.write(final)
            editor.truncate()
            editor.flush()
            if close_before_removal:
                editor.close()
            fired.append(True)

    monkeypatch.setattr(module.shutil, "copyfileobj", save_after_copy)
    _retire_synthetic_view(drive, monkeypatch, {"base": {"wiki/notes.md": expected}}, retirement)
    assert fired == [True]
    retained_root = drive.root / "retained"
    retained = [p for p in retained_root.rglob("FILE") if p.stat().st_ino == inode]
    assert len(retained) == 1 and retained[0].read_bytes() == final
    if not close_before_removal:
        editor.seek(0)
        editor.write(b"saved through held file after removal\n")
        editor.truncate()
        editor.flush()
        editor.close()
        assert retained[0].read_bytes() == b"saved through held file after removal\n"
    assert retained_root.stat().st_mode & 0o777 == 0o700
    with pytest.raises(FileNotFoundError):
        os.stat("notes.md", dir_fd=directory)
    with pytest.raises(FileNotFoundError):
        os.open("new.md", os.O_CREAT | os.O_WRONLY, 0o600, dir_fd=directory)


@pytest.mark.parametrize("resume", ["projection", "startup"])
def test_retirement_retries_a_creation_through_a_held_directory(drive_service, monkeypatch, request, resume):
    import errno

    from wiki_hub import drive as module

    drive = drive_service.drive
    drive._ensure_person(1)
    folder = drive.person_root(1) / "view" / "wiki"
    folder.mkdir(parents=True)
    (folder / "notes.md").write_bytes(b"original\n")
    directory = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    request.addfinalizer(lambda: os.close(directory))
    inode = os.fstat(directory).st_ino
    remove, fired = os.rmdir, []

    def save_before_rmdir(path, *args, **kwargs):
        if not fired and str(path).endswith("/incoming") and os.stat(path).st_ino == inode:
            descriptor = os.open("late.md", os.O_WRONLY | os.O_CREAT, 0o600, dir_fd=directory)
            with os.fdopen(descriptor, "wb") as output:
                output.write(b"created after directory enumeration\n")
            fired.append(True)
        return remove(path, *args, **kwargs)

    monkeypatch.setattr(os, "rmdir", save_before_rmdir)
    state = {"base": {"wiki/notes.md": module.blob_oid(b"original\n")}}
    with pytest.raises(module.DriveError, match="recovery is incomplete"):
        _retire_synthetic_view(drive, monkeypatch, state, "withdraw")
    assert fired == [True] and not folder.exists()
    assert list(drive.retained.rglob("incoming"))
    # A normal repeated projection completes the pending inode moves before
    # reporting success, even though the served view was already removed.
    if resume == "startup":
        drive.prepare()
    drive.withdraw(1, "view", park=False)
    assert not list(drive.retained.rglob("incoming"))
    assert b"created after directory enumeration\n" in [p.read_bytes() for p in drive.retained.rglob("FILE")]
    with pytest.raises(FileNotFoundError) as caught:
        os.stat("late.md", dir_fd=directory)
    assert caught.value.errno == errno.ENOENT


@pytest.mark.parametrize("source_name", ["byte-name", "deep-tree"])
@pytest.mark.parametrize("interrupt", [False, True])
def test_retirement_handles_filesystem_names_and_depth(drive_service, monkeypatch, source_name, interrupt):
    from wiki_hub import drive as module

    drive = drive_service.drive
    drive._ensure_person(1)
    folder = drive.person_root(1) / "view" / "wiki"
    folder.mkdir(parents=True)
    if source_name == "byte-name":
        relative = b"draft-\xff.md"
    else:
        relative = b"/".join([b"n"] * 100 + [b"draft.md"])
        folder.joinpath(*(["n"] * 100)).mkdir(parents=True)
    path = os.fsencode(folder) + b"/" + relative
    assert len(path) < 512
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT, 0o600)
    with os.fdopen(descriptor, "wb") as output:
        output.write(b"saved work with original inode\n")
    inode = os.stat(path).st_ino
    rename, fired = os.rename, []

    def interrupted_move(source, target, **kwargs):
        result = rename(source, target, **kwargs)
        if interrupt and not fired and kwargs.get("src_dir_fd") is not None:
            fired.append(True)
            raise OSError("Synthetic crash after entry move")
        return result

    monkeypatch.setattr(os, "rename", interrupted_move)
    state = {"mode": "write", "base": {}, "revision": "a" * 40, "build": "synthetic"}
    drive.save_view_state(1, "view", state)
    if interrupt:
        with pytest.raises(module.DriveError, match="recovery is incomplete"):
            drive.withdraw(1, "view", park=False)
    else:
        drive.withdraw(1, "view", park=False)
    # Both ordinary retry and actual fresh-start preparation must converge.
    drive.withdraw(1, "view", park=False)
    restarted = module.Drive(drive.settings, drive.git)
    restarted.prepare()
    assert not list(drive.retained.rglob("incoming"))
    [retained] = [p for p in drive.retained.rglob("FILE") if p.stat().st_ino == inode]
    assert retained.read_bytes() == b"saved work with original inode\n"
    entries = retained.parent.parent
    names = []
    entry = retained.parent
    while True:
        metadata = json.loads((entry / "NAME.json").read_text())
        names.append(os.fsencode(metadata["name"]))
        if metadata["parent"] is None:
            break
        entry = entries / metadata["parent"]
    reconstructed = b"/".join(reversed(names))
    assert reconstructed == b"wiki/" + relative
    assert max(len(os.fsencode(p)) for p in drive.retained.rglob("*")) < 512


async def test_ownership_transfer_withdraws_old_owner_and_preserves_unpublished_pages(
        drive_service, agent, drive_settings):
    await drive_service.create("owner", "starter", "Starter")
    await drive_service.add_drive_device("owner", "First laptop")
    await drive_service.add_drive_device("person", "Second laptop")
    await drive_service.refresh_drive("starter")
    old = view(drive_settings, drive_service, "owner") / "starter"
    (old / "wiki/index.md").write_text("Unpublished page from the previous owner\n")
    handle = os.open(old / "wiki", os.O_RDONLY | os.O_DIRECTORY)
    try:
        await drive_service.transfer_ownership("owner", "starter", "person", operation_id="transfer-drive-0001",
                                               expected_owner="owner", expected_version=0)
        assert not old.exists()
        with pytest.raises(FileNotFoundError):
            os.open("index.md", os.O_RDONLY, dir_fd=handle)
    finally:
        os.close(handle)
    assert (view(drive_settings, drive_service, "person") / "starter/wiki/index.md").is_file()
    number = person(drive_service, "owner")
    drive_service.drive.settle(number, "starter")
    retained = list(drive_service.drive.unpublished.rglob("index.md"))
    assert any(path.read_text() == "Unpublished page from the previous owner\n" for path in retained)


async def test_legacy_archived_views_are_withdrawn_without_fetching_content(drive_service, agent, drive_settings,
                                                                          monkeypatch):
    await writer(drive_service, agent)
    live = view(drive_settings, drive_service, "reader") / "starter"
    (live / "wiki/draft.md").write_text("Unpublished edits survive sealing\n")
    # Reproduce a pre-upgrade archive whose read-only projection still exists.
    drive_service.state.archive_transition("starter", "archiving")
    drive_service.state.archive_projected("starter", True)

    def unavailable(*args):
        raise AssertionError("Sealing a legacy drive view must not fetch wiki content")

    monkeypatch.setattr(drive_service.drive, "snapshot", unavailable)
    await drive_service.refresh_drive("starter")
    assert not live.exists()
    retained = list((drive_settings.state_dir / "drive-unpublished").rglob("draft.md"))
    assert len(retained) == 1 and retained[0].read_text() == "Unpublished edits survive sealing\n"
    assert (await drive_service.drive_status("reader"))["wikis"] == []


async def test_enrolling_additional_device_skips_full_wiki_reprojection(drive_service, agent, drive_settings,
                                                                        monkeypatch):
    await prepare(drive_service, agent)
    materialized = []
    status_writes = []
    original_materialize = drive_service.drive.materialize
    original_status = drive_service._write_drive_status

    def spy_materialize(number, wiki, *args, **kwargs):
        materialized.append((number, wiki["slug"]))
        return original_materialize(number, wiki, *args, **kwargs)

    async def spy_status(drive, number, subject):
        status_writes.append((number, subject))
        return await original_status(drive, number, subject)

    monkeypatch.setattr(drive_service.drive, "materialize", spy_materialize)
    monkeypatch.setattr(drive_service, "_write_drive_status", spy_status)
    second = await drive_service.add_drive_device("reader", "Second laptop")
    assert second["username"] == "wd2"
    assert materialized == []
    assert status_writes == []
    assert (view(drive_settings, drive_service, "reader") / "starter" / "wiki" / "index.md").is_file()


async def test_enrolling_first_device_projects_only_that_person_and_writes_status_once(
        drive_service, agent, drive_settings, monkeypatch):
    await drive_service.create("owner", "starter", "Starter handbook")
    await drive_service.create("owner", "private", "Private")
    await drive_service.share("owner", "starter", "reader", "read")
    await drive_service.add_drive_device("owner", "Owner laptop")
    for slug in ("starter", "private"):
        await drive_service.refresh_drive(slug)

    materialized = []
    status_writes = []
    original_materialize = drive_service.drive.materialize
    original_status = drive_service._write_drive_status

    def spy_materialize(number, wiki, *args, **kwargs):
        materialized.append((number, wiki["slug"]))
        return original_materialize(number, wiki, *args, **kwargs)

    async def spy_status(drive, number, subject):
        status_writes.append((number, subject))
        return await original_status(drive, number, subject)

    monkeypatch.setattr(drive_service.drive, "materialize", spy_materialize)
    monkeypatch.setattr(drive_service, "_write_drive_status", spy_status)
    credential = await drive_service.add_drive_device("reader", "Reader laptop")
    reader_number = person(drive_service, "reader")
    assert credential["username"] == "wd2"
    assert materialized == [(reader_number, "starter")]
    assert status_writes == [(reader_number, "reader")]
    root = view(drive_settings, drive_service, "reader")
    assert (root / "starter" / "wiki" / "index.md").is_file()
    assert (root / "Wiki status.html").is_file()
    assert not (root / "private").exists()


async def test_reenrolling_after_revoking_last_device_reprojects_person_views(drive_service, agent, drive_settings):
    first = await prepare(drive_service, agent)
    root = view(drive_settings, drive_service, "reader")
    assert (await drive_service.revoke_drive_device("reader", first["device"]["id"]))["pending"] is False
    assert not (root / "starter").exists()
    await drive_service._prune_drive_people()
    assert not root.exists()
    second = await drive_service.add_drive_device("reader", "Replacement laptop")
    assert second["username"] == "wd2"
    assert (root / "starter" / "wiki" / "index.md").is_file()
    assert (root / "Wiki status.html").is_file()


async def test_keep_staged_preserves_extension_and_label_for_output_files(drive_service, agent, drive_settings):
    await writer(drive_service, agent)
    number = person(drive_service, "reader")
    live = view(drive_settings, drive_service, "reader") / "starter"

    output_dest = live / "output" / "report.pdf"
    staged_pdf = output_dest.parent / ".drive-displaced-pdf"
    staged_pdf.write_bytes(b"%PDF-1.4\n")
    drive_service.drive._keep_staged(number, output_dest, str(staged_pdf), checked=False)
    output_copies = [p for p in output_dest.parent.iterdir() if p.name.startswith("report (")]
    assert len(output_copies) == 1
    assert "(your file, conflict " in output_copies[0].name
    assert output_copies[0].name.endswith(").pdf")
    assert output_copies[0].read_bytes() == b"%PDF-1.4\n"
    unpublished_pdfs = list((drive_settings.state_dir / "drive-unpublished").rglob("report (your file, conflict *.pdf"))
    assert len(unpublished_pdfs) == 1

    wiki_dest = live / "wiki" / "note.md"
    staged_md = wiki_dest.parent / ".drive-displaced-md"
    staged_md.write_bytes(b"# Displaced\n")
    drive_service.drive._keep_staged(number, wiki_dest, str(staged_md), checked=False)
    wiki_copies = [p for p in wiki_dest.parent.iterdir() if p.name.startswith("note (")]
    assert len(wiki_copies) == 1
    assert "(your edit, conflict " in wiki_copies[0].name
    assert wiki_copies[0].name.endswith(").md")


async def test_finish_retirements_skips_epoch_archives(drive_service, agent, drive_settings):
    await prepare(drive_service, agent)
    hosted_drive = drive_service.drive.hosted
    hosted_drive.hosted_write_gate = lambda _number: None
    retained_slug = hosted_drive.storage_area(1, "retained") / "starter"

    epoch_dir = retained_slug / "epoch-1-to-2"
    epoch_dir.mkdir(parents=True, mode=0o700)
    (epoch_dir / "EPOCH.json").write_text('{"complete": true}\n')

    normal_dir = retained_slug / ("a" * 32)
    (normal_dir / "incoming").mkdir(parents=True, mode=0o700)
    (normal_dir / "incoming" / "note.md").write_text("retained\n")

    hosted_drive._finish_retirements(1, "starter")

    assert not (epoch_dir / "entries").exists()
    assert (normal_dir / "entries").is_dir()
    assert not (normal_dir / "incoming").exists()


async def test_eight_hex_char_parent_folder_is_not_ignored_when_scanning_edits(drive_service, agent, monkeypatch):
    await prepare(drive_service, agent)
    await drive_service.share("owner", "starter", "reader", "write")
    directory = view(drive_service.settings, drive_service, "reader") / "starter"
    buffer = EditBuffer(drive_service.drive, person(drive_service, "reader"), "reader")
    monkeypatch.setattr(buffer.drive, "settings", replace(drive_service.settings, drive_edit_quiet_seconds=0))
    dated = directory / "wiki/20260405/note.md"
    dated.parent.mkdir(parents=True, exist_ok=True)
    dated.write_text("# Dated note\n")
    published = await drive_service.publish_edits(buffer, "starter")
    assert published is not None
    assert "wiki/20260405/note.md" in published["published"]
    await asyncio.gather(*drive_service.tasks)


async def test_archive_epoch_does_not_steal_sibling_wiki_stages(drive_service, agent):
    await prepare(drive_service, agent)
    hosted_drive = drive_service.drive.hosted
    hosted_drive.hosted_write_gate = lambda _number: None
    hosted_drive.person_root(1).mkdir(parents=True, mode=0o700, exist_ok=True)
    hosted_drive._ensure_person(1)
    staging = hosted_drive.storage_area(1, "staging")

    own_view = staging / f"view-wr1-foo-{'a' * 32}"
    own_part = staging / f"part-wr1-foo-wiki-{'b' * 32}"
    sibling_view = staging / f"view-wr1-foo-bar-{'c' * 32}"
    sibling_wiki_view = staging / f"view-wr1-foo-wiki-{'d' * 32}"
    sibling_part = staging / f"part-wr1-foo-bar-output-{'e' * 32}"
    for path in (own_view, own_part, sibling_view, sibling_wiki_view, sibling_part):
        path.mkdir(mode=0o700)

    hosted_drive.archive_epoch(1, "foo", 1, 2, "wiki")

    archive = hosted_drive.storage_area(1, "retained") / "foo" / "epoch-1-to-2"
    assert not own_view.exists() and (archive / f"stage-{own_view.name}").is_dir()
    assert not own_part.exists() and (archive / f"stage-{own_part.name}").is_dir()
    assert sibling_view.is_dir() and not (archive / f"stage-{sibling_view.name}").exists()
    assert sibling_wiki_view.is_dir() and not (archive / f"stage-{sibling_wiki_view.name}").exists()
    assert sibling_part.is_dir() and not (archive / f"stage-{sibling_part.name}").exists()


async def test_hosted_sync_raw_crash_leaves_recoverable_staging_dir(drive_service, agent, monkeypatch):
    await prepare(drive_service, agent)
    hosted_drive = drive_service.drive.hosted
    hosted_drive.hosted_write_gate = lambda _number: None
    hosted_drive.person_root(1).mkdir(parents=True, mode=0o700, exist_ok=True)
    hosted_drive._ensure_person(1)

    shared_raw = hosted_drive.shared / "starter" / "raw"
    shared_raw.mkdir(parents=True, exist_ok=True)
    (shared_raw / "doc.txt").write_bytes(b"Synthetic hosted original")
    view_dir = hosted_drive.person_root(1) / "starter"
    (view_dir / "raw").mkdir(parents=True, exist_ok=True)

    staging = hosted_drive.storage_area(1, "staging")
    seen_entries = []
    real_link = os.link

    def observe_link(src, dst):
        seen_entries.extend(staging.iterdir())
        return real_link(src, dst)

    monkeypatch.setattr(os, "link", observe_link)
    hosted_drive._sync_raw(1, "starter", view_dir, {"files": {"raw/doc.txt": "a" * 64}}, True, {})

    assert seen_entries, "expected _sync_raw to stage in .staging/"
    # Simulate an unclean crash leaving the staged entry behind: recover_hosted must clean it up, not raise.
    for entry in seen_entries:
        if entry.name.startswith("part-wr1-starter-raw-"):
            entry.mkdir(parents=True, mode=0o700, exist_ok=True)
            (entry / "original").write_bytes(b"partial")
        else:
            entry.write_bytes(b"partial")
    hosted_drive.recover_hosted(1)
    assert list(staging.iterdir()) == []


def _unpublished_bytes(drive, number, slug, filename):
    root = drive.storage_area(number, "unpublished") / slug
    if not root.exists():
        return []
    return [p.read_bytes() for p in root.rglob(filename) if p.is_file()]


async def _park_two_tree_edits(drive_service, agent, drive_settings,
                               wiki_bytes=b"Unpublished wiki edit\n",
                               output_bytes=b"Unpublished output artifact\n"):
    await writer(drive_service, agent)
    number = person(drive_service, "reader")
    live = view(drive_settings, drive_service, "reader") / "starter"
    (live / "wiki/index.md").write_bytes(wiki_bytes)
    (live / "output/report.txt").write_bytes(output_bytes)
    await drive_service.share("owner", "starter", "reader", "none")
    assert not live.exists()
    parked = drive_service.drive._park_path(number, "starter")
    assert (parked / "wiki/index.md").read_bytes() == wiki_bytes
    assert (parked / "output/report.txt").read_bytes() == output_bytes
    return number, live, parked


async def test_parked_restore_control_preserves_both_trees_without_autopublish(
        drive_service, agent, drive_settings):
    wiki_bytes = b"Control wiki edit\n"
    output_bytes = b"Control output bytes\n"
    number, live, parked = await _park_two_tree_edits(
        drive_service, agent, drive_settings, wiki_bytes, output_bytes)
    await drive_service.share("owner", "starter", "reader", "write")
    assert (live / "wiki/index.md").read_bytes() == wiki_bytes
    assert (live / "output/report.txt").read_bytes() == output_bytes
    assert not parked.exists()
    assert not drive_service.drive._park_state_path(number, "starter").exists()
    assert drive_service.drive.view_state(number, "starter") is not None
    assert (await accepted(drive_service, "starter", "wiki/index.md")).startswith("# Starter handbook")


@pytest.mark.parametrize("fault", [
    "first_rename",
    "first_moved",
    "second_moved",
    "second_rename",
    "live_rename",
    "state_save",
    "metadata_remove",
])
async def test_parked_restore_fault_and_retry_preserves_both_trees(
        drive_service, agent, drive_settings, monkeypatch, fault):
    from pathlib import Path

    wiki_bytes = f"Wiki edit ({fault})\n".encode()
    output_bytes = f"Output edit ({fault})\n".encode()
    number, live, parked = await _park_two_tree_edits(
        drive_service, agent, drive_settings, wiki_bytes, output_bytes)
    drive = drive_service.drive
    wiki = drive_service.state.wiki("starter")
    park_state = drive._park_state_path(number, "starter")
    real_rename = os.rename
    real_unlink = Path.unlink
    real_save = drive.save_view_state
    triggered = []

    def faulty_rename(src, dst, *args, **kwargs):
        src_p, dst_p = Path(src), Path(dst)
        if not triggered:
            if ((fault == "first_moved" and src_p == parked / "wiki")
                    or (fault == "second_moved" and src_p == parked / "output")):
                triggered.append(fault)
                real_rename(src, dst, *args, **kwargs)
                raise OSError("Synthetic interruption after move")
            if fault == "first_rename" and src_p == parked / "wiki":
                triggered.append(fault)
                raise OSError("Synthetic first rename failure")
            if fault == "second_rename" and src_p == parked / "output":
                triggered.append(fault)
                raise OSError("Synthetic second rename failure")
            if fault == "live_rename" and dst_p == live:
                triggered.append(fault)
                raise OSError("Synthetic live rename failure")
        return real_rename(src, dst, *args, **kwargs)

    def faulty_unlink(self_path, *args, **kwargs):
        if not triggered and fault == "metadata_remove" and self_path == park_state:
            triggered.append(fault)
            raise OSError("Synthetic metadata removal failure")
        return real_unlink(self_path, *args, **kwargs)

    def faulty_save(num, slug, state):
        if not triggered and fault == "state_save" and num == number and slug == "starter":
            triggered.append(fault)
            raise OSError("Synthetic view state save failure")
        return real_save(num, slug, state)

    with monkeypatch.context() as mp:
        mp.setattr(os, "rename", faulty_rename)
        mp.setattr(Path, "unlink", faulty_unlink)
        mp.setattr(drive, "save_view_state", faulty_save)
        with pytest.raises(OSError, match="Synthetic"):
            drive.materialize(number, wiki, "write")
    assert triggered == [fault]

    # Clear fault and retry restoration.
    assert drive.materialize(number, wiki, "write") is True
    assert (live / "wiki/index.md").read_bytes() == wiki_bytes
    assert (live / "output/report.txt").read_bytes() == output_bytes
    assert not parked.exists()
    assert not park_state.exists()
    assert drive.view_state(number, "starter") is not None
    assert (await accepted(drive_service, "starter", "wiki/index.md")).startswith("# Starter handbook")


@pytest.mark.parametrize("mode", ["rollback_fails", "competing_tree", "late_competitor"])
async def test_parked_restore_uncertain_rollback_never_destroys_or_overwrites(
        drive_service, agent, drive_settings, tmp_path, monkeypatch, mode):
    from pathlib import Path

    wiki_bytes = f"Wiki edit ({mode})\n".encode()
    output_bytes = f"Output edit ({mode})\n".encode()
    competing_bytes = b"Competing parked wiki edit\n"
    number, live, parked = await _park_two_tree_edits(
        drive_service, agent, drive_settings, wiki_bytes, output_bytes)
    drive = drive_service.drive
    wiki = drive_service.state.wiki("starter")
    real_rename = os.rename
    live_failed = []
    restore = drive._restore_without_replace

    def faulty_rename(src, dst, *args, **kwargs):
        dst_p = Path(dst)
        if not live_failed and dst_p == live:
            live_failed.append(True)
            if mode == "competing_tree":
                (parked / "wiki").mkdir(mode=0o700)
                (parked / "wiki/index.md").write_bytes(competing_bytes)
            raise OSError("Synthetic live rename failure")
        return real_rename(src, dst, *args, **kwargs)

    def faulty_restore(src, dst):
        if mode == "rollback_fails" and dst == parked / "wiki":
            raise OSError("Synthetic rollback rename failure")
        if mode == "late_competitor" and dst == parked / "output":
            dst.mkdir()  # Appears after preflight. Plain rename would replace this empty tree.
        return restore(src, dst)

    with monkeypatch.context() as mp:
        mp.setattr(os, "rename", faulty_rename)
        mp.setattr(drive, "_restore_without_replace", faulty_restore)
        with pytest.raises(OSError, match="Synthetic live rename failure"):
            drive.materialize(number, wiki, "write")

    # Unresolved stage must NOT have been deleted; competing tree must NOT be overwritten.
    stages = list(drive.staging.glob(f"view-{number}-starter-*"))
    assert len(stages) == 1
    assert (stages[0] / "wiki/index.md").read_bytes() == wiki_bytes
    if mode == "late_competitor":
        assert list((parked / "output").iterdir()) == []
        assert (stages[0] / "output/report.txt").read_bytes() == output_bytes
    if mode == "competing_tree":
        assert (parked / "wiki/index.md").read_bytes() == competing_bytes
        assert not (parked / "output").exists()
        assert (stages[0] / "output/report.txt").read_bytes() == output_bytes
    assert drive._park_state_path(number, "starter").exists()

    # Restarting twice must retain the unresolved stage without losing or overwriting edits.
    Service(drive_settings, LocalForgejo(tmp_path))
    restarted_2 = Service(drive_settings, LocalForgejo(tmp_path))
    assert not list(restarted_2.drive.staging.glob(f"view-{number}-starter-*"))
    assert wiki_bytes in _unpublished_bytes(restarted_2.drive, number, "starter", "index.md")
    if mode == "competing_tree":
        restarted_2.drive.materialize(number, wiki, "write")
        assert (live / "wiki/index.md").read_bytes() != competing_bytes
    restarted_2.drive.settle(number, "starter")
    assert output_bytes in _unpublished_bytes(restarted_2.drive, number, "starter", "report.txt")
    if mode == "competing_tree":
        assert competing_bytes in _unpublished_bytes(restarted_2.drive, number, "starter", "index.md")


@pytest.mark.parametrize("crash_point", [
    "after_wiki_move",
    "after_output_move",
    "output_alone_in_staging",
    "after_live_rename",
])
async def test_parked_restore_process_exit_and_double_restart_preserves_edits(
        drive_service, agent, drive_settings, tmp_path, monkeypatch, crash_point):
    wiki_bytes = f"Crash wiki edit ({crash_point})\n".encode()
    output_bytes = f"Crash output edit ({crash_point})\n".encode()
    number, live, parked = await _park_two_tree_edits(
        drive_service, agent, drive_settings, wiki_bytes, output_bytes)
    drive = drive_service.drive
    staged = drive.staging / f"view-{number}-starter-{'b' * 32}"

    if crash_point == "after_wiki_move":
        staged.mkdir(mode=0o755)
        os.rename(parked / "wiki", staged / "wiki")
    elif crash_point == "after_output_move":
        staged.mkdir(mode=0o755)
        os.rename(parked / "wiki", staged / "wiki")
        os.rename(parked / "output", staged / "output")
    elif crash_point == "output_alone_in_staging":
        staged.mkdir(mode=0o755)
        os.rename(parked / "output", staged / "output")
    elif crash_point == "after_live_rename":
        def crash_before_state_save(*_args):
            raise OSError("Simulated process exit after live rename")

        with monkeypatch.context() as mp:
            mp.setattr(drive, "save_view_state", crash_before_state_save)
            with pytest.raises(OSError, match="Simulated process exit after live rename"):
                drive.materialize(number, drive_service.state.wiki("starter"), "write")
        assert live.is_dir() and drive.view_state(number, "starter") is None

    # Restart twice without losing or overwriting anything.
    Service(drive_settings, LocalForgejo(tmp_path))
    restarted = Service(drive_settings, LocalForgejo(tmp_path))
    wiki = restarted.state.wiki("starter")
    assert restarted.drive.materialize(number, wiki, "write") is True

    wiki_found = (
        ([ (live / "wiki/index.md").read_bytes() ] if (live / "wiki/index.md").is_file() else [])
        + _unpublished_bytes(restarted.drive, number, "starter", "index.md")
    )
    output_found = (
        ([ (live / "output/report.txt").read_bytes() ] if (live / "output/report.txt").is_file() else [])
        + _unpublished_bytes(restarted.drive, number, "starter", "report.txt")
    )
    assert wiki_bytes in wiki_found
    assert output_bytes in output_found
    assert not list(restarted.drive.staging.glob(f"view-{number}-starter-*"))
    assert not restarted.drive._park_state_path(number, "starter").exists()
    assert (await accepted(restarted, "starter", "wiki/index.md")).startswith("# Starter handbook")


@pytest.mark.parametrize("next_role", ["read", "none"])
async def test_parked_restore_revoked_access_keeps_edits_private_from_self_and_others(
        drive_service, agent, drive_settings, monkeypatch, next_role):
    from pathlib import Path

    wiki_bytes = f"Revoked wiki secret ({next_role})\n".encode()
    output_bytes = f"Revoked output secret ({next_role})\n".encode()
    number, live, parked = await _park_two_tree_edits(
        drive_service, agent, drive_settings, wiki_bytes, output_bytes)
    drive = drive_service.drive
    wiki = drive_service.state.wiki("starter")
    real_rename = os.rename

    def fail_second(src, dst, *args, **kwargs):
        if Path(src) == parked / "output":
            raise OSError("Synthetic second rename failure")
        return real_rename(src, dst, *args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(os, "rename", fail_second)
        with pytest.raises(OSError, match="Synthetic second rename failure"):
            drive.materialize(number, wiki, "write")

    # Revoke or downgrade access before retry, and ensure another viewer gets a view.
    await drive_service.add_drive_device("owner", "Owner laptop")
    await drive_service.share("owner", "starter", "reader", next_role)
    if next_role == "none":
        drive.settle(number, "starter")
        assert not live.exists()
    else:
        assert (live / "wiki/index.md").read_bytes() != wiki_bytes
        assert not (live / "output/report.txt").exists()

    # Revoked writer's bytes stay private in their own unpublished recovery area.
    assert wiki_bytes in _unpublished_bytes(drive, number, "starter", "index.md")
    assert output_bytes in _unpublished_bytes(drive, number, "starter", "report.txt")

    # Another viewer never sees the revoked writer's edits.
    owner_view = view(drive_settings, drive_service, "owner") / "starter"
    assert (owner_view / "wiki/index.md").read_bytes() != wiki_bytes
    assert not (owner_view / "output/report.txt").exists()
    assert (await accepted(drive_service, "starter", "wiki/index.md")).startswith("# Starter handbook")


async def test_parked_restore_one_tree_legacy_view_fault_and_retry(
        drive_service, agent, drive_settings, monkeypatch):
    from pathlib import Path

    await writer(drive_service, agent)
    number = person(drive_service, "reader")
    live = view(drive_settings, drive_service, "reader") / "starter"
    wiki_bytes = b"Legacy one-tree wiki edit\n"
    (live / "wiki/index.md").write_bytes(wiki_bytes)
    state = drive_service.drive.view_state(number, "starter")
    state["writable_trees"] = False
    drive_service.drive.save_view_state(number, "starter", state)
    await drive_service.share("owner", "starter", "reader", "none")

    drive = drive_service.drive
    parked = drive._park_path(number, "starter")
    assert (parked / "wiki/index.md").read_bytes() == wiki_bytes
    assert not (parked / "output").exists()

    wiki = drive_service.state.wiki("starter")
    real_rename = os.rename
    failed = []

    def fail_live(src, dst, *args, **kwargs):
        if not failed and Path(dst) == live:
            failed.append(True)
            raise OSError("Synthetic live rename failure")
        return real_rename(src, dst, *args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(os, "rename", fail_live)
        with pytest.raises(OSError, match="Synthetic live rename failure"):
            drive.materialize(number, wiki, "write")

    # Rollback returns only the original parked wiki/ tree, not freshly copied output/.
    assert (parked / "wiki/index.md").read_bytes() == wiki_bytes
    assert not (parked / "output").exists()
    assert drive._park_state_path(number, "starter").exists()

    assert drive.materialize(number, wiki, "write") is True
    assert (live / "wiki/index.md").read_bytes() == wiki_bytes
    assert (live / "output").is_dir()
    assert not parked.exists()
    assert not drive._park_state_path(number, "starter").exists()


async def test_hosted_recovery_recognizes_output_alone_and_preserves_faulted_unpark(
        drive_service, agent, monkeypatch):
    from pathlib import Path

    await prepare(drive_service, agent)
    hosted = drive_service.drive.hosted
    hosted.hosted_write_gate = lambda _number: None
    hosted.person_root(1).mkdir(parents=True, mode=0o700, exist_ok=True)
    hosted._ensure_person(1)

    # 1. Hosted startup recovery must recognize output/ alone in .staging/ and survive double recovery.
    output_only_bytes = b"Hosted output-only edit\n"
    staged = hosted.storage_area(1, "staging") / f"view-wr1-starter-{'c' * 32}"
    (staged / "output").mkdir(parents=True, mode=0o700)
    (staged / "output/report.txt").write_bytes(output_only_bytes)
    hosted.recover_hosted(1)
    hosted.recover_hosted(1)
    assert not staged.exists()
    assert output_only_bytes in _unpublished_bytes(hosted, 1, "starter", "report.txt")

    # 2. Hosted parked restoration survives second-rename and metadata-removal faults on retry.
    wiki = drive_service.state.wiki("starter")
    assert hosted.materialize(1, wiki, "write") is True
    live = hosted.person_root(1) / "starter"
    wiki_bytes = b"Hosted wiki edit\n"
    output_bytes = b"Hosted output edit\n"
    (live / "wiki/index.md").write_bytes(wiki_bytes)
    (live / "output/report.txt").write_bytes(output_bytes)
    hosted.withdraw(1, "starter", park=True)
    parked = hosted._park_path(1, "starter")
    park_state = hosted._park_state_path(1, "starter")
    assert (parked / "wiki/index.md").read_bytes() == wiki_bytes
    assert (parked / "output/report.txt").read_bytes() == output_bytes

    real_rename = os.rename
    real_unlink = Path.unlink
    failed_second = []
    failed_meta = []

    def fail_second(src, dst, *args, **kwargs):
        if not failed_second and Path(src) == parked / "output":
            failed_second.append(True)
            raise OSError("Synthetic hosted second rename failure")
        return real_rename(src, dst, *args, **kwargs)

    def fail_meta(self_path, *args, **kwargs):
        if not failed_meta and self_path == park_state:
            failed_meta.append(True)
            raise OSError("Synthetic hosted metadata unlink failure")
        return real_unlink(self_path, *args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(os, "rename", fail_second)
        with pytest.raises(OSError, match="Synthetic hosted second rename failure"):
            hosted.materialize(1, wiki, "write")
    assert (parked / "wiki/index.md").read_bytes() == wiki_bytes
    assert (parked / "output/report.txt").read_bytes() == output_bytes

    with monkeypatch.context() as mp:
        mp.setattr(Path, "unlink", fail_meta)
        with pytest.raises(OSError, match="Synthetic hosted metadata unlink failure"):
            hosted.materialize(1, wiki, "write")
    assert hosted.materialize(1, wiki, "write") is True
    assert (live / "wiki/index.md").read_bytes() == wiki_bytes
    assert (live / "output/report.txt").read_bytes() == output_bytes
    assert not parked.exists()
    assert not park_state.exists()


def _install_revision(service, changes):
    """Advance the synthetic accepted tree without projecting any person's view."""
    wiki = service.state.wiki("starter")
    repo = service.git.sync(wiki)
    for name, data in changes.items():
        path = repo / name
        if data is None:
            path.unlink()
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
    service.git.run(repo, "add", "--all")
    service.git.run(repo, "commit", "-m", "Accepted revision")
    service.git.run(repo, "push", "origin", "HEAD:main")
    drive = service.drive
    drive.install("starter", drive.build(wiki, drive.snapshot(wiki)))
    return wiki


@pytest.mark.parametrize("hosted", [False, True])
@pytest.mark.parametrize("fault", ["unpark", "retry", "later", "mid_sync"])
async def test_interrupted_sync_never_presents_accepted_reverts_as_edits(
        drive_service, agent, monkeypatch, hosted, fault):
    await prepare(drive_service, agent)
    drive = drive_service.drive.hosted if hosted else drive_service.drive
    if hosted:
        drive.hosted_write_gate = lambda _number: None
        drive.person_root(2).mkdir(parents=True)
    original = {"wiki/change.md": b"Before\n", "output/remove.txt": b"Before\n", "wiki/add.md": None}
    wiki = _install_revision(drive_service, {k: v for k, v in original.items() if v})
    drive.materialize(2, wiki, "write")
    live = drive.person_root(2) / "starter"
    (live / "wiki/mine.md").write_bytes(b"My own edit\n")
    drive.withdraw(2, "starter")
    if fault == "later":
        drive.materialize(2, wiki, "write")
    if fault == "retry":
        with monkeypatch.context() as mp:
            def interrupt(*_args):
                raise OSError("Lost first save")
            mp.setattr(drive, "save_view_state", interrupt)
            with pytest.raises(OSError, match="Lost first save"):
                drive.materialize(2, wiki, "write")
    _install_revision(drive_service, {"wiki/change.md": b"After\n", "output/remove.txt": None,
                                     "wiki/add.md": b"Accepted addition\n"})
    save, place = drive.save_view_state, drive._place

    def fail_save(*args):
        if (live / "wiki/add.md").exists():
            raise OSError("Interrupted refresh")
        return save(*args)

    def fail_mid_sync(*args, **kwargs):
        placed = place(*args, **kwargs)
        if args[3] == "wiki/add.md":
            raise DriveError("Interrupted refresh")
        return placed

    with monkeypatch.context() as mp:
        if fault == "mid_sync":
            mp.setattr(drive, "_place", fail_mid_sync)
        else:
            mp.setattr(drive, "save_view_state", fail_save)
        with pytest.raises((OSError, DriveError), match="Interrupted refresh"):
            drive.materialize(2, wiki, "write")
    assert drive.view_state(2, "starter") is None  # A publisher cannot scan the ambiguous view.
    _install_revision(drive_service, original)
    for _ in range(2):
        drive.materialize(2, wiki, "write")
        state = drive.view_state(2, "starter")
        assert drive.scan(2, "starter", state)["edits"].keys() <= {"wiki/mine.md"}
        for path, data in original.items():
            assert (live / path).read_bytes() == data if data else not (live / path).exists()
    assert b"My own edit\n" in _unpublished_bytes(drive, 2, "starter", "mine.md")


@pytest.mark.parametrize("legacy", [True, False])
@pytest.mark.parametrize("revoke", [True, False])
async def test_live_rename_then_raise_preserves_reconstructed_base_through_settle(
        drive_service, agent, monkeypatch, legacy, revoke):
    await prepare(drive_service, agent)
    drive = drive_service.drive
    wiki = _install_revision(drive_service, {"output/stale.txt": b"Old\n"})
    drive.materialize(2, wiki, "write")
    live = drive.person_root(2) / "starter"
    (live / "wiki/mine.md").write_bytes(b"Private\n")
    if legacy:
        state = drive.view_state(2, "starter")
        state["writable_trees"] = False
        drive.save_view_state(2, "starter", state)
    drive.withdraw(2, "starter")
    if not legacy:
        # A failed rollback left only wiki/ parked and output/ in private staging.
        stage = drive.staging / f"view-2-starter-{'f' * 32}"
        stage.mkdir()
        os.rename(drive._park_path(2, "starter") / "output", stage / "output")
        drive.prepare()
        # An earlier withdrawal may have retired the view before unlinking its state.
        drive.save_view_state(2, "starter", drive._read_view_state(drive._park_state_path(2, "starter")))
    _install_revision(drive_service, {"output/stale.txt": None, "output/new.txt": b"New\n"})
    rename = os.rename

    def interrupt(src, dst, **kwargs):
        rename(src, dst, **kwargs)
        if dst == live:
            raise OSError("Interrupted after publication")

    with monkeypatch.context() as mp:
        mp.setattr(os, "rename", interrupt)
        with pytest.raises(OSError, match="Interrupted after publication"):
            drive.materialize(2, wiki, "write")
    drive.settle(2, "starter", older_than=0)
    parked = drive._read_view_state(drive._park_state_path(2, "starter"))
    assert parked and parked["writable_trees"]
    assert "output/stale.txt" not in parked["base"]
    assert parked["base"]["output/new.txt"] == drive.manifest("starter")["files"]["output/new.txt"]
    _install_revision(drive_service, {"output/new.txt": None, "output/stale.txt": b"Old\n"})
    drive.materialize(2, wiki, "read" if revoke else "write")
    if revoke:
        assert not (live / "wiki/mine.md").exists()
        assert b"Private\n" in _unpublished_bytes(drive, 2, "starter", "mine.md")
    else:
        assert (live / "wiki/mine.md").read_bytes() == b"Private\n"
        assert not (live / "output/new.txt").exists()
        assert (live / "output/stale.txt").read_bytes() == b"Old\n"
        assert drive.scan(2, "starter", drive.view_state(2, "starter"))["edits"].keys() == {"wiki/mine.md"}


async def test_nonwriter_parked_state_cannot_restore_private_files(drive_service, agent, drive_settings):
    number, live, _ = await _park_two_tree_edits(drive_service, agent, drive_settings)
    drive = drive_service.drive
    path = drive._park_state_path(number, "starter")
    drive._save_json(path, {**drive._read_view_state(path), "mode": "read"})
    drive.materialize(number, drive_service.state.wiki("starter"), "write")
    assert not (live / "output/report.txt").exists()
    assert b"Unpublished output artifact\n" in _unpublished_bytes(drive, number, "starter", "report.txt")
