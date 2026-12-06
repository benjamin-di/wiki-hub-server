"""Original Drive storage stays owned before exposure and through lifecycle changes."""

import asyncio
import json
import os
from dataclasses import replace

import pytest
from test_trash import backend as backend

from wiki_hub.drive import Drive, DriveError
from wiki_hub.service import Service
from wiki_hub.state import State


@pytest.fixture
def storage_settings(settings, tmp_path):
    return replace(settings, drive_dir=tmp_path / "drive", drive_control_dir=tmp_path / "control",
                   drive_server="files.example.test")


@pytest.fixture
async def projected(backend, storage_settings):
    backend.settings = storage_settings
    backend.drive = Drive(storage_settings, backend.git)
    backend.drive.prepare()
    backend.state.add_drive_device("computer", "owner", "Computer")
    await backend.create("owner", "handbook", "Handbook")
    await asyncio.gather(*backend.tasks)
    await backend.refresh_drive("handbook")
    return backend


@pytest.mark.parametrize("phase", ["before-trash", "after-trash"])
@pytest.mark.parametrize("changed", ["drive_dir", "drive_control_dir", "drive_server", "drive_share",
                                     "drive_domain", "drive_inbox_share"])
async def test_enabled_configuration_cannot_adopt_old_storage(projected, tmp_path, phase, changed):
    service = projected
    original_settings = service.settings
    shared = service.drive.shared / "handbook/wiki/index.md"
    view = service.drive.views / "wp1/handbook/wiki/index.md"
    before = shared.read_bytes()
    assert view.read_bytes() == before
    if phase == "after-trash":
        await service.trash("owner", "handbook")
    status = service.state.wiki("handbook")["status"]
    value = tmp_path / ("new-" + changed) if changed.endswith("_dir") else "changed"
    changed_settings = replace(service.settings, **{changed: value})
    receipt = service.drive.storage_receipt.read_bytes()
    with pytest.raises(DriveError):
        Service(changed_settings, service.forgejo)
    # Lifecycle hooks must refuse too, even if a caller bypassed enabled startup.
    service.settings = changed_settings
    service.drive = Drive(changed_settings, service.git)
    with pytest.raises(DriveError):
        if phase == "before-trash":
            await service.trash("owner", "handbook")
        else:
            await service.purge("owner", "handbook", "handbook")
    assert service.state.wiki("handbook")["status"] == status
    assert service.state.purge_cleanups() == []
    assert shared.read_bytes() == before
    if phase == "before-trash":
        assert view.read_bytes() == before
    assert service.drive.storage_receipt.read_bytes() == receipt
    # Returning to the recorded roots permits normal sealing and complete cleanup.
    restored = Service(original_settings, service.forgejo)
    await restored.reconcile_archive_seals()
    if phase == "before-trash":
        await restored.trash("owner", "handbook")
    await restored.purge("owner", "handbook", "handbook")
    assert not shared.exists()
    assert not view.exists()
    assert restored.state.purge_cleanups() == []



@pytest.mark.parametrize("phase", ["before-trash", "after-trash"])
@pytest.mark.parametrize("removed", ["drive_dir", "drive_control_dir", "drive_server"])
async def test_disabled_configuration_cannot_forget_recorded_roots(projected, phase, removed):
    service = projected
    shared = service.drive.shared / "handbook/wiki/index.md"
    before = shared.read_bytes()
    if phase == "after-trash":
        await service.trash("owner", "handbook")
    settings = replace(service.settings, **{removed: "" if removed == "drive_server" else None})
    restarted = Service(settings, service.forgejo)
    with pytest.raises(DriveError, match="disabled while retained storage exists"):
        await restarted.reconcile_archive_seals()
    with pytest.raises(DriveError, match="disabled while retained storage exists"):
        if phase == "before-trash":
            await restarted.trash("owner", "handbook")
        else:
            await restarted.purge("owner", "handbook", "handbook")
    assert shared.read_bytes() == before
    assert restarted.state.purge_cleanups() == []
    assert restarted.state.purge_tombstone("handbook") is None


@pytest.mark.parametrize("root", ["drive_dir", "drive_control_dir"])
@pytest.mark.parametrize("change", ["missing", "replacement", "symlink"])
async def test_missing_or_replaced_root_blocks_prepare_exposure_and_purge(projected, tmp_path, root, change):
    service = projected
    await service.trash("owner", "handbook")
    configured = getattr(service.settings, root)
    original = configured.with_name(configured.name + "-original")
    configured.rename(original)
    if change == "replacement":
        configured.mkdir()
    elif change == "symlink":
        configured.symlink_to(original, target_is_directory=True)
    outside = tmp_path / "outside"
    outside.write_text("Untouched")
    for operation in (service.drive.prepare,
                      lambda: service.drive.materialize(1, {"slug": "handbook"}, "read"),
                      lambda: service.drive.publish_accounts(99, [], []),
                      lambda: service.drive.prepare_inbox(1)):
        with pytest.raises(DriveError):
            operation()
    with pytest.raises(DriveError):
        await service.purge("owner", "handbook", "handbook")
    assert service.state.wiki("handbook")["status"] == "trashed"
    assert service.state.purge_cleanups() == []
    actual = original if root == "drive_dir" else service.settings.drive_dir
    assert (actual / "shared/handbook/wiki/index.md").exists()
    assert outside.read_text() == "Untouched"
    if change == "replacement":
        assert list(configured.iterdir()) == []


