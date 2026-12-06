"""Partial purges retain their original storage obligation across restarts."""

import asyncio
import shutil
import sqlite3
from dataclasses import replace

import pytest
from test_trash import backend as backend

from wiki_hub import lifecycle
from wiki_hub.drive import Drive, DriveError
from wiki_hub.service import Service
from wiki_hub.state import AccessConflict, State


@pytest.fixture
async def drive_trash(backend, tmp_path):
    backend.settings = replace(backend.settings, drive_dir=tmp_path / "drive",
                               drive_control_dir=tmp_path / "control", drive_server="files.example.test")
    backend.drive = Drive(backend.settings, backend.git)
    backend.drive.prepare()
    await backend.create("owner", "handbook", "Handbook")
    await asyncio.gather(*backend.tasks)
    await backend.refresh_drive("handbook")
    await backend.trash("owner", "handbook")
    retained = backend.drive.lfs_root / "handbook" / "retained.bin"
    retained.parent.mkdir(parents=True, exist_ok=True)
    retained.write_bytes(b"Retained synthetic storage")
    return backend


async def interrupt_cleanup(service, monkeypatch):
    remove = lifecycle.safe_remove

    def fail(root, relative):
        if root == service.drive.root and relative == "lfs/handbook":
            raise OSError("Synthetic partial removal failure")
        remove(root, relative)

    with monkeypatch.context() as patch:
        patch.setattr(lifecycle, "safe_remove", fail)
        with pytest.raises(OSError, match="Synthetic partial removal"):
            await service.purge("owner", "handbook", "handbook")
    assert not (service.drive.shared / "handbook").exists()
    assert (service.drive.lfs_root / "handbook/retained.bin").read_bytes() == b"Retained synthetic storage"


async def test_partial_removal_keeps_manifests_and_durable_obligation_until_retry(drive_trash, monkeypatch):
    service = drive_trash
    await interrupt_cleanup(service, monkeypatch)
    assert (service.drive.meta / "handbook.json").exists()
    [cleanup] = State(service.settings.state_dir).purge_cleanups()
    assert cleanup["wiki"] == "handbook" and not cleanup["removed"]
    assert cleanup["storage"]["drive"]["path"] == str(service.drive.root)
    assert cleanup["storage"]["workspace"]["path"] == str(service.settings.workspace_dir)
    with pytest.raises(AccessConflict, match="removal has not been confirmed"):
        service.state.finish_purge("handbook")
    restarted = Service(service.settings, service.forgejo)
    await restarted.reconcile_archive_seals()
    assert restarted.state.wiki("handbook") is None
    assert restarted.state.purge_tombstone("handbook") is not None
    assert restarted.state.purge_cleanups() == []
    assert not (service.drive.lfs_root / "handbook").exists()
    assert not (service.drive.meta / "handbook.json").exists()


@pytest.mark.parametrize("changed", ["drive_dir_missing", "drive_control_dir_missing", "drive_server_missing",
                                     "drive_dir", "drive_control_dir", "drive_server", "drive_share",
                                     "workspace_dir"])
async def test_restart_without_original_config_refuses_readiness_and_completion(
        drive_trash, monkeypatch, tmp_path, changed):
    service = drive_trash
    await interrupt_cleanup(service, monkeypatch)
    # A removable manifest is not the durable cleanup obligation. Rehearse a
    # restart with these files absent, as after the original cleanup ordering.
    shutil.rmtree(service.drive.meta)
    if changed.endswith("_missing"):
        field = changed.removesuffix("_missing")
        value = "" if field == "drive_server" else None
    else:
        field = changed
        value = tmp_path / ("replacement-" + field) if field.endswith("dir") else "replacement"
    changed_settings = replace(service.settings, **{field: value})
    retained = service.drive.lfs_root / "handbook/retained.bin"
    # Drive ownership can reject an enabled reconfiguration during construction,
    # before the existing startup cleanup-obligation check is reached.
    with pytest.raises(DriveError):
        restarted = Service(changed_settings, service.forgejo)
        await restarted.reconcile_archive_seals()
    # Exercise the lifecycle fence independently of enabled startup preparation.
    service.settings = changed_settings
    service.drive = Drive(changed_settings, service.git)
    with pytest.raises(DriveError, match="Original purge storage configuration is missing or changed"):
        await service.purge("owner", "handbook", "handbook")
    assert service.state.wiki("handbook")["status"] == "purging"
    assert service.state.purge_tombstone("handbook") is None
    assert not service.state.purge_cleanups()[0]["removed"]
    assert retained.read_bytes() == b"Retained synthetic storage"



@pytest.mark.parametrize("replacement", ["missing", "empty", "symlink"])
async def test_original_root_cannot_be_replaced_to_claim_cleanup(
        drive_trash, monkeypatch, tmp_path, replacement):
    service = drive_trash
    await interrupt_cleanup(service, monkeypatch)
    restarted = Service(service.settings, service.forgejo)
    original = tmp_path / "original-storage"
    service.drive.root.rename(original)
    if replacement == "empty":
        service.drive.root.mkdir()
    elif replacement == "symlink":
        service.drive.root.symlink_to(original, target_is_directory=True)
    error = OSError if replacement == "symlink" else DriveError
    with pytest.raises(error):
        await restarted.reconcile_archive_seals()
    with pytest.raises(error):
        await restarted.purge("owner", "handbook", "handbook")
    assert (original / "lfs/handbook/retained.bin").read_bytes() == b"Retained synthetic storage"
    assert restarted.state.wiki("handbook")["status"] == "purging"
    assert restarted.state.purge_tombstone("handbook") is None


def test_cleanup_schema_upgrade_on_copied_state_preserves_original(tmp_path):
    original = State(tmp_path / "original")
    original.add_wiki("handbook", "Handbook", "owner", "storage", 1)
    original.ready("handbook")
    original.begin_trash("handbook")
    original.lifecycle_status("handbook", "trashed")
    copied = tmp_path / "copied"
    copied.mkdir()
    with original.connect() as source, sqlite3.connect(copied / "wiki-hub.db") as target:
        source.backup(target)
        target.execute("DROP TABLE purge_cleanup")
    upgraded = State(copied)
    assert upgraded.wiki("handbook") == original.wiki("handbook")
    assert upgraded.purge_cleanups() == []
    upgraded.begin_purge_cleanup("handbook", {"version": 1, "drive": "/synthetic/storage"})
    assert State(copied).purge_cleanups() == upgraded.purge_cleanups()
    assert original.purge_cleanups() == []
