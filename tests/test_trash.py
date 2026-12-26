"""Disposable backend evidence for Trash; no live identity, Forgejo or model calls."""

import asyncio
import shutil
import sqlite3
import threading
from contextlib import AsyncExitStack
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from conftest import LocalForgejo
from fastmcp import Client

from wiki_hub.forgejo import Forgejo, ForgejoError
from wiki_hub.gitstore import ContentError
from wiki_hub.lifecycle import TRASH_STATES, safe_remove
from wiki_hub.mcp import create_mcp
from wiki_hub.service import Denied, Service
from wiki_hub.state import AccessConflict, State


@pytest.fixture
def backend(service, monkeypatch):
    events = []
    monkeypatch.setattr(service.forgejo, "set_archived", lambda *args: events.append(("archive", args[-1])))
    monkeypatch.setattr(service.forgejo, "revoke_repository_credentials",
                        lambda *args: events.append(("revoke", sorted(args[-1]))))
    monkeypatch.setattr(service.forgejo, "project_repository_access",
                        lambda *args: events.append(("roles", args[-1])))

    def delete(_owner, slug, _identifier):
        events.append(("delete", slug))
        safe_remove(service.forgejo.directory, slug + ".git")

    monkeypatch.setattr(service.forgejo, "delete_repository", delete, raising=False)
    service.trash_events = events
    return service


@pytest.mark.parametrize("previous", ["ready", "archived", "initializing"])
async def test_direct_trash_preserves_storage_grants_and_restores_in_one_step(backend, previous):
    service = backend
    await service.create("owner", "handbook", "Handbook")
    await service.share("owner", "handbook", "reader", "read")
    if previous == "archived":
        await service.archive("owner", "handbook", True)
    elif previous == "initializing":
        service.state.lifecycle_status("handbook", previous)
    service.state.add_job("failed-job", "handbook", "owner", "note.txt", "", "")
    service.state.update_job("failed-job", "failed", error="Synthetic failure")
    grants = service.state.grants("handbook")
    revision = service.git.revision(service.git.repo("handbook"))
    service.trash_events.clear()
    before = datetime.now(UTC)
    result = await service.trash("owner", "handbook")
    assert result == {"wiki": "handbook", "status": "trashed", "pending": False,
                      "previous_status": previous, "purge_at": service.state.wiki("handbook")["purge_at"],
                      "can_restore": True}
    deadline = datetime.fromisoformat(result["purge_at"])
    assert before + timedelta(days=30) <= deadline <= datetime.now(UTC) + timedelta(days=30)
    assert service.trash_events == [("archive", True), ("revoke", ["owner", "reader"]), ("roles", {})]
    assert (await service.trash("owner", "handbook"))["purge_at"] == result["purge_at"]
    assert service.state.wiki("handbook")["slug"] == "handbook"
    assert service.git.revision(service.git.repo("handbook")) == revision
    assert service.state.grants("handbook") == grants
    assert await service.list_wikis("owner", include_archived=True) == []
    [row] = await service.list_trash("owner")
    assert row["purge_at"] == result["purge_at"] and row["label"] == "Handbook"
    assert set(row) == {"slug", "wiki", "status", "created", "pending", "previous_status", "purge_at",
                        "title", "owner", "shared_count", "label", "short_name", "name_version"}
    restored = await service.restore("owner", "handbook")
    assert restored == {"wiki": "handbook", "status": previous, "pending": False,
                        "previous_status": previous, "purge_at": None}
    assert service.trash_events[-1] == ("archive", previous == "archived")
    assert service.state.job("failed-job")["status"] == "failed"
    assert service.state.grants("handbook") == grants
    assert await service.list_trash("owner") == []
    if previous == "ready":
        assert await service.pages("reader", "handbook")
    elif previous == "archived":
        with pytest.raises(Denied):
            await service.pages("owner", "handbook")
    else:
        assert (await service.create("owner", "handbook", "Recovery"))["status"] == "ready"


async def test_failed_creation_can_be_trashed_without_finishing_seed(backend, monkeypatch):
    def fail(*args):
        raise ContentError("Synthetic seed failure")
    monkeypatch.setattr(backend.git, "seed", fail)
    with pytest.raises(ContentError):
        await backend.create("owner", "incomplete", "Incomplete")
    assert backend.state.wiki("incomplete")["status"] == "initializing"
    assert (await backend.trash("owner", "incomplete"))["previous_status"] == "initializing"
    assert (await backend.restore("owner", "incomplete"))["status"] == "initializing"


async def test_authority_and_metadata_for_suspended_owner(backend):
    service = backend
    await service.create("owner", "private", "Notes", owner="person")
    await service.share("person", "private", "manager", "admin")
    await service.share("person", "private", "owner", "read")
    agent = await service.add_agent("owner", "Synthetic worker")
    await service.share("person", "private", agent["id"], "read")
    for subject in ("manager", "outsider", agent["id"]):
        with pytest.raises(Denied):
            await service.trash(subject, "private")
    await service.user_status("owner", "person", True)
    with pytest.raises(Denied):
        await service.trash("person", "private")
    await service.trash("owner", "private")
    [row] = await service.list_trash("owner")
    assert row["title"] == "Notes" and row["owner"] == {"name": "another person"}
    assert await service.list_trash("manager") == []
    assert await service.list_trash("outsider") == []
    for subject in ("manager", "outsider", agent["id"]):
        with pytest.raises(Denied):
            await service.purge(subject, "private", "private")
    with pytest.raises(Denied):
        await service.list_trash(agent["id"])
    for subject in ("owner", "person", "manager", agent["id"]):
        with pytest.raises(Denied):
            await service.restore(subject, "private")
    await service.user_status("owner", "person", False)
    assert (await service.restore("person", "private"))["status"] == "ready"


@pytest.mark.parametrize("pending", ["provisioning", "activating", "archiving", "reopening", "ownership", "rename"])
async def test_pending_operations_refuse_trash_without_touching_backend(backend, pending):
    await backend.create("owner", "handbook", "Handbook")
    if pending == "ownership":
        backend.state.begin_ownership("ownership-operation", "handbook", "owner", "next", "owner",
                                      backend.state.access_version("handbook"), "new-storage")
    elif pending == "rename":
        backend.state.add_job("rename-job", "handbook", "owner", "wiki/index.md", "", "", kind="rename")
        backend.state.begin_rename("rename-job", "handbook", "owner", "Renamed", "Handbook")
    else:
        backend.state.lifecycle_status("handbook", pending)
    backend.trash_events.clear()
    with pytest.raises(AccessConflict):
        await backend.trash("owner", "handbook")
    assert backend.trash_events == []
    assert backend.state.wiki("handbook")["purge_at"] is None