@pytest.mark.parametrize("evidence", ["root", "control", "manifest", "unpublished", "device", "revoked-device"])
def test_legacy_evidence_cannot_be_adopted_at_new_empty_roots(storage_settings, tmp_path, evidence):
    settings = storage_settings
    State(settings.state_dir)
    if evidence in {"device", "revoked-device"}:
        state = State(settings.state_dir)
        state.add_drive_device("legacy", "owner", "Legacy computer")
        if evidence == "revoked-device":
            state.revoke_drive_device("legacy")
    else:
        area = {"root": settings.drive_dir, "control": settings.drive_control_dir,
                "manifest": settings.state_dir / "drive-manifests",
                "unpublished": settings.state_dir / "drive-unpublished"}[evidence]
        area.mkdir(parents=True)
        (area / "evidence").write_text("Preserve legacy evidence")
    drive = Drive(settings, None)
    with pytest.raises(DriveError, match="ownership is unrecorded"):
        drive.prepare()
    assert not drive.storage_receipt.exists()
    assert not (settings.drive_dir / "views").exists()


def test_receipt_is_durable_before_layout_and_is_never_rewritten(storage_settings, monkeypatch):
    drive = Drive(storage_settings, None)
    original = os.chmod
    exposed = []

    def chmod(path, mode, *args, **kwargs):
        if path == drive.root or path == drive.views:
            receipt = json.loads(drive.storage_receipt.read_text())
            assert receipt["drive"]["inode"] == drive.root.stat().st_ino
            assert receipt["control"]["inode"] == drive.control.stat().st_ino
            exposed.append(path)
        return original(path, mode, *args, **kwargs)

    monkeypatch.setattr(os, "chmod", chmod)
    drive.prepare()
    assert exposed == [drive.root, drive.views]
    receipt = drive.storage_receipt.read_bytes()
    inode = drive.storage_receipt.stat().st_ino
    Drive(storage_settings, None).prepare()
    assert drive.storage_receipt.stat().st_ino == inode
    assert drive.storage_receipt.read_bytes() == receipt


def test_unprepared_drive_cannot_expose_or_materialize(storage_settings):
    drive = Drive(storage_settings, None)
    for operation in (lambda: drive.materialize(1, {"slug": "handbook"}, "read"),
                      lambda: drive.publish_accounts(1, [], []), lambda: drive.prepare_inbox(1),
                      lambda: drive.build({"slug": "handbook"}, {}), lambda: drive.install("handbook", {})):
        with pytest.raises(DriveError, match="ownership is unrecorded"):
            operation()
    assert not storage_settings.drive_dir.exists()
    assert not drive.storage_receipt.exists()


@pytest.mark.parametrize("receipt", ["null", "[]", "{}", "invalid"])
def test_invalid_receipt_is_not_replaced(storage_settings, receipt):
    storage_settings.state_dir.mkdir()
    drive = Drive(storage_settings, None)
    drive.storage_receipt.write_text(receipt)
    with pytest.raises(DriveError):
        drive.prepare()
    assert drive.storage_receipt.read_text() == receipt
    assert not drive.root.exists()


