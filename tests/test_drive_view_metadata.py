"""Actual Drive materialization keeps viewer labels independent of accepted content."""

import os
import stat
from dataclasses import replace

import pytest
from test_drive import commit

from wiki_hub.drive import Drive, desktop_ini

pytestmark = pytest.mark.skipif(not hasattr(os, "setxattr"), reason="Linux ACL support is required")


@pytest.fixture
async def label_drive(service, settings, tmp_path):
    await service.create("owner", "handbook", "Handbook")
    commit(service, "handbook", "reference/note.md", "# Synthetic reference\n\nOriginal facts.\n")
    drive = Drive(replace(settings, drive_dir=tmp_path / "drive", drive_control_dir=tmp_path / "control",
                          drive_server="files.example.test"), service.git)
    drive.prepare()
    wiki = service.state.wiki("handbook")
    drive.install("handbook", drive.build(wiki, drive.snapshot(wiki)))
    return drive, wiki


def test_owner_and_viewer_labels_have_distinct_inodes_and_identical_page_bytes(label_drive):
    drive, wiki = label_drive
    assert drive.materialize(1, wiki, "read", label="Handbook")
    assert drive.materialize(2, wiki, "read", label="Handbook (Alex)")
    owner = drive.person_root(1) / "handbook"
    viewer = drive.person_root(2) / "handbook"
    assert drive.view_wikis(1) == drive.view_wikis(2) == ["handbook"]
    assert (owner / "desktop.ini").read_bytes() == desktop_ini("Handbook")
    assert (viewer / "desktop.ini").read_bytes() == desktop_ini("Handbook (Alex)")
    assert (owner / "desktop.ini").stat().st_ino != (viewer / "desktop.ini").stat().st_ino
    assert (owner / "desktop.ini").stat().st_nlink == (viewer / "desktop.ini").stat().st_nlink == 1
    assert not (drive.shared / "handbook" / "desktop.ini").exists()
    for path in ("wiki/index.md", "reference/note.md"):
        accepted = (drive.shared / "handbook" / path).read_bytes()
        assert (owner / path).read_bytes() == (viewer / path).read_bytes() == accepted
        assert (owner / path).stat().st_ino == (viewer / path).stat().st_ino


@pytest.mark.parametrize("next_label,rebuild", [
    ("Renamed handbook (Alex)", False), ("Handbook (Alexandra)", False), ("Handbook", False),
    ("Renamed handbook (Alex)", True),
])
def test_metadata_refresh_preserves_writer_edits_and_conflicts(label_drive, next_label, rebuild):
    drive, wiki = label_drive
    drive.materialize(1, wiki, "write", label="Handbook (Alex)")
    live = drive.person_root(1) / "handbook"
    page = live / "wiki/index.md"
    page.write_text("# My unsaved heading\n\nKeep this edit.\n")
    conflict = live / "wiki/index (your edit, conflict synthetic).md"
    conflict.write_text("# Earlier conflict\n")
    state = drive.view_state(1, "handbook")
    build = drive.manifest("handbook")["build"]
    inode, reference_inode = page.stat().st_ino, (live / "reference/note.md").stat().st_ino
    if rebuild:
        drive.install("handbook", drive.build(wiki, drive.snapshot(wiki)))
    assert drive.materialize(1, {**wiki, "title": "Renamed handbook"}, "write", label=next_label)
    assert (drive.manifest("handbook")["build"] != build) == rebuild
    assert (live / "desktop.ini").read_bytes() == desktop_ini(next_label)
    assert page.read_text() == "# My unsaved heading\n\nKeep this edit.\n" and page.stat().st_ino == inode
    assert conflict.read_text() == "# Earlier conflict\n"
    assert (live / "reference/note.md").stat().st_ino == reference_inode
    assert drive.view_state(1, "handbook")["base"] == state["base"]
    assert (drive.shared / "handbook/wiki/index.md").read_text().startswith("# Handbook\n")


def test_default_label_uses_current_title_even_when_shared_manifest_title_is_old(label_drive):
    drive, wiki = label_drive
    drive.materialize(1, wiki, "read")
    assert drive.manifest("handbook")["title"] == "Handbook"
    drive.materialize(1, {**wiki, "title": "New handbook"}, "read")
    live = drive.person_root(1) / "handbook"
    assert (live / "desktop.ini").read_bytes() == desktop_ini("New handbook")
    assert (live / "wiki/index.md").read_text().startswith("# Handbook\n")


def test_legacy_materialize_call_with_slug_only_uses_shared_title(label_drive):
    drive, _ = label_drive
    assert drive.materialize(1, {"slug": "handbook"}, "read")
    assert (drive.person_root(1) / "handbook/desktop.ini").read_bytes() == desktop_ini("Handbook")


def test_recovery_with_no_title_metadata_uses_stable_slug(label_drive, monkeypatch):
    drive, _ = label_drive
    shared = drive.manifest("handbook")
    shared.pop("title")
    monkeypatch.setattr(drive, "manifest", lambda _slug: shared)
    assert drive.materialize(1, {"slug": "handbook"}, "read")
    assert (drive.person_root(1) / "handbook/desktop.ini").read_bytes() == desktop_ini("handbook")


def test_labels_remain_readable_with_restrictive_umask_on_create_and_refresh(label_drive):
    drive, wiki = label_drive
    previous = os.umask(0o077)
    try:
        drive.materialize(1, wiki, "read", label="Handbook")
        ini = drive.person_root(1) / "handbook/desktop.ini"
        assert stat.S_IMODE(ini.stat().st_mode) == 0o444
        drive.materialize(1, wiki, "read", label="Handbook (Alex)")
        assert stat.S_IMODE(ini.stat().st_mode) == 0o444
    finally:
        os.umask(previous)


def test_refresh_repairs_legacy_hardlinked_metadata_without_rewriting_other_view(label_drive):
    drive, wiki = label_drive
    for number in (1, 2):
        drive.materialize(number, wiki, "read", label="Handbook")
    owner = drive.person_root(1) / "handbook/desktop.ini"
    viewer = drive.person_root(2) / "handbook/desktop.ini"
    viewer.unlink()
    os.link(owner, viewer)
    assert owner.stat().st_nlink == 2
    drive.materialize(2, wiki, "read", label="Handbook")
    assert owner.stat().st_nlink == viewer.stat().st_nlink == 1
    drive.materialize(2, wiki, "read", label="Handbook (Alex)")
    assert owner.read_bytes() == desktop_ini("Handbook")
    assert viewer.read_bytes() == desktop_ini("Handbook (Alex)")


def test_refresh_repairs_missing_or_unreadable_metadata(label_drive):
    drive, wiki = label_drive
    drive.materialize(1, wiki, "read", label="Handbook")
    ini = drive.person_root(1) / "handbook/desktop.ini"
    ini.chmod(0o600)
    drive.materialize(1, wiki, "read", label="Handbook")
    assert stat.S_IMODE(ini.stat().st_mode) == 0o444
    ini.unlink()
    drive.materialize(1, wiki, "read", label="Handbook (another person)")
    assert ini.read_bytes() == desktop_ini("Handbook (another person)")