@pytest.mark.parametrize("status", sorted(TRASH_STATES))
async def test_all_content_and_connected_mcp_paths_remain_sealed(backend, status):
    service = backend
    await service.create("owner", "handbook", "Handbook")
    await service.share("owner", "handbook", "reader", "read")
    agent = await service.add_agent("owner", "Synthetic worker")
    await service.share("owner", "handbook", agent["id"], "contribute")
    service.state.add_job("retained", "handbook", "owner", "note.txt", "", "", submission_id="retained")
    async with AsyncExitStack() as stack:
        clients = []
        for subject in ("owner", "reader", agent["id"]):
            client = await stack.enter_async_context(Client(create_mcp(service, subject_provider=lambda s=subject: s)))
            await client.call_tool("wiki_pages", {"wiki": "handbook"})
            clients.append((subject, client))
        await service.trash("owner", "handbook")
        service.state.lifecycle_status("handbook", status)
        for subject, client in clients:
            assert await service.list_wikis(subject, include_archived=True) == []
            for operation in (
                service.pages(subject, "handbook"), service.read_page(subject, "handbook", "wiki/index.md"),
                service.history(subject, "handbook"), service.clone(subject, "handbook", write=False),
                service.extract_preview(subject, "handbook", "note.txt", "bm90ZQ=="),
                service.ingest(subject, "handbook", "note.txt", "bm90ZQ=="),
                service.jobs(subject, "handbook"), service.job(subject, "retained"),
                service.submission(subject, "handbook", "retained"),
                service.search(subject, "handbook", "Handbook"),
                service.maintain(subject, "handbook", "Update index", "new-edit"),
            ):
                with pytest.raises(Denied):
                    await operation
            for name, args in (("wiki_pages", {"wiki": "handbook"}),
                               ("wiki_read", {"wiki": "handbook", "path": "wiki/index.md"}),
                               ("wiki_ingest_status", {"job_id": "retained"}),
                               ("wiki_history", {"wiki": "handbook"})):
                assert (await client.call_tool(name, args, raise_on_error=False)).is_error
            assert (await client.call_tool("wiki_list", {})).data == []
            assert (await client.call_tool("wiki_search", {"query": "Handbook"})).data["results"] == []
            assert not service.copies_allowed(subject, "handbook")
        with pytest.raises(ContentError):
            await service.create("owner", "handbook", "Replacement")
        with pytest.raises(Denied):
            await service.archive("owner", "handbook", False)
        assert service.drive_access("handbook") == {}


@pytest.mark.parametrize("step", ["set_archived", "revoke_repository_credentials", "project_repository_access"])
async def test_failed_seal_keeps_deadline_and_restart_retry_fence(backend, monkeypatch, step):
    await backend.create("owner", "handbook", "Handbook")
    original = getattr(backend.forgejo, step)
    def fail(*args):
        raise ForgejoError("Synthetic unavailable backend")
    monkeypatch.setattr(backend.forgejo, step, fail)
    with pytest.raises(ForgejoError):
        await backend.trash("owner", "handbook")
    wiki = State(backend.settings.state_dir).wiki("handbook")
    assert wiki["status"] == "trashing" and wiki["trash_sealed"] == 0
    assert (await backend.list_trash("owner"))[0]["pending"]
    with pytest.raises(ContentError):
        await backend.purge("owner", "handbook", "handbook")
    monkeypatch.setattr(backend.forgejo, step, original)
    restarted = Service(backend.settings, backend.forgejo)
    await restarted.reconcile_archive_seals()
    assert restarted.state.wiki("handbook")["status"] == "trashed"
    assert restarted.state.wiki("handbook")["purge_at"] == wiki["purge_at"]


async def test_jobs_interrupt_without_replay_and_uncertain_acceptance_survives(backend):
    await backend.create("owner", "handbook", "Handbook")
    for status in ("queued", "running", "publishing", "uncertain", "completed", "failed"):
        backend.state.add_job(status, "handbook", "owner", "note.txt", "", "")
        backend.state.update_job(status, status, candidate_revision="a" * 40 if status == "publishing" else None)
    await backend.trash("owner", "handbook")
    await backend.restore("owner", "handbook")
    for status in ("queued", "running", "publishing", "uncertain", "completed", "failed"):
        assert backend.state.job(status)["status"] == {
            "queued": "interrupted", "running": "interrupted", "publishing": "uncertain"}.get(status, status)
    assert backend.state.job("publishing")["candidate_revision"] == "a" * 40
    assert backend.tasks == set()


async def test_restore_rechecks_current_grants_accounts_and_copy_policies(backend):
    await backend.create("owner", "handbook", "Handbook")
    for member in ("reader", "revoked", "suspended", "pending", "no-copies"):
        await backend.share("owner", "handbook", member, "read")
    await backend.trash("owner", "handbook")
    backend.state.set_grant("handbook", "revoked", "none")
    backend.state.projected("handbook", "revoked")
    backend.state.set_user_status("suspended", True)
    backend.state.set_grant("handbook", "pending", "read")
    backend.state.set_copy_setting("user", "no-copies", False)
    backend.state.copy_projected("user", "no-copies")
    backend.trash_events.clear()
    await backend.restore("owner", "handbook")
    assert backend.trash_events == [("archive", True),
        ("revoke", ["no-copies", "owner", "pending", "reader", "suspended"]),
        ("roles", {}), ("roles", {"owner": "admin", "reader": "read"}), ("archive", False)]
    assert backend.state.role("revoked", "handbook") is None