def test_symlink_ancestor_is_never_used_to_initialize_storage(storage_settings, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(outside, target_is_directory=True)
    settings = replace(storage_settings, drive_dir=alias / "drive")
    with pytest.raises(DriveError):
        Drive(settings, None).prepare()
    assert list(outside.iterdir()) == []
    assert not (settings.state_dir / "drive-storage-receipt.json").exists()


async def test_lost_receipt_does_not_adopt_new_empty_roots_from_current_config(projected, tmp_path):
    service = projected
    old_shared = service.drive.shared / "handbook/wiki/index.md"
    old_view = service.drive.views / "wp1/handbook/wiki/index.md"
    before = old_shared.read_bytes()
    service.drive.storage_receipt.unlink()
    settings = replace(service.settings, drive_dir=tmp_path / "new-drive", drive_control_dir=tmp_path / "new-control")
    with pytest.raises(DriveError, match="ownership is unrecorded"):
        Service(settings, service.forgejo)
    assert not settings.drive_dir.exists()
    assert not settings.drive_control_dir.exists()
    assert old_shared.read_bytes() == old_view.read_bytes() == before
    assert not service.drive.storage_receipt.exists()


def test_missing_root_marker_is_not_adopted_even_when_inode_is_unchanged(storage_settings):
    from wiki_hub.drive_storage import MARKER

    drive = Drive(storage_settings, None)
    drive.prepare()
    root_inode = drive.root.stat().st_ino
    (drive.root / MARKER).unlink()
    assert drive.root.stat().st_ino == root_inode
    with pytest.raises(DriveError, match="roots changed or were replaced"):
        drive.prepare()


def test_receipt_failure_never_exposes_views_or_accounts(storage_settings, monkeypatch):
    import stat

    drive = Drive(storage_settings, None)
    fsync = os.fsync

    def fail_receipt(fd):
        if stat.S_ISREG(os.fstat(fd).st_mode) and os.fstat(fd).st_size > 32:
            raise OSError("Synthetic receipt persistence failure")
        fsync(fd)

    monkeypatch.setattr(os, "fsync", fail_receipt)
    with pytest.raises(DriveError):
        drive.prepare()
    assert not drive.storage_receipt.exists()
    assert not drive.views.exists()
    assert not (drive.control / "accounts.tsv").exists()
    assert drive.root.stat().st_mode & 0o777 == 0o700
    # An interrupted establishment leaves ownership unresolved, never auto-adopted.
    monkeypatch.setattr(os, "fsync", fsync)
    with pytest.raises(DriveError, match="ownership is unrecorded"):
        drive.prepare()


async def test_root_change_while_purge_waits_cannot_delete_remote_or_local_storage(projected):
    service = projected
    await service.trash("owner", "handbook")
    async with service.write_lock("handbook"):
        task = asyncio.create_task(service.purge("owner", "handbook", "handbook"))
        for _ in range(100):
            if service.state.purge_cleanups():
                break
            await asyncio.sleep(0.01)
        assert service.state.purge_cleanups()
        original = service.drive.root.with_name("original-drive")
        service.drive.root.rename(original)
        service.drive.root.mkdir()
    with pytest.raises(DriveError):
        await task
    assert service.state.wiki("handbook")["status"] == "purging"
    assert service.state.purge_cleanups()
    assert not any(event[0] == "delete" for event in service.trash_events)
    assert (original / "shared/handbook/wiki/index.md").exists()
    assert list(service.drive.root.iterdir()) == []


@pytest.mark.parametrize("operation", ["trash", "restore", "purge"])
async def test_lifecycle_rechecks_roots_after_backend_or_storage_work(projected, monkeypatch, operation):
    service = projected
    if operation != "trash":
        await service.trash("owner", "handbook")
    original_root = service.drive.root.with_name("original-drive")

    def replace_root():
        service.drive.root.rename(original_root)
        service.drive.root.mkdir()

    if operation == "purge":
        original = service._purge_storage

        def finish_removal(slug):
            original(slug)
            replace_root()

        monkeypatch.setattr(service, "_purge_storage", finish_removal)
    else:
        original = service.forgejo.set_archived

        def set_archived(owner, slug, archived):
            original(owner, slug, archived)
            if archived == (operation == "trash"):
                replace_root()

        monkeypatch.setattr(service.forgejo, "set_archived", set_archived)
    args = ("owner", "handbook", "handbook") if operation == "purge" else ("owner", "handbook")
    with pytest.raises(DriveError):
        await getattr(service, operation)(*args)
    assert service.state.wiki("handbook")["status"] == {
        "trash": "trashing", "restore": "restoring", "purge": "purging"}[operation]
    assert service.state.purge_tombstone("handbook") is None
    if operation == "purge":
        assert service.state.purge_cleanups() and not service.state.purge_cleanups()[0]["removed"]
    else:
        assert (original_root / "shared/handbook/wiki/index.md").exists()
    assert list(service.drive.root.iterdir()) == []


def test_receipt_directory_sync_failure_leaves_ownership_unresolved(storage_settings, monkeypatch):
    drive = Drive(storage_settings, None)
    fsync = os.fsync

    def fail_directory(fd):
        if drive.storage_receipt.exists():
            parent = storage_settings.state_dir.stat()
            current = os.fstat(fd)
            if (current.st_dev, current.st_ino) == (parent.st_dev, parent.st_ino):
                raise OSError("Synthetic receipt directory persistence failure")
        fsync(fd)

    monkeypatch.setattr(os, "fsync", fail_directory)
    with pytest.raises(DriveError):
        drive.prepare()
    assert not drive.storage_receipt.exists()
    assert not drive.views.exists()
    with pytest.raises(DriveError, match="ownership is unrecorded"):
        drive.prepare_inbox(1)


def test_existing_receipt_must_cross_directory_sync_barrier_before_exposure(storage_settings, monkeypatch):
    from wiki_hub.drive_storage import DriveStorage

    DriveStorage(storage_settings).prepare()
    drive = Drive(storage_settings, None)
    fsync = os.fsync
    parent = storage_settings.state_dir.stat()

    def fail_directory(fd):
        current = os.fstat(fd)
        if (current.st_dev, current.st_ino) == (parent.st_dev, parent.st_ino):
            raise OSError("Synthetic competing receipt persistence failure")
        fsync(fd)

    monkeypatch.setattr(os, "fsync", fail_directory)
    with pytest.raises(DriveError):
        drive.prepare()
    assert not drive.views.exists()
    assert drive.storage_receipt.exists()