async def test_cancelled_trash_drains_projection_before_restore(backend, monkeypatch):
    await backend.create("owner", "handbook", "Handbook")
    entered, release = threading.Event(), threading.Event()
    def block(*args):
        if args[-1]:
            entered.set()
            assert release.wait(10)
    monkeypatch.setattr(backend.forgejo, "set_archived", block)
    task = asyncio.create_task(backend.trash("owner", "handbook"))
    await asyncio.wait_for(asyncio.to_thread(entered.wait), 5)
    task.cancel()
    restore = asyncio.create_task(backend.restore("owner", "handbook"))
    try:
        await asyncio.sleep(0)
        assert not task.done() and not restore.done()
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert (await restore)["status"] == "ready"


async def test_failed_restore_is_sealed_and_retries_without_model_execution(backend, monkeypatch):
    await backend.create("owner", "handbook", "Handbook")
    await backend.trash("owner", "handbook")
    original = backend.forgejo.set_archived
    def fail(*args):
        if not args[-1]:
            raise ForgejoError("Synthetic uncertain unarchive")
        original(*args)
    monkeypatch.setattr(backend.forgejo, "set_archived", fail)
    with pytest.raises(ForgejoError):
        await backend.restore("owner", "handbook")
    assert backend.state.wiki("handbook")["status"] == "restoring"
    with pytest.raises(Denied):
        await backend.pages("owner", "handbook")
    restarted = Service(backend.settings, backend.forgejo)
    await restarted.maintain_trash()
    assert restarted.state.wiki("handbook")["status"] == "restoring"
    monkeypatch.setattr(backend.forgejo, "set_archived", original)
    assert (await restarted.restore("owner", "handbook"))["status"] == "ready"


async def test_named_retained_edits_block_trash_without_disclosing_private_identifiers(backend):
    await backend.create("owner", "handbook", "Handbook")
    number = backend.state.inbox_person("private-person-id")
    backend.state.update_owner_profile("private-person-id", "Taylor Example")
    folder = backend.settings.state_dir / "drive-unpublished" / f"wp{number}" / "handbook" / "held"
    folder.mkdir(parents=True)
    (folder / "note.md").write_text("Unpublished evidence")
    with pytest.raises(ContentError, match="Taylor Example") as error:
        await backend.trash("owner", "handbook")
    assert "private-person-id" not in str(error.value) and str(folder) not in str(error.value)
    assert backend.state.wiki("handbook")["status"] == "ready"
    assert (folder / "note.md").read_text() == "Unpublished evidence"


async def test_purge_removes_all_local_stores_and_only_minimal_state(backend, tmp_path):
    from wiki_hub.drive import Drive

    # Removal of retained Drive stores requires its configured recovery path.
    # Disabled integration must instead refuse completion (separate regressions).
    backend.settings = replace(backend.settings, drive_dir=tmp_path / "drive",
                               drive_control_dir=tmp_path / "control", drive_server="files.example.test")
    backend.drive = Drive(backend.settings, backend.git)
    backend.drive.prepare()
    await backend.create("owner", "handbook", "Handbook")
    await backend.create("owner", "neighbor", "Neighbor")
    await asyncio.gather(*backend.tasks)
    await backend.share("owner", "handbook", "reader", "read")
    await backend.wiki_settings("owner", "handbook", False)
    backend.state.add_job("source-job", "handbook", "owner", "note.txt", "/outside/do-not-use", "private instructions")
    backend.state.update_job("source-job", "uncertain", candidate_revision="b" * 40)
    root = backend.settings.state_dir
    for relative in ("originals/handbook/file", "indexes/handbook.db", "indexes/handbook.db-wal",
                     "indexes/handbook.db-shm", "sources/source-job/note.txt", "drive-manifests/handbook.json",
                     "drive-manifests/views/wp1/handbook.json", "drive-manifests/parked/wp1/handbook.json"):
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("Synthetic storage")
    for name in ("source-job", "drive-source-job", "unrelated"):
        (backend.settings.workspace_dir / name).mkdir()
        (backend.settings.workspace_dir / name / "retained").write_text("Synthetic work")
    await backend.trash("owner", "handbook")
    for confirm in (None, "Handbook", " handbook", "handbook ", True):
        with pytest.raises(ContentError):
            await backend.purge("owner", "handbook", confirm)
    result = await backend.purge("owner", "handbook", "handbook")
    assert result["status"] == "purged" and not result["pending"]
    assert backend.state.wiki("handbook") is None and backend.state.job("source-job") is None
    assert backend.state.wiki("neighbor") and backend.git.repo("neighbor").exists()
    assert not (backend.forgejo.directory / "handbook.git").exists()
    assert not backend.git.repo("handbook").exists()
    assert not (root / "originals/handbook").exists()
    assert not list((root / "indexes").glob("handbook.db*"))
    assert not (root / "sources/source-job").exists()
    assert not (root / "drive-manifests/handbook.json").exists()
    assert not (root / "drive-manifests/views/wp1/handbook.json").exists()
    assert not (backend.settings.workspace_dir / "source-job").exists()
    assert not (backend.settings.workspace_dir / "drive-source-job").exists()
    assert (backend.settings.workspace_dir / "unrelated/retained").exists()
    with backend.state.connect() as db:
        for table in ("grants", "jobs", "access_versions", "access_operations",
                      "ownership_operations", "rename_intents"):
            assert db.execute(f"SELECT count(*) FROM {table} WHERE wiki='handbook'").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM copy_settings WHERE kind='wiki' AND key='handbook'").fetchone()[0] == 0
    assert set(backend.state.purge_tombstone("handbook")) == {"slug", "owner_hash", "purged_at"}
    assert (await backend.purge("owner", "handbook", "handbook"))["status"] == "purged"
    with pytest.raises(Denied):
        await backend.purge("outsider", "handbook", "handbook")


async def test_auto_purge_and_retry_through_startup_hook_on_copied_state(backend, tmp_path, monkeypatch):
    await backend.create("owner", "expired", "Expired")
    await backend.create("owner", "future", "Future")
    await backend.create("owner", "archive", "Archived")
    await backend.trash("owner", "expired")
    await backend.trash("owner", "future")
    await backend.archive("owner", "archive", True)
    with backend.state.connect() as db:
        db.execute("UPDATE wikis SET purge_at=? WHERE slug='expired'",
                   ((datetime.now(UTC) - timedelta(seconds=1)).isoformat(),))
    copied = tmp_path / "rehearsal"
    copied.mkdir()
    with backend.state.connect() as source, sqlite3.connect(copied / "wiki-hub.db") as target:
        source.backup(target)
    # Copy content, and point the rehearsal's fake remote at its own disposable repositories.
    shutil.copytree(backend.settings.state_dir / "repos", copied / "repos")
    remote = tmp_path / "rehearsal-remotes"
    remote.mkdir()
    for slug in ("expired", "future", "archive"):
        shutil.copytree(backend.forgejo.directory / (slug + ".git"), remote / (slug + ".git"))
    forgejo = LocalForgejo(remote)
    def fail(*args):
        raise ForgejoError("Synthetic deletion unavailable")
    monkeypatch.setattr(forgejo, "delete_repository", fail, raising=False)
    rehearsal = Service(replace(backend.settings, state_dir=copied, workspace_dir=tmp_path / "rehearsal-work"), forgejo)
    await rehearsal.reconcile_archive_seals()
    assert rehearsal.state.wiki("expired")["status"] == "purging"
    assert rehearsal.state.purge_tombstone("expired") is None
    monkeypatch.setattr(forgejo, "delete_repository",
                        lambda owner, slug, identifier: safe_remove(remote, slug + ".git"))
    await rehearsal.reconcile_archive_seals()
    assert rehearsal.state.wiki("expired") is None
    assert rehearsal.state.wiki("future")["status"] == "trashed"
    assert rehearsal.state.wiki("archive")["status"] == "archived"
    assert backend.state.wiki("expired")["status"] == "trashed"
    assert (backend.forgejo.directory / "expired.git").exists()


async def test_uncertain_remote_delete_and_local_failure_never_report_success(backend, monkeypatch):
    await backend.create("owner", "handbook", "Handbook")
    await backend.trash("owner", "handbook")
    delete = backend.forgejo.delete_repository
    def lost_response(*args):
        delete(*args)
        raise ForgejoError("Synthetic lost response")
    monkeypatch.setattr(backend.forgejo, "delete_repository", lost_response)
    with pytest.raises(ForgejoError):
        await backend.purge("owner", "handbook", "handbook")
    assert backend.state.wiki("handbook")["status"] == "purging"
    assert backend.state.purge_tombstone("handbook") is None
    monkeypatch.setattr(backend.forgejo, "delete_repository", delete)
    cleanup = backend._purge_storage
    def fail(slug):
        cleanup(slug)
        raise OSError("Synthetic local fsync/removal failure")
    monkeypatch.setattr(backend, "_purge_storage", fail)
    with pytest.raises(OSError):
        await backend.purge("owner", "handbook", "handbook")
    assert backend.state.wiki("handbook")["status"] == "purging"
    assert backend.state.purge_tombstone("handbook") is None
    monkeypatch.setattr(backend, "_purge_storage", cleanup)
    assert (await backend.purge("owner", "handbook", "handbook"))["status"] == "purged"


async def test_cancelled_purge_retains_fence_and_drains_delete_before_retry(backend, monkeypatch):
    await backend.create("owner", "handbook", "Handbook")
    await backend.trash("owner", "handbook")
    entered, release = threading.Event(), threading.Event()
    delete = backend.forgejo.delete_repository
    def blocked(*args):
        entered.set()
        assert release.wait(10)
        delete(*args)
    monkeypatch.setattr(backend.forgejo, "delete_repository", blocked)
    task = asyncio.create_task(backend.purge("owner", "handbook", "handbook"))
    await asyncio.wait_for(asyncio.to_thread(entered.wait), 5)
    task.cancel()
    retry = asyncio.create_task(backend.purge("owner", "handbook", "handbook"))
    try:
        await asyncio.sleep(0)
        assert not task.done() and not retry.done()
        assert backend.state.wiki("handbook")["status"] == "purging"
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert (await retry)["status"] == "purged"


@pytest.mark.parametrize("where", ["parent", "root", "leaf", "internal"])
async def test_purge_never_traverses_unsafe_symlinks(backend, tmp_path, where):
    await backend.create("owner", "handbook", "Handbook")
    await backend.trash("owner", "handbook")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep").write_text("Unrelated bytes")
    root = backend.settings.state_dir
    if where == "parent":
        (root / "originals").symlink_to(outside, target_is_directory=True)
    elif where == "root":
        moved = tmp_path / "real-state"
        root.rename(moved)
        root.symlink_to(moved, target_is_directory=True)
    elif where == "leaf":
        (root / "originals").mkdir()
        (root / "originals/handbook").symlink_to(outside, target_is_directory=True)
    else:
        (backend.git.repo("handbook") / "escape").symlink_to(outside, target_is_directory=True)
    if where in {"root", "parent"}:
        from wiki_hub.drive import DriveError
        with pytest.raises((OSError, DriveError)):
            await backend.purge("owner", "handbook", "handbook")
        assert backend.state.wiki("handbook")["status"] in {"trashed", "purging"}
    else:
        assert (await backend.purge("owner", "handbook", "handbook"))["status"] == "purged"
    assert (outside / "keep").read_text() == "Unrelated bytes"


@pytest.mark.parametrize("responses", [
    [(404, None), (200, {"id": 7, "name": "moved"})],
    [(404, None), (403, None)],
    [(200, {"id": 8})],
    [(500, None)],
    [(200, {"id": 7}), (500, None)],
    [(200, {"id": 7}), (204, None), (200, {"id": 7})],
])
def test_forgejo_delete_stays_pending_when_identity_or_removal_unconfirmed(settings, responses):
    replies = iter(responses)
    methods = []
    def handle(request):
        methods.append(request.method)
        status, body = next(replies)
        return httpx.Response(status, json=body) if body else httpx.Response(status)
    forgejo = Forgejo(settings, httpx.Client(base_url="https://git.example.test/api/v1",
                                           transport=httpx.MockTransport(handle)))
    with pytest.raises(ForgejoError):
        forgejo.delete_repository("storage", "handbook", 7)
    assert len(methods) == len(responses)


@pytest.mark.parametrize("edit", [False, True])
async def test_drive_clean_views_withdraw_and_named_unpublished_saves_block(backend, tmp_path, edit):
    from wiki_hub.drive import Drive

    backend.settings = replace(backend.settings, drive_dir=tmp_path / "drive",
                               drive_control_dir=tmp_path / "control", drive_server="files.example.test")
    backend.drive = Drive(backend.settings, backend.git)
    backend.drive.prepare()
    backend.state.add_drive_device("computer", "owner", "Computer")
    backend.state.update_owner_profile("owner", "Morgan Example")
    await backend.create("owner", "handbook", "Handbook")
    await asyncio.gather(*backend.tasks)
    await backend.refresh_drive("handbook")
    number = backend.state.inbox_person("owner")
    view = backend.drive.person_root(number) / "handbook"
    assert (view / "wiki/index.md").exists()
    if edit:
        (view / "wiki/index.md").write_text("# Unpublished save\n")
        with pytest.raises(ContentError, match="Morgan Example"):
            await backend.trash("owner", "handbook")
        assert backend.state.wiki("handbook")["status"] == "ready"
        assert (view / "wiki/index.md").read_text() == "# Unpublished save\n"
        assert list(backend.drive.unpublished.rglob("index.md"))
    else:
        await backend.trash("owner", "handbook")
        assert not view.exists()
        assert backend.drive_access("handbook") == {}
        assert not backend._retained_holders("handbook")
        # Derived shared trees and flat retired inodes must also disappear on purge.
        assert (backend.drive.shared / "handbook").exists()
        await backend.purge("owner", "handbook", "handbook")
        assert not (backend.drive.shared / "handbook").exists()
        assert not (backend.drive.retained / f"wp{number}" / "handbook").exists()
        assert not (backend.drive.meta / "handbook.json").exists()


async def test_disposable_git_lfs_bytes_survive_restore_and_are_removed_on_purge(backend):
    import hashlib

    if not shutil.which("git-lfs"):
        pytest.skip("Native git-lfs executable unavailable")
    await backend.create("owner", "handbook", "Handbook")
    wiki = backend.state.wiki("handbook")
    repo, work, base = backend.git.worktree(wiki, "lfs-job")
    data = b"%PDF-1.7\n\x00\xffSynthetic original source\n"
    (work / "raw/source.pdf").write_bytes(data)
    (work / "wiki/source.md").write_text("Source: raw/source.pdf\n")
    backend.git.publish(wiki, repo, work, base, "owner", "lfs-job")
    backend.git.cleanup(repo, work)
    digest = hashlib.sha256(data).hexdigest()
    remote = backend.forgejo.directory / "handbook.git"
    assert list(remote.rglob(digest)), "The disposable remote must actually hold LFS bytes"
    await backend.trash("owner", "handbook")
    await backend.restore("owner", "handbook")
    assert backend.git.original(backend.state.wiki("handbook"), "raw/source.pdf").read_bytes() == data
    assert list(remote.rglob(digest))
    await backend.trash("owner", "handbook")
    await backend.purge("owner", "handbook", "handbook")
    assert not remote.exists() and not repo.exists()
    assert not (backend.settings.state_dir / "originals/handbook").exists()


@pytest.mark.parametrize("status", ["ready", "archived", "initializing"])
async def test_permanent_delete_is_never_allowed_outside_trash(backend, status):
    await backend.create("owner", "handbook", "Handbook")
    backend.state.lifecycle_status("handbook", status)
    backend.trash_events.clear()
    with pytest.raises(ContentError, match="Only a fully sealed wiki in Trash"):
        await backend.purge("owner", "handbook", "handbook")
    assert backend.trash_events == []
    assert backend.state.wiki("handbook")["status"] == status


async def test_purge_fences_immediately_then_waits_for_inflight_job_before_cleanup(backend):
    await backend.create("owner", "handbook", "Handbook")
    await backend.trash("owner", "handbook")
    async with backend.write_lock("handbook"):
        task = asyncio.create_task(backend.purge("owner", "handbook", "handbook"))
        # The copy/access lock acquisition and fence are synchronous until write_lock.
        await asyncio.sleep(0)
        assert backend.state.wiki("handbook")["status"] == "purging"
        assert not task.done()
        assert backend.git.repo("handbook").exists()
        assert not any(event[0] == "delete" for event in backend.trash_events)
        with pytest.raises(Denied):
            await backend.pages("owner", "handbook")
    assert (await task)["status"] == "purged"


async def test_cancelled_restore_stays_sealed_and_startup_never_replays_it(backend, monkeypatch):
    await backend.create("owner", "handbook", "Handbook")
    await backend.trash("owner", "handbook")
    entered, release = threading.Event(), threading.Event()
    original = backend.forgejo.set_archived
    def blocked(*args):
        if not args[-1]:
            entered.set()
            assert release.wait(10)
        original(*args)
    monkeypatch.setattr(backend.forgejo, "set_archived", blocked)
    task = asyncio.create_task(backend.restore("owner", "handbook"))
    await asyncio.wait_for(asyncio.to_thread(entered.wait), 5)
    task.cancel()
    try:
        await asyncio.sleep(0)
        assert not task.done()
        assert backend.state.wiki("handbook")["status"] == "restoring"
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    restarted = Service(backend.settings, backend.forgejo)
    await restarted.reconcile_archive_seals()
    assert restarted.state.wiki("handbook")["status"] == "restoring"
    assert backend.trash_events[-2:] == [("revoke", ["owner"]), ("roles", {})]
    with pytest.raises(Denied):
        await restarted.pages("owner", "handbook")
    assert (await restarted.restore("owner", "handbook"))["status"] == "ready"


def test_legacy_schema_upgrade_rehearsal_changes_only_the_copy(tmp_path):
    original = State(tmp_path / "original")
    original.add_wiki("handbook", "Handbook", "owner", "storage", 1)
    original.ready("handbook")
    original.set_grant("handbook", "reader", "read")
    original.projected("handbook", "reader")
    original.add_job("retained", "handbook", "owner", "note.txt", "/synthetic/source", "Keep me")
    original.update_job("retained", "uncertain", candidate_revision="d" * 40)
    copied = tmp_path / "copied"
    copied.mkdir()
    with original.connect() as source, sqlite3.connect(copied / "wiki-hub.db") as target:
        source.backup(target)
        for column in ("previous_status", "purge_at", "trash_sealed"):
            target.execute(f"ALTER TABLE wikis DROP COLUMN {column}")
        target.execute("DROP TABLE purge_tombstones")
        target.execute("DROP TABLE wiki_name_reservations")
    upgraded = State(copied)
    assert upgraded.wiki("handbook") == original.wiki("handbook")
    assert upgraded.grants("handbook") == original.grants("handbook")
    assert upgraded.job("retained") == original.job("retained")
    upgraded.begin_trash("handbook")
    assert upgraded.wiki("handbook")["status"] == "trashing"
    assert original.wiki("handbook")["status"] == "ready"
    assert State(copied).wiki("handbook")["purge_at"] == upgraded.wiki("handbook")["purge_at"]


async def test_retained_edits_found_during_withdrawal_keep_pending_seal_visible(backend, monkeypatch):
    from wiki_hub.drive import Drive

    backend.settings = replace(backend.settings, drive_dir=backend.settings.state_dir / "drive",
                               drive_control_dir=backend.settings.state_dir / "control",
                               drive_server="files.example.test")
    backend.drive = Drive(backend.settings, backend.git)
    backend.drive.prepare()
    await backend.create("owner", "handbook", "Handbook")
    number = backend.state.inbox_person("owner")
    backend.state.update_owner_profile("owner", "Morgan Example")
    async def discover(_slug):
        folder = backend.settings.state_dir / "drive-unpublished" / f"wp{number}" / "handbook" / "held"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "saved.md").write_text("Saved during withdrawal")
    monkeypatch.setattr(backend, "_project_drive", discover)
    with pytest.raises(ContentError, match="Morgan Example"):
        await backend.trash("owner", "handbook")
    [row] = await backend.list_trash("owner")
    assert row["pending"] and row["status"] == "trashing"
    assert not backend.state.wiki("handbook")["trash_sealed"]
    with pytest.raises(ContentError):
        await backend.purge("owner", "handbook", "handbook")
    # Undo remains available, preserving the retained save rather than discarding it.
    assert (await backend.restore("owner", "handbook"))["status"] == "ready"


async def test_final_name_hook_failure_rolls_back_catalog_cleanup(backend, monkeypatch):
    await backend.create("owner", "handbook", "Handbook")
    await backend.trash("owner", "handbook")
    with backend.state.connect() as db:
        db.execute("CREATE TABLE test_name_decisions (slug TEXT)")
    def fail(db, slug):
        db.execute("INSERT INTO test_name_decisions VALUES(?)", (slug,))
        raise AccessConflict("Synthetic unresolved decision")
    monkeypatch.setattr(backend.state, "reserve_purged_names", fail)
    with pytest.raises(AccessConflict):
        await backend.purge("owner", "handbook", "handbook")
    with backend.state.connect() as db:
        assert db.execute("SELECT * FROM test_name_decisions").fetchall() == []
    assert backend.state.wiki("handbook")["status"] == "purging"
    assert backend.state.purge_tombstone("handbook") is None


async def test_purged_names_are_permanently_reserved_before_backend_provisioning(backend, monkeypatch):
    await backend.create("owner", "handbook", "Private title")
    await backend.trash("owner", "handbook")
    await backend.purge("owner", "handbook", "handbook")
    with backend.state.connect() as db:
        assert [row["name"] for row in db.execute("PRAGMA table_info(wiki_name_reservations)")] == ["name"]
        assert [tuple(row) for row in db.execute("SELECT * FROM wiki_name_reservations")] == [("handbook",)]
    def unexpected(*args):
        pytest.fail("A permanently reserved name reached backend provisioning")
    monkeypatch.setattr(backend.forgejo, "ensure_storage", unexpected)
    monkeypatch.setattr(backend.forgejo, "create_repository", unexpected)
    for new in (False, True):
        with pytest.raises(AccessConflict, match="unavailable"):
            await backend.create("owner", "handbook", "Replacement", new=new)
    with pytest.raises(AccessConflict, match="unavailable"):
        backend.state.add_wiki("handbook", "Replacement", "new-owner", "new-storage", 99)
    reopened = State(backend.settings.state_dir)
    with pytest.raises(AccessConflict, match="unavailable"):
        reopened.check_name_available("handbook")
    assert reopened.wiki("handbook") is None


async def test_name_history_hook_can_reserve_aliases_atomically_without_private_metadata(backend, monkeypatch):
    await backend.create("owner", "original", "Synthetic title")
    await backend.trash("owner", "original")
    def history(db, slug):
        # The alias sibling supplies its own history lookup; this is a synthetic
        # adapter contract, not an implementation of the #54 registry.
        State.reserve_purged_names(db, slug)
        for alias in ("later-name", "old-alias"):
            State.reserve_name(db, alias)
    monkeypatch.setattr(backend.state, "reserve_purged_names", history)
    await backend.purge("owner", "original", "original")
    with backend.state.connect() as db:
        assert [row["name"] for row in db.execute("SELECT name FROM wiki_name_reservations ORDER BY name")] == [
            "later-name", "old-alias", "original"]
    def unexpected(*args):
        pytest.fail("A retained alias reached backend provisioning")
    monkeypatch.setattr(backend.forgejo, "ensure_storage", unexpected)
    for alias in ("later-name", "old-alias"):
        with pytest.raises(AccessConflict, match="unavailable"):
            await backend.create("owner", alias, "Replacement")


async def test_failed_drive_withdrawal_keeps_trash_pending(backend, monkeypatch):
    from wiki_hub.drive import DriveError

    await backend.create("owner", "handbook", "Handbook")
    original = backend._project_drive
    async def fail(_slug):
        raise DriveError("Synthetic withdrawal unavailable")
    monkeypatch.setattr(backend, "_project_drive", fail)
    with pytest.raises(DriveError):
        await backend.trash("owner", "handbook")
    assert backend.state.wiki("handbook")["status"] == "trashing"
    assert not backend.state.wiki("handbook")["trash_sealed"]
    assert (await backend.list_trash("owner"))[0]["pending"]
    with pytest.raises(Denied):
        await backend.pages("owner", "handbook")
    monkeypatch.setattr(backend, "_project_drive", original)
    assert (await backend.trash("owner", "handbook"))["status"] == "trashed"


async def test_periodic_maintenance_starts_without_blocking_job_drains_and_stops(backend):
    backend.start()
    maintenance = backend.trash_task
    assert maintenance is not None and not maintenance.done()
    await asyncio.wait_for(asyncio.gather(*backend.tasks), 1)
    backend.start()
    assert backend.trash_task is maintenance
    await backend.shutdown()
    assert maintenance.done()


async def test_existing_http_content_routes_cannot_bypass_trash(backend):
    from test_http_mcp import FixtureVerifier

    from wiki_hub.server import create_app

    await backend.create("owner", "handbook", "Handbook")
    backend.state.add_job("retained", "handbook", "owner", "note.txt", "", "", submission_id="retained")
    await backend.trash("owner", "handbook")
    app = create_app(backend.settings, backend, FixtureVerifier())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                base_url=backend.settings.public_url,
                                headers={"Authorization": "Bearer owner-token"}) as client:
        for path in ("pages", "page?path=wiki/index.md", "history", "jobs", "search?q=Handbook",
                     "archive", "access"):
            response = await client.get("/api/wikis/handbook/" + path)
            assert response.status_code == 403, (path, response.text)
        assert (await client.get("/api/jobs/retained")).status_code == 403
        assert (await client.get("/api/wikis/handbook/submissions/retained")).status_code == 403
        for path, data in (("clone", {"write": False}),
                           ("ingest", {"filename": "note.txt", "content_base64": "bm90ZQ=="}),
                           ("extract", {"filename": "note.txt", "content_base64": "bm90ZQ=="}),
                           ("maintenance", {"instructions": "Edit index", "submission_id": "new"}),
                           ("archive", {"archived": False})):
            response = await client.post("/api/wikis/handbook/" + path, json=data)
            assert response.status_code == 403, (path, response.text)
        assert (await client.get("/api/wikis?include_archived=true")).json() == []


async def test_late_queued_job_and_uncertain_observer_do_not_recreate_purged_storage(backend):
    await backend.create("owner", "handbook", "Handbook")
    backend.state.add_job("late", "handbook", "owner", "note.txt", "", "")
    await backend.trash("owner", "handbook")
    await backend.purge("owner", "handbook", "handbook")
    await backend.process("late")
    await backend.reconcile_publication("late")
    await backend.publication_failed("late", ForgejoError("Synthetic late observer"))
    assert not backend.git.repo("handbook").exists()
    assert not (backend.settings.state_dir / "sources/late").exists()
    assert backend.state.job("late") is None


async def test_purge_drains_failed_extraction_accounting_before_removing_sources(backend, monkeypatch):
    from wiki_hub import extraction as module
    from wiki_hub.extraction import ExtractionError

    await backend.create("owner", "handbook", "Handbook")
    entered, release = threading.Event(), threading.Event()
    retain = backend._retain_extraction_accounting
    def fail_extract(*args, **kwargs):
        raise ExtractionError("Synthetic extraction failure")
    def blocked(*args):
        entered.set()
        assert release.wait(10)
        retain(*args)
    monkeypatch.setattr(module, "extract_text", fail_extract)
    monkeypatch.setattr(backend, "_retain_extraction_accounting", blocked)
    job = await backend.ingest("owner", "handbook", "note.txt", "bm90ZQ==")
    await asyncio.wait_for(asyncio.to_thread(entered.wait), 5)
    purge = None
    try:
        await backend.trash("owner", "handbook")
        purge = asyncio.create_task(backend.purge("owner", "handbook", "handbook"))
        await asyncio.sleep(0)
        assert not purge.done()
        assert backend.state.wiki("handbook")["status"] == "purging"
    finally:
        release.set()
        await asyncio.gather(*backend.tasks)
        if purge:
            assert (await purge)["status"] == "purged"
    assert backend.state.job(job["id"]) is None
    assert not (backend.settings.state_dir / "sources" / job["id"]).exists()
    assert not (backend.settings.workspace_dir / job["id"]).exists()


async def test_ambiguous_legacy_drive_staging_never_deletes_neighboring_recovery(backend, tmp_path):
    from wiki_hub.drive import Drive

    await backend.create("owner", "notes", "Notes")
    await backend.create("owner", "notes-wiki", "Other wiki")
    backend.settings = replace(backend.settings, drive_dir=tmp_path / "drive",
                               drive_control_dir=tmp_path / "control", drive_server="files.example.test")
    backend.drive = Drive(backend.settings, backend.git)
    backend.drive.prepare()
    await backend.trash("owner", "notes")
    staged = backend.drive.staging / ("view-1-notes-wiki-" + "a" * 32)
    staged.mkdir()
    (staged / "saved.md").write_text("Neighbor's possible unpublished bytes")
    with pytest.raises(ContentError, match="retained"):
        await backend.purge("owner", "notes", "notes")
    assert (staged / "saved.md").read_text() == "Neighbor's possible unpublished bytes"
    assert backend.state.wiki("notes")["status"] == "trashed"
    assert ("delete", "notes") not in backend.trash_events
    assert backend.git.repo("notes").exists()
    assert backend._retained_holders("notes-wiki") == {"wp1"}
    assert backend.state.wiki("notes-wiki")["status"] == "ready"
    assert backend.git.repo("notes-wiki").exists()
    # Simulate the neighboring build/recovery finishing; the durable purge retries.
    safe_remove(backend.drive.staging, staged.name)
    assert (await backend.purge("owner", "notes", "notes"))["status"] == "purged"


async def test_backend_metadata_absence_completes_purge_idempotently(backend, monkeypatch):
    await backend.create("owner", "handbook", "Handbook")
    await backend.create("owner", "neighbor", "Neighbor")
    await backend.trash("owner", "handbook")
    calls = []

    def absent(request):
        calls.append((request.method, request.url.path))
        return httpx.Response(404)

    adapter = Forgejo(backend.settings, httpx.Client(base_url="https://git.example.test/api/v1",
                                                    transport=httpx.MockTransport(absent)))
    monkeypatch.setattr(backend.forgejo, "delete_repository", adapter.delete_repository)
    result = await backend.purge("owner", "handbook", "handbook")
    assert result["status"] == "purged" and result["pending"] is False
    assert State(backend.settings.state_dir).wiki("handbook") is None
    assert backend.state.purge_tombstone("handbook") is not None
    assert not backend.git.repo("handbook").exists()
    with pytest.raises(Denied):
        await backend.pages("owner", "handbook")
    restarted = Service(backend.settings, backend.forgejo)
    await restarted.reconcile_archive_seals()
    assert restarted.state.wiki("handbook") is None
    assert restarted.state.purge_tombstone("handbook") is not None
    assert restarted.state.wiki("neighbor")["status"] == "ready"
    assert restarted.git.repo("neighbor").exists()
    assert calls == [
        ("GET", "/api/v1/repos/storage/handbook"),
        ("GET", "/api/v1/repositories/1"),
    ]


@pytest.mark.parametrize("status", sorted(TRASH_STATES))
async def test_user_status_and_settings_never_readd_collaborators_to_trashed_wikis(backend, monkeypatch, status):
    await backend.create("owner", "trashed-wiki", "Trashed")
    await backend.share("owner", "trashed-wiki", "reader", "read")
    await backend.create("owner", "archived-wiki", "Archived")
    await backend.share("owner", "archived-wiki", "reader", "read")
    await backend.archive("owner", "archived-wiki", True)
    await backend.trash("owner", "trashed-wiki")
    backend.state.lifecycle_status("trashed-wiki", status)

    collaborator_calls = []
    monkeypatch.setattr(
        backend.forgejo,
        "set_collaborator",
        lambda owner, slug, subject, role: collaborator_calls.append((slug, subject, role)),
    )

    await backend.user_status("owner", "reader", False)
    await backend.user_settings("owner", "reader", True)

    trashed_roles = [role for slug, subject, role in collaborator_calls
                     if slug == "trashed-wiki" and subject == "reader"]
    archived_roles = [role for slug, subject, role in collaborator_calls
                      if slug == "archived-wiki" and subject == "reader"]
    assert trashed_roles and all(role == "none" for role in trashed_roles)
    assert archived_roles and all(role == "read" for role in archived_roles)


async def test_purging_missing_repo_does_not_leave_user_status_or_settings_pending(backend, monkeypatch):
    await backend.create("owner", "dying", "Dying")
    await backend.share("owner", "dying", "reader", "read")
    await backend.trash("owner", "dying")
    backend.state.lifecycle_status("dying", "purging")

    def missing_repo(owner, slug, subject, *rest):
        if slug == "dying":
            raise ForgejoError("Forgejo request failed (HTTP 404).")

    monkeypatch.setattr(backend.forgejo, "revoke_copies", missing_repo)
    monkeypatch.setattr(backend.forgejo, "set_collaborator", missing_repo)

    status = await backend.user_status("owner", "reader", False)
    assert status == {"subject": "reader", "suspended": False, "pending": False}
    settings_result = await backend.user_settings("owner", "reader", True)
    assert settings_result == {"subject": "reader", "local_copies": True, "pending": False}


async def test_purge_removes_drive_drops_rows(backend):
    await backend.create("owner", "handbook", "Handbook")
    await backend.create("owner", "neighbor", "Neighbor")
    with backend.state.connect() as db:
        db.execute(
            "INSERT INTO drive_drops(subject,view_name,wiki,path,occurrence,updated,record) VALUES(?,?,?,?,?,?,?)",
            ("owner", "wp1", "handbook", "raw/secret-drop.pdf", "occ-1", 1.0, '{"status":"done"}'),
        )
        db.execute(
            "INSERT INTO drive_drops(subject,view_name,wiki,path,occurrence,updated,record) VALUES(?,?,?,?,?,?,?)",
            ("owner", "wp1", "neighbor", "raw/keep.pdf", "occ-2", 1.0, '{"status":"done"}'),
        )
    await backend.trash("owner", "handbook")
    result = await backend.purge("owner", "handbook", "handbook")
    assert result["status"] == "purged" and not result["pending"]
    with backend.state.connect() as db:
        assert db.execute("SELECT count(*) FROM drive_drops WHERE wiki='handbook'").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM drive_drops WHERE wiki='neighbor'").fetchone()[0] == 1


async def test_trash_loop_survives_unexpected_error_and_continues(backend, monkeypatch):
    calls = 0

    async def flaky_maintain():
        nonlocal calls
        calls += 1
        if calls == 1:
            raise sqlite3.OperationalError("database is locked")
        backend.closing = True

    async def noop_reconcile():
        return None

    async def fast_wait(_seconds):
        return None

    monkeypatch.setattr(backend, "maintain_trash", flaky_maintain)
    monkeypatch.setattr(backend, "reconcile_uncertain_publications", noop_reconcile)
    monkeypatch.setattr(backend, "prune_stale_workspaces", noop_reconcile)
    monkeypatch.setattr(asyncio, "sleep", fast_wait)
    await asyncio.wait_for(backend.trash_loop(), 2)
    assert calls == 2


async def test_failed_desktop_rollback_blocks_purge_before_restart(backend, tmp_path, monkeypatch):
    import os

    from wiki_hub.drive import Drive

    backend.settings = replace(backend.settings, drive_dir=tmp_path / "drive",
                               drive_control_dir=tmp_path / "control", drive_server="files.example.test")
    drive = backend.drive = Drive(backend.settings, backend.git)
    drive.prepare()
    await backend.create("owner", "handbook", "Handbook")
    await asyncio.gather(*backend.tasks)
    await backend.refresh_drive("handbook")
    wiki = backend.state.wiki("handbook")
    await backend.trash("owner", "handbook")
    # Reproduce an interrupted projection whose private stage remains at purge time.
    drive.materialize(1, wiki, "write")
    live = drive.person_root(1) / "handbook"
    (live / "wiki/mine.md").write_bytes(b"Unpublished\n")
    drive.withdraw(1, "handbook")
    parked = drive._park_path(1, "handbook")
    rename = os.rename

    def fail(src, dst, **kwargs):
        if dst in (live, parked / "wiki"):
            raise OSError("Interrupted move")
        return rename(src, dst, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(os, "rename", fail)
        mp.setattr(drive, "_restore_without_replace", fail)
        with pytest.raises(OSError, match="Interrupted move"):
            drive.materialize(1, wiki, "write")
    [stage] = drive.staging.glob("view-1-handbook-*")
    with pytest.raises(ContentError, match="retained"):
        await backend.purge("owner", "handbook", "handbook")
    with pytest.raises(ContentError, match="retained"):
        backend._purge_storage("handbook")
    assert (stage / "wiki/mine.md").read_bytes() == b"Unpublished\n"
    assert ("delete", "handbook") not in backend.trash_events
    assert backend.git.repo("handbook").exists()
