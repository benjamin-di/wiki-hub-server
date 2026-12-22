"""Disposable retained-copy purge evidence, including pre-ledger Git metadata."""

import errno
import json
import os
import shutil
import sqlite3
import stat
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest
from test_gitstore import empty_store as empty_store
from test_gitstore import setup_store as setup_store
from test_trash import backend as backend

from wiki_hub import lifecycle
from wiki_hub.gitstore import ContentError, GitError, GitStore
from wiki_hub.service import Service


def ledger(store):
    with sqlite3.connect(store.worktree_ledger) as db:
        db.row_factory = sqlite3.Row
        return [dict(row) for row in db.execute("SELECT * FROM worktrees ORDER BY name")]


def legacy(store):
    # Rehearse upgrading copied, disposable state, without altering the source
    # database schema or relying on any real repository/account.
    with sqlite3.connect(store.worktree_ledger) as db:
        db.execute("DELETE FROM worktrees")


@pytest.mark.parametrize("operation", ["rollback", "undo"])
async def test_confirmed_purge_removes_retained_supported_rollback_and_undo(backend, monkeypatch, operation):
    await backend.create("owner", "handbook", "Handbook")
    await backend.create("owner", "neighbor", "Neighbor")
    wiki = backend.state.wiki("handbook")
    repo, work, initial = backend.git.worktree(wiki, "original-job")
    (work / "wiki/source.md").write_text("Synthetic source\n")
    revision = backend.git.publish(wiki, repo, work, initial, "owner", "original-job")
    backend.git.cleanup(repo, work)
    backend.state.add_job("original-job", "handbook", "owner", "note.txt", "", "")
    backend.state.update_job("original-job", "completed", revision=revision)
    _, neighbor, _ = backend.git.worktree(backend.state.wiki("neighbor"), operation + "-neighbor")

    def fail_cleanup(*args):
        raise GitError("Synthetic retained copy")

    with monkeypatch.context() as patch:
        patch.setattr(backend.git, "cleanup", fail_cleanup)
        if operation == "rollback":
            result = await backend.rollback("owner", "handbook", initial)
        else:
            result = await backend.undo_ingest("owner", "original-job")
    [owned] = [row for row in ledger(backend.git) if row["wiki"] == "handbook"]
    retained = Path(owned["root"]) / owned["name"]
    assert owned["name"].startswith(operation + "-") and owned["name"] != result["job_id"]
    assert (retained / "wiki/index.md").read_bytes()
    await backend.trash("owner", "handbook")
    assert retained.exists() and backend.state.job(result["job_id"])["status"] == "completed"
    assert (await backend.purge("owner", "handbook", "handbook"))["status"] == "purged"
    assert not retained.exists() and not repo.exists()
    assert backend.state.wiki("handbook") is None and backend.state.job(result["job_id"]) is None
    assert neighbor.exists() and backend.state.wiki("neighbor") is not None
    assert [row["wiki"] for row in ledger(backend.git)] == ["neighbor"]


@pytest.mark.parametrize("name", ["failed-job", "rollback-retained", "undo-retained", "drive-failed-job"])
def test_creation_obligation_precedes_even_partial_git_failure(setup_store, monkeypatch, name):
    store, wiki, _ = setup_store
    repo = store.repo(wiki["slug"])
    work = store.settings.workspace_dir / name

    def interrupted(*args, **kwargs):
        [row] = ledger(store)
        assert row["wiki"] == wiki["slug"] and row["name"] == name
        assert row["inode"] == work.parent.stat().st_ino
        work.mkdir()
        (work / "partial.txt").write_text("Interrupted checkout")
        raise OSError("Synthetic interruption")

    with monkeypatch.context() as patch:
        patch.setattr("wiki_hub.gitstore.subprocess.run", interrupted)
        with pytest.raises(GitError):
            # Also exercises the direct Drive creation path, outside worktree().
            store.run(repo, "worktree", "add", "--detach", str(work), "HEAD")
    restarted = GitStore(store.settings, store.forgejo)
    restarted.purge_worktrees(wiki["slug"])
    assert not work.exists() and ledger(restarted) == []


def test_success_without_actual_removal_keeps_obligation(setup_store, monkeypatch):
    store, wiki, _ = setup_store
    repo, work, _ = store.worktree(wiki, "retained")
    run = store.run

    def false_success(path, *args, **kwargs):
        return b"" if args[:2] == ("worktree", "remove") else run(path, *args, **kwargs)

    monkeypatch.setattr(store, "run", false_success)
    with pytest.raises(GitError, match="not been confirmed"):
        store.cleanup(repo, work)
    assert work.exists() and ledger(store)


@pytest.mark.parametrize("operation", ["rollback", "undo"])
def test_legacy_backfill_from_copied_repaired_git_metadata(setup_store, tmp_path, operation):
    store, wiki, _ = setup_store
    repo, work, _ = store.worktree(wiki, operation + "-legacy")
    copied_state, copied_work = tmp_path / "copied-state", tmp_path / "copied-work"
    shutil.copytree(store.settings.state_dir, copied_state)
    shutil.copytree(work.parent, copied_work)
    settings = type(store.settings)(**{**vars(store.settings), "state_dir": copied_state, "workspace_dir": copied_work})
    copied = GitStore(settings, store.forgejo)
    legacy(copied)
    target = copied_work / work.name
    # A trustworthy relocated backup must repair both local Git links. Raw
    # copied absolute pointers still identify the original and must fail closed.
    metadata = copied.repo(wiki["slug"]) / ".git/worktrees" / work.name
    (metadata / "gitdir").write_text(str(target / ".git") + "\n")
    (target / ".git").write_text("gitdir: " + str(metadata) + "\n")
    [row] = copied.inventory_worktrees(wiki["slug"])
    assert row["wiki"] == wiki["slug"] and row["root"] == str(copied_work)
    copied.purge_worktrees(wiki["slug"])
    assert not target.exists() and work.exists() and repo.exists()
    assert ledger(copied) == [] and ledger(store)


@pytest.mark.parametrize("fault", ["copied_pointer", "other_wiki_pointer", "external_gitdir", "bad_commondir"])
def test_ambiguous_legacy_evidence_preserves_every_copy(setup_store, tmp_path, fault):
    store, wiki, _ = setup_store
    repo, work, _ = store.worktree(wiki, "rollback-legacy")
    legacy(store)
    metadata = repo / ".git/worktrees" / work.name
    other = tmp_path / "outside"
    other.mkdir()
    (other / "keep.txt").write_text("Do not remove")
    if fault == "copied_pointer":
        shutil.copytree(work, work.parent / "undo-duplicate")
    elif fault == "other_wiki_pointer":
        other_repo = store.repo("neighbor")
        shutil.copytree(repo, other_repo)
        (work / ".git").write_text("gitdir: " + str(other_repo / ".git/worktrees" / work.name) + "\n")
    elif fault == "external_gitdir":
        (metadata / "gitdir").write_text(str(other / ".git") + "\n")
    else:
        (metadata / "commondir").write_text(str(other) + "\n")
    with pytest.raises(ContentError):
        store.purge_worktrees(wiki["slug"])
    assert work.exists() and repo.exists() and (other / "keep.txt").read_text() == "Do not remove"


async def test_interrupted_purge_preserves_git_and_uncertain_jobs_until_restart(backend, monkeypatch):
    await backend.create("owner", "handbook", "Handbook")
    wiki = backend.state.wiki("handbook")
    repo, first, _ = backend.git.worktree(wiki, "rollback-first")
    _, second, _ = backend.git.worktree(wiki, "undo-second")
    backend.state.add_job("uncertain-job", "handbook", "owner", "note.txt", "", "")
    backend.state.update_job("uncertain-job", "uncertain", candidate_revision="a" * 40)
    evidence = backend.settings.state_dir / "sources/uncertain-job/note.txt"
    evidence.parent.mkdir(parents=True)
    evidence.write_text("Uncertain evidence")
    await backend.trash("owner", "handbook")
    remove = lifecycle.safe_remove

    def interrupted(root, relative):
        if root == second.parent and relative == second.name:
            raise OSError("Synthetic interrupted removal")
        remove(root, relative)

    with monkeypatch.context() as patch:
        patch.setattr(lifecycle, "safe_remove", interrupted)
        with pytest.raises(OSError, match="interrupted removal"):
            await backend.purge("owner", "handbook", "handbook")
    assert not first.exists() and second.exists() and repo.exists()
    assert evidence.exists() and backend.state.job("uncertain-job")["candidate_revision"] == "a" * 40
    assert backend.state.wiki("handbook")["status"] == "purging"
    assert not backend.state.purge_cleanups()[0]["removed"]
    assert "undo-second" in [row["name"] for row in ledger(backend.git)]
    restarted = Service(backend.settings, backend.forgejo)
    await restarted.reconcile_archive_seals()
    assert not second.exists() and not repo.exists() and not evidence.exists()
    assert restarted.state.wiki("handbook") is None and restarted.state.job("uncertain-job") is None
    assert ledger(restarted.git) == []


async def test_workspace_change_before_purge_removes_bound_original_and_current_copies(backend, tmp_path):
    await backend.create("owner", "handbook", "Handbook")
    repo, work, _ = backend.git.worktree(backend.state.wiki("handbook"), "rollback-retained")
    await backend.trash("owner", "handbook")
    restarted = Service(replace(backend.settings, workspace_dir=tmp_path / "new-work"), backend.forgejo)
    current = restarted.settings.workspace_dir / work.name
    restarted.git.run(repo, "worktree", "add", "--detach", str(current), "HEAD")
    unrelated = current.parent / "unrelated"
    unrelated.mkdir()
    assert (await restarted.purge("owner", "handbook", "handbook"))["status"] == "purged"
    assert not work.exists() and not current.exists() and not repo.exists()
    assert unrelated.exists() and ledger(restarted.git) == []
    assert restarted.state.wiki("handbook") is None and restarted.state.purge_tombstone("handbook")


@pytest.mark.parametrize("boundary", ["workspace", "workspace_ancestor", "metadata", "git_pointer", "content"])
def test_purge_never_follows_storage_or_metadata_symlinks(setup_store, tmp_path, boundary):
    store, wiki, _ = setup_store
    repo, work, _ = store.worktree(wiki, "rollback-retained")
    outside = tmp_path / "outside"
    outside.mkdir()
    sentinel = outside / "keep.txt"
    sentinel.write_text("Outside storage")
    if boundary == "workspace":
        original = tmp_path / "original-work"
        work.parent.rename(original)
        work.parent.symlink_to(original, target_is_directory=True)
    elif boundary == "workspace_ancestor":
        # Same root inode through a new symlink ancestor is still unsafe.
        bridge = tmp_path / "bridge"
        bridge.symlink_to(work.parent.parent, target_is_directory=True)
        store.settings.workspace_dir = bridge / work.parent.name
    elif boundary == "metadata":
        metadata = repo / ".git/worktrees" / work.name
        metadata.rename(outside / "metadata")
        metadata.symlink_to(outside / "metadata", target_is_directory=True)
    elif boundary == "git_pointer":
        (work / ".git").rename(outside / "pointer")
        (work / ".git").symlink_to(outside / "pointer")
    else:
        (work / "wiki/outside").symlink_to(outside, target_is_directory=True)
    if boundary == "content":
        store.purge_worktrees(wiki["slug"])
        assert not work.exists() and ledger(store) == []
    else:
        with pytest.raises((ContentError, OSError)):
            store.purge_worktrees(wiki["slug"])
        assert ledger(store) and repo.exists()
    assert sentinel.read_text() == "Outside storage"


def test_catalog_job_name_cannot_authorize_removing_other_wiki_worktree(setup_store):
    store, wiki, _ = setup_store
    repo, work, _ = store.worktree(wiki, "neighbor-job")
    with pytest.raises(ContentError, match="ownership"):
        store.purge_worktrees("other-wiki", [work.name])
    assert work.exists() and repo.exists()


@pytest.mark.parametrize("kind", ["directory", "symlink"])
def test_unowned_rollback_name_requires_recovery_without_authorizing_deletion(setup_store, tmp_path, kind):
    store, wiki, _ = setup_store
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("Keep this copy")
    work = store.settings.workspace_dir / "rollback-unknown"
    if kind == "symlink":
        work.symlink_to(outside, target_is_directory=True)
    else:
        shutil.copytree(outside, work)
    with pytest.raises(ContentError, match="Ambiguous legacy"):
        store.purge_worktrees(wiki["slug"])
    assert work.exists() and (outside / "keep.txt").read_text() == "Keep this copy"


def test_removal_before_ledger_commit_is_retryable_after_restart(setup_store, monkeypatch):
    store, wiki, _ = setup_store
    _, work, _ = store.worktree(wiki, "rollback-retained")

    def interrupted(_row):
        raise OSError("Synthetic ledger interruption")

    with monkeypatch.context() as patch:
        patch.setattr(store, "_forget_removed_worktree", interrupted)
        with pytest.raises(OSError, match="ledger interruption"):
            store.purge_worktrees(wiki["slug"])
    assert not work.exists() and ledger(store)
    restarted = GitStore(store.settings, store.forgejo)
    restarted.purge_worktrees(wiki["slug"])
    assert ledger(restarted) == []


@pytest.mark.parametrize("replacement", ["empty", "symlink"])
def test_creation_root_identity_survives_root_replacement_before_purge(setup_store, tmp_path, replacement):
    store, wiki, _ = setup_store
    _, work, _ = store.worktree(wiki, "undo-retained")
    original = tmp_path / "original-work"
    work.parent.rename(original)
    if replacement == "empty":
        work.parent.mkdir()
    else:
        work.parent.symlink_to(original, target_is_directory=True)
    with pytest.raises((ContentError, OSError)):
        store.purge_worktrees(wiki["slug"])
    assert (original / work.name / "wiki/index.md").exists() and ledger(store)


def test_legacy_metadata_in_original_root_blocks_adopting_new_root(setup_store, tmp_path):
    store, wiki, _ = setup_store
    _, work, _ = store.worktree(wiki, "undo-legacy")
    legacy(store)
    settings = type(store.settings)(**{**vars(store.settings), "workspace_dir": tmp_path / "new-work"})
    restarted = GitStore(settings, store.forgejo)
    with pytest.raises(ContentError, match="original workspace root"):
        restarted.purge_worktrees(wiki["slug"])
    assert work.exists() and store.repo(wiki["slug"]).exists()


@pytest.mark.parametrize("boundary", ["outside", "root_link", "leaf_link", "existing_directory"])
def test_creation_cannot_claim_unowned_or_symlinked_storage(setup_store, tmp_path, boundary):
    store, wiki, _ = setup_store
    outside = tmp_path / "outside"
    outside.mkdir()
    work = store.settings.workspace_dir / "new-job"
    if boundary == "outside":
        work = outside / work.name
    elif boundary == "root_link":
        work.parent.rmdir()
        work.parent.symlink_to(outside, target_is_directory=True)
    elif boundary == "leaf_link":
        work.symlink_to(outside, target_is_directory=True)
    else:
        work.mkdir()
    with pytest.raises((ContentError, OSError)):
        store.run(store.repo(wiki["slug"]), "worktree", "add", "--detach", str(work), "HEAD")
    assert not list(outside.iterdir()) and ledger(store) == []


def test_cleanup_at_new_root_preserves_older_same_named_obligation(setup_store, tmp_path):
    store, wiki, _ = setup_store
    repo, old, _ = store.worktree(wiki, "retained-job")
    settings = type(store.settings)(**{**vars(store.settings), "workspace_dir": tmp_path / "new-work"})
    restarted = GitStore(settings, store.forgejo)
    _, current, _ = restarted.worktree(wiki, old.name)
    restarted.cleanup(repo, current)
    [row] = ledger(restarted)
    assert row["root"] == str(old.parent) and old.exists() and not current.exists()
    restarted.purge_worktrees(wiki["slug"])
    assert not old.exists() and ledger(restarted) == []


def _create_over_path_max_tree(work: Path, outside_target: Path) -> None:
    """Create a >5,000-byte nested subtree inside ``work`` using dir_fd (including 000 dir and symlink)."""
    fd = os.open(work, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for idx in range(25):
            seg = f"d{idx:02d}_" + "x" * 196
            os.mkdir(seg, 0o700, dir_fd=fd)
            nxt = os.open(seg, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = nxt
        # Deep mode-000 subdir with a file and a symlink pointing outside the worktree.
        os.mkdir("locked", 0o700, dir_fd=fd)
        lfd = os.open("locked", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
        try:
            leaf = os.open("deep.txt", os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600, dir_fd=lfd)
            os.write(leaf, b"deep-data")
            os.close(leaf)
            os.fchmod(lfd, 0o000)
        finally:
            os.close(lfd)
        os.symlink(str(outside_target), "escape", dir_fd=fd)
    finally:
        os.close(fd)


@pytest.mark.parametrize("legacy_unbound", [False, True])
def test_purge_refuses_unrelated_replacement_after_worktree_move(setup_store, legacy_unbound):
    store, wiki, _ = setup_store
    repo, work, _ = store.worktree(wiki, "jobmoved01")
    if legacy_unbound:
        with sqlite3.connect(store.worktree_ledger) as db, db:
            db.execute("DELETE FROM worktree_identities")
    moved = store.settings.workspace_dir / "jobmoved01-relocated"
    store.run(repo, "worktree", "move", str(work), str(moved))
    work.mkdir()
    sentinel = work / "unrelated.txt"
    sentinel.write_text("keep-me", encoding="utf-8")

    with pytest.raises(ContentError):
        store.purge_worktrees(wiki["slug"])
    assert sentinel.read_text(encoding="utf-8") == "keep-me"
    assert moved.is_dir() and repo.exists()


def test_purge_succeeds_after_worktree_move_when_old_path_is_absent(setup_store):
    store, wiki, _ = setup_store
    repo, work, _ = store.worktree(wiki, "jobmoved02")
    moved = store.settings.workspace_dir / "jobmoved02-relocated"
    store.run(repo, "worktree", "move", str(work), str(moved))

    store.purge_worktrees(wiki["slug"])
    assert not work.exists() and not moved.exists()
    assert ledger(store) == []


def test_cleanup_and_purge_handle_path_max_exceeding_nested_worktrees(setup_store, tmp_path):
    store, wiki, _ = setup_store
    outside = tmp_path / "outside"
    outside.mkdir()
    outside_sentinel = outside / "keep.txt"
    outside_sentinel.write_text("outside-intact", encoding="utf-8")

    # 1. GitStore.cleanup() removes a >5,000-byte nested worktree cleanly without stranding .git.
    repo, work_clean, _ = store.worktree(wiki, "jobdeepclean")
    _create_over_path_max_tree(work_clean, outside)
    store.cleanup(repo, work_clean)
    assert not work_clean.exists()
    assert not (repo / ".git/worktrees/jobdeepclean").exists()

    # 2. GitStore.purge_worktrees() removes a >5,000-byte nested worktree via iterative safe_remove.
    _, work_purge, _ = store.worktree(wiki, "jobdeeppurge")
    _create_over_path_max_tree(work_purge, outside)
    store.purge_worktrees(wiki["slug"])
    assert not work_purge.exists()
    assert ledger(store) == []
    assert outside_sentinel.read_text(encoding="utf-8") == "outside-intact"


def test_purge_refuses_legacy_relocation_with_suffixed_git_admin_name(setup_store, tmp_path):
    store, wiki, _ = setup_store
    # Create first worktree in an alternate root so Git assigns a numeric suffix (same-job1)
    # to the second worktree with the same basename, then remove the first and move the second.
    repo, first, _ = store.worktree(wiki, "same-job")
    alt_settings = type(store.settings)(**{**vars(store.settings), "workspace_dir": tmp_path / "alt-work"})
    alt_store = GitStore(alt_settings, store.forgejo)
    _, second, _ = alt_store.worktree(wiki, "same-job")
    store.cleanup(repo, first)
    with sqlite3.connect(alt_store.worktree_ledger) as db, db:
        db.execute("DELETE FROM worktree_identities")
    moved = alt_settings.workspace_dir / "same-job-relocated"
    alt_store.run(repo, "worktree", "move", str(second), str(moved))
    second.mkdir()
    sentinel = second / "keep.txt"
    sentinel.write_text("unrelated", encoding="utf-8")

    with pytest.raises(ContentError, match="relocated"):
        alt_store.purge_worktrees(wiki["slug"])
    assert sentinel.read_text(encoding="utf-8") == "unrelated"


def test_interrupted_purge_preserves_top_level_git_pointer_for_retry(setup_store, monkeypatch):
    store, wiki, _ = setup_store
    _, work, _ = store.worktree(wiki, "retry-work")
    (work / "subdir").mkdir()
    (work / "subdir/file.txt").write_text("payload", encoding="utf-8")
    real_open = lifecycle._open_writable_dir
    failed_once = False

    def fail_subdir(parent_fd, entry, *, require_id=None):
        nonlocal failed_once
        if entry == "subdir" and not failed_once:
            failed_once = True
            raise OSError("Synthetic child open failure")
        return real_open(parent_fd, entry, require_id=require_id)

    monkeypatch.setattr(lifecycle, "_open_writable_dir", fail_subdir)
    with pytest.raises(OSError, match="Synthetic child open failure"):
        store.purge_worktrees(wiki["slug"])
    # Top-level .git pointer survived the partial failure so retry succeeds cleanly.
    assert (work / ".git").is_file()
    store.purge_worktrees(wiki["slug"])
    assert not work.exists() and ledger(store) == []


def test_safe_remove_verified_refuses_replacement_renamed_before_rmdir(setup_store, monkeypatch):
    store, wiki, _ = setup_store
    _, work, _ = store.worktree(wiki, "swap-rmdir")
    info = work.lstat()
    relocated = work.parent / "swap-rmdir-moved"
    (work / "trigger").mkdir()
    real_open = lifecycle._open_writable_dir

    def rename_during_walk(parent_fd, entry, *, require_id=None):
        fd = real_open(parent_fd, entry, require_id=require_id)
        if entry == "trigger" and not relocated.exists():
            work.rename(relocated)
            work.mkdir()
        return fd

    monkeypatch.setattr(lifecycle, "_open_writable_dir", rename_during_walk)
    with pytest.raises(ContentError, match="identity changed"):
        lifecycle.safe_remove_verified(work.parent, work.name, (info.st_dev, info.st_ino))
    assert work.is_dir() and relocated.is_dir()


def test_purge_accepts_legitimate_checkout_recreated_by_older_binary(setup_store):
    store, wiki, _ = setup_store
    repo, work, _ = store.worktree(wiki, "rollback-recreate")
    # Simulate rolling back to an older binary (<= 6.2.4) that removes the worktree and
    # recreates a new Git worktree at the same name without updating worktree_identities.
    store.run(repo, "worktree", "remove", "--force", str(work))
    with sqlite3.connect(store.worktree_ledger) as db, db:
        db.execute("DELETE FROM worktrees WHERE name = ?", (work.name,))
    subprocess.run(
        ["git", "worktree", "add", "--detach", str(work), "HEAD"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    with sqlite3.connect(store.worktree_ledger) as db, db:
        db.execute(
            "INSERT OR IGNORE INTO worktrees VALUES(?,?,?,?,?)",
            (str(work.parent), work.name, wiki["slug"], work.parent.stat().st_dev, work.parent.stat().st_ino),
        )
    store.purge_worktrees(wiki["slug"])
    assert not work.exists() and ledger(store) == []


def test_purge_refuses_manual_rename_with_copied_git_pointer_and_ledger_commit_gap(setup_store, tmp_path, monkeypatch):
    store, wiki, _ = setup_store
    # 1. Manual rename + unrelated replacement carrying a copy of the original .git pointer
    # under the same untouched Git admin entry must be refused.
    _, work, _ = store.worktree(wiki, "manual-rename")
    relocated = tmp_path / "relocated-original"
    work.rename(relocated)
    work.mkdir()
    (work / ".git").write_bytes((relocated / ".git").read_bytes())
    (work / "keep.txt").write_text("unrelated", encoding="utf-8")
    with pytest.raises(ContentError, match="identity changed"):
        store.purge_worktrees(wiki["slug"])
    assert (work / "keep.txt").read_text(encoding="utf-8") == "unrelated"
    assert relocated.is_dir()
    shutil.rmtree(work)
    relocated.rename(work)
    store.purge_worktrees(wiki["slug"])

    # 2. Stopping immediately after _forget_removed_worktree() already committed the (-1, -1)
    # sentinel atomically in the same transaction, so retry refuses a copied-.git replacement.
    _, work2, _ = store.worktree(wiki, "commit-gap")
    saved_pointer = (work2 / ".git").read_bytes()
    orig_forget = store._forget_removed_worktree

    def stop_after_forget(row):
        orig_forget(row)
        raise OSError("Synthetic stop after forget")

    monkeypatch.setattr(store, "_forget_removed_worktree", stop_after_forget)
    with pytest.raises(OSError, match="stop after forget"):
        store.purge_worktrees(wiki["slug"], clear_identities=False)
    monkeypatch.undo()
    work2.mkdir()
    (work2 / ".git").write_bytes(saved_pointer)
    (work2 / "keep.txt").write_text("unrelated-gap", encoding="utf-8")
    with pytest.raises(ContentError, match="identity changed"):
        store.purge_worktrees(wiki["slug"], clear_identities=False)
    assert (work2 / "keep.txt").read_text(encoding="utf-8") == "unrelated-gap"
    shutil.rmtree(work2)
    store.purge_worktrees(wiki["slug"])
    assert ledger(store) == []


def test_purge_refuses_legacy_unbound_replacement_even_after_relocated_copy_removed(setup_store):
    store, wiki, _ = setup_store
    repo, work, _ = store.worktree(wiki, "legacy-moved-removed")
    with sqlite3.connect(store.worktree_ledger) as db, db:
        db.execute("DELETE FROM worktree_identities")
    moved = store.settings.workspace_dir / "legacy-moved-removed-reloc"
    store.run(repo, "worktree", "move", str(work), str(moved))
    store.run(repo, "worktree", "remove", "--force", str(moved))
    work.mkdir()
    sentinel = work / "keep.txt"
    sentinel.write_text("do-not-delete", encoding="utf-8")

    with pytest.raises(ContentError, match="identity proof"):
        store.purge_worktrees(wiki["slug"])
    assert sentinel.read_text(encoding="utf-8") == "do-not-delete"


def test_purge_retry_succeeds_after_failure_at_final_rmdir(setup_store, monkeypatch):
    store, wiki, _ = setup_store
    _, work, _ = store.worktree(wiki, "retry-rmdir")
    real_rmdir = os.rmdir
    failed_once = False

    def fail_final_rmdir(path, *, dir_fd=None):
        nonlocal failed_once
        if path == work.name and dir_fd is not None and not failed_once:
            failed_once = True
            raise OSError("Synthetic rmdir failure")
        return real_rmdir(path, dir_fd=dir_fd)

    monkeypatch.setattr(lifecycle.os, "rmdir", fail_final_rmdir)
    with pytest.raises(OSError, match="Synthetic rmdir failure"):
        store.purge_worktrees(wiki["slug"])
    assert work.is_dir() and not list(work.iterdir())
    # Retry succeeds even though top-level .git was already unlinked before rmdir failed.
    store.purge_worktrees(wiki["slug"])
    assert not work.exists() and ledger(store) == []


def test_purge_recovers_checkout_already_stranded_by_path_max_git_failure(setup_store, tmp_path):
    store, wiki, _ = setup_store
    outside = tmp_path / "outside"
    outside.mkdir()
    outside_sentinel = outside / "keep.txt"
    outside_sentinel.write_text("intact", encoding="utf-8")
    repo, work, _ = store.worktree(wiki, "prestranded-deep")
    _create_over_path_max_tree(work, outside)
    # Simulate a pre-stranded checkout where Git deleted the admin dir before failing
    # on PATH_MAX while leaving work + work/.git on disk (Git 2.53 behavior).
    shutil.rmtree(repo / ".git/worktrees/prestranded-deep")
    assert work.is_dir() and (work / ".git").is_file()

    # Also exercise raw `git worktree remove --force` failing on PATH_MAX (which may
    # unlink .git on Git 2.47 or keep .git on Git 2.53); purge must recover either way.
    _, work_raw, _ = store.worktree(wiki, "prestranded-raw")
    _create_over_path_max_tree(work_raw, outside)
    with pytest.raises(GitError):
        store.run(repo, "worktree", "remove", "--force", str(work_raw))
    assert work_raw.is_dir()

    _ws_fd = os.open(store.settings.workspace_dir, os.O_RDONLY | os.O_DIRECTORY)
    try:
        has_fs_gen = lifecycle._dir_generation(_ws_fd) is not None
    finally:
        os.close(_ws_fd)
    if not has_fs_gen:
        # On filesystems without inode generation (e.g. tmpfs), a one-way .git pointer
        # cannot prove identity against recycled inodes, so stranded recovery fails closed.
        with pytest.raises(ContentError, match="without inode generation"):
            store.purge_worktrees(wiki["slug"])
        assert work.is_dir() and work_raw.is_dir()
        lifecycle.safe_remove(work.parent, work.name)
        if not (repo / ".git/worktrees/prestranded-raw").exists():
            lifecycle.safe_remove(work_raw.parent, work_raw.name)
    store.purge_worktrees(wiki["slug"])
    assert not work.exists() and not work_raw.exists() and ledger(store) == []
    assert outside_sentinel.read_text(encoding="utf-8") == "intact"


def test_purge_refuses_file_replacement_and_legacy_catalog_replacement_and_failed_add(setup_store, monkeypatch):
    store, wiki, _ = setup_store
    repo, work, _ = store.worktree(wiki, "legacy-cat")
    with sqlite3.connect(store.worktree_ledger) as db, db:
        db.execute("DELETE FROM worktree_identities")
    moved = store.settings.workspace_dir / "legacy-cat-reloc"
    store.run(repo, "worktree", "move", str(work), str(moved))
    stale_pointer = (moved / ".git").read_bytes()
    store.run(repo, "worktree", "remove", "--force", str(moved))

    # 1. Replacement directory is refused even when the job ID is passed via job_ids.
    work.mkdir()
    sentinel = work / "keep.txt"
    sentinel.write_text("protected", encoding="utf-8")
    with pytest.raises(ContentError, match="identity proof"):
        store.purge_worktrees(wiki["slug"], ["legacy-cat"])
    assert sentinel.read_text(encoding="utf-8") == "protected"

    # 2. Copying a stale one-way .git pointer into an unbound replacement is also refused.
    (work / ".git").write_bytes(stale_pointer)
    with pytest.raises((ContentError, FileNotFoundError)):
        store.purge_worktrees(wiki["slug"], ["legacy-cat"])
    assert sentinel.read_text(encoding="utf-8") == "protected"
    (work / ".git").unlink()
    sentinel.unlink()
    work.rmdir()

    # 3. Replacement regular file at worktree path is refused.
    work.write_text("file-sentinel", encoding="utf-8")
    with pytest.raises(ContentError, match="not a directory"):
        store.purge_worktrees(wiki["slug"])
    assert work.read_text(encoding="utf-8") == "file-sentinel"
    work.unlink()
    store.purge_worktrees(wiki["slug"])

    # 4. Unrelated non-empty directory racing in before `git worktree add` is never bound
    # on nonzero Git exit, real kernel pre-exec launch failures (ENOENT, E2BIG), or TimeoutExpired.
    for case, launch_err in (
        ("raced-add", None),
        ("raced-enoent", FileNotFoundError(errno.ENOENT, "git not found", "git")),
        ("raced-e2big", OSError(errno.E2BIG, "Argument list too long")),
        ("raced-timeout", subprocess.TimeoutExpired(["git", "worktree", "add"], 120)),
    ):
        raced = store.settings.workspace_dir / case
        orig_sub = subprocess.run

        def create_unrelated_before_git(*args, _raced=raced, _err=launch_err, _orig=orig_sub, **kwargs):
            if not _raced.exists():
                _raced.mkdir()
                (_raced / "keep.txt").write_text("unrelated", encoding="utf-8")
            if _err is not None:
                raise _err
            return _orig(*args, **kwargs)

        monkeypatch.setattr("wiki_hub.gitstore.subprocess.run", create_unrelated_before_git)
        with pytest.raises(GitError):
            store.run(repo, "worktree", "add", "--detach", str(raced), "HEAD")
        monkeypatch.undo()
        with pytest.raises(ContentError, match="identity proof"):
            store.purge_worktrees(wiki["slug"])
        assert (raced / "keep.txt").read_text(encoding="utf-8") == "unrelated"
        (raced / "keep.txt").unlink()
        raced.rmdir()
        store.purge_worktrees(wiki["slug"])


def test_stranded_checkouts_across_two_wikis_do_not_block_each_other_and_rmdir_retries(setup_store, monkeypatch):
    store, wiki, _ = setup_store
    repo_a, work_a, _ = store.worktree(wiki, "stranded-a")
    # Create second wiki repo in the same GitStore/workspace_dir.
    repo_b = store.repo("neighbor")
    shutil.copytree(repo_a, repo_b)
    shutil.rmtree(repo_b / ".git/worktrees")
    work_b = store.settings.workspace_dir / "stranded-b"
    store.run(repo_b, "worktree", "add", "--detach", str(work_b), "HEAD")

    # Strand both bound checkouts (delete admin dirs, leave work + .git pointers).
    shutil.rmtree(repo_a / ".git/worktrees/stranded-a")
    shutil.rmtree(repo_b / ".git/worktrees/stranded-b")

    # Inject a one-time failure at final rmdir on stranded-a; retry must succeed without
    # being blocked by stranded-b or by the already-unlinked .git pointer.
    real_rmdir = os.rmdir
    failed_once = False

    def fail_a_rmdir(path, *, dir_fd=None):
        nonlocal failed_once
        if path == work_a.name and dir_fd is not None and not failed_once:
            failed_once = True
            raise OSError("Synthetic rmdir failure")
        return real_rmdir(path, dir_fd=dir_fd)

    _ws_fd = os.open(store.settings.workspace_dir, os.O_RDONLY | os.O_DIRECTORY)
    try:
        has_fs_gen = lifecycle._dir_generation(_ws_fd) is not None
    finally:
        os.close(_ws_fd)
    if not has_fs_gen:
        with pytest.raises(ContentError, match="without inode generation"):
            store.purge_worktrees(wiki["slug"])
        assert work_a.is_dir() and work_b.is_dir()
        shutil.rmtree(work_a)
        shutil.rmtree(work_b)
        store.purge_worktrees(wiki["slug"])
        store.purge_worktrees("neighbor")
        assert ledger(store) == []
        return

    monkeypatch.setattr(lifecycle.os, "rmdir", fail_a_rmdir)
    with pytest.raises(OSError, match="Synthetic rmdir failure"):
        store.purge_worktrees(wiki["slug"])
    assert work_a.is_dir() and not list(work_a.iterdir())
    store.purge_worktrees(wiki["slug"])
    assert not work_a.exists()
    assert work_b.is_dir()

    # Now wiki B purges cleanly too.
    store.purge_worktrees("neighbor")
    assert not work_b.exists() and ledger(store) == []


def test_purge_retry_preserves_catalog_dir_after_sibling_validation_failure_and_nested_swap(setup_store, monkeypatch):
    store, wiki, _ = setup_store
    # 1. Validation failure on one target must not strand a valid catalog-only pre-Git directory.
    repo, bad_work, _ = store.worktree(wiki, "bad-target")
    shutil.rmtree(bad_work)
    shutil.rmtree(repo / ".git/worktrees/bad-target")
    bad_work.write_text("not-a-dir", encoding="utf-8")
    cat_dir = store.settings.workspace_dir / "cat-only-job"
    cat_dir.mkdir()
    (cat_dir / "partial.txt").write_text("ok", encoding="utf-8")
    with pytest.raises(ContentError, match="not a directory"):
        store.purge_worktrees(wiki["slug"], ["cat-only-job"])
    assert cat_dir.is_dir()
    bad_work.unlink()
    store.purge_worktrees(wiki["slug"], ["cat-only-job"])
    assert not cat_dir.exists() and ledger(store) == []

    # 2. Swapping a nested ancestor directory during iterative removal fails closed.
    _, deep, _ = store.worktree(wiki, "nested-swap")
    (deep / "a/b").mkdir(parents=True)
    (deep / "a/b/orig.txt").write_text("orig", encoding="utf-8")
    (deep / "z/b").mkdir(parents=True)
    (deep / "z/b/orig.txt").write_text("orig", encoding="utf-8")
    info = deep.lstat()
    moved = deep.parent / "moved-sibling"
    swapped_target = []
    real_open = lifecycle._open_writable_dir

    def swap_ancestor(parent_fd, entry, *, require_id=None):
        fd = real_open(parent_fd, entry, require_id=require_id)
        if entry in {"a", "z"} and not swapped_target:
            other = "z" if entry == "a" else "a"
            swapped_target.append(other)
            (deep / other).rename(moved)
            (deep / other / "b").mkdir(parents=True)
            (deep / other / "b/keep.txt").write_text("unrelated-nested", encoding="utf-8")
        return fd

    monkeypatch.setattr(lifecycle, "_open_writable_dir", swap_ancestor)
    with pytest.raises(ContentError, match="identity changed"):
        lifecycle.safe_remove_verified(deep.parent, deep.name, (info.st_dev, info.st_ino))
    assert swapped_target
    assert (deep / swapped_target[0] / "b/keep.txt").read_text(encoding="utf-8") == "unrelated-nested"


def test_purge_retry_refuses_replacement_at_completed_or_absent_job_id_and_unbound_stranded(setup_store, monkeypatch):
    store, wiki, _ = setup_store
    # 1. Mid-purge failure must not let a retry delete replacements at already-purged
    # or already-absent job_ids paths.
    done_dir = store.settings.workspace_dir / "cat-done"
    done_dir.mkdir()
    (done_dir / "old.txt").write_text("old", encoding="utf-8")
    fail_dir = store.settings.workspace_dir / "cat-fail"
    fail_dir.mkdir()
    (fail_dir / "wait.txt").write_text("wait", encoding="utf-8")
    absent_dir = store.settings.workspace_dir / "cat-absent"
    real_remove = lifecycle.safe_remove_verified
    failed_once = False

    def fail_second(root, relative, expected_id, **kwargs):
        nonlocal failed_once
        if relative == "cat-fail" and not failed_once:
            failed_once = True
            raise OSError("Synthetic mid-purge sibling failure")
        return real_remove(root, relative, expected_id, **kwargs)

    monkeypatch.setattr(lifecycle, "safe_remove_verified", fail_second)
    with pytest.raises(OSError, match="mid-purge sibling failure"):
        store.purge_worktrees(wiki["slug"], ["cat-done", "cat-absent", "cat-fail"])
    assert not done_dir.exists() and fail_dir.is_dir()

    # Place unrelated replacements at both the completed and previously-absent paths.
    for target in (done_dir, absent_dir):
        target.mkdir()
        (target / "keep.txt").write_text("unrelated", encoding="utf-8")
        with pytest.raises(ContentError, match="identity changed"):
            store.purge_worktrees(wiki["slug"], ["cat-done", "cat-absent", "cat-fail"])
        assert (target / "keep.txt").read_text(encoding="utf-8") == "unrelated"
        (target / "keep.txt").unlink()
        target.rmdir()

    # Once replacements are gone, retry finishes cleanly and clears worktree_identities.
    store.purge_worktrees(wiki["slug"], ["cat-done", "cat-absent", "cat-fail"])
    assert not fail_dir.exists() and ledger(store) == []
    with sqlite3.connect(store.worktree_ledger) as db:
        assert db.execute("SELECT COUNT(*) FROM worktree_identities WHERE wiki=?", (wiki["slug"],)).fetchone()[0] == 0

    # 2. Pre-upgrade unbound PATH_MAX-stranded checkout (missing worktree_identities row,
    # one-way .git pointer only) fails closed rather than trusting a copyable pointer.
    repo, stranded, _ = store.worktree(wiki, "unbound-stranded")
    with sqlite3.connect(store.worktree_ledger) as db, db:
        db.execute("DELETE FROM worktree_identities WHERE name=?", (stranded.name,))
    shutil.rmtree(repo / ".git/worktrees/unbound-stranded")
    with pytest.raises((ContentError, FileNotFoundError)):
        store.purge_worktrees(wiki["slug"])
    assert stranded.is_dir() and (stranded / ".git").is_file()


def test_cleanup_refuses_nested_directory_swap_during_make_tree_writable(setup_store, monkeypatch):
    store, wiki, _ = setup_store
    repo, work, _ = store.worktree(wiki, "cleanup-nested-swap")
    (work / "a/b").mkdir(parents=True)
    (work / "a/b/orig.txt").write_text("orig", encoding="utf-8")
    (work / "z/b").mkdir(parents=True)
    (work / "z/b/orig.txt").write_text("orig", encoding="utf-8")
    moved = work.parent / "cleanup-moved-sibling"
    swapped_target = []
    real_open = lifecycle._open_writable_dir

    def swap_during_writable(parent_fd, entry, *, require_id=None):
        fd = real_open(parent_fd, entry, require_id=require_id)
        if entry in {"a", "z"} and not swapped_target:
            other = "z" if entry == "a" else "a"
            swapped_target.append(other)
            (work / other).rename(moved)
            (work / other / "b").mkdir(parents=True)
            (work / other / "b/keep.txt").write_text("unrelated-nested", encoding="utf-8")
        return fd

    monkeypatch.setattr(lifecycle, "_open_writable_dir", swap_during_writable)
    with pytest.raises(ContentError, match="identity changed"):
        store.cleanup(repo, work)
    assert swapped_target
    assert (work / swapped_target[0] / "b/keep.txt").read_text(encoding="utf-8") == "unrelated-nested"


def test_purge_retry_refuses_copied_git_pointer_at_completed_worktree_and_purges_legacy_managed(
    setup_store, monkeypatch
):
    store, wiki, _ = setup_store
    # 1. After removing w1 and failing on w2, placing an unrelated directory with a copied
    # .git pointer at w1 must be refused on retry even though repo/.git/worktrees/w1 remains.
    _, w1, _ = store.worktree(wiki, "git-done")
    _, w2, _ = store.worktree(wiki, "git-fail")
    saved_pointer = (w1 / ".git").read_bytes()
    real_remove = lifecycle.safe_remove_verified
    failed_once = False

    def fail_w2(root, relative, expected_id, **kwargs):
        nonlocal failed_once
        if relative == "git-fail" and not failed_once:
            failed_once = True
            raise OSError("Synthetic w2 failure")
        return real_remove(root, relative, expected_id, **kwargs)

    monkeypatch.setattr(lifecycle, "safe_remove_verified", fail_w2)
    with pytest.raises(OSError, match="Synthetic w2 failure"):
        store.purge_worktrees(wiki["slug"])
    assert not w1.exists() and w2.is_dir()

    w1.mkdir()
    (w1 / ".git").write_bytes(saved_pointer)
    (w1 / "keep.txt").write_text("unrelated-with-pointer", encoding="utf-8")
    with pytest.raises(ContentError, match="identity changed"):
        store.purge_worktrees(wiki["slug"])
    assert (w1 / "keep.txt").read_text(encoding="utf-8") == "unrelated-with-pointer"
    shutil.rmtree(w1)

    store.purge_worktrees(wiki["slug"])
    assert not w2.exists() and ledger(store) == []

    # 2. Pre-upgrade unbound managed_workspace() (preview-/merge-<32-hex>) without
    # worktree_identities rows fails closed so a reused path can never delete an unrelated dir.
    for purpose in ("preview", "merge"):
        retained = store.settings.workspace_dir / f"{purpose}-{'a' * 32}"
        retained.mkdir()
        (retained / "unrelated.txt").write_text("keep-pre-upgrade", encoding="utf-8")
        store._remember_worktree(wiki["slug"], retained)
    with sqlite3.connect(store.worktree_ledger) as db, db:
        db.execute("DELETE FROM worktree_identities")
    with pytest.raises(ContentError, match="lacks identity proof"):
        store.purge_worktrees(wiki["slug"])
    for purpose in ("preview", "merge"):
        retained = store.settings.workspace_dir / f"{purpose}-{'a' * 32}"
        assert (retained / "unrelated.txt").read_text(encoding="utf-8") == "keep-pre-upgrade"
        shutil.rmtree(retained)
    with pytest.raises(ContentError, match="Legacy preview/merge workspace is missing"):
        store.purge_worktrees(wiki["slug"])
    with sqlite3.connect(store.worktree_ledger) as db, db:
        db.execute("DELETE FROM worktrees WHERE wiki=?", (wiki["slug"],))
    store.purge_worktrees(wiki["slug"])
    assert ledger(store) == []


async def test_purge_retry_after_source_cleanup_failure_refuses_replacement_at_drive_job_path(backend, monkeypatch):
    await backend.create("owner", "handbook", "Handbook")
    backend.state.add_job("srcfailjob", "handbook", "owner", "note.txt", "", "")
    backend.state.update_job("srcfailjob", "completed", revision="a" * 40)
    src_dir = backend.settings.state_dir / "sources/srcfailjob"
    src_dir.mkdir(parents=True)
    (src_dir / "note.txt").write_text("source", encoding="utf-8")
    await backend.trash("owner", "handbook")

    real_remove = lifecycle.safe_remove
    failed_once = False

    def fail_sources(root, relative):
        nonlocal failed_once
        if relative == "sources/srcfailjob" and not failed_once:
            failed_once = True
            raise OSError("Synthetic source cleanup failure")
        return real_remove(root, relative)

    with monkeypatch.context() as patch:
        patch.setattr(lifecycle, "safe_remove", fail_sources)
        with pytest.raises(OSError, match="source cleanup failure"):
            await backend.purge("owner", "handbook", "handbook")

    # Place an unrelated directory at the previously absent drive-<job_id> path before retry.
    replaced = backend.settings.workspace_dir / "drive-srcfailjob"
    replaced.mkdir()
    (replaced / "keep.txt").write_text("unrelated-drive", encoding="utf-8")
    restarted = Service(backend.settings, backend.forgejo)
    with pytest.raises(ContentError, match="identity changed"):
        await restarted.purge("owner", "handbook", "handbook")
    assert (replaced / "keep.txt").read_text(encoding="utf-8") == "unrelated-drive"
    shutil.rmtree(replaced)

    assert (await restarted.purge("owner", "handbook", "handbook"))["status"] == "purged"
    with sqlite3.connect(restarted.git.worktree_ledger) as db:
        assert db.execute("SELECT COUNT(*) FROM worktree_identities WHERE wiki=?", ("handbook",)).fetchone()[0] == 0


def test_purge_and_cleanup_refuse_copied_pointer_after_move_and_managed_swap_and_post_rmdir_reuse(
    setup_store, tmp_path, monkeypatch
):
    store, wiki, _ = setup_store
    slug = wiki["slug"]

    # 1. git worktree move away-and-back + replacement with copied .git pointer is refused.
    repo, w_roundtrip, _ = store.worktree(wiki, "move-roundtrip")
    mid = store.settings.workspace_dir / "move-roundtrip-mid"
    store.run(repo, "worktree", "move", str(w_roundtrip), str(mid))
    store.run(repo, "worktree", "move", str(mid), str(w_roundtrip))
    saved_rt = tmp_path / "saved-rt"
    w_roundtrip.rename(saved_rt)
    w_roundtrip.mkdir()
    (w_roundtrip / ".git").write_bytes((saved_rt / ".git").read_bytes())
    (w_roundtrip / "keep.txt").write_text("keep-rt", encoding="utf-8")
    with pytest.raises(ContentError, match="identity changed"):
        store.purge_worktrees(slug)
    with pytest.raises(ContentError, match="identity changed"):
        store.cleanup(repo, w_roundtrip)
    assert (w_roundtrip / "keep.txt").read_text(encoding="utf-8") == "keep-rt"
    shutil.rmtree(w_roundtrip)
    saved_rt.rename(w_roundtrip)
    store.cleanup(repo, w_roundtrip)

    # 2. Single git worktree move + replacement at destination with copied .git pointer is refused.
    _, w_single, _ = store.worktree(wiki, "move-single")
    dest = store.settings.workspace_dir / "move-single-dest"
    store.run(repo, "worktree", "move", str(w_single), str(dest))
    saved_dest = tmp_path / "saved-dest"
    dest.rename(saved_dest)
    dest.mkdir()
    (dest / ".git").write_bytes((saved_dest / ".git").read_bytes())
    (dest / "keep.txt").write_text("keep-dest", encoding="utf-8")
    with pytest.raises(ContentError, match="identity changed"):
        store.purge_worktrees(slug)
    assert (dest / "keep.txt").read_text(encoding="utf-8") == "keep-dest"
    shutil.rmtree(dest)
    saved_dest.rename(dest)
    store.purge_worktrees(slug)

    # 3. Routine cleanup() refuses replacement carrying copied .git under untouched admin entry.
    _, w_clean, _ = store.worktree(wiki, "routine-clean")
    saved_clean = tmp_path / "saved-clean"
    w_clean.rename(saved_clean)
    w_clean.mkdir()
    (w_clean / ".git").write_bytes((saved_clean / ".git").read_bytes())
    (w_clean / "keep.txt").write_text("keep-clean", encoding="utf-8")
    with pytest.raises(ContentError, match="identity changed"):
        store.cleanup(repo, w_clean)
    assert (w_clean / "keep.txt").read_text(encoding="utf-8") == "keep-clean"
    shutil.rmtree(w_clean)
    saved_clean.rename(w_clean)
    store.cleanup(repo, w_clean)

    # 4. managed_workspace() refuses replacement in its finally block.
    saved_managed = tmp_path / "saved-managed"
    replaced_managed = None
    with pytest.raises(ContentError, match="identity changed"):
        with store.managed_workspace(slug, "preview") as mwork:
            replaced_managed = mwork
            mwork.rename(saved_managed)
            mwork.mkdir()
            (mwork / "keep.txt").write_text("keep-managed", encoding="utf-8")
    assert replaced_managed is not None
    assert (replaced_managed / "keep.txt").read_text(encoding="utf-8") == "keep-managed"
    shutil.rmtree(replaced_managed)
    store.purge_worktrees(slug)

    # 5. Stop after rmdir + before _forget_removed_worktree records EMPTY_ONLY before rmdir,
    # so even a non-empty replacement with a copied .git pointer (and even matching inode) is refused.
    _, w_rmdir, _ = store.worktree(wiki, "post-rmdir")
    saved_ptr = (w_rmdir / ".git").read_bytes()
    orig_forget = store._forget_removed_worktree

    def stop_before_forget(row):
        if row["name"] == w_rmdir.name:
            raise OSError("Synthetic stop after rmdir")
        return orig_forget(row)

    monkeypatch.setattr(store, "_forget_removed_worktree", stop_before_forget)
    with pytest.raises(OSError, match="stop after rmdir"):
        store.purge_worktrees(slug)
    monkeypatch.undo()
    assert not w_rmdir.exists()
    w_rmdir.mkdir()
    (w_rmdir / ".git").write_bytes(saved_ptr)
    (w_rmdir / "keep.txt").write_text("keep-reused", encoding="utf-8")
    # Force the DB identity inode to match w_rmdir to simulate OS inode reuse deterministically.
    st = w_rmdir.lstat()
    with sqlite3.connect(store.worktree_ledger) as db, db:
        db.execute(
            "UPDATE worktree_identities SET work_device=?, work_inode=? WHERE name=?",
            (st.st_dev, st.st_ino, w_rmdir.name),
        )
    with pytest.raises(ContentError, match="identity changed"):
        store.purge_worktrees(slug)
    assert (w_rmdir / "keep.txt").read_text(encoding="utf-8") == "keep-reused"
    shutil.rmtree(w_rmdir)
    store.purge_worktrees(slug)

    # 6. Partial canonical repository deletion after worktree purge (missing gitdir in admin entry)
    # does not block retry while still rejecting replacements at purged paths.
    _, w_repo, _ = store.worktree(wiki, "partial-repo")
    store.purge_worktrees(slug, ["partial-repo"], clear_identities=False)
    admin_dir = repo / ".git/worktrees/partial-repo"
    (admin_dir / "gitdir").unlink()
    assert admin_dir.is_dir()
    # Retry succeeds past the half-deleted admin dir without FileNotFoundError.
    store.purge_worktrees(slug, ["partial-repo"], clear_identities=False)
    # Yet a replacement at the purged path is still refused!
    w_repo.mkdir()
    (w_repo / "keep.txt").write_text("keep-partial", encoding="utf-8")
    with pytest.raises(ContentError, match="identity changed"):
        store.purge_worktrees(slug, ["partial-repo"], clear_identities=False)
    assert (w_repo / "keep.txt").read_text(encoding="utf-8") == "keep-partial"
    shutil.rmtree(w_repo)
    store.clear_purge_identities(slug)


def test_empty_only_race_cleanup_interrupt_former_root_sentinel_and_per_wiki_pk(setup_store, tmp_path, monkeypatch):
    store, wiki, _ = setup_store
    slug = wiki["slug"]

    # 1. EMPTY_ONLY retry never enters recursive deletion: a file arriving after os.listdir
    # makes os.rmdir fail with ENOTEMPTY while preserving the file.
    empty_dir = store.settings.workspace_dir / "empty-race"
    empty_dir.mkdir()
    info = empty_dir.lstat()
    orig_listdir = os.listdir

    def drop_file_after_listdir(fd):
        entries = orig_listdir(fd)
        if not entries and (empty_dir / "late.txt").exists() is False:
            (empty_dir / "late.txt").write_text("arrived-late", encoding="utf-8")
        return entries

    monkeypatch.setattr(lifecycle.os, "listdir", drop_file_after_listdir)
    with pytest.raises(OSError):
        lifecycle.safe_remove_verified(empty_dir.parent, empty_dir.name, (info.st_dev, info.st_ino), require_empty=True)
    monkeypatch.undo()
    assert (empty_dir / "late.txt").read_text(encoding="utf-8") == "arrived-late"
    shutil.rmtree(empty_dir)

    # 2. Interrupted routine cleanup() keeps worktree_identities intact across git worktree
    # remove so neither a post-remove stop (even under OS inode reuse) nor a Git launch failure
    # can authorize deleting a replacement directory on subsequent purge, while normal cleanup
    # retires worktrees and worktree_identities atomically without writing a purge sentinel.
    repo, w_clean, _ = store.worktree(wiki, "cleanup-interrupt")
    orig_clean_forget = store._forget_cleaned_worktree

    def stop_cleanup_forget(row):
        if row["name"] == w_clean.name:
            raise OSError("Synthetic cleanup interruption")
        return orig_clean_forget(row)

    monkeypatch.setattr(store, "_forget_cleaned_worktree", stop_cleanup_forget)
    with pytest.raises(OSError, match="cleanup interruption"):
        store.cleanup(repo, w_clean)
    monkeypatch.undo()
    assert not w_clean.exists()
    w_clean.mkdir()
    (w_clean / "keep.txt").write_text("keep-cleanup-race", encoding="utf-8")
    with pytest.raises(ContentError, match="identity changed"):
        store.purge_worktrees(slug)
    assert (w_clean / "keep.txt").read_text(encoding="utf-8") == "keep-cleanup-race"
    shutil.rmtree(w_clean)
    store.purge_worktrees(slug)

    # 2b. Git launch failure inside cleanup() preserves worktree_identities so a copied-.git
    # replacement under the still-present registration is refused on subsequent purge.
    _, w_launch, _ = store.worktree(wiki, "cleanup-launch-fail")
    orig_run = store.run

    def fail_remove_launch(path, *args, **kwargs):
        if args[:2] == ("worktree", "remove"):
            raise GitError("Synthetic remove launch failure")
        return orig_run(path, *args, **kwargs)

    monkeypatch.setattr(store, "run", fail_remove_launch)
    with pytest.raises(GitError, match="remove launch failure"):
        store.cleanup(repo, w_launch)
    monkeypatch.undo()
    moved_launch = tmp_path / "cleanup-launch-orig"
    w_launch.rename(moved_launch)
    w_launch.mkdir()
    (w_launch / ".git").write_bytes((moved_launch / ".git").read_bytes())
    (w_launch / "keep.txt").write_text("keep-launch-fail", encoding="utf-8")
    with pytest.raises(ContentError, match="identity changed"):
        store.purge_worktrees(slug)
    assert (w_launch / "keep.txt").read_text(encoding="utf-8") == "keep-launch-fail"
    shutil.rmtree(w_launch)
    moved_launch.rename(w_launch)
    store.cleanup(repo, w_launch)

    # 3. Phase marker enforces (-1, -1) sentinels in former workspace roots on retry.
    _, old_work, _ = store.worktree(wiki, "former-root-work")
    new_settings = type(store.settings)(**{**vars(store.settings), "workspace_dir": tmp_path / "new-work"})
    new_store = GitStore(new_settings, store.forgejo)
    new_store.purge_worktrees(slug, clear_identities=False)
    assert not old_work.exists()
    old_work.mkdir()
    (old_work / "keep.txt").write_text("keep-former-root", encoding="utf-8")
    with pytest.raises(ContentError, match="identity changed"):
        new_store.purge_worktrees(slug, clear_identities=False)
    assert (old_work / "keep.txt").read_text(encoding="utf-8") == "keep-former-root"
    shutil.rmtree(old_work)
    new_store.clear_purge_identities(slug)
    store.run(repo, "worktree", "prune")

    # 4. Stale sentinel left by a finalized wiki cannot block another wiki from binding
    # a new checkout at the same path (per-wiki primary key).
    with sqlite3.connect(store.worktree_ledger) as db, db:
        db.execute(
            "INSERT INTO worktree_identities(root,name,wiki,work_device,work_inode,meta_token) "
            "VALUES(?,?,?,?,?,?)",
            (str(store.settings.workspace_dir.absolute()), "shared-name", "retired-wiki", -1, -1, ""),
        )
    _, w_other, _ = store.worktree(wiki, "shared-name")
    identities = store._worktree_identities(slug)
    assert (str(w_other.parent.absolute()), "shared-name") in identities
    assert identities[(str(w_other.parent.absolute()), "shared-name")][:2] == (
        w_other.lstat().st_dev,
        w_other.lstat().st_ino,
    )
    store.cleanup(repo, w_other)
    store.clear_purge_identities("retired-wiki")

    # 5. Attempting `git worktree add` at a path whose original checkout was renamed away fails
    # closed with ContentError and preserves the existing worktree_identities row, so purge
    # still refuses a copied-.git replacement.
    _, w_failed_add, _ = store.worktree(wiki, "failed-add-keep")
    orig_moved = tmp_path / "failed-add-orig"
    w_failed_add.rename(orig_moved)
    with pytest.raises(ContentError, match="Unreconciled worktree obligation"):
        store.run(repo, "worktree", "add", "--detach", str(w_failed_add), "HEAD")
    w_failed_add.mkdir()
    (w_failed_add / ".git").write_bytes((orig_moved / ".git").read_bytes())
    (w_failed_add / "keep.txt").write_text("unrelated-failed-add", encoding="utf-8")
    with pytest.raises(ContentError, match="identity changed"):
        store.purge_worktrees(slug)
    assert (w_failed_add / "keep.txt").read_text(encoding="utf-8") == "unrelated-failed-add"
    shutil.rmtree(w_failed_add)
    orig_moved.rename(w_failed_add)
    store.cleanup(repo, w_failed_add)

    # 6. managed_workspace() FileExistsError race cleans up its tentative worktrees row so
    # purge never deletes a pre-existing directory at that preview-/merge- path.
    race_name = "preview-" + "d" * 32
    raced_managed = store.settings.workspace_dir / race_name
    real_mkdir = os.mkdir

    def race_managed_mkdir(path, mode=0o777, *, dir_fd=None):
        if path == race_name and dir_fd is not None:
            real_mkdir(path, mode, dir_fd=dir_fd)
            (raced_managed / "keep.txt").write_text("unrelated-managed-race", encoding="utf-8")
        return real_mkdir(path, mode, dir_fd=dir_fd)

    monkeypatch.setattr("wiki_hub.gitstore.uuid4", lambda: type("U", (), {"hex": "d" * 32})())
    monkeypatch.setattr("wiki_hub.gitstore.os.mkdir", race_managed_mkdir)
    with pytest.raises(FileExistsError):
        with store.managed_workspace(slug, "preview"):
            raise AssertionError("expected FileExistsError")
    monkeypatch.undo()
    store.purge_worktrees(slug)
    assert (raced_managed / "keep.txt").read_text(encoding="utf-8") == "unrelated-managed-race"
    shutil.rmtree(raced_managed)

    # 7. Interrupted SQLite migration of worktree_identities rolls back cleanly so restart succeeds.
    with sqlite3.connect(store.worktree_ledger) as db, db:
        db.execute("DROP TABLE worktree_identities")
        db.execute(
            "CREATE TABLE worktree_identities "
            "(root TEXT, name TEXT, wiki TEXT, work_device INTEGER, work_inode INTEGER, PRIMARY KEY(root,name))"
        )
        db.execute(
            "INSERT INTO worktree_identities VALUES (?, ?, ?, ?, ?)",
            (str(store.settings.workspace_dir.absolute()), "migrated-job", slug, -1, -1),
        )
    orig_db = GitStore._worktree_db

    def fail_migration_insert(self):
        conn = orig_db(self)
        conn.set_authorizer(
            lambda op, name, *_: sqlite3.SQLITE_DENY
            if op == sqlite3.SQLITE_INSERT and name == "worktree_identities_v2"
            else sqlite3.SQLITE_OK
        )
        return conn

    monkeypatch.setattr(GitStore, "_worktree_db", fail_migration_insert)
    with pytest.raises(sqlite3.DatabaseError):
        GitStore(store.settings, store.forgejo)
    monkeypatch.undo()
    restarted = GitStore(store.settings, store.forgejo)
    assert (str(store.settings.workspace_dir.absolute()), "migrated-job") in restarted._worktree_identities(slug)
    restarted.clear_purge_identities(slug)

    # 8. Replacement directory swapped in right after managed_workspace() os.mkdir succeeds is refused.
    swap_name = "preview-" + "f" * 32
    swap_work = store.settings.workspace_dir / swap_name
    orig_dir = tmp_path / "managed-orig-after-mkdir"
    unrelated_dir = tmp_path / "managed-unrelated-after-mkdir"
    unrelated_dir.mkdir()
    (unrelated_dir / "keep.txt").write_text("unrelated-after-mkdir", encoding="utf-8")

    def swap_after_mkdir(path, mode=0o777, *, dir_fd=None):
        real_mkdir(path, mode, dir_fd=dir_fd)
        if path == swap_name and dir_fd is not None:
            swap_work.rename(orig_dir)
            unrelated_dir.rename(swap_work)

    monkeypatch.setattr("wiki_hub.gitstore.uuid4", lambda: type("U", (), {"hex": "f" * 32})())
    monkeypatch.setattr("wiki_hub.gitstore.os.mkdir", swap_after_mkdir)
    with pytest.raises(ContentError, match="identity changed"):
        with store.managed_workspace(slug, "preview"):
            raise AssertionError("should not yield swapped directory")
    monkeypatch.undo()
    assert (swap_work / "keep.txt").read_text(encoding="utf-8") == "unrelated-after-mkdir"
    shutil.rmtree(swap_work)
    shutil.rmtree(orig_dir)

    # 9. External git worktree remove + same-inode replacement with distinct fs_gen (or NULL
    # migrated work_gen on a generation-capable filesystem) is refused with or without .git.
    for case, copy_ptr, stored_gen in (
        ("gen-reuse-plain", False, 123456789),
        ("gen-reuse-ptr", True, 123456789),
    ):
        _, w_gen, _ = store.worktree(wiki, case)
        saved_ptr = (w_gen / ".git").read_bytes()
        store.run(repo, "worktree", "remove", "--force", str(w_gen))
        w_gen.mkdir()
        (w_gen / "keep.txt").write_text("keep-gen", encoding="utf-8")
        if copy_ptr:
            (w_gen / ".git").write_bytes(saved_ptr)
        st = w_gen.lstat()
        with sqlite3.connect(store.worktree_ledger) as db, db:
            db.execute(
                "UPDATE worktree_identities SET work_device=?, work_inode=?, work_gen=? WHERE name=?",
                (st.st_dev, st.st_ino, stored_gen, case),
            )
        with pytest.raises((ContentError, FileNotFoundError)):
            store.purge_worktrees(slug)
        assert (w_gen / "keep.txt").read_text(encoding="utf-8") == "keep-gen"
        shutil.rmtree(w_gen)
        store.purge_worktrees(slug)

    # 10. _open_writable_dir restores full mode bits (including sticky/setgid 01000/02000)
    # when generation verification fails after O_PATH repair.
    assert not lifecycle._identity_matches((1, 2, 999), (1, 2, None))
    assert lifecycle._identity_matches((1, 2, None), (1, 2, None))
    for special_mode in (0o000, 0o1000, 0o2000):
        mode0 = tmp_path / f"mode-{special_mode:o}-gen-mismatch"
        mode0.mkdir(mode=0o700)
        st0 = mode0.lstat()
        mode0.chmod(special_mode)
        pfd = lifecycle._directory(mode0.parent)
        try:
            with pytest.raises(ContentError, match="identity changed"):
                lifecycle._open_writable_dir(pfd, mode0.name, require_id=(st0.st_dev, st0.st_ino, 987654321))
            assert (mode0.lstat().st_mode & 0o7777) == special_mode
        finally:
            os.close(pfd)
            mode0.chmod(0o700)

    # 11. safe_remove_verified rejects non-directory targets even when (dev, ino) matches,
    # and re-verifies identity after on_empty() before rmdir.
    reg = tmp_path / "regular-not-dir"
    reg.write_text("keep-file", encoding="utf-8")
    rst = reg.lstat()
    with pytest.raises(ContentError, match="identity changed"):
        lifecycle.safe_remove_verified(reg.parent, reg.name, (rst.st_dev, rst.st_ino))
    assert reg.read_text(encoding="utf-8") == "keep-file"

    cb_dir = tmp_path / "callback-swap"
    cb_dir.mkdir()
    cb_st = cb_dir.lstat()
    cb_moved = tmp_path / "callback-swap-orig"

    def swap_in_callback():
        cb_dir.rename(cb_moved)
        cb_dir.mkdir()

    with pytest.raises(ContentError, match="identity changed"):
        lifecycle.safe_remove_verified(
            cb_dir.parent, cb_dir.name, (cb_st.st_dev, cb_st.st_ino), on_empty=swap_in_callback
        )
    assert cb_dir.is_dir() and cb_moved.is_dir()

    # 12. cleanup() persists legacy unbound checkout identity before invoking Git so a
    # launch failure still prevents purge from deleting a copied-.git replacement.
    _, w_legacy_clean, _ = store.worktree(wiki, "legacy-cleanup-bind")
    with sqlite3.connect(store.worktree_ledger) as db, db:
        db.execute("DELETE FROM worktree_identities WHERE name=?", (w_legacy_clean.name,))
    monkeypatch.setattr(store, "run", fail_remove_launch)
    with pytest.raises(GitError, match="remove launch failure"):
        store.cleanup(repo, w_legacy_clean)
    monkeypatch.undo()
    moved_lc = tmp_path / "legacy-cleanup-orig"
    w_legacy_clean.rename(moved_lc)
    w_legacy_clean.mkdir()
    (w_legacy_clean / ".git").write_bytes((moved_lc / ".git").read_bytes())
    (w_legacy_clean / "keep.txt").write_text("keep-legacy-cleanup", encoding="utf-8")
    with pytest.raises(ContentError, match="identity changed"):
        store.purge_worktrees(slug)
    assert (w_legacy_clean / "keep.txt").read_text(encoding="utf-8") == "keep-legacy-cleanup"
    shutil.rmtree(w_legacy_clean)
    moved_lc.rename(w_legacy_clean)
    store.cleanup(repo, w_legacy_clean)

    # 13. Touching or atomically replacing commondir after a move + replacement with copied .git
    # pointer still fails closed (token tracks only the admin directory inode + generation).
    _, w_mtime, _ = store.worktree(wiki, "mtime-touch")
    moved_mtime = store.settings.workspace_dir / "mtime-touch-moved"
    store.run(repo, "worktree", "move", str(w_mtime), str(moved_mtime))
    saved_mtime = tmp_path / "mtime-touch-saved"
    moved_mtime.rename(saved_mtime)
    moved_mtime.mkdir()
    (moved_mtime / ".git").write_bytes((saved_mtime / ".git").read_bytes())
    (moved_mtime / "keep.txt").write_text("keep-mtime", encoding="utf-8")
    commondir = repo / ".git/worktrees/mtime-touch/commondir"
    os.utime(commondir, (1700000000, 1700000000))
    tmp_commondir = commondir.with_name("commondir.tmp")
    tmp_commondir.write_bytes(commondir.read_bytes())
    tmp_commondir.replace(commondir)
    with pytest.raises(ContentError, match="identity changed"):
        store.purge_worktrees(slug)
    with pytest.raises(ContentError, match="identity changed"):
        store.cleanup(repo, moved_mtime)
    assert (moved_mtime / "keep.txt").read_text(encoding="utf-8") == "keep-mtime"
    shutil.rmtree(moved_mtime)
    saved_mtime.rename(moved_mtime)
    store.purge_worktrees(slug)

    # 14. Swapping a mode-000 directory right after O_PATH chmod still rolls back ONLY the
    # original pinned directory and never chmods the replacement.
    race_orig = tmp_path / "mode-rollback-target"
    race_orig.mkdir(mode=0o700)
    st_orig = race_orig.lstat()
    race_orig.chmod(0o3000)
    race_moved = tmp_path / "mode-rollback-orig-moved"
    real_chmod = os.chmod

    def swap_after_opath_chmod(path, mode, **kwargs):
        real_chmod(path, mode, **kwargs)
        if str(path).startswith("/proc/self/fd/") and not race_moved.exists():
            race_orig.rename(race_moved)
            race_orig.mkdir(mode=0o755)
            real_chmod(race_orig, 0o755)

    monkeypatch.setattr(lifecycle.os, "chmod", swap_after_opath_chmod)
    pfd2 = lifecycle._directory(race_orig.parent)
    try:
        with pytest.raises(ContentError, match="identity changed"):
            lifecycle._open_writable_dir(pfd2, race_orig.name, require_id=(st_orig.st_dev, st_orig.st_ino, 987654321))
    finally:
        monkeypatch.undo()
        os.close(pfd2)
    assert (race_orig.lstat().st_mode & 0o7777) == 0o755
    assert (race_moved.lstat().st_mode & 0o7777) == 0o3000
    race_moved.chmod(0o700)

    # 15. After normal cleanup() completes, a non-Git replacement directory at EITHER the
    # completed job's former path OR its unused sibling prefix (drive-<job-id>) is refused
    # by purge even when the catalog job ID is supplied, while a legitimate rollback-recreated
    # bidirectional Git checkout at that path is still accepted.
    _, w_done_job, _ = store.worktree(wiki, "completed-job-path")
    store.cleanup(repo, w_done_job)
    assert not w_done_job.exists()
    for candidate in (w_done_job, store.settings.workspace_dir / "drive-completed-job-path"):
        candidate.mkdir()
        (candidate / "keep.txt").write_text("unrelated-at-cleaned-job", encoding="utf-8")
        with pytest.raises(ContentError, match="identity changed"):
            store.purge_worktrees(slug, ["completed-job-path"])
        assert (candidate / "keep.txt").read_text(encoding="utf-8") == "unrelated-at-cleaned-job"
        shutil.rmtree(candidate)
    # Also verify an unrelated dir at drive-<job-id> is refused while <job-id> is still live.
    _, w_live_job, _ = store.worktree(wiki, "live-job-path")
    sib_live = store.settings.workspace_dir / "drive-live-job-path"
    sib_live.mkdir()
    (sib_live / "keep.txt").write_text("unrelated-at-live-sibling", encoding="utf-8")
    with pytest.raises(ContentError, match="identity proof"):
        store.purge_worktrees(slug, ["live-job-path"])
    assert (sib_live / "keep.txt").read_text(encoding="utf-8") == "unrelated-at-live-sibling"
    shutil.rmtree(sib_live)
    store.cleanup(repo, w_live_job)
    # Now simulate a rolled-back older binary recreating a legitimate Git checkout at that path.
    subprocess.run(
        ["git", "worktree", "add", "--detach", str(w_done_job), "HEAD"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    with sqlite3.connect(store.worktree_ledger) as db, db:
        parent_st = w_done_job.parent.stat()
        db.execute(
            "INSERT OR IGNORE INTO worktrees VALUES(?,?,?,?,?)",
            (str(w_done_job.parent), w_done_job.name, slug, parent_st.st_dev, parent_st.st_ino),
        )
    store.purge_worktrees(slug, ["completed-job-path"])
    assert not w_done_job.exists() and ledger(store) == []

    # 16. Relocated identity-bound checkout that subsequently hits a PATH_MAX failure (both
    # when .git survives and when Git removes BOTH admin dir AND .git pointer!) is discovered
    # via its bound (dev, ino, fs_gen) and removed cleanly by purge.
    outside = tmp_path / "outside-reloc-deep"
    outside.mkdir()
    (outside / "keep.txt").write_text("intact", encoding="utf-8")
    _ws_fd = os.open(store.settings.workspace_dir, os.O_RDONLY | os.O_DIRECTORY)
    try:
        has_fs_gen = lifecycle._dir_generation(_ws_fd) is not None
    finally:
        os.close(_ws_fd)
    for case, remove_gitfile in (("reloc-deep-ptr", False), ("reloc-deep-noptr", True)):
        _, w_reloc_deep, _ = store.worktree(wiki, case)
        moved_deep = store.settings.workspace_dir / (case + "-moved")
        store.run(repo, "worktree", "move", str(w_reloc_deep), str(moved_deep))
        _create_over_path_max_tree(moved_deep, outside)
        shutil.rmtree(repo / ".git/worktrees" / case)
        if remove_gitfile:
            (moved_deep / ".git").unlink()
        assert moved_deep.is_dir()
        if not has_fs_gen:
            with pytest.raises(ContentError, match="without inode generation"):
                store.purge_worktrees(slug)
            lifecycle.safe_remove(moved_deep.parent, moved_deep.name)
            store.purge_worktrees(slug)
        else:
            store.purge_worktrees(slug)
        assert not moved_deep.exists() and ledger(store) == []
    assert (outside / "keep.txt").read_text(encoding="utf-8") == "intact"

    # 17. After switching workspace roots, unrelated catalog directories in the new root
    # are refused both when the real checkout is still live in the old root AND after
    # normal cleanup in the old root.
    _, w_old_live, _ = store.worktree(wiki, "root-change-live")
    _, w_old_cleaned, _ = store.worktree(wiki, "root-change-cleaned")
    store.cleanup(repo, w_old_cleaned)
    new_root = tmp_path / "switched-work"
    new_root.mkdir()
    switched = GitStore(type(store.settings)(**{**vars(store.settings), "workspace_dir": new_root}), store.forgejo)
    for unrelated_name, jid in (
        ("drive-root-change-live", "root-change-live"),
        ("root-change-cleaned", "root-change-cleaned"),
        ("drive-root-change-cleaned", "root-change-cleaned"),
    ):
        target = new_root / unrelated_name
        target.mkdir()
        (target / "keep.txt").write_text("keep-switched-root", encoding="utf-8")
        with pytest.raises(ContentError, match="identity"):
            switched.purge_worktrees(slug, [jid])
        assert (target / "keep.txt").read_text(encoding="utf-8") == "keep-switched-root"
        shutil.rmtree(target)
    store.cleanup(repo, w_old_live)

    # 18. Recreating a checkout at its original path while a moved/stranded obligation still
    # exists for that path fails closed rather than overwriting the stranded copy's identity.
    _, w_stranded_dup, _ = store.worktree(wiki, "dup-stranded")
    moved_dup = store.settings.workspace_dir / "dup-stranded-moved"
    store.run(repo, "worktree", "move", str(w_stranded_dup), str(moved_dup))
    shutil.rmtree(repo / ".git/worktrees/dup-stranded")
    (moved_dup / ".git").unlink()
    with pytest.raises(ContentError, match="Unreconciled worktree obligation"):
        store.run(repo, "worktree", "add", "--detach", str(w_stranded_dup), "HEAD")
    if not has_fs_gen:
        with pytest.raises(ContentError, match="without inode generation"):
            store.purge_worktrees(slug)
        shutil.rmtree(moved_dup)
        store.purge_worktrees(slug)
    else:
        store.purge_worktrees(slug)
    assert not moved_dup.exists() and ledger(store) == []

    # 19. Stranded bound checkout moved into a workspace root recorded only for another wiki
    # (with both Git links removed) is still discovered and purged cleanly on generation-capable FS.
    other_root = tmp_path / "other-wiki-root"
    other_root.mkdir()
    other_store = GitStore(type(store.settings)(**{**vars(store.settings), "workspace_dir": other_root}), store.forgejo)
    other_repo = other_store.repo("neighbor")
    shutil.copytree(repo, other_repo)
    if (other_repo / ".git/worktrees").exists():
        shutil.rmtree(other_repo / ".git/worktrees")
    other_work = other_root / "neighbor-job"
    other_store.run(other_repo, "worktree", "add", "--detach", str(other_work), "HEAD")
    _, w_cross_root, _ = store.worktree(wiki, "cross-root-stranded")
    moved_cross = other_root / "cross-root-moved"
    w_cross_root.rename(moved_cross)
    shutil.rmtree(repo / ".git/worktrees/cross-root-stranded")
    (moved_cross / ".git").unlink()
    if not has_fs_gen:
        with pytest.raises(ContentError, match="without inode generation"):
            store.purge_worktrees(slug)
        shutil.rmtree(moved_cross)
        store.purge_worktrees(slug)
    else:
        store.purge_worktrees(slug)
    assert not moved_cross.exists() and other_work.is_dir()

    # 20. Unreadable mode-000 stranded bound checkout moved into another wiki's root is still
    # discovered via O_PATH generation check and purged cleanly on generation-capable FS.
    _, w_mode0_cross, _ = store.worktree(wiki, "cross-root-mode0")
    moved_mode0 = other_root / "cross-root-mode0-moved"
    w_mode0_cross.rename(moved_mode0)
    shutil.rmtree(repo / ".git/worktrees/cross-root-mode0")
    (moved_mode0 / ".git").unlink()
    moved_mode0.chmod(0o000)
    if not has_fs_gen:
        with pytest.raises(ContentError, match="without inode generation"):
            store.purge_worktrees(slug)
        moved_mode0.chmod(0o700)
        shutil.rmtree(moved_mode0)
        store.purge_worktrees(slug)
    else:
        store.purge_worktrees(slug)
    assert not moved_mode0.exists() and other_work.is_dir()
    store.run(repo, "worktree", "prune")
    other_store.cleanup(other_repo, other_work)

    # 21. Rollback-era path reuse (v6.2.4 recreating a valid checkout at the original path of a
    # moved stranded checkout, then cleaning it with EITHER new cleanup() OR legacy v6.2.4)
    # preserves the displaced identity so purge still discovers and removes the stranded copy.
    for clean_with_new in (True, False):
        case = "rb-reuse-new" if clean_with_new else "rb-reuse-old"
        _, w_rb, _ = store.worktree(wiki, case)
        moved_rb = store.settings.workspace_dir / (case + "-stranded")
        w_rb.rename(moved_rb)
        shutil.rmtree(repo / ".git/worktrees" / case)
        (moved_rb / ".git").unlink()
        # Simulate v6.2.4 recreating a valid Git checkout at w_rb.
        subprocess.run(
            ["git", "worktree", "add", "--detach", str(w_rb), "HEAD"],
            cwd=repo,
            check=True,
            capture_output=True,
        )
        with sqlite3.connect(store.worktree_ledger) as db, db:
            pst = w_rb.parent.stat()
            db.execute(
                "INSERT OR IGNORE INTO worktrees VALUES(?,?,?,?,?)",
                (str(w_rb.parent), w_rb.name, slug, pst.st_dev, pst.st_ino),
            )
        if clean_with_new:
            store.cleanup(repo, w_rb)
        else:
            store.run(repo, "worktree", "remove", "--force", str(w_rb))
            with sqlite3.connect(store.worktree_ledger) as db, db:
                db.execute("DELETE FROM worktrees WHERE root=? AND name=?", (str(w_rb.parent), w_rb.name))
        assert not w_rb.exists() and moved_rb.is_dir()
        if not has_fs_gen:
            with pytest.raises(ContentError, match="without inode generation"):
                store.purge_worktrees(slug)
            shutil.rmtree(moved_rb)
            store.purge_worktrees(slug)
        else:
            store.purge_worktrees(slug)
        assert not moved_rb.exists() and ledger(store) == []

    # 22. Mode-000 registered bound checkouts clean up and purge cleanly, while a Git-locked
    # mode-000 checkout is refused by cleanup() without modifying its permissions.
    _, w_m0_clean, _ = store.worktree(wiki, "mode0-cleanup")
    w_m0_clean.chmod(0o000)
    store.cleanup(repo, w_m0_clean, require_app_created=True)
    assert not w_m0_clean.exists()

    _, w_m0_locked, _ = store.worktree(wiki, "mode0-locked")
    store.run(repo, "worktree", "lock", str(w_m0_locked))
    w_m0_locked.chmod(0o000)
    with pytest.raises(GitError, match="locked"):
        store.cleanup(repo, w_m0_locked)
    assert stat.S_IMODE(w_m0_locked.lstat().st_mode) == 0o000
    store.purge_worktrees(slug)
    assert not w_m0_locked.exists() and not (repo / ".git/worktrees/mode0-locked").exists() and ledger(store) == []

    # 23. Rollback-era v6.2.4 cleanup deleting the worktrees row while a PATH_MAX-stranded
    # bound checkout is later restored to its original path (including rollback-* names):
    # match_live_identity still discovers it at its original path and purges the >4096-byte tree.
    for case in ("retained-orig-path", "rollback-orig-path"):
        _, w_orig, _ = store.worktree(wiki, case)
        moved_orig = store.settings.workspace_dir / (case + "-moved")
        store.run(repo, "worktree", "move", str(w_orig), str(moved_orig))
        cur_fd = os.open(moved_orig, os.O_RDONLY | os.O_DIRECTORY)
        try:
            for idx in range(20):
                part = f"{idx:02d}_" + "x" * 225
                os.mkdir(part, dir_fd=cur_fd)
                nxt_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY, dir_fd=cur_fd)
                os.close(cur_fd)
                cur_fd = nxt_fd
            file_fd = os.open("private.txt", os.O_CREAT | os.O_WRONLY, 0o600, dir_fd=cur_fd)
            os.write(file_fd, b"synthetic retained private bytes")
            os.close(file_fd)
        finally:
            os.close(cur_fd)
        with pytest.raises(GitError):
            store.run(repo, "worktree", "remove", "--force", str(moved_orig))
        (moved_orig / ".git").unlink(missing_ok=True)
        # Simulate v6.2.4 recreating and cleaning w_orig, removing the worktrees row.
        subprocess.run(
            ["git", "worktree", "add", "--detach", str(w_orig), "HEAD"],
            cwd=repo,
            check=True,
            capture_output=True,
        )
        store.run(repo, "worktree", "remove", "--force", str(w_orig))
        with sqlite3.connect(store.worktree_ledger) as db, db:
            db.execute("DELETE FROM worktrees WHERE root=? AND name=?", (str(w_orig.parent), w_orig.name))
        moved_orig.rename(w_orig)
        if not has_fs_gen:
            with pytest.raises(ContentError, match="without inode generation"):
                store.purge_worktrees(slug)
            lifecycle.safe_remove(w_orig.parent, w_orig.name)
            store.purge_worktrees(slug)
        else:
            store.purge_worktrees(slug)
        assert not w_orig.exists() and ledger(store) == []

    # 24. Upgrading from v6.2.4 (sealed app_worktrees row, no worktree_identities row):
    # moving the checkout aside and placing a replacement with a copied .git pointer must
    # be refused by BOTH purge_worktrees() and default cleanup(require_app_created=False).
    _, w_v624, _ = store.worktree(wiki, "v624-sealed")
    with sqlite3.connect(store.worktree_ledger) as db, db:
        db.execute("DELETE FROM worktree_identities WHERE name='v624-sealed'")
    moved_v624 = tmp_path / "v624-sealed-aside"
    w_v624.rename(moved_v624)
    w_v624.mkdir()
    (w_v624 / ".git").write_bytes((moved_v624 / ".git").read_bytes())
    (w_v624 / "unrelated.txt").write_text("keep-v624-replacement", encoding="utf-8")
    with pytest.raises(ContentError, match="identity changed"):
        store.purge_worktrees(slug)
    with pytest.raises(ContentError, match="identity changed"):
        store.cleanup(repo, w_v624)
    assert (w_v624 / "unrelated.txt").read_text(encoding="utf-8") == "keep-v624-replacement"
    shutil.rmtree(w_v624)
    moved_v624.rename(w_v624)
    store.cleanup(repo, w_v624)
    assert not w_v624.exists()

    # 25. Bound checkout moved into another wiki's workspace root, PATH_MAX-stranded with .git
    # intact, while v6.2.4 recreates a checkout reusing the same Git admin directory name:
    # extra-root scan still discovers and purges the stranded checkout (gitdir points elsewhere).
    other_root2 = tmp_path / "other-wiki-root-reused-admin"
    other_root2.mkdir()
    other_store2 = GitStore(
        type(store.settings)(**{**vars(store.settings), "workspace_dir": other_root2}), store.forgejo
    )
    other_repo2 = other_store2.repo("neighbor2")
    shutil.copytree(repo, other_repo2)
    if (other_repo2 / ".git/worktrees").exists():
        shutil.rmtree(other_repo2 / ".git/worktrees")
    other_work2 = other_root2 / "neighbor2-job"
    other_store2.run(other_repo2, "worktree", "add", "--detach", str(other_work2), "HEAD")
    _, w_reused, _ = store.worktree(wiki, "reused-admin")
    moved_reused = other_root2 / "reused-admin-stranded"
    w_reused.rename(moved_reused)
    shutil.rmtree(repo / ".git/worktrees/reused-admin")
    # Simulate v6.2.4 recreating a checkout at w_reused reusing admin dir name "reused-admin".
    subprocess.run(
        ["git", "worktree", "add", "--detach", str(w_reused), "HEAD"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    assert (repo / ".git/worktrees/reused-admin").is_dir()
    assert (moved_reused / ".git").is_file()
    if not has_fs_gen:
        with pytest.raises(ContentError, match="without inode generation"):
            store.purge_worktrees(slug)
        shutil.rmtree(moved_reused)
    store.purge_worktrees(slug)
    assert not moved_reused.exists() and not w_reused.exists() and other_work2.is_dir()
    store.run(repo, "worktree", "prune")
    other_store2.cleanup(other_repo2, other_work2)

    # 26. Replacing the workspace root after rollback (when v6.2.4 removed the worktrees row
    # leaving only worktree_identities) fails closed instead of recording WORKTREES_PURGED
    # while the retained checkout sits in the displaced root.
    _, w_root_swap, _ = store.worktree(wiki, "root-swap-rb")
    with sqlite3.connect(store.worktree_ledger) as db, db:
        db.execute("DELETE FROM worktrees WHERE name='root-swap-rb'")
        db.execute("DELETE FROM app_worktrees WHERE name='root-swap-rb'")
    orig_ws = store.settings.workspace_dir
    displaced_ws = tmp_path / "displaced-ws-root"
    orig_ws.rename(displaced_ws)
    restarted_ws = GitStore(store.settings, store.forgejo)
    assert orig_ws.is_dir()
    with pytest.raises(ContentError, match="workspace root is missing or changed"):
        restarted_ws.purge_worktrees(slug, clear_identities=False)
    assert not restarted_ws._purge_phase_done(slug)
    assert (displaced_ws / "root-swap-rb").is_dir()
    orig_ws.rmdir()
    displaced_ws.rename(orig_ws)
    restarted_ws.purge_worktrees(slug)
    assert not (orig_ws / "root-swap-rb").exists() and ledger(restarted_ws) == []

    # 27. Upgrading from v6.2.4/v6.2.5 after `git worktree move`: the sealed app_worktrees row
    # under the original name still protects the moved path against an unrelated replacement
    # carrying a copied .git pointer in BOTH purge_worktrees() and cleanup().
    _, w_v624_mv, _ = store.worktree(wiki, "v624-moved-seal")
    with sqlite3.connect(store.worktree_ledger) as db, db:
        db.execute("DELETE FROM worktree_identities WHERE name='v624-moved-seal'")
    moved_v624_target = store.settings.workspace_dir / "v624-moved-seal-reloc"
    store.run(repo, "worktree", "move", str(w_v624_mv), str(moved_v624_target))
    aside_v624 = tmp_path / "v624-moved-aside"
    moved_v624_target.rename(aside_v624)
    moved_v624_target.mkdir()
    (moved_v624_target / ".git").write_bytes((aside_v624 / ".git").read_bytes())
    (moved_v624_target / "keep.txt").write_text("keep-moved-v624", encoding="utf-8")
    with pytest.raises(ContentError, match="identity changed"):
        store.purge_worktrees(slug)
    with pytest.raises(ContentError, match="identity changed"):
        store.cleanup(repo, moved_v624_target)
    assert (moved_v624_target / "keep.txt").read_text(encoding="utf-8") == "keep-moved-v624"
    shutil.rmtree(moved_v624_target)
    aside_v624.rename(moved_v624_target)
    store.purge_worktrees(slug)
    assert not moved_v624_target.exists() and ledger(store) == []

    # 28. Pre-upgrade v6.2.4/v6.2.5 sealed checkout moved across roots keeping the SAME basename,
    # AND suffixed Git admin name on a digit-ending checkout (`job123` -> admin `job1231`):
    # both must refuse an unrelated replacement carrying a copied .git pointer.
    alt_root_v625 = tmp_path / "alt-root-v625"
    alt_root_v625.mkdir()
    _, w_same_base, _ = store.worktree(wiki, "samebase01")
    with sqlite3.connect(store.worktree_ledger) as db, db:
        db.execute("DELETE FROM worktree_identities WHERE name='samebase01'")
    alt_store_v625 = GitStore(
        type(store.settings)(**{**vars(store.settings), "workspace_dir": alt_root_v625}), store.forgejo
    )
    moved_same_base = alt_root_v625 / "samebase01"
    alt_store_v625.run(repo, "worktree", "move", str(w_same_base), str(moved_same_base))
    aside_same = tmp_path / "samebase01-aside"
    moved_same_base.rename(aside_same)
    moved_same_base.mkdir()
    (moved_same_base / ".git").write_bytes((aside_same / ".git").read_bytes())
    (moved_same_base / "keep.txt").write_text("keep-samebase", encoding="utf-8")
    with pytest.raises(ContentError, match="identity changed"):
        alt_store_v625.purge_worktrees(slug)
    with pytest.raises(ContentError, match="identity changed"):
        alt_store_v625.cleanup(repo, moved_same_base)
    assert (moved_same_base / "keep.txt").read_text(encoding="utf-8") == "keep-samebase"
    shutil.rmtree(moved_same_base)
    aside_same.rename(moved_same_base)
    alt_store_v625.purge_worktrees(slug)
    assert not moved_same_base.exists()
    store.run(repo, "worktree", "prune")

    # Digit-ending checkout name getting suffixed Git admin entry (`job123` -> `job1231`).
    w_d1 = store.settings.workspace_dir / "job123"
    subprocess.run(
        ["git", "worktree", "add", "--detach", str(w_d1), "HEAD"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    w_d1_mv = store.settings.workspace_dir / "job123-other"
    store.run(repo, "worktree", "move", str(w_d1), str(w_d1_mv))
    _, w_d2, _ = store.worktree(wiki, "job123")
    assert (repo / ".git/worktrees/job1231").is_dir()
    subprocess.run(
        ["git", "worktree", "remove", "--force", str(w_d1_mv)],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    with sqlite3.connect(store.worktree_ledger) as db, db:
        db.execute("DELETE FROM worktree_identities WHERE name='job123'")
    w_d2_reloc = store.settings.workspace_dir / "job123-reloc"
    store.run(repo, "worktree", "move", str(w_d2), str(w_d2_reloc))
    aside_d2 = tmp_path / "job123-aside"
    w_d2_reloc.rename(aside_d2)
    w_d2_reloc.mkdir()
    (w_d2_reloc / ".git").write_bytes((aside_d2 / ".git").read_bytes())
    (w_d2_reloc / "keep.txt").write_text("keep-job1231", encoding="utf-8")
    with pytest.raises(ContentError, match="identity changed"):
        store.purge_worktrees(slug)
    with pytest.raises(ContentError, match="identity changed"):
        store.cleanup(repo, w_d2_reloc)
    assert (w_d2_reloc / "keep.txt").read_text(encoding="utf-8") == "keep-job1231"
    shutil.rmtree(w_d2_reloc)
    aside_d2.rename(w_d2_reloc)
    store.purge_worktrees(slug)
    assert not w_d2_reloc.exists() and ledger(store) == []

    # 29. Mode-0400 (listable but unsearchable) stranded bound checkout with .git intact in
    # another wiki's workspace root is still discovered, repaired, and purged cleanly.
    other_root3 = tmp_path / "other-wiki-root-mode0400"
    other_root3.mkdir()
    other_store3 = GitStore(
        type(store.settings)(**{**vars(store.settings), "workspace_dir": other_root3}), store.forgejo
    )
    other_repo3 = other_store3.repo("neighbor3")
    shutil.copytree(repo, other_repo3)
    if (other_repo3 / ".git/worktrees").exists():
        shutil.rmtree(other_repo3 / ".git/worktrees")
    other_work3 = other_root3 / "neighbor3-job"
    other_store3.run(other_repo3, "worktree", "add", "--detach", str(other_work3), "HEAD")
    _, w_m400, _ = store.worktree(wiki, "mode0400-stranded")
    moved_m400 = other_root3 / "mode0400-moved"
    w_m400.rename(moved_m400)
    shutil.rmtree(repo / ".git/worktrees/mode0400-stranded")
    moved_m400.chmod(0o400)
    if not has_fs_gen:
        with pytest.raises(ContentError, match="without inode generation"):
            store.purge_worktrees(slug)
        moved_m400.chmod(0o700)
        shutil.rmtree(moved_m400)
        store.purge_worktrees(slug)
    else:
        store.purge_worktrees(slug)
    assert not moved_m400.exists() and other_work3.is_dir()
    store.run(repo, "worktree", "prune")
    other_store3.cleanup(other_repo3, other_work3)
    assert ledger(store) == []

    # 30. Calling inventory_worktrees(slug, [job_id]) before purge_worktrees(slug, [job_id])
    # binds the valid catalog-only job directory so purge still succeeds cleanly.
    cat_dir = store.settings.workspace_dir / "catalog-pre-inv"
    cat_dir.mkdir()
    (cat_dir / "partial.txt").write_text("catalog-only", encoding="utf-8")
    inv_rows = store.inventory_worktrees(slug, ["catalog-pre-inv"])
    assert any(r["name"] == "catalog-pre-inv" for r in inv_rows)
    store.purge_worktrees(slug, ["catalog-pre-inv"])
    assert not cat_dir.exists() and ledger(store) == []

    # 31. Pre-upgrade v6.2.4/v6.2.5 sealed checkout moved away and back via `git worktree move`
    # (rewriting `.git` and changing its ctime while keeping the exact directory inode) purges cleanly.
    _, w_rt, _ = store.worktree(wiki, "v624-roundtrip")
    with sqlite3.connect(store.worktree_ledger) as db, db:
        db.execute("DELETE FROM worktree_identities WHERE name='v624-roundtrip'")
    rt_tmp = store.settings.workspace_dir / "v624-roundtrip-away"
    store.run(repo, "worktree", "move", str(w_rt), str(rt_tmp))
    store.run(repo, "worktree", "move", str(rt_tmp), str(w_rt))
    store.purge_worktrees(slug)
    assert not w_rt.exists() and ledger(store) == []

    # 32. A CLEANED marker must NOT suppress a newer rollback-era app_worktrees seal:
    # if v6.2.4/v6.2.5 recreates & seals a checkout at a CLEANED path, moving it aside and
    # copying its .git pointer into a replacement is refused by BOTH purge and cleanup.
    _, w_cln_rb, _ = store.worktree(wiki, "cleaned-rb-seal")
    store.cleanup(repo, w_cln_rb)
    # Simulate v6.2.4/v6.2.5 recreating and sealing w_cln_rb alongside the CLEANED sentinel.
    subprocess.run(
        ["git", "worktree", "add", "--detach", str(w_cln_rb), "HEAD"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    st_cr = w_cln_rb.lstat()
    gf_cr = (w_cln_rb / ".git").lstat()
    pst_cr = w_cln_rb.parent.lstat()
    with sqlite3.connect(store.worktree_ledger) as db, db:
        db.execute(
            "INSERT OR IGNORE INTO worktrees VALUES(?,?,?,?,?)",
            (str(w_cln_rb.parent), w_cln_rb.name, slug, pst_cr.st_dev, pst_cr.st_ino),
        )
        db.execute(
            "INSERT OR IGNORE INTO app_worktrees VALUES(?,?,?,?,?,?,?,?,?)",
            (str(w_cln_rb.parent), w_cln_rb.name, slug, pst_cr.st_dev, pst_cr.st_ino,
             st_cr.st_dev, st_cr.st_ino, gf_cr.st_ino, gf_cr.st_ctime_ns),
        )
    aside_cr = tmp_path / "cleaned-rb-aside"
    w_cln_rb.rename(aside_cr)
    w_cln_rb.mkdir()
    (w_cln_rb / ".git").write_bytes((aside_cr / ".git").read_bytes())
    (w_cln_rb / "keep.txt").write_text("keep-cleaned-seal", encoding="utf-8")
    with pytest.raises(ContentError, match="identity changed"):
        store.purge_worktrees(slug)
    with pytest.raises(ContentError, match="identity changed"):
        store.cleanup(repo, w_cln_rb)
    assert (w_cln_rb / "keep.txt").read_text(encoding="utf-8") == "keep-cleaned-seal"
    shutil.rmtree(w_cln_rb)
    aside_cr.rename(w_cln_rb)
    store.purge_worktrees(slug)
    assert not w_cln_rb.exists() and ledger(store) == []

    # 33. On a filesystem without inode generation (work_gen=None, e.g. tmpfs), a recycled
    # inode matching a stale binding at a different name fails closed without deleting it.
    recycled_dir = store.settings.workspace_dir / "recycled-occupant"
    recycled_dir.mkdir()
    (recycled_dir / "keep.txt").write_text("do-not-delete-recycled", encoding="utf-8")
    rst = recycled_dir.lstat()
    pst_r = recycled_dir.parent.lstat()
    with sqlite3.connect(store.worktree_ledger) as db, db:
        db.execute(
            "INSERT INTO worktree_identities"
            "(root,name,wiki,work_device,work_inode,work_gen,meta_token,root_device,root_inode) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (str(recycled_dir.parent), "stale-tmpfs-job", slug, rst.st_dev, rst.st_ino, None, "",
             pst_r.st_dev, pst_r.st_ino),
        )
    with monkeypatch.context() as patch:
        patch.setattr(lifecycle, "_dir_generation", lambda _fd: None)
        with pytest.raises(ContentError, match="without inode generation"):
            store.purge_worktrees(slug)
    assert (recycled_dir / "keep.txt").read_text(encoding="utf-8") == "do-not-delete-recycled"
    shutil.rmtree(recycled_dir)
    store.purge_worktrees(slug)

    # 34. Relocating an active managed_workspace() directory fails cleanup without dropping
    # its worktrees row or identity binding, so a later purge discovers and removes it on
    # both ext4 and tmpfs (via its per-instance 256-bit secret marker).
    relocated_preview = store.settings.workspace_dir / "preview-relocated-copy"
    with pytest.raises(ContentError, match="moved or missing"):
        with store.managed_workspace(slug, "preview") as m_reloc:
            (m_reloc / "secret.txt").write_text("relocated-preview-bytes", encoding="utf-8")
            m_reloc.rename(relocated_preview)
    assert relocated_preview.is_dir() and len(ledger(store)) == 1
    store.purge_worktrees(slug)
    assert not relocated_preview.exists() and ledger(store) == []

    # 35. Healthy identity-bound `git worktree move` into another wiki's validated workspace
    # root purges cleanly without touching the neighboring wiki's worktrees.
    other_root4 = tmp_path / "other-wiki-root-healthy-move"
    other_root4.mkdir()
    other_store4 = GitStore(
        type(store.settings)(**{**vars(store.settings), "workspace_dir": other_root4}), store.forgejo
    )
    other_repo4 = other_store4.repo("neighbor4")
    shutil.copytree(repo, other_repo4)
    if (other_repo4 / ".git/worktrees").exists():
        shutil.rmtree(other_repo4 / ".git/worktrees")
    other_work4 = other_root4 / "neighbor4-job"
    other_store4.run(other_repo4, "worktree", "add", "--detach", str(other_work4), "HEAD")
    _, w_healthy_x, _ = store.worktree(wiki, "healthy-cross-move")
    moved_healthy_x = other_root4 / "healthy-cross-moved"
    store.run(repo, "worktree", "move", str(w_healthy_x), str(moved_healthy_x))
    store.purge_worktrees(slug)
    assert not moved_healthy_x.exists() and other_work4.is_dir()
    store.run(repo, "worktree", "prune")
    other_store4.cleanup(other_repo4, other_work4)
    store.run(repo, "worktree", "prune")
    assert ledger(store) == []

    # 36. Moving the second inventoried checkout while purge removes the first fails closed
    # without setting WORKTREES_PURGED or dropping its obligation; retry removes the moved copy.
    _, w_seq1, _ = store.worktree(wiki, "seq-first")
    _, w_seq2, _ = store.worktree(wiki, "seq-second")
    moved_seq2 = store.settings.workspace_dir / "seq-second-moved"
    orig_srv = lifecycle.safe_remove_verified

    def move_second_during_first(root_arg, rel_arg, exp_id, **kwargs):
        orig_srv(root_arg, rel_arg, exp_id, **kwargs)
        if rel_arg == "seq-first" and w_seq2.exists():
            store.run(repo, "worktree", "move", str(w_seq2), str(moved_seq2))

    with monkeypatch.context() as patch:
        patch.setattr(lifecycle, "safe_remove_verified", move_second_during_first)
        with pytest.raises(ContentError, match="moved or missing"):
            store.purge_worktrees(slug, clear_identities=False)
    assert not store._purge_phase_done(slug) and moved_seq2.is_dir()
    store.purge_worktrees(slug)
    assert not moved_seq2.exists() and ledger(store) == []

    # 37. Stale positive binding in worktree_identities must NOT suppress a newer rollback-era
    # app_worktrees seal when v6.2.4 cleaned and recreated the checkout with a new admin token.
    _, w_stale_pos, _ = store.worktree(wiki, "stale-pos-rb")
    # Simulate v6.2.4 cleanup + recreate (leaves old positive binding in worktree_identities,
    # creates new checkout with new admin token and new sealed app_worktrees row).
    store.run(repo, "worktree", "remove", "--force", str(w_stale_pos))
    subprocess.run(
        ["git", "worktree", "add", "--detach", str(w_stale_pos), "HEAD"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    st_sp = w_stale_pos.lstat()
    gf_sp = (w_stale_pos / ".git").lstat()
    pst_sp = w_stale_pos.parent.lstat()
    with sqlite3.connect(store.worktree_ledger) as db, db:
        db.execute("DELETE FROM app_worktrees WHERE name='stale-pos-rb'")
        db.execute(
            "INSERT INTO app_worktrees VALUES(?,?,?,?,?,?,?,?,?)",
            (str(w_stale_pos.parent), "stale-pos-rb", slug, pst_sp.st_dev, pst_sp.st_ino,
             st_sp.st_dev, st_sp.st_ino, gf_sp.st_ino, gf_sp.st_ctime_ns),
        )
    aside_sp = tmp_path / "stale-pos-aside"
    w_stale_pos.rename(aside_sp)
    w_stale_pos.mkdir()
    (w_stale_pos / ".git").write_bytes((aside_sp / ".git").read_bytes())
    (w_stale_pos / "keep.txt").write_text("keep-stale-pos", encoding="utf-8")
    with pytest.raises(ContentError, match="identity changed"):
        store.purge_worktrees(slug)
    with pytest.raises(ContentError, match="identity changed"):
        store.cleanup(repo, w_stale_pos)
    assert (w_stale_pos / "keep.txt").read_text(encoding="utf-8") == "keep-stale-pos"
    shutil.rmtree(w_stale_pos)
    aside_sp.rename(w_stale_pos)
    store.purge_worktrees(slug)
    assert not w_stale_pos.exists() and ledger(store) == []

    # 38. On tmpfs (work_gen=None), another wiki's relocated managed directory matching a
    # catalog-only job name of slug stays in other_owned and vetoes catalog adoption.
    foreign_reloc = store.settings.workspace_dir / "cat-foreign-collision"
    foreign_reloc.mkdir()
    (foreign_reloc / "neighbor.txt").write_text("neighbor-secret", encoding="utf-8")
    fst = foreign_reloc.lstat()
    fpst = foreign_reloc.parent.lstat()
    with sqlite3.connect(store.worktree_ledger) as db, db:
        db.execute(
            "INSERT INTO worktree_identities"
            "(root,name,wiki,work_device,work_inode,work_gen,meta_token,root_device,root_inode) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (str(foreign_reloc.parent), "preview-neighbor-orig", "other-wiki",
             fst.st_dev, fst.st_ino, None, "", fpst.st_dev, fpst.st_ino),
        )
    with monkeypatch.context() as patch:
        patch.setattr(lifecycle, "_dir_generation", lambda _fd: None)
        with pytest.raises(ContentError, match="belongs to another wiki"):
            store.purge_worktrees(slug, ["cat-foreign-collision"])
    assert (foreign_reloc / "neighbor.txt").read_text(encoding="utf-8") == "neighbor-secret"
    shutil.rmtree(foreign_reloc)
    with sqlite3.connect(store.worktree_ledger) as db, db:
        db.execute("DELETE FROM worktree_identities WHERE wiki='other-wiki'")

    # 39. On tmpfs (work_gen=None), a surviving Git checkout ledger row + positive binding
    # with non-empty meta_token refuses a .git-less same-path replacement even if inode matches.
    git_same_tmpfs = store.settings.workspace_dir / "same-path-tmpfs"
    git_same_tmpfs.mkdir()
    (git_same_tmpfs / "keep.txt").write_text("unrelated-tmpfs-same", encoding="utf-8")
    gst = git_same_tmpfs.lstat()
    gpst = git_same_tmpfs.parent.lstat()
    with sqlite3.connect(store.worktree_ledger) as db, db:
        db.execute(
            "INSERT INTO worktrees VALUES(?,?,?,?,?)",
            (str(git_same_tmpfs.parent), "same-path-tmpfs", slug, gpst.st_dev, gpst.st_ino),
        )
        db.execute(
            "INSERT INTO worktree_identities"
            "(root,name,wiki,work_device,work_inode,work_gen,meta_token,root_device,root_inode) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (str(git_same_tmpfs.parent), "same-path-tmpfs", slug,
             gst.st_dev, gst.st_ino, None, "1:2:None", gpst.st_dev, gpst.st_ino),
        )
    with monkeypatch.context() as patch:
        patch.setattr(lifecycle, "_dir_generation", lambda _fd: None)
        with pytest.raises(ContentError, match="without inode generation"):
            store.purge_worktrees(slug)
    assert (git_same_tmpfs / "keep.txt").read_text(encoding="utf-8") == "unrelated-tmpfs-same"
    shutil.rmtree(git_same_tmpfs)
    store.purge_worktrees(slug)

    # 40. Recovery usability: (a) confirmed ENOENT launching Git with nothing on disk drops
    # tentative reservation so retry succeeds; (b) cleanup of a moved checkout reconciles its
    # absent original ledger alias so reusing the original name succeeds.
    with monkeypatch.context() as patch:
        patch.setattr(
            "wiki_hub.gitstore.subprocess.run",
            lambda *a, **k: (_ for _ in ()).throw(FileNotFoundError(errno.ENOENT, "git missing", "git")),
        )
        with pytest.raises(GitError):
            store.run(repo, "worktree", "add", "--detach", str(store.settings.workspace_dir / "enoent-retry"), "HEAD")
    _, w_enoent_ok, _ = store.worktree(wiki, "enoent-retry")
    store.cleanup(repo, w_enoent_ok)

    _, w_mv_orig, _ = store.worktree(wiki, "reuse-after-move")
    w_mv_dest = store.settings.workspace_dir / "reuse-after-move-dest"
    store.run(repo, "worktree", "move", str(w_mv_orig), str(w_mv_dest))
    store.cleanup(repo, w_mv_dest)
    _, w_mv_reused, _ = store.worktree(wiki, "reuse-after-move")
    store.cleanup(repo, w_mv_reused)
    assert ledger(store) == []

    # 41. Relocating an inventoried checkout between _collect_inventory() and planning fails
    # closed without retiring its obligation or setting WORKTREES_PURGED.
    _, w_inv_race, _ = store.worktree(wiki, "inv-plan-race")
    moved_inv_race = store.settings.workspace_dir / "inv-plan-race-moved"
    orig_collect = store._collect_inventory

    def move_after_inventory(target_slug, job_ids=()):
        res = orig_collect(target_slug, job_ids)
        if w_inv_race.exists():
            store.run(repo, "worktree", "move", str(w_inv_race), str(moved_inv_race))
        return res

    with monkeypatch.context() as patch:
        patch.setattr(store, "_collect_inventory", move_after_inventory)
        with pytest.raises(ContentError, match="moved or missing"):
            store.purge_worktrees(slug, clear_identities=False)
    assert not store._purge_phase_done(slug) and moved_inv_race.is_dir()
    store.purge_worktrees(slug)
    assert not moved_inv_race.exists() and ledger(store) == []

    # 42. On non-generation FS (tmpfs), neither a surviving ledger row + one-way .git pointer
    # nor a surviving managed_workspace() row with recycled inode authorizes deletion.
    _, w_str_tmpfs, _ = store.worktree(wiki, "stranded-tmpfs-recycled")
    (w_str_tmpfs / "keep.txt").write_text("keep-stranded-tmpfs", encoding="utf-8")
    shutil.rmtree(repo / ".git/worktrees/stranded-tmpfs-recycled")
    with sqlite3.connect(store.worktree_ledger) as db, db:
        db.execute("UPDATE worktree_identities SET work_gen=NULL WHERE name='stranded-tmpfs-recycled'")
    with monkeypatch.context() as patch:
        patch.setattr(lifecycle, "_dir_generation", lambda _fd: None)
        with pytest.raises(ContentError, match="without inode generation"):
            store.purge_worktrees(slug)
    assert (w_str_tmpfs / "keep.txt").read_text(encoding="utf-8") == "keep-stranded-tmpfs"
    shutil.rmtree(w_str_tmpfs)
    store.purge_worktrees(slug)

    recycled_managed = None
    with monkeypatch.context() as patch:
        patch.setattr(lifecycle, "safe_remove", lambda *_a, **_k: (_ for _ in ()).throw(OSError("stop-managed")))
        with pytest.raises(OSError, match="stop-managed"):
            with store.managed_workspace(slug, "preview") as m_tmpfs:
                recycled_managed = m_tmpfs
    assert recycled_managed is not None
    # Simulate deletion + exact (dev, ino) reuse by an unrelated dir without .wiki-hub-workspace.
    shutil.rmtree(recycled_managed)
    recycled_managed.mkdir()
    (recycled_managed / "keep.txt").write_text("keep-managed-recycled", encoding="utf-8")
    mst = recycled_managed.lstat()
    with sqlite3.connect(store.worktree_ledger) as db, db:
        db.execute(
            "UPDATE worktree_identities SET work_device=?, work_inode=?, work_gen=NULL WHERE name=?",
            (mst.st_dev, mst.st_ino, recycled_managed.name),
        )
    with monkeypatch.context() as patch:
        patch.setattr(lifecycle, "_dir_generation", lambda _fd: None)
        with pytest.raises(ContentError, match="identity changed"):
            store.purge_worktrees(slug)
    assert (recycled_managed / "keep.txt").read_text(encoding="utf-8") == "keep-managed-recycled"
    shutil.rmtree(recycled_managed)
    store.purge_worktrees(slug)

    # 43. Legacy sealed app_worktrees row (no worktree_identities row) rejects a replacement
    # directory that reused (work_dev, work_ino) under an untouched canonical registration.
    _, w_seal_reuse, _ = store.worktree(wiki, "legacy-seal-reuse")
    with sqlite3.connect(store.worktree_ledger) as db, db:
        db.execute("DELETE FROM worktree_identities WHERE name='legacy-seal-reuse'")
    saved_seal_ptr = (w_seal_reuse / ".git").read_bytes()
    shutil.rmtree(w_seal_reuse)
    w_seal_reuse.mkdir()
    (w_seal_reuse / ".git").write_bytes(saved_seal_ptr)
    (w_seal_reuse / "keep.txt").write_text("keep-seal-reuse", encoding="utf-8")
    sr_st = w_seal_reuse.lstat()
    with sqlite3.connect(store.worktree_ledger) as db, db:
        # Simulate exact ext4 directory inode reuse while keeping original gitfile seal & untouched gitdir.
        db.execute(
            "UPDATE app_worktrees SET work_dev=?, work_ino=? WHERE name='legacy-seal-reuse'",
            (sr_st.st_dev, sr_st.st_ino),
        )
    with pytest.raises(ContentError, match="identity changed"):
        store.purge_worktrees(slug)
    with pytest.raises(ContentError, match="identity changed"):
        store.cleanup(repo, w_seal_reuse)
    assert (w_seal_reuse / "keep.txt").read_text(encoding="utf-8") == "keep-seal-reuse"
    shutil.rmtree(w_seal_reuse)
    store.run(repo, "worktree", "prune")
    store.purge_worktrees(slug)

    # 44. Transient SQLite failure in _mark_worktree_empty() leaves .git intact on disk so
    # retry succeeds cleanly on BOTH ext4 and tmpfs.
    _, w_sql_fail, _ = store.worktree(wiki, "sqlite-empty-fail")
    orig_mark = store._mark_worktree_empty
    failed_mark = False

    def fail_mark_once(*a, **k):
        nonlocal failed_mark
        if not failed_mark:
            failed_mark = True
            raise sqlite3.OperationalError("database is locked")
        return orig_mark(*a, **k)

    with monkeypatch.context() as patch:
        patch.setattr(lifecycle, "_dir_generation", lambda _fd: None)
        patch.setattr(store, "_mark_worktree_empty", fail_mark_once)
        with pytest.raises(sqlite3.OperationalError, match="database is locked"):
            store.purge_worktrees(slug)
        assert w_sql_fail.is_dir() and (w_sql_fail / ".git").is_file()
        store.purge_worktrees(slug)
    assert not w_sql_fail.exists() and ledger(store) == []

    # 45. Cleanup of a moved pre-upgrade checkout (sealed app_worktrees row, no worktree_identities
    # row) reconciles the absent original ledger row so reusing the original name succeeds.
    _, w_pre_mv, _ = store.worktree(wiki, "preupgrade-move-alias")
    with sqlite3.connect(store.worktree_ledger) as db, db:
        db.execute("DELETE FROM worktree_identities WHERE name='preupgrade-move-alias'")
    w_pre_mv_dest = store.settings.workspace_dir / "preupgrade-move-alias-dest"
    store.run(repo, "worktree", "move", str(w_pre_mv), str(w_pre_mv_dest))
    store.cleanup(repo, w_pre_mv_dest)
    assert ledger(store) == []
    _, w_pre_reused, _ = store.worktree(wiki, "preupgrade-move-alias")
    store.cleanup(repo, w_pre_reused)
    assert ledger(store) == []

    # 46. Real Git exit 128 on read-only .git/worktrees (zero checkout, zero admin entries)
    # drops its tentative reservation so retrying after restoring write access succeeds.
    wt_admin_dir = repo / ".git/worktrees"
    wt_admin_dir.mkdir(exist_ok=True)
    wt_admin_dir.chmod(0o500)
    try:
        with pytest.raises(GitError, match="exit 128"):
            store.worktree(wiki, "ro-admin-retry")
    finally:
        wt_admin_dir.chmod(0o700)
    assert ledger(store) == []
    _, w_ro_ok, _ = store.worktree(wiki, "ro-admin-retry")
    store.cleanup(repo, w_ro_ok)
    assert ledger(store) == []

    # 47. Mode-000 current-version ledger-bound managed preview purges cleanly on BOTH ext4
    # and tmpfs (via verified .wiki-hub-workspace), while an unrelated mode-000 recycled-inode
    # directory on tmpfs fails closed and preserves its exact mode 000.
    m_mode000 = None
    with monkeypatch.context() as patch:
        patch.setattr(lifecycle, "_dir_generation", lambda _fd: None)
        with monkeypatch.context() as rm_patch:
            rm_patch.setattr(lifecycle, "safe_remove", lambda *_a, **_k: (_ for _ in ()).throw(OSError("stop-m000")))
            with pytest.raises(OSError, match="stop-m000"):
                with store.managed_workspace(slug, "preview") as m_dir:
                    m_mode000 = m_dir
                    (m_dir / "note.txt").write_text("secret-preview", encoding="utf-8")
        assert m_mode000 is not None
        m_mode000.chmod(0o000)
        try:
            store.purge_worktrees(slug)
        finally:
            if m_mode000.exists():
                m_mode000.chmod(0o700)
    assert not m_mode000.exists() and ledger(store) == []

    unrel_m000 = None
    with monkeypatch.context() as patch:
        patch.setattr(lifecycle, "_dir_generation", lambda _fd: None)
        with monkeypatch.context() as rm_patch:
            rm_patch.setattr(
                lifecycle, "safe_remove", lambda *_a, **_k: (_ for _ in ()).throw(OSError("stop-m000-bad"))
            )
            with pytest.raises(OSError, match="stop-m000-bad"):
                with store.managed_workspace(slug, "preview") as m_dir:
                    unrel_m000 = m_dir
        assert unrel_m000 is not None
        shutil.rmtree(unrel_m000)
        unrel_m000.mkdir()
        (unrel_m000 / "keep.txt").write_text("keep-m000", encoding="utf-8")
        ust = unrel_m000.lstat()
        with sqlite3.connect(store.worktree_ledger) as db, db:
            db.execute(
                "UPDATE worktree_identities SET work_device=?, work_inode=?, work_gen=NULL WHERE name=?",
                (ust.st_dev, ust.st_ino, unrel_m000.name),
            )
        unrel_m000.chmod(0o000)
        try:
            with pytest.raises(ContentError, match="without inode generation"):
                store.purge_worktrees(slug)
            assert stat.S_IMODE(unrel_m000.lstat().st_mode) == 0o000
        finally:
            unrel_m000.chmod(0o700)
    assert (unrel_m000 / "keep.txt").read_text(encoding="utf-8") == "keep-m000"
    shutil.rmtree(unrel_m000)
    store.purge_worktrees(slug)
    assert ledger(store) == []

    # 48. Legacy sealed app_worktrees row rejects a replacement after an earlier genuine
    # `git worktree move` round trip even if BOTH (work_dev, work_ino) AND gitfile_ino collide.
    _, w_mv_reuse, _ = store.worktree(wiki, "legacy-move-dual-reuse")
    with sqlite3.connect(store.worktree_ledger) as db, db:
        db.execute("DELETE FROM worktree_identities WHERE name='legacy-move-dual-reuse'")
    w_mv_tmp = store.settings.workspace_dir / "legacy-move-dual-reuse-tmp"
    store.run(repo, "worktree", "move", str(w_mv_reuse), str(w_mv_tmp))
    store.run(repo, "worktree", "move", str(w_mv_tmp), str(w_mv_reuse))
    ptr_dual = (w_mv_reuse / ".git").read_bytes()
    shutil.rmtree(w_mv_reuse)
    w_mv_reuse.mkdir()
    (w_mv_reuse / ".git").write_bytes(ptr_dual)
    (w_mv_reuse / "keep.txt").write_text("keep-dual-reuse", encoding="utf-8")
    dw_st = w_mv_reuse.lstat()
    dgf_st = (w_mv_reuse / ".git").lstat()
    with sqlite3.connect(store.worktree_ledger) as db, db:
        # Force both work_ino and gitfile_ino to collide while keeping original pre-move seal ctime.
        db.execute(
            "UPDATE app_worktrees SET work_dev=?, work_ino=?, gitfile_ino=? WHERE name='legacy-move-dual-reuse'",
            (dw_st.st_dev, dw_st.st_ino, dgf_st.st_ino),
        )
    with pytest.raises(ContentError, match="identity changed"):
        store.purge_worktrees(slug)
    with pytest.raises(ContentError, match="identity changed"):
        store.cleanup(repo, w_mv_reuse)
    assert (w_mv_reuse / "keep.txt").read_text(encoding="utf-8") == "keep-dual-reuse"
    shutil.rmtree(w_mv_reuse)
    store.run(repo, "worktree", "prune")
    store.purge_worktrees(slug)

    # 49. Relocated managed_workspace() preview whose .wiki-hub-workspace marker is missing
    # must block purge completion on ext4 instead of silently discarding the match.
    reloc_nomarker = store.settings.workspace_dir / "preview-reloc-nomarker"
    with pytest.raises(ContentError, match="moved or missing"):
        with store.managed_workspace(slug, "preview") as m_nm:
            (m_nm / "wiki-data.txt").write_text("must-not-be-forgotten", encoding="utf-8")
            (m_nm / ".wiki-hub-workspace").unlink()
            m_nm.rename(reloc_nomarker)
    if has_fs_gen:
        with pytest.raises(ContentError, match="identity changed"):
            store.purge_worktrees(slug, clear_identities=False)
        assert not store._purge_phase_done(slug)
        assert (reloc_nomarker / "wiki-data.txt").read_text(encoding="utf-8") == "must-not-be-forgotten"
    shutil.rmtree(reloc_nomarker)
    store.purge_worktrees(slug)

    # 50. A later validation failure during purge planning must not leave an O_EXCL marker
    # inside an earlier valid catalog-only directory that would permanently brick retry.
    cat_good = store.settings.workspace_dir / "aaa-valid-cat"
    cat_good.mkdir()
    (cat_good / "data.txt").write_text("ok", encoding="utf-8")
    cat_bad = store.settings.workspace_dir / "zzz-bad-cat"
    cat_bad.write_text("not-a-dir", encoding="utf-8")
    with pytest.raises(ContentError, match="not a directory"):
        store.purge_worktrees(slug, ["aaa-valid-cat", "zzz-bad-cat"])
    assert not (cat_good / ".wiki-hub-workspace").exists()
    cat_bad.unlink()
    store.purge_worktrees(slug, ["aaa-valid-cat", "zzz-bad-cat"])
    assert not cat_good.exists() and ledger(store) == []

    # 51. On a non-generation filesystem (tmpfs), re-verify ownership directly on the opened
    # removal fd inside safe_remove_verified() so an inode recycled during an earlier target's
    # deletion cannot lose files.
    m_first = None
    m_second = None
    with monkeypatch.context() as patch:
        patch.setattr(lifecycle, "_dir_generation", lambda _fd: None)
        with monkeypatch.context() as rm_patch:
            rm_patch.setattr(lifecycle, "safe_remove", lambda *_a, **_k: (_ for _ in ()).throw(OSError("leave")))
            with pytest.raises(OSError, match="leave"):
                with store.managed_workspace(slug, "preview") as d1:
                    m_first = d1
                    (d1 / "a.txt").write_text("a", encoding="utf-8")
            with pytest.raises(OSError, match="leave"):
                with store.managed_workspace(slug, "preview") as d2:
                    m_second = d2
                    (d2 / "b.txt").write_text("b", encoding="utf-8")
        assert m_first is not None and m_second is not None
        first_name, second_name = sorted([m_first.name, m_second.name])
        second_path = store.settings.workspace_dir / second_name
        orig_srv_fd = lifecycle.safe_remove_verified
        tampered = False

        def tamper_second_on_first(root_arg, rel_arg, exp_id, **kwargs):
            nonlocal tampered
            orig_srv_fd(root_arg, rel_arg, exp_id, **kwargs)
            if rel_arg == first_name and not tampered:
                tampered = True
                # Simulate same-(dev, ino) replacement without the secret managed marker.
                (second_path / ".wiki-hub-workspace").unlink()
                (second_path / "keep.txt").write_text("keep-recycled-plan", encoding="utf-8")

        patch.setattr(lifecycle, "safe_remove_verified", tamper_second_on_first)
        with pytest.raises(ContentError, match="identity changed"):
            store.purge_worktrees(slug)
    assert (second_path / "keep.txt").read_text(encoding="utf-8") == "keep-recycled-plan"
    shutil.rmtree(second_path)
    store.purge_worktrees(slug)

    # 52. A Git checkout containing a dangling .wiki-hub-workspace symlink unlinks the symlink
    # in pass 1 before on_empty() commits EMPTY_ONLY so an interrupted retry succeeds cleanly.
    _, w_sym_marker, _ = store.worktree(wiki, "dangling-marker-sym")
    (w_sym_marker / ".wiki-hub-workspace").symlink_to("does-not-exist")
    orig_mark_sym = store._mark_worktree_empty
    interrupted_sym = False

    def stop_after_mark_sym(*a, **k):
        nonlocal interrupted_sym
        orig_mark_sym(*a, **k)
        if not interrupted_sym:
            interrupted_sym = True
            raise OSError("stop-right-after-empty-commit")

    with monkeypatch.context() as patch:
        patch.setattr(store, "_mark_worktree_empty", stop_after_mark_sym)
        with pytest.raises(OSError, match="stop-right-after-empty-commit"):
            store.purge_worktrees(slug)
    assert not (w_sym_marker / ".wiki-hub-workspace").is_symlink()
    assert (w_sym_marker / ".git").is_file()
    store.purge_worktrees(slug)
    assert not w_sym_marker.exists() and ledger(store) == []

    # 53. Crash-safe SQLite-first PENDING_MANAGED -> marker write -> MANAGED promotion:
    # a fresh process recovers cleanly if interrupted right after PENDING_MANAGED commit
    # (before marker write) OR right after marker write (before MANAGED promotion), for
    # managed_workspace(), purge_worktrees() catalog dirs, and interrupted worktree add.
    # (a) managed_workspace() interrupted right after marker write before MANAGED promotion:
    orig_bind = store._bind_worktree_identity
    mw_crash_dir = None

    def fail_on_promote(s_arg, w_arg, **kwargs):
        nonlocal mw_crash_dir
        if kwargs.get("meta_token", "").startswith("MANAGED:"):
            mw_crash_dir = w_arg
            raise OSError("crash-before-managed-promote")
        return orig_bind(s_arg, w_arg, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(store, "_bind_worktree_identity", fail_on_promote)
        with pytest.raises(OSError, match="crash-before-managed-promote"):
            with store.managed_workspace(slug, "preview"):
                pass
    assert mw_crash_dir is not None and (mw_crash_dir / ".wiki-hub-workspace").is_file()
    GitStore(store.settings, store.forgejo).purge_worktrees(slug)
    assert not mw_crash_dir.exists() and ledger(store) == []

    # (b) managed_workspace() interrupted right after PENDING_MANAGED before marker write (empty dir):
    mw_empty_dir = None
    orig_os_open = os.open

    def fail_marker_create(path, flags, *args, **kwargs):
        nonlocal mw_empty_dir
        if isinstance(path, str) and path.startswith(".wiki-hub-workspace") and (flags & os.O_CREAT):
            raise OSError("crash-before-marker-write")
        return orig_os_open(path, flags, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr("wiki_hub.gitstore.os.open", fail_marker_create)
        with pytest.raises(OSError, match="crash-before-marker-write"):
            with store.managed_workspace(slug, "preview") as d:
                mw_empty_dir = d
    assert mw_empty_dir is None and len(ledger(store)) == 1
    pending_path = Path(ledger(store)[0]["root"]) / ledger(store)[0]["name"]
    assert pending_path.is_dir() and not list(pending_path.iterdir())
    GitStore(store.settings, store.forgejo).purge_worktrees(slug)
    assert not pending_path.exists() and ledger(store) == []

    # (c) purge_worktrees() catalog dir interrupted after PENDING_MANAGED commit before marker write:
    cat_pending = store.settings.workspace_dir / "cat-pending-crash"
    cat_pending.mkdir()
    (cat_pending / "partial.txt").write_text("partial", encoding="utf-8")
    with monkeypatch.context() as patch:
        patch.setattr(store, "_stamp_managed_marker", lambda *_a, **_k: (_ for _ in ()).throw(OSError("crash-stamp")))
        with pytest.raises(OSError, match="crash-stamp"):
            store.purge_worktrees(slug, ["cat-pending-crash"])
    assert cat_pending.is_dir() and not (cat_pending / ".wiki-hub-workspace").exists()
    restarted_p = GitStore(store.settings, store.forgejo)
    if has_fs_gen:
        restarted_p.purge_worktrees(slug, ["cat-pending-crash"])
    else:
        with pytest.raises(ContentError, match="without inode generation"):
            restarted_p.purge_worktrees(slug, ["cat-pending-crash"])
        shutil.rmtree(cat_pending)
        restarted_p.purge_worktrees(slug, ["cat-pending-crash"])
    assert not cat_pending.exists() and ledger(store) == []

    # 54. Absent pre-upgrade legacy preview-/merge- row (no worktree_identities row) must
    # block purge completion instead of retiring the obligation and setting WORKTREES_PURGED
    # while a renamed legacy preview still holds source data.
    legacy_prev = store.settings.workspace_dir / f"preview-{'b' * 32}"
    legacy_prev.mkdir()
    (legacy_prev / "source.txt").write_text("legacy-preview-source", encoding="utf-8")
    store._remember_worktree(slug, legacy_prev)
    renamed_legacy_prev = store.settings.workspace_dir / "renamed-legacy-preview"
    legacy_prev.rename(renamed_legacy_prev)
    with pytest.raises(ContentError, match="Legacy preview/merge workspace is missing"):
        store.purge_worktrees(slug, clear_identities=False)
    assert not store._purge_phase_done(slug)
    assert (renamed_legacy_prev / "source.txt").read_text(encoding="utf-8") == "legacy-preview-source"
    shutil.rmtree(renamed_legacy_prev)
    with sqlite3.connect(store.worktree_ledger) as db, db:
        db.execute("DELETE FROM worktrees WHERE name=?", (legacy_prev.name,))
    store.run(repo, "worktree", "prune")
    store.purge_worktrees(slug)
    assert ledger(store) == []

    # 55. Process death (SIGKILL) after O_CREAT|O_EXCL opens the temp marker file before writing
    # the nonce leaves a 0-byte temp file and NEVER creates a 0-byte .wiki-hub-workspace, so a
    # fresh process recovers cleanly on BOTH ext4 and tmpfs.
    orig_write_fd = store._write_managed_marker_fd

    def simulate_sigkill_before_write(wfd, nonce):
        tmp_name = f".wiki-hub-workspace.tmp.{nonce[:16]}"
        fd = os.open(tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=wfd)
        os.close(fd)
        raise OSError("crash-after-creat-before-write")

    with monkeypatch.context() as patch:
        patch.setattr(store, "_write_managed_marker_fd", simulate_sigkill_before_write)
        with pytest.raises(OSError, match="crash-after-creat-before-write"):
            with store.managed_workspace(slug, "preview"):
                pass
    assert orig_write_fd is not None and len(ledger(store)) == 1
    crashed_mw = Path(ledger(store)[0]["root"]) / ledger(store)[0]["name"]
    assert crashed_mw.is_dir() and not (crashed_mw / ".wiki-hub-workspace").exists()
    assert len(list(crashed_mw.iterdir())) == 1  # only the 0-byte nonce-derived temp file
    GitStore(store.settings, store.forgejo).purge_worktrees(slug)
    assert not crashed_mw.exists() and ledger(store) == []

    # 56. inventory_worktrees() validates all job_ids before mutating SQLite or disk, and
    # commits new catalog worktrees rows atomically together with PENDING_MANAGED identities.
    inv_good = store.settings.workspace_dir / "inv-atomic-good"
    inv_good.mkdir()
    (inv_good / "note.txt").write_text("ok", encoding="utf-8")
    with pytest.raises(ContentError, match="Invalid retained job identifier"):
        store.inventory_worktrees(slug, ["inv-atomic-good", "../bad-id"])
    assert not any(r["name"] in {"inv-atomic-good", "drive-inv-atomic-good"} for r in ledger(store))
    assert not (inv_good / ".wiki-hub-workspace").exists()
    with monkeypatch.context() as patch:
        patch.setattr(store, "_stamp_managed_marker", lambda *_a, **_k: (_ for _ in ()).throw(OSError("inv-crash")))
        with pytest.raises(OSError, match="inv-crash"):
            store.inventory_worktrees(slug, ["inv-atomic-good"])
    # Both worktrees row AND PENDING_MANAGED identity were committed atomically together.
    with sqlite3.connect(store.worktree_ledger) as db:
        row_meta = db.execute(
            "SELECT meta_token FROM worktree_identities WHERE name='inv-atomic-good'"
        ).fetchone()
    assert row_meta is not None and row_meta[0].startswith("PENDING_MANAGED:")
    if has_fs_gen:
        GitStore(store.settings, store.forgejo).purge_worktrees(slug, ["inv-atomic-good"])
    else:
        with pytest.raises(ContentError, match="without inode generation"):
            GitStore(store.settings, store.forgejo).purge_worktrees(slug, ["inv-atomic-good"])
        shutil.rmtree(inv_good)
        GitStore(store.settings, store.forgejo).purge_worktrees(slug, ["inv-atomic-good"])
    assert not inv_good.exists() and ledger(store) == []

    # 57. An ordinary untracked regular `.wiki-hub-workspace` file inside a Git checkout is
    # unlinked in pass 1 (only `.git` deferred), so interrupting right after EMPTY_ONLY commit
    # recovers cleanly on BOTH ext4 and tmpfs.
    _, w_untracked_mk, _ = store.worktree(wiki, "git-with-untracked-marker")
    (w_untracked_mk / ".wiki-hub-workspace").write_text("user-file-not-a-nonce", encoding="utf-8")
    orig_mark_um = store._mark_worktree_empty
    stopped_um = False

    def stop_after_mark_um(*a, **k):
        nonlocal stopped_um
        orig_mark_um(*a, **k)
        if not stopped_um:
            stopped_um = True
            raise OSError("stop-after-empty-um")

    with monkeypatch.context() as patch:
        patch.setattr(store, "_mark_worktree_empty", stop_after_mark_um)
        with pytest.raises(OSError, match="stop-after-empty-um"):
            store.purge_worktrees(slug)
    assert not (w_untracked_mk / ".wiki-hub-workspace").exists() and (w_untracked_mk / ".git").is_file()
    GitStore(store.settings, store.forgejo).purge_worktrees(slug)
    assert not w_untracked_mk.exists() and ledger(store) == []

    # 58. Dropping a one-way `.git` pointer into a managed_workspace() whose `.wiki-hub-workspace`
    # was removed/tampered must NOT bypass managed marker verification via stranded-Git recovery.
    _, w_ptr_src, _ = store.worktree(wiki, "ptr-donor")
    donor_ptr = (w_ptr_src / ".git").read_bytes()
    store.cleanup(repo, w_ptr_src)
    m_tampered = None
    with monkeypatch.context() as patch:
        patch.setattr(lifecycle, "safe_remove", lambda *_a, **_k: (_ for _ in ()).throw(OSError("keep-m")))
        with pytest.raises(OSError, match="keep-m"):
            with store.managed_workspace(slug, "preview") as d:
                m_tampered = d
                (d / "keep.txt").write_text("keep-tampered-managed", encoding="utf-8")
    assert m_tampered is not None
    (m_tampered / ".wiki-hub-workspace").unlink()
    (m_tampered / ".git").write_bytes(donor_ptr)
    with pytest.raises(ContentError, match="identity changed"):
        store.purge_worktrees(slug)
    assert (m_tampered / "keep.txt").read_text(encoding="utf-8") == "keep-tampered-managed"
    shutil.rmtree(m_tampered)
    store.purge_worktrees(slug)

    # 59. Normal cleanup() validates cross-wiki workspace roots BEFORE removing the checkout
    # so an unavailable second wiki's root never leaves the first checkout deleted with a stale row.
    other_root5 = tmp_path / "other-wiki-root-unavail"
    other_root5.mkdir()
    other_store5 = GitStore(
        type(store.settings)(**{**vars(store.settings), "workspace_dir": other_root5}), store.forgejo
    )
    other_repo5 = other_store5.repo("neighbor5")
    shutil.copytree(repo, other_repo5)
    if (other_repo5 / ".git/worktrees").exists():
        shutil.rmtree(other_repo5 / ".git/worktrees")
    other_work5 = other_root5 / "neighbor5-job"
    other_store5.run(other_repo5, "worktree", "add", "--detach", str(other_work5), "HEAD")
    _, w_keep_before_fail, _ = store.worktree(wiki, "keep-on-other-root-missing")
    other_root5_aside = tmp_path / "other-wiki-root-unavail-aside"
    other_root5.rename(other_root5_aside)
    w_keep_before_fail.chmod(0o000)
    try:
        with pytest.raises((FileNotFoundError, ContentError)):
            store.cleanup(repo, w_keep_before_fail)
        assert stat.S_IMODE(w_keep_before_fail.lstat().st_mode) == 0o000
    finally:
        other_root5_aside.rename(other_root5)
        w_keep_before_fail.chmod(0o700)
    assert w_keep_before_fail.is_dir() and (w_keep_before_fail / ".git").is_file()
    store.cleanup(repo, w_keep_before_fail)
    store.run(repo, "worktree", "prune")
    other_store5.cleanup(other_repo5, other_work5)
    assert ledger(store) == []

    # 60. Managed preview containing a `.git` file moved into another wiki's workspace root
    # (`extra_roots`) is still discovered via match_live_identity and purged cleanly.
    other_root6 = tmp_path / "other-wiki-root-managed-git"
    other_root6.mkdir()
    other_store6 = GitStore(
        type(store.settings)(**{**vars(store.settings), "workspace_dir": other_root6}), store.forgejo
    )
    other_repo6 = other_store6.repo("neighbor6")
    shutil.copytree(repo, other_repo6)
    if (other_repo6 / ".git/worktrees").exists():
        shutil.rmtree(other_repo6 / ".git/worktrees")
    other_work6 = other_root6 / "neighbor6-job"
    other_store6.run(other_repo6, "worktree", "add", "--detach", str(other_work6), "HEAD")
    reloc_m_git = other_root6 / "relocated-managed-with-git"
    with pytest.raises(ContentError, match="moved or missing"):
        with store.managed_workspace(slug, "preview") as mw_git:
            (mw_git / ".git").write_text("untracked payload", encoding="utf-8")
            (mw_git / "source.txt").write_text("disposable source", encoding="utf-8")
            mw_git.rename(reloc_m_git)
    store.purge_worktrees(slug, clear_identities=False)
    assert store._purge_phase_done(slug) and not reloc_m_git.exists()
    store.clear_purge_identities(slug)
    store.run(repo, "worktree", "prune")
    other_store6.cleanup(other_repo6, other_work6)

    # 61. Pre-upgrade sealed checkout (app_worktrees row, no worktree_identities row) moved and
    # stripped of Git metadata blocks WORKTREES_PURGED instead of retiring its absent row.
    _, w_leg_reloc, _ = store.worktree(wiki, "legacy-reloc-stripped")
    with sqlite3.connect(store.worktree_ledger) as db, db:
        db.execute("DELETE FROM worktree_identities WHERE name='legacy-reloc-stripped'")
    moved_leg_reloc = store.settings.workspace_dir / "legacy-reloc-stripped-moved"
    store.run(repo, "worktree", "move", str(w_leg_reloc), str(moved_leg_reloc))
    (moved_leg_reloc / "retained.txt").write_text("keep-legacy-reloc", encoding="utf-8")
    shutil.rmtree(repo / ".git/worktrees/legacy-reloc-stripped")
    (moved_leg_reloc / ".git").unlink()
    with pytest.raises(ContentError, match="Relocated legacy worktree"):
        store.purge_worktrees(slug, ["legacy-reloc-stripped"], clear_identities=False)
    assert not store._purge_phase_done(slug)
    assert (moved_leg_reloc / "retained.txt").read_text(encoding="utf-8") == "keep-legacy-reloc"
    shutil.rmtree(moved_leg_reloc)
    store.purge_worktrees(slug)

    # 62. Stranded checkout interrupted immediately after _mark_worktree_empty() commits
    # EMPTY_ONLY:STRANDED (with `.git` still on disk) retries cleanly on ext4.
    if has_fs_gen:
        _, w_str_emp, _ = store.worktree(wiki, "stranded-empty-retry")
        shutil.rmtree(repo / ".git/worktrees/stranded-empty-retry")
        orig_mark_se = store._mark_worktree_empty
        stopped_se = False

        def stop_after_stranded_empty(*a, **k):
            nonlocal stopped_se
            orig_mark_se(*a, **k)
            if not stopped_se:
                stopped_se = True
                raise OSError("stop-after-stranded-empty")

        with monkeypatch.context() as patch:
            patch.setattr(store, "_mark_worktree_empty", stop_after_stranded_empty)
            with pytest.raises(OSError, match="stop-after-stranded-empty"):
                store.purge_worktrees(slug, clear_identities=False)
        assert w_str_emp.is_dir() and [p.name for p in w_str_emp.iterdir()] == [".git"]
        GitStore(store.settings, store.forgejo).purge_worktrees(slug)
        assert not w_str_emp.exists() and ledger(store) == []

    # 63. One-shot generator/iterator passed as job_ids to purge_worktrees() or
    # inventory_worktrees() is materialized so catalog directories are never silently skipped.
    gen_cat = store.settings.workspace_dir / "gen-catjob"
    gen_cat.mkdir()
    (gen_cat / "source.txt").write_text("from-generator", encoding="utf-8")
    store.purge_worktrees(slug, iter(["gen-catjob"]), clear_identities=False)
    assert store._purge_phase_done(slug) and not gen_cat.exists()
    store.clear_purge_identities(slug)

    # 64. Current-version managed_workspace() interrupted between os.mkdir() and PENDING_MANAGED
    # (recorded as CREATING_MANAGED) recovers via rmdir-only if empty, while a pre-upgrade
    # unbound preview renamed away and replaced with an empty directory STILL fails closed.
    empty_pre_pending = store.settings.workspace_dir / f"preview-{'c' * 32}"
    empty_pre_pending.mkdir()
    store._remember_worktree(slug, empty_pre_pending, creating_managed=True)
    store.purge_worktrees(slug)
    assert not empty_pre_pending.exists() and ledger(store) == []

    leg_prev_empty_rep = store.settings.workspace_dir / f"preview-{'d' * 32}"
    leg_prev_empty_rep.mkdir()
    (leg_prev_empty_rep / "source.txt").write_text("retained-legacy-preview", encoding="utf-8")
    store._remember_worktree(slug, leg_prev_empty_rep)
    moved_leg_prev = store.settings.workspace_dir / "moved-legacy-preview"
    leg_prev_empty_rep.rename(moved_leg_prev)
    leg_prev_empty_rep.mkdir()  # empty replacement at original legacy path
    with pytest.raises(ContentError, match="lacks identity proof"):
        store.purge_worktrees(slug, clear_identities=False)
    assert not store._purge_phase_done(slug)
    assert (moved_leg_prev / "source.txt").read_text(encoding="utf-8") == "retained-legacy-preview"
    leg_prev_empty_rep.rmdir()
    shutil.rmtree(moved_leg_prev)
    with sqlite3.connect(store.worktree_ledger) as db, db:
        db.execute("DELETE FROM worktrees WHERE name=?", (leg_prev_empty_rep.name,))

    # 65. Rollback-recreated sealed checkout after CLEANED sentinel (moved + stripped of Git
    # metadata) blocks WORKTREES_PURGED instead of retiring its absent original row.
    _, w_rb_clean, _ = store.worktree(wiki, "rb-cleaned-reloc")
    store.cleanup(repo, w_rb_clean)
    # Simulate rollback to older binary recreating checkout at the CLEANED path:
    subprocess.run(
        ["git", "worktree", "add", "--detach", str(w_rb_clean), "HEAD"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    st_rb = w_rb_clean.lstat()
    gf_rb = (w_rb_clean / ".git").lstat()
    pst_rb = w_rb_clean.parent.lstat()
    with sqlite3.connect(store.worktree_ledger) as db, db:
        db.execute(
            "INSERT INTO worktrees VALUES(?,?,?,?,?)",
            (str(w_rb_clean.parent), "rb-cleaned-reloc", slug, pst_rb.st_dev, pst_rb.st_ino),
        )
        db.execute(
            "INSERT INTO app_worktrees VALUES(?,?,?,?,?,?,?,?,?)",
            (str(w_rb_clean.parent), "rb-cleaned-reloc", slug, pst_rb.st_dev, pst_rb.st_ino,
             st_rb.st_dev, st_rb.st_ino, gf_rb.st_ino, gf_rb.st_ctime_ns),
        )
    moved_rb_clean = store.settings.workspace_dir / "rb-cleaned-reloc-moved"
    store.run(repo, "worktree", "move", str(w_rb_clean), str(moved_rb_clean))
    (moved_rb_clean / "source.txt").write_text("keep-rb-clean", encoding="utf-8")
    shutil.rmtree(repo / ".git/worktrees/rb-cleaned-reloc")
    (moved_rb_clean / ".git").unlink()
    with pytest.raises(ContentError, match="Relocated legacy worktree"):
        store.purge_worktrees(slug, ["rb-cleaned-reloc"], clear_identities=False)
    assert not store._purge_phase_done(slug)
    assert (moved_rb_clean / "source.txt").read_text(encoding="utf-8") == "keep-rb-clean"
    shutil.rmtree(moved_rb_clean)
    store.purge_worktrees(slug)

    # 66. Bound Git checkout moved into another wiki's workspace root (`extra_roots`) with a
    # corrupted/empty `.git` file blocks WORKTREES_PURGED instead of being ignored.
    other_root7 = tmp_path / "other-wiki-root-corrupt-git"
    other_root7.mkdir()
    other_store7 = GitStore(
        type(store.settings)(**{**vars(store.settings), "workspace_dir": other_root7}), store.forgejo
    )
    other_store7._remember_worktree("neighbor7", other_root7 / "neighbor7-job")
    _, w_corrupt_x, _ = store.worktree(wiki, "corrupt-git-extra")
    (w_corrupt_x / "source.txt").write_text("retained-corrupt-extra", encoding="utf-8")
    dest_corrupt_x = other_root7 / "corrupt-git-extra-moved"
    w_corrupt_x.rename(dest_corrupt_x)
    (dest_corrupt_x / ".git").write_text("", encoding="utf-8")
    with pytest.raises(ContentError, match="invalid Git metadata|without inode generation"):
        store.purge_worktrees(slug, clear_identities=False)
    assert not store._purge_phase_done(slug)
    assert (dest_corrupt_x / "source.txt").read_text(encoding="utf-8") == "retained-corrupt-extra"
    shutil.rmtree(dest_corrupt_x)
    store.run(repo, "worktree", "prune")
    store.purge_worktrees(slug)
    with sqlite3.connect(store.worktree_ledger) as db, db:
        db.execute("DELETE FROM worktrees WHERE wiki='neighbor7'")

    # 67. Relocated managed_workspace() preview carrying an untracked `.git` file inside the
    # primary workspace root is discovered via its secret marker and purged cleanly.
    reloc_primary_git = store.settings.workspace_dir / "relocated-primary-managed-git"
    with pytest.raises(ContentError, match="moved or missing"):
        with store.managed_workspace(slug, "preview") as mw_pg:
            (mw_pg / ".git").write_text("untracked payload", encoding="utf-8")
            (mw_pg / "source.txt").write_text("disposable", encoding="utf-8")
            mw_pg.rename(reloc_primary_git)
    store.purge_worktrees(slug, clear_identities=False)
    assert store._purge_phase_done(slug) and not reloc_primary_git.exists()
    store.clear_purge_identities(slug)
    assert ledger(store) == []

    # 68. Deeply nested short-segment checkout exceeding RLIMIT_NOFILE cleans cleanly via
    # cleanup() without stranding the checkout or dropping Git admin metadata.
    import resource

    _, w_deep_fd, _ = store.worktree(wiki, "deep-nofile")
    dfd = os.open(w_deep_fd, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for _ in range(150):
            os.mkdir("d", dir_fd=dfd)
            nxt = os.open("d", os.O_RDONLY | os.O_DIRECTORY, dir_fd=dfd)
            os.close(dfd)
            dfd = nxt
    finally:
        os.close(dfd)
    soft_nofile, hard_nofile = resource.getrlimit(resource.RLIMIT_NOFILE)
    open_fds = len(os.listdir("/proc/self/fd")) if os.path.isdir("/proc/self/fd") else 0
    fd_limit = min(hard_nofile, max(96, open_fds + 32))
    resource.setrlimit(resource.RLIMIT_NOFILE, (fd_limit, hard_nofile))
    try:
        store.cleanup(repo, w_deep_fd)
    finally:
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft_nofile, hard_nofile))
    assert not w_deep_fd.exists() and not (repo / ".git/worktrees/deep-nofile").exists()

    # 69. Interrupted managed_workspace() right after os.mkdir() (CREATING_MANAGED) in a
    # former workspace root still purges cleanly after workspace_dir switches, while a
    # non-empty directory at that path still fails closed.
    ws_v1 = tmp_path / "creating-move-v1"
    ws_v2 = tmp_path / "creating-move-v2"
    ws_v1.mkdir()
    ws_v2.mkdir()
    orig_ws = store.settings.workspace_dir
    cm_slug = "creating-move"
    store.settings = type(store.settings)(**{**vars(store.settings), "workspace_dir": ws_v1})
    try:
        # Simulate hard process death right after os.mkdir() before PENDING_MANAGED commit:
        created_stub = ws_v1 / f"preview-{'a' * 32}"
        store._remember_worktree(cm_slug, created_stub, creating_managed=True)
        created_stub.mkdir(mode=0o700)
        store.settings = type(store.settings)(**{**vars(store.settings), "workspace_dir": ws_v2})
        # Non-empty directory at CREATING_MANAGED path in former root still fails closed.
        (created_stub / "unexpected.txt").write_text("keep", encoding="utf-8")
        with pytest.raises(ContentError, match="identity changed"):
            store.purge_worktrees(cm_slug, clear_identities=False)
        assert not store._purge_phase_done(cm_slug)
        (created_stub / "unexpected.txt").unlink()
        # Empty CREATING_MANAGED stub in validated former root purges cleanly to WORKTREES_PURGED.
        store.purge_worktrees(cm_slug, clear_identities=False)
        assert store._purge_phase_done(cm_slug) and not created_stub.exists()
        store.clear_purge_identities(cm_slug)
    finally:
        store.settings = type(store.settings)(**{**vars(store.settings), "workspace_dir": orig_ws})

    # 70. Pre-upgrade v6.2.4 cross-wiki app_worktrees seal (with empty worktree_identities)
    # vetoes catalog job_ids adoption when another wiki's checkout was relocated to a matching
    # job ID path and stripped of `.git` (both readable and mode-000).
    other_repo8 = store.repo("neighbor8")
    shutil.copytree(repo, other_repo8)
    if (other_repo8 / ".git/worktrees").exists():
        shutil.rmtree(other_repo8 / ".git/worktrees")
    other_work8 = store.settings.workspace_dir / "neighbor8-v624-orig"
    store.run(other_repo8, "worktree", "add", "--detach", str(other_work8), "HEAD")
    with sqlite3.connect(store.worktree_ledger) as db, db:
        # Simulate pre-upgrade v6.2.4 state: no worktree_identities rows at all,
        # only neighbor8's sealed app_worktrees row.
        db.execute("DELETE FROM worktree_identities")
    reloc_other8 = store.settings.workspace_dir / "cat-veto-v624"
    other_work8.rename(reloc_other8)
    (reloc_other8 / ".git").unlink()
    (reloc_other8 / "keep.txt").write_text("other-wiki-v624-data", encoding="utf-8")
    with pytest.raises(ContentError, match="belongs to another wiki"):
        store.purge_worktrees(slug, ["cat-veto-v624"])
    assert (reloc_other8 / "keep.txt").read_text(encoding="utf-8") == "other-wiki-v624-data"
    reloc_other8.chmod(0o000)
    try:
        with pytest.raises(ContentError, match="belongs to another wiki"):
            store.purge_worktrees(slug, ["cat-veto-v624"])
        assert stat.S_IMODE(reloc_other8.lstat().st_mode) == 0o000
    finally:
        reloc_other8.chmod(0o700)
    assert (reloc_other8 / "keep.txt").read_text(encoding="utf-8") == "other-wiki-v624-data"
    shutil.rmtree(reloc_other8)
    with sqlite3.connect(store.worktree_ledger) as db, db:
        db.execute("DELETE FROM worktrees WHERE wiki='neighbor8'")
        db.execute("DELETE FROM app_worktrees WHERE wiki='neighbor8'")
    shutil.rmtree(other_repo8)
    store.purge_worktrees(slug)

    # 71. Rollback-recreated checkout that reused the same (work_dev, work_ino) as a stale
    # worktree_identities row (with distinct fs_gen / app_seal) and was moved & stripped of
    # `.git` still triggers the absent-path scan and blocks WORKTREES_PURGED.
    _, w_rb_reuse, _ = store.worktree(wiki, "rb-inode-reuse-scan")
    (w_rb_reuse / "source.txt").write_text("keep-rb-reuse-scan", encoding="utf-8")
    moved_rb_reuse = store.settings.workspace_dir / "rb-inode-reuse-moved"
    w_rb_reuse.rename(moved_rb_reuse)
    (moved_rb_reuse / ".git").unlink()
    shutil.rmtree(repo / ".git/worktrees/rb-inode-reuse-scan")
    rb_st = moved_rb_reuse.lstat()
    with sqlite3.connect(store.worktree_ledger) as db, db:
        # Simulate stale pre-rollback worktree_identities row sharing (dev, ino) but older
        # fs_gen and older app_seal, while app_worktrees holds the newer rollback seal.
        db.execute(
            "UPDATE worktree_identities SET work_device=?, work_inode=?, work_gen=?, app_seal=? "
            "WHERE name='rb-inode-reuse-scan'",
            (rb_st.st_dev, rb_st.st_ino, 999999999, "1:1"),
        )
    with pytest.raises(
        ContentError, match="Relocated legacy worktree|relocated to a nested path|without inode generation"
    ):
        store.purge_worktrees(slug, clear_identities=False)
    assert not store._purge_phase_done(slug)
    assert (moved_rb_reuse / "source.txt").read_text(encoding="utf-8") == "keep-rb-reuse-scan"
    shutil.rmtree(moved_rb_reuse)
    store.purge_worktrees(slug)
    assert ledger(store) == []

    # 72. Bound checkout relocated into a nested subdirectory (`work/holding/<job>`) whose
    # Git admin registration was dropped (e.g. PATH_MAX removal failure) blocks WORKTREES_PURGED
    # instead of retiring the absent original path while wiki data remains on disk.
    _, w_nest, _ = store.worktree(wiki, "nested-reloc-job")
    (w_nest / "wiki").mkdir(exist_ok=True)
    (w_nest / "wiki/secret.md").write_text("retained-nested-data", encoding="utf-8")
    holding = store.settings.workspace_dir / "holding"
    holding.mkdir()
    nested_dest = holding / "nested-reloc-job"
    w_nest.rename(nested_dest)
    shutil.rmtree(repo / ".git/worktrees/nested-reloc-job")
    with pytest.raises(ContentError, match="relocated to a nested path"):
        store.purge_worktrees(slug, clear_identities=False)
    assert not store._purge_phase_done(slug)
    assert (nested_dest / "wiki/secret.md").read_text(encoding="utf-8") == "retained-nested-data"
    shutil.rmtree(holding)
    store.purge_worktrees(slug, clear_identities=False)
    assert store._purge_phase_done(slug)
    store.clear_purge_identities(slug)
    assert ledger(store) == []

    # 73. Overlapping workspace roots: when wiki B's workspace root is configured beneath
    # wiki A's retained checkout, inventory, purge, and cleanup of wiki A all refuse removal
    # so wiki B's checkout is never recursively deleted.
    _, w_outer, _ = store.worktree(wiki, "outer-enclosing")
    nested_ws_b = w_outer / "nested-ws-b"
    nested_ws_b.mkdir()
    other_store9 = GitStore(
        type(store.settings)(**{**vars(store.settings), "workspace_dir": nested_ws_b}), store.forgejo
    )
    other_repo9 = other_store9.repo("neighbor9")
    shutil.copytree(repo, other_repo9)
    if (other_repo9 / ".git/worktrees").exists():
        shutil.rmtree(other_repo9 / ".git/worktrees")
    w_inner = nested_ws_b / "inner-job"
    other_store9.run(other_repo9, "worktree", "add", "--detach", str(w_inner), "HEAD")
    (w_inner / "keep.txt").write_text("wiki-b-data", encoding="utf-8")
    with pytest.raises(ContentError, match="encloses another wiki"):
        store.inventory_worktrees(slug)
    with pytest.raises(ContentError, match="encloses another wiki"):
        store.purge_worktrees(slug, clear_identities=False)
    assert not store._purge_phase_done(slug)
    with pytest.raises(ContentError, match="encloses another wiki"):
        store.cleanup(repo, w_outer)
    assert (w_inner / "keep.txt").read_text(encoding="utf-8") == "wiki-b-data"
    store.run(repo, "worktree", "prune")
    other_store9.cleanup(other_repo9, w_inner)
    with sqlite3.connect(store.worktree_ledger) as db, db:
        db.execute("DELETE FROM worktrees WHERE wiki='neighbor9'")
        db.execute("DELETE FROM app_worktrees WHERE wiki='neighbor9'")
        db.execute("DELETE FROM worktree_identities WHERE wiki='neighbor9'")
    shutil.rmtree(other_repo9)
    store.cleanup(repo, w_outer)
    assert not w_outer.exists()
    store.purge_worktrees(slug)
    assert ledger(store) == []

    # 74. Interrupted Git add early-initializing stub (locked='initializing' + gitdir, no
    # commondir) in a validated former workspace root recovers cleanly after workspace_dir changes.
    ws_early_v1 = tmp_path / "early-stub-v1"
    ws_early_v2 = tmp_path / "early-stub-v2"
    ws_early_v1.mkdir()
    ws_early_v2.mkdir()
    em_slug = "early-former"
    em_repo = store.repo(em_slug)
    shutil.copytree(repo, em_repo)
    if (em_repo / ".git/worktrees").exists():
        shutil.rmtree(em_repo / ".git/worktrees")
    orig_ws_em = store.settings.workspace_dir
    store.settings = type(store.settings)(**{**vars(store.settings), "workspace_dir": ws_early_v1})
    try:
        stub_work = ws_early_v1 / "early-add-job"
        store._remember_worktree(em_slug, stub_work, app_created=True)
        stub_work.mkdir(mode=0o700)
        stub_meta = em_repo / ".git/worktrees/early-add-job"
        stub_meta.mkdir(parents=True)
        (stub_meta / "locked").write_text("initializing\n", encoding="utf-8")
        (stub_meta / "gitdir").write_text(str(stub_work / ".git") + "\n", encoding="utf-8")
        store.settings = type(store.settings)(**{**vars(store.settings), "workspace_dir": ws_early_v2})
        inv_rows = store.inventory_worktrees(em_slug)
        assert [(r["root"], r["name"]) for r in inv_rows] == [(str(ws_early_v1), "early-add-job")]
        store.purge_worktrees(em_slug, clear_identities=False)
        assert store._purge_phase_done(em_slug) and not stub_work.exists()
        store.clear_purge_identities(em_slug)
    finally:
        store.settings = type(store.settings)(**{**vars(store.settings), "workspace_dir": orig_ws_em})
        shutil.rmtree(em_repo)
    assert ledger(store) == []

    # 75. Relocated foreign checkout moved beneath wiki A's checkout (while B's ledger and
    # Git backlink still name B's old path) blocks inventory, purge, and cleanup of wiki A.
    _, w_enclose_a, _ = store.worktree(wiki, "enclose-reloc-a")
    other_repo10 = store.repo("neighbor10")
    shutil.copytree(repo, other_repo10)
    if (other_repo10 / ".git/worktrees").exists():
        shutil.rmtree(other_repo10 / ".git/worktrees")
    w_foreign_b = store.settings.workspace_dir / "neighbor10-job"
    store.run(other_repo10, "worktree", "add", "--detach", str(w_foreign_b), "HEAD")
    (w_foreign_b / "keep.txt").write_text("relocated-foreign-b", encoding="utf-8")
    moved_b_inside_a = w_enclose_a / "sub" / "moved-b"
    moved_b_inside_a.parent.mkdir(parents=True)
    w_foreign_b.rename(moved_b_inside_a)
    with pytest.raises(ContentError, match="encloses another wiki"):
        store.inventory_worktrees(slug)
    with pytest.raises(ContentError, match="encloses another wiki"):
        store.purge_worktrees(slug, clear_identities=False)
    assert not store._purge_phase_done(slug)
    with pytest.raises(ContentError, match="encloses another wiki"):
        store.cleanup(repo, w_enclose_a)
    assert (moved_b_inside_a / "keep.txt").read_text(encoding="utf-8") == "relocated-foreign-b"
    # Even if hidden under a mode-000 intermediate subdir inside w_enclose_a, still refuses.
    moved_b_inside_a.parent.chmod(0o000)
    try:
        with pytest.raises(ContentError, match="unreadable|encloses another wiki|unresolved missing"):
            store.purge_worktrees(slug, clear_identities=False)
        assert not store._purge_phase_done(slug)
    finally:
        moved_b_inside_a.parent.chmod(0o700)
    moved_b_inside_a.rename(w_foreign_b)
    store.run(repo, "worktree", "prune")
    store.cleanup(other_repo10, w_foreign_b)
    with sqlite3.connect(store.worktree_ledger) as db, db:
        db.execute("DELETE FROM worktrees WHERE wiki='neighbor10'")
        db.execute("DELETE FROM app_worktrees WHERE wiki='neighbor10'")
        db.execute("DELETE FROM worktree_identities WHERE wiki='neighbor10'")
    shutil.rmtree(other_repo10)
    store.cleanup(repo, w_enclose_a)
    store.purge_worktrees(slug)
    assert ledger(store) == []

    # 76. Active managed_workspace() preview enclosing another wiki's registered workspace
    # root and checkout refuses removal on context exit, preserving the foreign checkout.
    other_repo11 = store.repo("neighbor11")
    shutil.copytree(repo, other_repo11)
    if (other_repo11 / ".git/worktrees").exists():
        shutil.rmtree(other_repo11 / ".git/worktrees")
    preview_box = []
    foreign_in_preview = []
    with pytest.raises(ContentError, match="encloses another wiki"):
        with store.managed_workspace(slug, "preview") as mw_enclose:
            preview_box.append(mw_enclose)
            nested_ws11 = mw_enclose / "ws-b11"
            nested_ws11.mkdir()
            other_store11 = GitStore(
                type(store.settings)(**{**vars(store.settings), "workspace_dir": nested_ws11}), store.forgejo
            )
            w_b11 = nested_ws11 / "job-b11"
            other_store11.run(other_repo11, "worktree", "add", "--detach", str(w_b11), "HEAD")
            (w_b11 / "keep.txt").write_text("foreign-inside-preview", encoding="utf-8")
            foreign_in_preview.append((other_store11, w_b11))
    assert (foreign_in_preview[0][1] / "keep.txt").read_text(encoding="utf-8") == "foreign-inside-preview"
    store.run(repo, "worktree", "prune")
    foreign_in_preview[0][0].cleanup(other_repo11, foreign_in_preview[0][1])
    with sqlite3.connect(store.worktree_ledger) as db, db:
        db.execute("DELETE FROM worktrees WHERE wiki='neighbor11'")
        db.execute("DELETE FROM app_worktrees WHERE wiki='neighbor11'")
        db.execute("DELETE FROM worktree_identities WHERE wiki='neighbor11'")
    shutil.rmtree(other_repo11)
    store.purge_worktrees(slug)
    assert not preview_box[0].exists() and ledger(store) == []

    # 77. Incomplete nested relocation scan (either an unreadable subdir inside a foreign
    # checkout OR an EIO error during os.listdir) refuses to certify WORKTREES_PURGED.
    other_repo12 = store.repo("neighbor12")
    shutil.copytree(repo, other_repo12)
    if (other_repo12 / ".git/worktrees").exists():
        shutil.rmtree(other_repo12 / ".git/worktrees")
    w_foreign12 = store.settings.workspace_dir / "neighbor12-host"
    store.run(other_repo12, "worktree", "add", "--detach", str(w_foreign12), "HEAD")
    _, w_hidden_a, _ = store.worktree(wiki, "hidden-under-foreign")
    (w_hidden_a / "keep.txt").write_text("hidden-wiki-a", encoding="utf-8")
    locked_box = w_foreign12 / "locked-box"
    locked_box.mkdir()
    hidden_dest = locked_box / "hidden-under-foreign"
    w_hidden_a.rename(hidden_dest)
    shutil.rmtree(repo / ".git/worktrees/hidden-under-foreign")
    locked_box.chmod(0o000)
    try:
        with pytest.raises(ContentError, match="unreadable directory"):
            store.purge_worktrees(slug, clear_identities=False)
        assert not store._purge_phase_done(slug)
    finally:
        locked_box.chmod(0o700)
    # Also test EIO raised by os.listdir during nested scan:
    real_listdir_eio = os.listdir
    target_box_st = locked_box.lstat()

    def eio_on_locked_box(arg):
        if isinstance(arg, int):
            st = os.fstat(arg)
            if (st.st_dev, st.st_ino) == (target_box_st.st_dev, target_box_st.st_ino):
                raise OSError(errno.EIO, "Synthetic I/O error")
        return real_listdir_eio(arg)

    with monkeypatch.context() as patch:
        patch.setattr(os, "listdir", eio_on_locked_box)
        with pytest.raises(ContentError, match="Could not scan workspace"):
            store.purge_worktrees(slug, clear_identities=False)
    assert not store._purge_phase_done(slug)
    assert (hidden_dest / "keep.txt").read_text(encoding="utf-8") == "hidden-wiki-a"
    shutil.rmtree(locked_box)
    store.run(repo, "worktree", "prune")
    store.cleanup(other_repo12, w_foreign12)
    with sqlite3.connect(store.worktree_ledger) as db, db:
        db.execute("DELETE FROM worktrees WHERE wiki='neighbor12'")
        db.execute("DELETE FROM app_worktrees WHERE wiki='neighbor12'")
        db.execute("DELETE FROM worktree_identities WHERE wiki='neighbor12'")
    shutil.rmtree(other_repo12)
    store.purge_worktrees(slug)
    assert ledger(store) == []

    # 78. Pre-upgrade v6.2.4 inventory-backfilled Git checkout (worktrees row only, no
    # worktree_identities and no app_worktrees) relocated under holding/ with pruned admin
    # registration blocks WORKTREES_PURGED instead of retiring without reconciliation.
    _, w_v624_inv, _ = store.worktree(wiki, "v624-inv-only")
    with sqlite3.connect(store.worktree_ledger) as db, db:
        db.execute("DELETE FROM worktree_identities WHERE name='v624-inv-only'")
        db.execute("DELETE FROM app_worktrees WHERE name='v624-inv-only'")
    holding_inv = store.settings.workspace_dir / "holding-v624"
    holding_inv.mkdir()
    reloc_inv = holding_inv / "v624-inv-only"
    w_v624_inv.rename(reloc_inv)
    store.run(repo, "worktree", "prune")
    with pytest.raises(ContentError, match="missing without identity proof"):
        store.purge_worktrees(slug, clear_identities=False)
    assert not store._purge_phase_done(slug)
    assert (reloc_inv / ".git").is_file()
    shutil.rmtree(holding_inv)
    with sqlite3.connect(store.worktree_ledger) as db, db:
        db.execute("DELETE FROM worktrees WHERE name='v624-inv-only'")
    store.purge_worktrees(slug)
    assert ledger(store) == []

    # 79. Interrupted Git add with a numbered admin directory (`common1` for a second checkout
    # named `common` in another recorded workspace root) recovers cleanly in both inventory and purge.
    ws_num_v1 = tmp_path / "num-stub-v1"
    ws_num_v2 = tmp_path / "num-stub-v2"
    ws_num_v1.mkdir()
    ws_num_v2.mkdir()
    num_slug = "numbered-stub"
    num_repo = store.repo(num_slug)
    shutil.copytree(repo, num_repo)
    if (num_repo / ".git/worktrees").exists():
        shutil.rmtree(num_repo / ".git/worktrees")
    orig_ws_num = store.settings.workspace_dir
    store.settings = type(store.settings)(**{**vars(store.settings), "workspace_dir": ws_num_v1})
    try:
        w_common1 = ws_num_v1 / "common"
        store.run(num_repo, "worktree", "add", "--detach", str(w_common1), "HEAD")
        store.settings = type(store.settings)(**{**vars(store.settings), "workspace_dir": ws_num_v2})
        w_common2 = ws_num_v2 / "common"
        store._remember_worktree(num_slug, w_common2, app_created=True)
        w_common2.mkdir(mode=0o700)
        stub_meta1 = num_repo / ".git/worktrees/common1"
        stub_meta1.mkdir(parents=True)
        (stub_meta1 / "locked").write_text("initializing\n", encoding="utf-8")
        (stub_meta1 / "gitdir").write_text(str(w_common2 / ".git") + "\n", encoding="utf-8")
        inv_num = store.inventory_worktrees(num_slug)
        assert {(r["root"], r["name"]) for r in inv_num} == {
            (str(ws_num_v1), "common"),
            (str(ws_num_v2), "common"),
        }
        store.purge_worktrees(num_slug, clear_identities=False)
        assert store._purge_phase_done(num_slug) and not w_common1.exists() and not w_common2.exists()
        store.clear_purge_identities(num_slug)
    finally:
        store.settings = type(store.settings)(**{**vars(store.settings), "workspace_dir": orig_ws_num})
        shutil.rmtree(num_repo)
    assert ledger(store) == []

    # 80. Mode-000 target enclosing a relocated foreign checkout refuses cleanup() without
    # modifying permissions or deleting the foreign checkout.
    other_repo13 = store.repo("neighbor13")
    shutil.copytree(repo, other_repo13)
    if (other_repo13 / ".git/worktrees").exists():
        shutil.rmtree(other_repo13 / ".git/worktrees")
    _, w_m0_outer, _ = store.worktree(wiki, "m0-outer")
    w_m0_inner = store.settings.workspace_dir / "neighbor13-inner"
    store.run(other_repo13, "worktree", "add", "--detach", str(w_m0_inner), "HEAD")
    (w_m0_inner / "retained.txt").write_text("keep-m0-foreign", encoding="utf-8")
    moved_m0_inner = w_m0_outer / "moved-inner"
    w_m0_inner.rename(moved_m0_inner)
    w_m0_outer.chmod(0o000)
    try:
        with pytest.raises(ContentError, match="unreadable|encloses another wiki"):
            store.cleanup(repo, w_m0_outer)
        assert stat.S_IMODE(w_m0_outer.lstat().st_mode) == 0o000
    finally:
        w_m0_outer.chmod(0o700)
    assert (moved_m0_inner / "retained.txt").read_text(encoding="utf-8") == "keep-m0-foreign"
    moved_m0_inner.rename(w_m0_inner)
    store.run(repo, "worktree", "prune")
    store.cleanup(other_repo13, w_m0_inner)
    with sqlite3.connect(store.worktree_ledger) as db, db:
        db.execute("DELETE FROM worktrees WHERE wiki='neighbor13'")
        db.execute("DELETE FROM app_worktrees WHERE wiki='neighbor13'")
        db.execute("DELETE FROM worktree_identities WHERE wiki='neighbor13'")
    shutil.rmtree(other_repo13)
    store.cleanup(repo, w_m0_outer)
    store.purge_worktrees(slug)

    # 81. Legacy inventory-only foreign checkout (worktrees row only) moved beneath an
    # unreadable subdirectory of another wiki's checkout blocks purge and is preserved.
    other_repo14 = store.repo("neighbor14")
    shutil.copytree(repo, other_repo14)
    if (other_repo14 / ".git/worktrees").exists():
        shutil.rmtree(other_repo14 / ".git/worktrees")
    _, w_leg_outer, _ = store.worktree(wiki, "leg-outer")
    w_leg_inner = store.settings.workspace_dir / "neighbor14-inner"
    store.run(other_repo14, "worktree", "add", "--detach", str(w_leg_inner), "HEAD")
    (w_leg_inner / "retained.txt").write_text("keep-legacy-foreign", encoding="utf-8")
    with sqlite3.connect(store.worktree_ledger) as db, db:
        db.execute("DELETE FROM worktree_identities WHERE name='neighbor14-inner'")
        db.execute("DELETE FROM app_worktrees WHERE name='neighbor14-inner'")
    sub_box = w_leg_outer / "sub"
    sub_box.mkdir()
    moved_leg_inner = sub_box / "moved"
    w_leg_inner.rename(moved_leg_inner)
    sub_box.chmod(0o000)
    try:
        with pytest.raises(ContentError, match="unreadable|encloses another wiki|unresolved missing"):
            store.purge_worktrees(slug, clear_identities=False)
        assert not store._purge_phase_done(slug)
    finally:
        sub_box.chmod(0o700)
    assert (moved_leg_inner / "retained.txt").read_text(encoding="utf-8") == "keep-legacy-foreign"
    moved_leg_inner.rename(w_leg_inner)
    store.run(repo, "worktree", "prune")
    store.cleanup(other_repo14, w_leg_inner)
    with sqlite3.connect(store.worktree_ledger) as db, db:
        db.execute("DELETE FROM worktrees WHERE wiki='neighbor14'")
        db.execute("DELETE FROM app_worktrees WHERE wiki='neighbor14'")
        db.execute("DELETE FROM worktree_identities WHERE wiki='neighbor14'")
    shutil.rmtree(other_repo14)
    store.cleanup(repo, w_leg_outer)
    store.purge_worktrees(slug)

    # 82. Legacy numbered names (`sample` vs `sample1`) stay distinct: an unmodified `sample1`
    # admin entry cannot excuse retiring a missing relocated `sample` legacy row.
    _, w_num_a, _ = store.worktree(wiki, "sample")
    (w_num_a / "retained.txt").write_text("keep-sample", encoding="utf-8")
    with sqlite3.connect(store.worktree_ledger) as db, db:
        db.execute("DELETE FROM worktree_identities WHERE name='sample'")
        db.execute("DELETE FROM app_worktrees WHERE name='sample'")
    _, w_num_b, _ = store.worktree(wiki, "sample1")
    holding_num = store.settings.workspace_dir / "holding-num"
    holding_num.mkdir()
    moved_num_a = holding_num / "moved"
    w_num_a.rename(moved_num_a)
    store.run(repo, "worktree", "prune")
    with pytest.raises(ContentError, match="missing without identity proof"):
        store.purge_worktrees(slug, clear_identities=False)
    assert not store._purge_phase_done(slug) and (moved_num_a / "retained.txt").is_file()
    shutil.rmtree(holding_num)
    with sqlite3.connect(store.worktree_ledger) as db, db:
        db.execute("DELETE FROM worktrees WHERE name='sample'")
    store.cleanup(repo, w_num_b)
    store.purge_worktrees(slug)

    # 83. Unreadable `.git` file inside a relocated legacy checkout (dangling admin entry,
    # no worktrees row) blocks WORKTREES_PURGED instead of being swallowed by the nested scan.
    _, w_chmod_git, _ = store.worktree(wiki, "legacy-chmod-git")
    (w_chmod_git / "retained.txt").write_text("keep-chmod-git", encoding="utf-8")
    with sqlite3.connect(store.worktree_ledger) as db, db:
        db.execute("DELETE FROM worktrees WHERE name='legacy-chmod-git'")
        db.execute("DELETE FROM worktree_identities WHERE name='legacy-chmod-git'")
        db.execute("DELETE FROM app_worktrees WHERE name='legacy-chmod-git'")
    holding_cg = store.settings.workspace_dir / "holding-cg"
    holding_cg.mkdir()
    dest_cg = holding_cg / "moved"
    w_chmod_git.rename(dest_cg)
    (dest_cg / ".git").chmod(0o000)
    try:
        with pytest.raises(ContentError, match="unreadable Git metadata"):
            store.purge_worktrees(slug, clear_identities=False)
        assert not store._purge_phase_done(slug) and (dest_cg / "retained.txt").is_file()
    finally:
        (dest_cg / ".git").chmod(0o600)
    shutil.rmtree(holding_cg)
    store.run(repo, "worktree", "prune")
    store.purge_worktrees(slug)

    # 84. Positive `worktree_identities` row retained after a rollback-era cleanup removed the
    # `worktrees` row still triggers nested relocation reconciliation and blocks WORKTREES_PURGED.
    _, w_rb_ret, _ = store.worktree(wiki, "rb-retained-id")
    (w_rb_ret / "retained.txt").write_text("keep-rb-retained", encoding="utf-8")
    holding_rb = store.settings.workspace_dir / "holding-rb-ret"
    holding_rb.mkdir()
    dest_rb = holding_rb / "moved"
    w_rb_ret.rename(dest_rb)
    store.run(repo, "worktree", "prune")
    with sqlite3.connect(store.worktree_ledger) as db, db:
        # Simulate v6.2.4 cleanup deleting worktrees + app_worktrees while leaving worktree_identities.
        db.execute("DELETE FROM worktrees WHERE name='rb-retained-id'")
        db.execute("DELETE FROM app_worktrees WHERE name='rb-retained-id'")
    with pytest.raises(ContentError, match="relocated to a nested path"):
        store.purge_worktrees(slug, ["rb-retained-id"], clear_identities=False)
    assert not store._purge_phase_done(slug) and (dest_rb / "retained.txt").is_file()
    shutil.rmtree(holding_rb)
    store.purge_worktrees(slug, ["rb-retained-id"])

    # 85. Unsealed pre-upgrade `app_worktrees` row (crashed before `_seal_app_worktree`, no
    # early-initializing stub) whose checkout was moved, `.git`-stripped, and pruned blocks
    # WORKTREES_PURGED instead of retiring without identity proof.
    _, w_unsealed_mv, _ = store.worktree(wiki, "v624-unsealed-moved")
    (w_unsealed_mv / "retained.txt").write_text("keep-unsealed-moved", encoding="utf-8")
    with sqlite3.connect(store.worktree_ledger) as db, db:
        db.execute("DELETE FROM worktree_identities WHERE name='v624-unsealed-moved'")
        db.execute(
            "UPDATE app_worktrees SET work_dev=NULL, work_ino=NULL, gitfile_ino=NULL, gitfile_ctime_ns=NULL "
            "WHERE name='v624-unsealed-moved'"
        )
    holding_us = store.settings.workspace_dir / "holding-unsealed"
    holding_us.mkdir()
    dest_us = holding_us / "moved"
    w_unsealed_mv.rename(dest_us)
    (dest_us / ".git").unlink()
    store.run(repo, "worktree", "prune")
    with pytest.raises(ContentError, match="missing without identity proof"):
        store.purge_worktrees(slug, clear_identities=False)
    assert not store._purge_phase_done(slug) and (dest_us / "retained.txt").is_file()
    shutil.rmtree(holding_us)
    with sqlite3.connect(store.worktree_ledger) as db, db:
        db.execute("DELETE FROM worktrees WHERE name='v624-unsealed-moved'")
        db.execute("DELETE FROM app_worktrees WHERE name='v624-unsealed-moved'")
    store.purge_worktrees(slug)
    assert ledger(store) == []

    # 86. Legacy inventory-only foreign checkout moved into an unreadable subdirectory of
    # another wiki's checkout AND replaced by an ordinary dummy directory at its old recorded
    # path still sets has_missing_foreign and blocks cleanup/purge.
    other_repo15 = store.repo("neighbor15")
    shutil.copytree(repo, other_repo15)
    if (other_repo15 / ".git/worktrees").exists():
        shutil.rmtree(other_repo15 / ".git/worktrees")
    _, w_dummy_outer, _ = store.worktree(wiki, "dummy-outer")
    w_dummy_inner = store.settings.workspace_dir / "neighbor15-inner"
    store.run(other_repo15, "worktree", "add", "--detach", str(w_dummy_inner), "HEAD")
    (w_dummy_inner / "retained.txt").write_text("keep-dummy-foreign", encoding="utf-8")
    with sqlite3.connect(store.worktree_ledger) as db, db:
        db.execute("DELETE FROM worktree_identities WHERE name='neighbor15-inner'")
        db.execute("DELETE FROM app_worktrees WHERE name='neighbor15-inner'")
    sub_dummy = w_dummy_outer / "sub"
    sub_dummy.mkdir()
    moved_dummy_inner = sub_dummy / "moved"
    w_dummy_inner.rename(moved_dummy_inner)
    # Place an ordinary dummy directory at neighbor15's old recorded path:
    w_dummy_inner.mkdir()
    sub_dummy.chmod(0o000)
    try:
        with pytest.raises(ContentError, match="unreadable|encloses another wiki|unresolved missing"):
            store.cleanup(repo, w_dummy_outer)
        with pytest.raises(ContentError, match="unreadable|encloses another wiki|unresolved missing"):
            store.purge_worktrees(slug, clear_identities=False)
        assert not store._purge_phase_done(slug)
    finally:
        sub_dummy.chmod(0o700)
    assert (moved_dummy_inner / "retained.txt").read_text(encoding="utf-8") == "keep-dummy-foreign"
    w_dummy_inner.rmdir()
    moved_dummy_inner.rename(w_dummy_inner)
    store.run(repo, "worktree", "prune")
    store.cleanup(other_repo15, w_dummy_inner)
    with sqlite3.connect(store.worktree_ledger) as db, db:
        db.execute("DELETE FROM worktrees WHERE wiki='neighbor15'")
        db.execute("DELETE FROM app_worktrees WHERE wiki='neighbor15'")
        db.execute("DELETE FROM worktree_identities WHERE wiki='neighbor15'")
    shutil.rmtree(other_repo15)
    store.cleanup(repo, w_dummy_outer)
    store.purge_worktrees(slug)

    # 87. One moved checkout (`sample1 -> live`) cannot discharge two legacy inventory-only
    # obligations (`sample` and `sample1`).
    _, w_dup_a, _ = store.worktree(wiki, "dup-sample")
    _, w_dup_b, _ = store.worktree(wiki, "dup-sample1")
    (w_dup_a / "retained.txt").write_text("keep-dup-a", encoding="utf-8")
    with sqlite3.connect(store.worktree_ledger) as db, db:
        db.execute("DELETE FROM worktree_identities WHERE name IN ('dup-sample', 'dup-sample1')")
        db.execute("DELETE FROM app_worktrees WHERE name IN ('dup-sample', 'dup-sample1')")
    holding_dup = store.settings.workspace_dir / "holding-dup"
    holding_dup.mkdir()
    moved_dup_a = holding_dup / "moved"
    w_dup_a.rename(moved_dup_a)
    store.run(repo, "worktree", "prune")
    live_dup_b = store.settings.workspace_dir / "dup-live"
    store.run(repo, "worktree", "move", str(w_dup_b), str(live_dup_b))
    with pytest.raises(ContentError, match="missing without identity proof"):
        store.purge_worktrees(slug, clear_identities=False)
    assert not store._purge_phase_done(slug) and (moved_dup_a / "retained.txt").is_file()
    shutil.rmtree(holding_dup)
    store.cleanup(repo, live_dup_b)
    with sqlite3.connect(store.worktree_ledger) as db, db:
        db.execute("DELETE FROM worktrees WHERE name IN ('dup-sample', 'dup-sample1')")
    store.purge_worktrees(slug)

    # 88. Relative `.git` pointer (`worktree.useRelativePaths=true`) moved one directory deeper
    # into holding/ while its dangling admin entry still exists (no worktrees row) blocks
    # WORKTREES_PURGED instead of missing own_wt_dir.
    _, w_rel_ptr, _ = store.worktree(wiki, "rel-ptr-job")
    (w_rel_ptr / "retained.txt").write_text("keep-rel-ptr", encoding="utf-8")
    rel_gitdir = os.path.relpath(repo / ".git/worktrees/rel-ptr-job", w_rel_ptr)
    (w_rel_ptr / ".git").write_text(f"gitdir: {rel_gitdir}\n", encoding="utf-8")
    with sqlite3.connect(store.worktree_ledger) as db, db:
        db.execute("DELETE FROM worktrees WHERE name='rel-ptr-job'")
        db.execute("DELETE FROM worktree_identities WHERE name='rel-ptr-job'")
        db.execute("DELETE FROM app_worktrees WHERE name='rel-ptr-job'")
    holding_rel = store.settings.workspace_dir / "holding-rel"
    holding_rel.mkdir()
    dest_rel = holding_rel / "moved"
    w_rel_ptr.rename(dest_rel)
    with pytest.raises(ContentError, match="unresolved relative Git pointer"):
        store.purge_worktrees(slug, clear_identities=False)
    assert not store._purge_phase_done(slug) and (dest_rel / "retained.txt").is_file()
    shutil.rmtree(holding_rel)
    store.run(repo, "worktree", "prune")
    store.purge_worktrees(slug)
    assert ledger(store) == []

    # 89. Pre-upgrade v6.2.4 foreign preview (worktrees row only, no inode/Git/marker) moved
    # beneath wiki A's checkout blocks BOTH cleanup() and purge_worktrees() without deleting it.
    _, w_prev_outer, _ = store.worktree(wiki, "prev-outer-a")
    foreign_prev = store.settings.workspace_dir / f"preview-{'f' * 32}"
    foreign_prev.mkdir()
    (foreign_prev / "retained.txt").write_text("keep-foreign-v624-preview", encoding="utf-8")
    store._remember_worktree("neighbor16", foreign_prev)
    moved_foreign_prev = w_prev_outer / "moved-foreign-preview"
    foreign_prev.rename(moved_foreign_prev)
    with pytest.raises(ContentError, match="unresolved missing checkout"):
        store.cleanup(repo, w_prev_outer)
    with pytest.raises(ContentError, match="unresolved missing checkout"):
        store.purge_worktrees(slug, clear_identities=False)
    assert not store._purge_phase_done(slug)
    assert (moved_foreign_prev / "retained.txt").read_text(encoding="utf-8") == "keep-foreign-v624-preview"
    shutil.rmtree(moved_foreign_prev)
    with sqlite3.connect(store.worktree_ledger) as db, db:
        db.execute("DELETE FROM worktrees WHERE wiki='neighbor16'")
    store.cleanup(repo, w_prev_outer)
    store.purge_worktrees(slug)

    # 90. Reusing a Git admin name (`sample` moved to holding + pruned, then fresh `sample`
    # created and moved to `live`) cannot discharge the original inventory-only `sample` row.
    _, w_reuse_a, _ = store.worktree(wiki, "reuse-sample")
    (w_reuse_a / "retained.txt").write_text("keep-orig-reuse-sample", encoding="utf-8")
    with sqlite3.connect(store.worktree_ledger) as db, db:
        db.execute("DELETE FROM worktree_identities WHERE name='reuse-sample'")
        db.execute("DELETE FROM app_worktrees WHERE name='reuse-sample'")
    holding_rs = store.settings.workspace_dir / "holding-rs"
    holding_rs.mkdir()
    moved_rs = holding_rs / "moved"
    w_reuse_a.rename(moved_rs)
    store.run(repo, "worktree", "prune")
    subprocess.run(
        ["git", "worktree", "add", "--detach", str(w_reuse_a), "HEAD"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    live_rs = store.settings.workspace_dir / "reuse-live"
    store.run(repo, "worktree", "move", str(w_reuse_a), str(live_rs))
    with pytest.raises(ContentError, match="missing without identity proof"):
        store.purge_worktrees(slug, clear_identities=False)
    assert not store._purge_phase_done(slug) and (moved_rs / "retained.txt").is_file()
    shutil.rmtree(holding_rs)
    store.cleanup(repo, live_rs)
    with sqlite3.connect(store.worktree_ledger) as db, db:
        db.execute("DELETE FROM worktrees WHERE name='reuse-sample'")
    store.purge_worktrees(slug)

    # 91. Unreadable foreign Git admin `gitdir` backlink + unreadable `holder/` beneath wiki A's
    # checkout sets has_missing_foreign / has_unproven_missing_foreign and blocks cleanup().
    other_repo17 = store.repo("neighbor17")
    shutil.copytree(repo, other_repo17)
    if (other_repo17 / ".git/worktrees").exists():
        shutil.rmtree(other_repo17 / ".git/worktrees")
    _, w_back_outer, _ = store.worktree(wiki, "backlink-outer")
    holder17 = w_back_outer / "holder"
    holder17.mkdir()
    w_back_inner = holder17 / "neighbor17-git"
    subprocess.run(
        ["git", "worktree", "add", "--detach", str(w_back_inner), "HEAD"],
        cwd=other_repo17,
        check=True,
        capture_output=True,
    )
    (w_back_inner / "retained.txt").write_text("keep-unreadable-backlink", encoding="utf-8")
    gitdir17 = other_repo17 / ".git/worktrees/neighbor17-git/gitdir"
    gitdir17.chmod(0o000)
    holder17.chmod(0o000)
    try:
        with pytest.raises(ContentError, match="unresolved missing checkout|unreadable subdirectory"):
            store.cleanup(repo, w_back_outer)
    finally:
        gitdir17.chmod(0o600)
        holder17.chmod(0o700)
    assert (w_back_inner / "retained.txt").read_text(encoding="utf-8") == "keep-unreadable-backlink"
    shutil.rmtree(other_repo17)
    shutil.rmtree(holder17)
    store.cleanup(repo, w_back_outer)
    store.purge_worktrees(slug)
    assert ledger(store) == []

    # 92. File-only pre-upgrade foreign preview moved directly to another wiki's catalog-only
    # job path is refused by BOTH inventory_worktrees() and purge_worktrees() before stamping.
    foreign_file_prev = store.settings.workspace_dir / f"preview-{'e' * 32}"
    foreign_file_prev.mkdir()
    (foreign_file_prev / "only-file.txt").write_text("foreign-file-only", encoding="utf-8")
    store._remember_worktree("neighbor18", foreign_file_prev)
    cat_target = store.settings.workspace_dir / "cat-foreign-file-only"
    foreign_file_prev.rename(cat_target)
    with pytest.raises(ContentError, match="Cannot adopt unproven workspace directory"):
        store.inventory_worktrees(slug, ["cat-foreign-file-only"])
    with pytest.raises(ContentError, match="Cannot adopt unproven workspace directory"):
        store.purge_worktrees(slug, ["cat-foreign-file-only"], clear_identities=False)
    assert not (cat_target / ".wiki-hub-workspace").exists()
    assert (cat_target / "only-file.txt").read_text(encoding="utf-8") == "foreign-file-only"
    shutil.rmtree(cat_target)
    with sqlite3.connect(store.worktree_ledger) as db, db:
        db.execute("DELETE FROM worktrees WHERE wiki='neighbor18'")
    store.purge_worktrees(slug)

    # 93. Dangling Git registration for absent legacy inventory-only row whose checkout was
    # moved under holding/ and `.git`-stripped blocks WORKTREES_PURGED instead of retiring.
    _, w_dang_leg, _ = store.worktree(wiki, "dangling-leg-strip")
    (w_dang_leg / "retained.txt").write_text("keep-dangling-leg", encoding="utf-8")
    with sqlite3.connect(store.worktree_ledger) as db, db:
        db.execute("DELETE FROM worktree_identities WHERE name='dangling-leg-strip'")
        db.execute("DELETE FROM app_worktrees WHERE name='dangling-leg-strip'")
    holding_dl = store.settings.workspace_dir / "holding-dl"
    holding_dl.mkdir()
    dest_dl = holding_dl / "moved"
    w_dang_leg.rename(dest_dl)
    (dest_dl / ".git").unlink()
    with pytest.raises(ContentError, match="missing without identity proof"):
        store.purge_worktrees(slug, clear_identities=False)
    assert not store._purge_phase_done(slug) and (dest_dl / "retained.txt").is_file()
    shutil.rmtree(holding_dl)
    store.run(repo, "worktree", "prune")
    with sqlite3.connect(store.worktree_ledger) as db, db:
        db.execute("DELETE FROM worktrees WHERE name='dangling-leg-strip'")
    store.purge_worktrees(slug)

    # 94. prune_stale_worktree_metadata() refuses to prune a mid-checkout initializing stub
    # (or mark CLEANED) when the partial checkout was moved under holding/.
    _, w_mid_prune, _ = store.worktree(wiki, "mid-prune-reloc")
    (w_mid_prune / "partial.txt").write_text("keep-mid-prune", encoding="utf-8")
    meta_mp = repo / ".git/worktrees/mid-prune-reloc"
    (meta_mp / "locked").write_text("initializing\n", encoding="utf-8")
    if (meta_mp / "index").exists():
        (meta_mp / "index").unlink()
    (meta_mp / "index.lock").write_text("", encoding="utf-8")
    with sqlite3.connect(store.worktree_ledger) as db, db:
        db.execute(
            "UPDATE app_worktrees SET work_dev=NULL, work_ino=NULL, gitfile_ino=NULL, gitfile_ctime_ns=NULL "
            "WHERE name='mid-prune-reloc'"
        )
    holding_mp = store.settings.workspace_dir / "holding-mp"
    holding_mp.mkdir()
    dest_mp = holding_mp / "mid-prune-reloc"
    w_mid_prune.rename(dest_mp)
    pruned_mp = store.prune_stale_worktree_metadata(slug, {"mid-prune-reloc"})
    assert pruned_mp == [] and meta_mp.is_dir()
    with pytest.raises(ContentError, match="relocated to a nested path"):
        store.purge_worktrees(slug, clear_identities=False)
    assert not store._purge_phase_done(slug) and (dest_mp / "partial.txt").is_file()
    shutil.rmtree(holding_mp)
    store.run(repo, "worktree", "prune")
    store.purge_worktrees(slug)

    # 95. (a) Readable foreign Git registration (no ledger row) moved beneath wiki A's checkout
    # and `.git`-stripped blocks cleanup/purge; (b) transient EIO on target.lstat() propagates.
    other_repo19 = store.repo("neighbor19")
    shutil.copytree(repo, other_repo19)
    if (other_repo19 / ".git/worktrees").exists():
        shutil.rmtree(other_repo19 / ".git/worktrees")
    _, w_fgit_outer, _ = store.worktree(wiki, "fgit-outer")
    w_fgit_inner = store.settings.workspace_dir / "neighbor19-pure-git"
    subprocess.run(
        ["git", "worktree", "add", "--detach", str(w_fgit_inner), "HEAD"],
        cwd=other_repo19,
        check=True,
        capture_output=True,
    )
    (w_fgit_inner / "retained.txt").write_text("keep-pure-git-stripped", encoding="utf-8")
    dest_fgit = w_fgit_outer / "moved-pure-git"
    w_fgit_inner.rename(dest_fgit)
    (dest_fgit / ".git").unlink()
    with pytest.raises(ContentError, match="unresolved missing checkout"):
        store.cleanup(repo, w_fgit_outer)
    with pytest.raises(ContentError, match="unresolved missing checkout"):
        store.purge_worktrees(slug, clear_identities=False)
    assert (dest_fgit / "retained.txt").read_text(encoding="utf-8") == "keep-pure-git-stripped"
    shutil.rmtree(other_repo19)
    shutil.rmtree(dest_fgit)
    # Transient EIO on lifecycle._directory(target) propagates as ContentError:
    real_dir_fn = lifecycle._directory

    def eio_on_target(path):
        if Path(path).name == "fgit-outer":
            raise OSError(errno.EIO, "Synthetic target EIO")
        return real_dir_fn(path)

    other_repo20 = store.repo("neighbor20")
    shutil.copytree(repo, other_repo20)
    if (other_repo20 / ".git/worktrees").exists():
        shutil.rmtree(other_repo20 / ".git/worktrees")
    try:
        with monkeypatch.context() as patch:
            patch.setattr(lifecycle, "_directory", eio_on_target)
            with pytest.raises(ContentError, match="Could not inspect working copy"):
                store.cleanup(repo, w_fgit_outer)
    finally:
        shutil.rmtree(other_repo20)
    store.cleanup(repo, w_fgit_outer)
    store.purge_worktrees(slug)

    # 96. TimeoutExpired during `worktree add` before Git creates checkout or admin dir drops
    # the tentative reservation so retrying the same name and purge both succeed cleanly.
    w_to_clean = store.settings.workspace_dir / "timeout-before-create"
    with monkeypatch.context() as patch:
        patch.setattr(
            "wiki_hub.gitstore.subprocess.run",
            lambda *_a, **_k: (_ for _ in ()).throw(subprocess.TimeoutExpired(["git", "worktree", "add"], 120)),
        )
        with pytest.raises(GitError):
            store.run(repo, "worktree", "add", "--detach", str(w_to_clean), "HEAD")
    assert not w_to_clean.exists() and ledger(store) == []
    # Retrying the same job name succeeds immediately:
    store.run(repo, "worktree", "add", "--detach", str(w_to_clean), "HEAD")
    assert w_to_clean.is_dir()
    store.cleanup(repo, w_to_clean)
    store.purge_worktrees(slug)
    assert ledger(store) == []

    # 97. (a) Unbound dangling Git registration (no ledger row) whose relocated checkout lost
    # `.git` fails closed without recording WORKTREES_PURGED; (b) unsealed mid-checkout stub
    # without a positive identity is NOT pruned or marked CLEANED by prune_stale_worktree_metadata.
    w_unbound_dang = store.settings.workspace_dir / "unbound-dangling-git"
    subprocess.run(
        ["git", "worktree", "add", "--detach", str(w_unbound_dang), "HEAD"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    (w_unbound_dang / "retained.txt").write_text("keep-unbound-dangling", encoding="utf-8")
    holding_ud = store.settings.workspace_dir / "holding-ud"
    holding_ud.mkdir()
    dest_ud = holding_ud / "moved"
    w_unbound_dang.rename(dest_ud)
    (dest_ud / ".git").unlink()
    with pytest.raises(ContentError, match="Dangling Git worktree registration is missing without identity proof"):
        store.purge_worktrees(slug, clear_identities=False)
    assert not store._purge_phase_done(slug) and (dest_ud / "retained.txt").is_file()
    shutil.rmtree(holding_ud)
    store.run(repo, "worktree", "prune")
    store.purge_worktrees(slug)

    _, w_mid_noid, _ = store.worktree(wiki, "mid-stub-no-id")
    (w_mid_noid / "partial.txt").write_text("keep-mid-no-id", encoding="utf-8")
    meta_mn = repo / ".git/worktrees/mid-stub-no-id"
    (meta_mn / "locked").write_text("initializing\n", encoding="utf-8")
    if (meta_mn / "index").exists():
        (meta_mn / "index").unlink()
    (meta_mn / "index.lock").write_text("", encoding="utf-8")
    with sqlite3.connect(store.worktree_ledger) as db, db:
        db.execute("DELETE FROM worktree_identities WHERE name='mid-stub-no-id'")
        db.execute(
            "UPDATE app_worktrees SET work_dev=NULL, work_ino=NULL, gitfile_ino=NULL, gitfile_ctime_ns=NULL "
            "WHERE name='mid-stub-no-id'"
        )
    holding_mn = store.settings.workspace_dir / "holding-mn"
    holding_mn.mkdir()
    dest_mn = holding_mn / "moved"
    w_mid_noid.rename(dest_mn)
    (dest_mn / ".git").unlink()
    assert store.prune_stale_worktree_metadata(slug, {"mid-stub-no-id"}) == []
    assert meta_mn.is_dir()
    with pytest.raises(ContentError, match="missing without identity proof"):
        store.purge_worktrees(slug, clear_identities=False)
    assert not store._purge_phase_done(slug) and (dest_mn / "partial.txt").is_file()
    shutil.rmtree(holding_mn)
    shutil.rmtree(meta_mn)
    with sqlite3.connect(store.worktree_ledger) as db, db:
        db.execute("DELETE FROM worktrees WHERE name='mid-stub-no-id'")
        db.execute("DELETE FROM app_worktrees WHERE name='mid-stub-no-id'")
    store.purge_worktrees(slug)

    # 98. When inode generation is unavailable (simulated via work_gen=NULL / _dir_generation=None),
    # a relocated managed workspace whose marker was stripped still blocks BOTH foreign cleanup/purge
    # AND own-wiki WORKTREES_PURGED.
    with monkeypatch.context() as patch:
        patch.setattr(lifecycle, "_dir_generation", lambda _fd: None)
        _, w_nogen_outer, _ = store.worktree(wiki, "nogen-outer")
        with pytest.raises(ContentError, match="moved or missing"):
            with store.managed_workspace("neighbor21", "preview") as foreign_nogen:
                (foreign_nogen / "retained.txt").write_text("keep-foreign-nogen", encoding="utf-8")
                (foreign_nogen / ".wiki-hub-workspace").unlink()
                moved_foreign_nogen = w_nogen_outer / "moved-foreign-nogen"
                foreign_nogen.rename(moved_foreign_nogen)
                with pytest.raises(ContentError, match="encloses another wiki"):
                    store.cleanup(repo, w_nogen_outer)
                with pytest.raises(ContentError, match="encloses another wiki"):
                    store.purge_worktrees(slug, clear_identities=False)
                assert not store._purge_phase_done(slug)
                assert (moved_foreign_nogen / "retained.txt").read_text(encoding="utf-8") == "keep-foreign-nogen"
                shutil.rmtree(moved_foreign_nogen)
        with sqlite3.connect(store.worktree_ledger) as db, db:
            db.execute("DELETE FROM worktrees WHERE wiki='neighbor21'")
            db.execute("DELETE FROM app_worktrees WHERE wiki='neighbor21'")
            db.execute("DELETE FROM worktree_identities WHERE wiki='neighbor21'")
        store.cleanup(repo, w_nogen_outer)
        store.purge_worktrees(slug)

        holding_ng = store.settings.workspace_dir / "holding-ng"
        holding_ng.mkdir()
        with pytest.raises(ContentError, match="moved or missing"):
            with store.managed_workspace(slug, "preview") as own_nogen:
                (own_nogen / "retained.txt").write_text("keep-own-nogen", encoding="utf-8")
                (own_nogen / ".wiki-hub-workspace").unlink()
                moved_own_nogen = holding_ng / "moved-own-nogen"
                own_nogen.rename(moved_own_nogen)
                with pytest.raises(ContentError, match="relocated to a nested path"):
                    store.purge_worktrees(slug, clear_identities=False)
                assert not store._purge_phase_done(slug)
                assert (moved_own_nogen / "retained.txt").read_text(encoding="utf-8") == "keep-own-nogen"
                shutil.rmtree(holding_ng)
        store.purge_worktrees(slug)

    # 99. Stub pruning scans descendants of other live checkouts of the same wiki (exempting only
    # the live checkout's own `.git` pointer) so a partial checkout moved beneath a live checkout
    # cannot be pruned or marked CLEANED.
    _, w_live_parent, _ = store.worktree(wiki, "live-parent-own")
    _, w_mid_nested, _ = store.worktree(wiki, "mid-nested-under-live")
    (w_mid_nested / "partial.txt").write_text("keep-under-live", encoding="utf-8")
    meta_nl = repo / ".git/worktrees/mid-nested-under-live"
    (meta_nl / "locked").write_text("initializing\n", encoding="utf-8")
    if (meta_nl / "index").exists():
        (meta_nl / "index").unlink()
    (meta_nl / "index.lock").write_text("", encoding="utf-8")
    with sqlite3.connect(store.worktree_ledger) as db, db:
        db.execute(
            "UPDATE app_worktrees SET work_dev=NULL, work_ino=NULL, gitfile_ino=NULL, gitfile_ctime_ns=NULL "
            "WHERE name='mid-nested-under-live'"
        )
    dest_nl = w_live_parent / "hidden-stub"
    w_mid_nested.rename(dest_nl)
    assert store.prune_stale_worktree_metadata(slug, {"mid-nested-under-live"}) == []
    assert meta_nl.is_dir() and (dest_nl / "partial.txt").is_file()
    shutil.rmtree(dest_nl)
    assert store.prune_stale_worktree_metadata(slug, {"mid-nested-under-live"}) == ["mid-nested-under-live"]
    assert not meta_nl.exists()
    store.cleanup(repo, w_live_parent)
    store.purge_worktrees(slug)

    # 100. Interrupted early-stub prune (SQLite failure after admin-dir removal, before ledger
    # retirement) persists PRUNING_STUB intent first so both pruner retry and direct purge finish.
    early_int_work = store.settings.workspace_dir / "early-int-prune"
    store._remember_worktree(slug, early_int_work, app_created=True)
    early_int_meta = repo / ".git/worktrees/early-int-prune"
    early_int_meta.mkdir(parents=True)
    (early_int_meta / "locked").write_text("initializing\n", encoding="utf-8")
    with monkeypatch.context() as patch:
        patch.setattr(
            store,
            "_forget_cleaned_worktree",
            lambda _row: (_ for _ in ()).throw(sqlite3.OperationalError("injected sqlite failure")),
        )
        with pytest.raises(sqlite3.OperationalError, match="injected sqlite failure"):
            store.prune_stale_worktree_metadata(slug, {"early-int-prune"})
    assert not early_int_meta.exists()
    # Direct purge succeeds immediately (without needing pruner retry):
    store.purge_worktrees(slug, clear_identities=False)
    assert store._purge_phase_done(slug)
    store.clear_purge_identities(slug)
    assert ledger(store) == []

    # Second early-stub interrupted prune verifies pruner retry also completes ledger retirement:
    early_int2_work = store.settings.workspace_dir / "early-int-prune2"
    store._remember_worktree(slug, early_int2_work, app_created=True)
    early_int2_meta = repo / ".git/worktrees/early-int-prune2"
    early_int2_meta.mkdir(parents=True)
    (early_int2_meta / "locked").write_text("initializing\n", encoding="utf-8")
    with monkeypatch.context() as patch:
        patch.setattr(
            store,
            "_forget_cleaned_worktree",
            lambda _row: (_ for _ in ()).throw(sqlite3.OperationalError("injected sqlite failure 2")),
        )
        with pytest.raises(sqlite3.OperationalError, match="injected sqlite failure 2"):
            store.prune_stale_worktree_metadata(slug, {"early-int-prune2"})
    assert not early_int2_meta.exists()
    assert store.prune_stale_worktree_metadata(slug, {"early-int-prune2"}) == ["early-int-prune2"]
    assert ledger(store) == []
    store.purge_worktrees(slug)
    assert ledger(store) == []

    # 101. One-sided missing inode generation (foreign managed workspace recorded with work_gen=NULL
    # while ext4 later returns an integer generation) moved directly to a catalog job path and
    # stripped of its marker is refused by BOTH match_live_identity() and _assert_no_nested_foreign_storage().
    with monkeypatch.context() as patch:
        patch.setattr(lifecycle, "_dir_generation", lambda _fd: None)
        with pytest.raises(ContentError, match="moved or missing"):
            with store.managed_workspace("neighbor22", "preview") as foreign_mixed:
                (foreign_mixed / "retained.txt").write_text("keep-mixed-gen", encoding="utf-8")
                (foreign_mixed / ".wiki-hub-workspace").unlink()
                cat_mixed = store.settings.workspace_dir / "cat-mixed-gen-job"
                foreign_mixed.rename(cat_mixed)
                patch.undo()
                with pytest.raises(ContentError, match="another wiki"):
                    store.inventory_worktrees(slug, ["cat-mixed-gen-job"])
                with pytest.raises(ContentError, match="another wiki|encloses another wiki"):
                    store.purge_worktrees(slug, ["cat-mixed-gen-job"], clear_identities=False)
                assert not store._purge_phase_done(slug)
                assert not (cat_mixed / ".wiki-hub-workspace").exists()
                assert (cat_mixed / "retained.txt").read_text(encoding="utf-8") == "keep-mixed-gen"
                shutil.rmtree(cat_mixed)
    with sqlite3.connect(store.worktree_ledger) as db, db:
        db.execute("DELETE FROM worktrees WHERE wiki='neighbor22'")
        db.execute("DELETE FROM app_worktrees WHERE wiki='neighbor22'")
        db.execute("DELETE FROM worktree_identities WHERE wiki='neighbor22'")
    store.purge_worktrees(slug)

    # 102. inventory_worktrees(slug, [job_id]) for an absent catalog path writes ABSENT_CATALOG
    # (never a verified removal sentinel), so an unbound dangling Git registration for that job_id
    # whose checkout was moved and `.git`-stripped still blocks WORKTREES_PURGED.
    w_cat_dang = store.settings.workspace_dir / "cat-dangling-unbound"
    subprocess.run(
        ["git", "worktree", "add", "--detach", str(w_cat_dang), "HEAD"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    (w_cat_dang / "retained.txt").write_text("keep-cat-dangling", encoding="utf-8")
    holding_cd = store.settings.workspace_dir / "holding-cd"
    holding_cd.mkdir()
    dest_cd = holding_cd / "moved"
    w_cat_dang.rename(dest_cd)
    (dest_cd / ".git").unlink()
    store.inventory_worktrees(slug, ["cat-dangling-unbound"])
    with pytest.raises(ContentError, match="Dangling Git worktree registration is missing without identity proof"):
        store.purge_worktrees(slug, ["cat-dangling-unbound"], clear_identities=False)
    assert not store._purge_phase_done(slug) and (dest_cd / "retained.txt").is_file()
    shutil.rmtree(holding_cd)
    store.run(repo, "worktree", "prune")
    store.purge_worktrees(slug, ["cat-dangling-unbound"])
    assert ledger(store) == []

    # 103. Reusing a previously CLEANED job name where the second checkout is interrupted
    # mid-checkout (leaving old (-1, -1, 'CLEANED') beside the new unsealed app_worktrees row)
    # cannot be pruned by Case 2 or retired by purge while the relocated `.git`-stripped copy exists.
    _, w_reuse_1, _ = store.worktree(wiki, "reused-cleaned-job")
    store.cleanup(repo, w_reuse_1)
    # Second checkout reuses the name; simulate mid-checkout crash before _bind_worktree_identity:
    w_reuse_2 = store.settings.workspace_dir / "reused-cleaned-job"
    store._remember_worktree(slug, w_reuse_2, app_created=True)
    subprocess.run(
        ["git", "worktree", "add", "--detach", str(w_reuse_2), "HEAD"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    (w_reuse_2 / "partial.txt").write_text("keep-reused-mid", encoding="utf-8")
    meta_rc = repo / ".git/worktrees/reused-cleaned-job"
    (meta_rc / "locked").write_text("initializing\n", encoding="utf-8")
    if (meta_rc / "index").exists():
        (meta_rc / "index").unlink()
    (meta_rc / "index.lock").write_text("", encoding="utf-8")
    holding_rc = store.settings.workspace_dir / "holding-rc"
    holding_rc.mkdir()
    dest_rc = holding_rc / "moved"
    w_reuse_2.rename(dest_rc)
    (dest_rc / ".git").unlink()
    assert store.prune_stale_worktree_metadata(slug, {"reused-cleaned-job"}) == []
    assert meta_rc.is_dir()
    with pytest.raises(ContentError, match="missing without identity proof"):
        store.purge_worktrees(slug, clear_identities=False)
    assert not store._purge_phase_done(slug) and (dest_rc / "partial.txt").is_file()
    shutil.rmtree(holding_rc)
    shutil.rmtree(meta_rc)
    with sqlite3.connect(store.worktree_ledger) as db, db:
        db.execute("DELETE FROM worktrees WHERE name='reused-cleaned-job'")
        db.execute("DELETE FROM app_worktrees WHERE name='reused-cleaned-job'")
    store.purge_worktrees(slug)

    # 104. Partial admin-directory removal (interrupted after unlinking `locked`, leaving an empty
    # admin directory beside PRUNING_STUB:<admin>) recovers cleanly on BOTH pruner retry and direct purge.
    orig_safe_remove = lifecycle.safe_remove
    for suffix, via_purge in (("a", False), ("b", True)):
        stub_name = f"partial-admin-rm-{suffix}"
        stub_work = store.settings.workspace_dir / stub_name
        store._remember_worktree(slug, stub_work, app_created=True)
        stub_meta = repo / ".git/worktrees" / stub_name
        stub_meta.mkdir(parents=True)
        (stub_meta / "locked").write_text("initializing\n", encoding="utf-8")

        def fail_after_unlink_locked(parent, target_name, _sn=stub_name):
            if target_name == _sn and Path(parent) == repo / ".git/worktrees":
                (Path(parent) / target_name / "locked").unlink(missing_ok=True)
                raise OSError("Synthetic rmdir failure after unlinking locked")
            return orig_safe_remove(parent, target_name)

        with monkeypatch.context() as patch:
            patch.setattr(lifecycle, "safe_remove", fail_after_unlink_locked)
            with pytest.raises(OSError, match="Synthetic rmdir failure"):
                store.prune_stale_worktree_metadata(slug, {stub_name})
        assert stub_meta.is_dir() and list(stub_meta.iterdir()) == []
        if via_purge:
            store.purge_worktrees(slug)
            assert not stub_meta.exists() and ledger(store) == []
        else:
            assert store.prune_stale_worktree_metadata(slug, {stub_name}) == [stub_name]
            assert not stub_meta.exists() and ledger(store) == []
            store.purge_worktrees(slug)

    # 105. Unrelated empty directory appearing at an absent early stub's path AFTER PRUNING_STUB
    # intent was committed (before admin removal) is NEVER deleted by pruner retry or purge.
    repl_stub = "pruning-stub-empty-repl"
    repl_work = store.settings.workspace_dir / repl_stub
    store._remember_worktree(slug, repl_work, app_created=True)
    repl_meta = repo / ".git/worktrees" / repl_stub
    repl_meta.mkdir(parents=True)
    (repl_meta / "locked").write_text("initializing\n", encoding="utf-8")
    orig_sr2 = lifecycle.safe_remove

    def fail_before_admin_rm(parent, target_name):
        if target_name == repl_stub and Path(parent) == repo / ".git/worktrees":
            raise OSError("Synthetic failure before admin removal")
        return orig_sr2(parent, target_name)

    with monkeypatch.context() as patch:
        patch.setattr(lifecycle, "safe_remove", fail_before_admin_rm)
        with pytest.raises(OSError, match="before admin removal"):
            store.prune_stale_worktree_metadata(slug, {repl_stub})
    assert repl_meta.is_dir()
    repl_work.mkdir()  # Unrelated empty directory appears at the checkout path
    assert store.prune_stale_worktree_metadata(slug, {repl_stub}) == []
    assert repl_work.is_dir() and repl_meta.is_dir()
    with pytest.raises(ContentError, match="Ambiguous early worktree|identity changed"):
        store.purge_worktrees(slug, clear_identities=False)
    assert repl_work.is_dir() and not store._purge_phase_done(slug)
    repl_work.rmdir()
    assert store.prune_stale_worktree_metadata(slug, {repl_stub}) == [repl_stub]
    assert not repl_meta.exists()
    store.purge_worktrees(slug)
    assert ledger(store) == []

    # 106. Rollback-stale positive worktree_identities row for checkout A cannot discharge
    # checkout B (new Git admin dir under the reused job name, unsealed, moved & `.git`-stripped)
    # in either purge_worktrees() or prune_stale_worktree_metadata().
    _, w_rb_a, _ = store.worktree(wiki, "rb-stale-pos")
    # Simulate rollback cleaning A without deleting its worktree_identities row, then recreating B:
    store.run(repo, "worktree", "remove", "--force", str(w_rb_a))
    with sqlite3.connect(store.worktree_ledger) as db, db:
        db.execute("DELETE FROM worktrees WHERE name='rb-stale-pos'")
        db.execute("DELETE FROM app_worktrees WHERE name='rb-stale-pos'")
    store._remember_worktree(slug, w_rb_a, app_created=True)
    subprocess.run(
        ["git", "worktree", "add", "--detach", str(w_rb_a), "HEAD"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    (w_rb_a / "partial.txt").write_text("keep-b-files", encoding="utf-8")
    meta_rb_b = repo / ".git/worktrees/rb-stale-pos"
    (meta_rb_b / "locked").write_text("initializing\n", encoding="utf-8")
    if (meta_rb_b / "index").exists():
        (meta_rb_b / "index").unlink()
    (meta_rb_b / "index.lock").write_text("", encoding="utf-8")
    holding_rbb = store.settings.workspace_dir / "holding-rbb"
    holding_rbb.mkdir()
    dest_rbb = holding_rbb / "moved"
    w_rb_a.rename(dest_rbb)
    (dest_rbb / ".git").unlink()
    assert store.prune_stale_worktree_metadata(slug, {"rb-stale-pos"}) == []
    assert meta_rb_b.is_dir()
    with pytest.raises(ContentError, match="Dangling Git worktree registration is missing without identity proof"):
        store.purge_worktrees(slug, clear_identities=False)
    assert not store._purge_phase_done(slug) and (dest_rbb / "partial.txt").is_file()
    shutil.rmtree(holding_rbb)
    shutil.rmtree(meta_rb_b)
    with sqlite3.connect(store.worktree_ledger) as db, db:
        db.execute("DELETE FROM worktrees WHERE name='rb-stale-pos'")
        db.execute("DELETE FROM app_worktrees WHERE name='rb-stale-pos'")
        db.execute("DELETE FROM worktree_identities WHERE name='rb-stale-pos'")
    store.purge_worktrees(slug)

    # 107. On a non-generation filesystem (work_gen=NULL), a matching Git admin token cannot
    # suppress a contradictory app_worktrees `.git` seal when a replacement directory reuses the
    # same inode at the registered path with a copied `.git` pointer.
    with monkeypatch.context() as patch:
        patch.setattr(lifecycle, "_dir_generation", lambda _fd: None)
        _, w_nogen_seal, _ = store.worktree(wiki, "nogen-seal-check")
        (w_nogen_seal / "keep.txt").write_text("replacement-data", encoding="utf-8")
        # Rewrite `.git` to simulate a new file inode/ctime (replacement dir reusing dir inode):
        orig_git_bytes = (w_nogen_seal / ".git").read_bytes()
        (w_nogen_seal / ".git").unlink()
        (w_nogen_seal / ".git").write_bytes(orig_git_bytes)
        with pytest.raises(ContentError, match="identity changed"):
            store.purge_worktrees(slug, clear_identities=False)
        assert not store._purge_phase_done(slug) and (w_nogen_seal / "keep.txt").is_file()
        # Clean up manually:
        shutil.rmtree(w_nogen_seal)
        shutil.rmtree(repo / ".git/worktrees/nogen-seal-check")
        with sqlite3.connect(store.worktree_ledger) as db, db:
            db.execute("DELETE FROM worktrees WHERE name='nogen-seal-check'")
            db.execute("DELETE FROM app_worktrees WHERE name='nogen-seal-check'")
            db.execute("DELETE FROM worktree_identities WHERE name='nogen-seal-check'")
        store.purge_worktrees(slug)

    # 108. Purge interruption after plan write / after retiring an early stub (both partially-removed
    # PRUNING_STUB:<admin> and intact early stub) preserves PRUNING_STUB:<admin> so retry never
    # raises FileNotFoundError for `commondir`.
    # (a) Partially removed admin dir interrupted during purge on a second worktree:
    _, w_second_a, _ = store.worktree(wiki, "second-wt-a")
    pstub_a = "purge-int-pstub-a"
    store._remember_worktree(slug, store.settings.workspace_dir / pstub_a, app_created=True)
    pmeta_a = repo / ".git/worktrees" / pstub_a
    pmeta_a.mkdir(parents=True)
    pmeta_a_id, pmeta_a_btime = store._admin_dir_identity(pmeta_a, return_btime=True)
    pmeta_a_snap = store._admin_snapshot_json(pmeta_a, pmeta_a_btime)
    with sqlite3.connect(store.worktree_ledger) as db, db:
        pst = store.settings.workspace_dir.stat()
        db.execute(
            "INSERT INTO worktree_identities"
            "(root,name,wiki,work_device,work_inode,work_gen,meta_token,root_device,root_inode,app_seal) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                str(store.settings.workspace_dir),
                pstub_a,
                slug,
                -5,
                -5,
                None,
                f"PRUNING_STUB:{pstub_a}:{pmeta_a_id[0]}:{pmeta_a_id[1]}:{pmeta_a_id[2]}",
                pst.st_dev,
                pst.st_ino,
                pmeta_a_snap,
            ),
        )
    orig_srv = lifecycle.safe_remove_verified

    def fail_on_second_a(root_p, name_p, *a, **kw):
        if name_p == "second-wt-a":
            raise OSError("Synthetic interrupt on second-wt-a")
        return orig_srv(root_p, name_p, *a, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(lifecycle, "safe_remove_verified", fail_on_second_a)
        with pytest.raises(OSError, match="second-wt-a"):
            store.purge_worktrees(slug, clear_identities=False)
    assert pmeta_a.is_dir() and not store._purge_phase_done(slug)
    # Retry completes cleanly without FileNotFoundError:
    store.purge_worktrees(slug)
    assert not pmeta_a.exists() and not w_second_a.exists() and ledger(store) == []

    # (b) Intact early stub retired before a later worktree fails during purge:
    estub_b = "aaa-intact-early-b"
    store._remember_worktree(slug, store.settings.workspace_dir / estub_b, app_created=True)
    emeta_b = repo / ".git/worktrees" / estub_b
    emeta_b.mkdir(parents=True)
    (emeta_b / "locked").write_text("initializing\n", encoding="utf-8")
    _, w_second_b, _ = store.worktree(wiki, "zzz-second-wt-b")

    def fail_on_second_b(root_p, name_p, *a, **kw):
        if name_p == "zzz-second-wt-b":
            raise OSError("Synthetic interrupt on zzz-second-wt-b")
        return orig_srv(root_p, name_p, *a, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(lifecycle, "safe_remove_verified", fail_on_second_b)
        with pytest.raises(OSError, match="zzz-second-wt-b"):
            store.purge_worktrees(slug, clear_identities=False)
    assert emeta_b.is_dir() and not store._purge_phase_done(slug)
    store.purge_worktrees(slug)
    assert not emeta_b.exists() and not w_second_b.exists() and ledger(store) == []

    # 109. Early stub at a reused previously-CLEANED job name still writes PRUNING_STUB intent
    # before admin removal so interrupted prune finishes cleanly on retry.
    _, w_reused_es, _ = store.worktree(wiki, "reused-early-stub")
    store.cleanup(repo, w_reused_es)
    store._remember_worktree(slug, store.settings.workspace_dir / "reused-early-stub", app_created=True)
    meta_res = repo / ".git/worktrees/reused-early-stub"
    meta_res.mkdir(parents=True)
    (meta_res / "locked").write_text("initializing\n", encoding="utf-8")
    with monkeypatch.context() as patch:
        patch.setattr(
            store,
            "_forget_cleaned_worktree",
            lambda _row: (_ for _ in ()).throw(sqlite3.OperationalError("injected sqlite failure reused")),
        )
        with pytest.raises(sqlite3.OperationalError, match="reused"):
            store.prune_stale_worktree_metadata(slug, {"reused-early-stub"})
    assert not meta_res.exists()
    assert store.prune_stale_worktree_metadata(slug, {"reused-early-stub"}) == ["reused-early-stub"]
    store.purge_worktrees(slug)
    assert ledger(store) == []

    # 110. Cleaning a job, calling inventory_worktrees(slug, [job_id]), then purging succeeds
    # cleanly without manufacturing a spurious worktrees row beside CLEANED.
    _, w_clean_cat, _ = store.worktree(wiki, "cleaned-then-inventoried")
    store.cleanup(repo, w_clean_cat)
    store.inventory_worktrees(slug, ["cleaned-then-inventoried"])
    store.purge_worktrees(slug, ["cleaned-then-inventoried"])
    assert ledger(store) == []

    # 111. Non-generation filesystem per-incarnation admin token (`commondir` ino/ctime_ns, and
    # failing closed if token falls back to `:None`): rollback-recreated checkout B cannot match
    # checkout A's stale token even when _dir_generation returns None.
    with monkeypatch.context() as patch:
        patch.setattr(lifecycle, "_dir_generation", lambda _fd: None)
        patch.setattr(lifecycle, "_fd_birthtime_ns", lambda _fd: None)
        _, w_nogen_a, _ = store.worktree(wiki, "nogen-admin-incarn")
        token_a = store._git_metadata_token(repo / ".git/worktrees/nogen-admin-incarn")
        assert ":cd:" in token_a and not token_a.endswith(":None")
        store.run(repo, "worktree", "remove", "--force", str(w_nogen_a))
        with sqlite3.connect(store.worktree_ledger) as db, db:
            db.execute("DELETE FROM worktrees WHERE name='nogen-admin-incarn'")
            db.execute("DELETE FROM app_worktrees WHERE name='nogen-admin-incarn'")
        # Allocate a throwaway dir so checkout B gets a distinct inode from checkout A:
        inode_occupier = tmp_path / "occupy-inode-a"
        inode_occupier.mkdir()
        store._remember_worktree(slug, w_nogen_a, app_created=True)
        subprocess.run(
            ["git", "worktree", "add", "--detach", str(w_nogen_a), "HEAD"],
            cwd=repo,
            check=True,
            capture_output=True,
        )
        token_b = store._git_metadata_token(repo / ".git/worktrees/nogen-admin-incarn")
        assert token_b != token_a
        (w_nogen_a / "partial.txt").write_text("keep-nogen-b", encoding="utf-8")
        meta_nb = repo / ".git/worktrees/nogen-admin-incarn"
        (meta_nb / "locked").write_text("initializing\n", encoding="utf-8")
        if (meta_nb / "index").exists():
            (meta_nb / "index").unlink()
        (meta_nb / "index.lock").write_text("", encoding="utf-8")
        holding_nb = store.settings.workspace_dir / "holding-nb"
        holding_nb.mkdir()
        dest_nb = holding_nb / "moved"
        w_nogen_a.rename(dest_nb)
        (dest_nb / ".git").unlink()
        assert store.prune_stale_worktree_metadata(slug, {"nogen-admin-incarn"}) == []
        with pytest.raises(
            ContentError,
            # A recycled inode number can also match an older record, which is refused just the same.
            match="Dangling Git worktree registration is missing without identity proof|relocated to a nested path"
                  "|cannot be verified without inode generation",
        ):
            store.purge_worktrees(slug, clear_identities=False)
        assert not store._purge_phase_done(slug) and (dest_nb / "partial.txt").is_file()
        shutil.rmtree(holding_nb)
        shutil.rmtree(meta_nb)
        inode_occupier.rmdir()
        with sqlite3.connect(store.worktree_ledger) as db, db:
            db.execute("DELETE FROM worktrees WHERE name='nogen-admin-incarn'")
            db.execute("DELETE FROM app_worktrees WHERE name='nogen-admin-incarn'")
            db.execute("DELETE FROM worktree_identities WHERE name='nogen-admin-incarn'")
        store.purge_worktrees(slug)

    # 112. Empty early-stub checkout dir is planned as EMPTY_ONLY:NONE (never stamped with
    # `.wiki-hub-workspace`), so interrupting purge before safe_remove_verified leaves it
    # cleanly empty and retry succeeds without 'Ambiguous early worktree directory'.
    empty_es = "early-empty-no-marker"
    empty_es_work = store.settings.workspace_dir / empty_es
    store._remember_worktree(slug, empty_es_work, app_created=True)
    empty_es_work.mkdir()
    empty_es_meta = repo / ".git/worktrees" / empty_es
    empty_es_meta.mkdir(parents=True)
    (empty_es_meta / "locked").write_text("initializing\n", encoding="utf-8")

    def fail_before_empty_es(root_p, name_p, *a, **kw):
        if name_p == empty_es:
            raise OSError("Synthetic interrupt before removing empty early stub")
        return orig_srv(root_p, name_p, *a, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(lifecycle, "safe_remove_verified", fail_before_empty_es)
        with pytest.raises(OSError, match="empty early stub"):
            store.purge_worktrees(slug, clear_identities=False)
    assert empty_es_work.is_dir() and list(empty_es_work.iterdir()) == []
    store.purge_worktrees(slug)
    assert not empty_es_work.exists() and not empty_es_meta.exists() and ledger(store) == []

    # 113. Interrupted Case 2 mid-checkout stub prune persists PRUNING_MID:<admin> before admin
    # removal so BOTH direct pruner retry and pending_pruning_stub_names() recover cleanly.
    _, w_mid_int, _ = store.worktree(wiki, "mid-case2-interrupt")
    meta_mi = repo / ".git/worktrees/mid-case2-interrupt"
    (meta_mi / "locked").write_text("initializing\n", encoding="utf-8")
    if (meta_mi / "index").exists():
        (meta_mi / "index").unlink()
    (meta_mi / "index.lock").write_text("", encoding="utf-8")
    with sqlite3.connect(store.worktree_ledger) as db, db:
        db.execute(
            "UPDATE app_worktrees SET work_dev=NULL, work_ino=NULL, gitfile_ino=NULL, gitfile_ctime_ns=NULL "
            "WHERE name='mid-case2-interrupt'"
        )
    shutil.rmtree(w_mid_int)
    with monkeypatch.context() as patch:
        patch.setattr(
            store,
            "_forget_cleaned_worktree",
            lambda _row: (_ for _ in ()).throw(sqlite3.OperationalError("injected sqlite failure case2")),
        )
        with pytest.raises(sqlite3.OperationalError, match="case2"):
            store.prune_stale_worktree_metadata(slug, {"mid-case2-interrupt"})
    assert not meta_mi.exists()
    assert store.pending_pruning_stub_names(slug) == ["mid-case2-interrupt"]
    assert store.prune_stale_worktree_metadata(slug, {"mid-case2-interrupt"}) == ["mid-case2-interrupt"]
    assert store.pending_pruning_stub_names(slug) == [] and ledger(store) == []
    store.purge_worktrees(slug)
    assert ledger(store) == []

    # 114. Replaced Git admin directory during interrupted Case 2 PRUNING_MID recovery is NOT
    # deleted (admin dir identity + allowed filename check reject the replacement and keep its files).
    _, w_mid_repl, _ = store.worktree(wiki, "mid-admin-replaced")
    meta_mr = repo / ".git/worktrees/mid-admin-replaced"
    (meta_mr / "locked").write_text("initializing\n", encoding="utf-8")
    if (meta_mr / "index").exists():
        (meta_mr / "index").unlink()
    (meta_mr / "index.lock").write_text("", encoding="utf-8")
    with sqlite3.connect(store.worktree_ledger) as db, db:
        db.execute(
            "UPDATE app_worktrees SET work_dev=NULL, work_ino=NULL, gitfile_ino=NULL, gitfile_ctime_ns=NULL "
            "WHERE name='mid-admin-replaced'"
        )
    shutil.rmtree(w_mid_repl)

    def fail_before_mr_rm(parent_p, name_p, *a, **kw):
        if name_p == "mid-admin-replaced" and Path(parent_p) == repo / ".git/worktrees":
            raise OSError("Synthetic interrupt after PRUNING_MID commit")
        return orig_srv(parent_p, name_p, *a, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(lifecycle, "safe_remove_verified", fail_before_mr_rm)
        with pytest.raises(OSError, match="PRUNING_MID commit"):
            store.prune_stale_worktree_metadata(slug, {"mid-admin-replaced"})
    # Replace the admin directory with an unrelated directory carrying unrelated files:
    shutil.rmtree(meta_mr)
    meta_mr.mkdir()
    (meta_mr / "unrelated.txt").write_text("do-not-delete-admin-repl", encoding="utf-8")
    assert store.prune_stale_worktree_metadata(slug, {"mid-admin-replaced"}) == []
    assert (meta_mr / "unrelated.txt").read_text(encoding="utf-8") == "do-not-delete-admin-repl"
    shutil.rmtree(meta_mr)
    assert store.prune_stale_worktree_metadata(slug, {"mid-admin-replaced"}) == ["mid-admin-replaced"]
    store.purge_worktrees(slug)
    assert ledger(store) == []

    # 115. Reusing a previously-CLEANED job name where the new checkout stops early after
    # creating an empty checkout dir + initializing admin stub purges cleanly via EMPTY_ONLY:NONE.
    _, w_cln_es, _ = store.worktree(wiki, "cleaned-reused-empty-es")
    store.cleanup(repo, w_cln_es)
    store._remember_worktree(slug, w_cln_es, app_created=True)
    w_cln_es.mkdir()
    meta_ces = repo / ".git/worktrees/cleaned-reused-empty-es"
    meta_ces.mkdir(parents=True)
    (meta_ces / "locked").write_text("initializing\n", encoding="utf-8")
    (meta_ces / "gitdir").write_text(f"{w_cln_es / '.git'}\n", encoding="utf-8")
    store.purge_worktrees(slug)
    assert not w_cln_es.exists() and not meta_ces.exists() and ledger(store) == []

    # 116. Interrupted early-stub purge with `.git` pointer intact resumes cleanly even without
    # inode generation (EMPTY_ONLY:EARLY_STUB:<admin> verifies early-stub links instead of STRANDED).
    with monkeypatch.context() as patch:
        patch.setattr(lifecycle, "_dir_generation", lambda _fd: None)
        es_nogen = "early-git-nogen-resume"
        es_nogen_work = store.settings.workspace_dir / es_nogen
        store._remember_worktree(slug, es_nogen_work, app_created=True)
        es_nogen_meta = repo / ".git/worktrees" / es_nogen
        es_nogen_meta.mkdir(parents=True)
        (es_nogen_meta / "locked").write_text("initializing\n", encoding="utf-8")
        (es_nogen_meta / "gitdir").write_text(f"{es_nogen_work / '.git'}\n", encoding="utf-8")
        (es_nogen_meta / "HEAD").write_text(store.revision(repo) + "\n", encoding="utf-8")
        es_nogen_work.mkdir()
        (es_nogen_work / ".git").write_text(f"gitdir: {es_nogen_meta}\n", encoding="utf-8")
        orig_mark_empty = store._mark_worktree_empty

        def stop_after_mark_empty(s, r, n, eid, prev_meta=""):
            orig_mark_empty(s, r, n, eid, prev_meta=prev_meta)
            if n == es_nogen:
                raise OSError("Synthetic interrupt before unlinking .git")

        with monkeypatch.context() as p2:
            p2.setattr(store, "_mark_worktree_empty", stop_after_mark_empty)
            with pytest.raises(OSError, match="before unlinking .git"):
                store.purge_worktrees(slug, clear_identities=False)
        assert (es_nogen_work / ".git").is_file()
        store.purge_worktrees(slug)
        assert not es_nogen_work.exists() and not es_nogen_meta.exists() and ledger(store) == []

    # 117. Direct purge_worktrees(clear_identities=True) interrupted after emptying an ordinary
    # Git admin directory (right before final rmdir) persists PURGING_ADMIN:<admin>:<dev>:<ino>:<gen>
    # so retry resumes cleanly instead of raising FileNotFoundError reading commondir.
    _, w_ord_admin, _ = store.worktree(wiki, "ordinary-admin-rmdir-int")
    meta_oa = repo / ".git/worktrees/ordinary-admin-rmdir-int"

    def fail_after_emptying_oa(parent_p, name_p, *a, **kw):
        if name_p == "ordinary-admin-rmdir-int" and Path(parent_p) == repo / ".git/worktrees":
            for child in list((Path(parent_p) / name_p).iterdir()):
                if child.is_dir():
                    shutil.rmtree(child)
                else:
                    child.unlink()
            raise OSError("Synthetic rmdir failure on empty ordinary admin dir")
        return orig_srv(parent_p, name_p, *a, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(lifecycle, "safe_remove_verified", fail_after_emptying_oa)
        with pytest.raises(OSError, match="empty ordinary admin dir"):
            store.purge_worktrees(slug)
    assert not w_ord_admin.exists() and meta_oa.is_dir() and list(meta_oa.iterdir()) == []
    # Retry completes cleanly without FileNotFoundError on commondir:
    store.purge_worktrees(slug)
    assert not meta_oa.exists() and ledger(store) == []

    # 118. Replacement Git admin directory restored at the same name (with valid commondir/gitdir
    # links to the already-removed checkout, different inode) after PURGING_ADMIN was committed is
    # refused instead of falling through to fresh discovery and overwriting the intent.
    _, w_pa_repl, _ = store.worktree(wiki, "purging-admin-replaced")
    meta_par = repo / ".git/worktrees/purging-admin-replaced"
    saved_par_files = {
        p.name: p.read_bytes() for p in meta_par.iterdir() if p.is_file()
    }

    def fail_before_par_rm(parent_p, name_p, *a, **kw):
        if name_p == "purging-admin-replaced" and Path(parent_p) == repo / ".git/worktrees":
            raise OSError("Synthetic interrupt after PURGING_ADMIN commit")
        return orig_srv(parent_p, name_p, *a, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(lifecycle, "safe_remove_verified", fail_before_par_rm)
        with pytest.raises(OSError, match="PURGING_ADMIN commit"):
            store.purge_worktrees(slug)
    assert not w_pa_repl.exists() and meta_par.is_dir()
    # Replace meta_par with a restored directory carrying valid links + an unrelated file:
    shutil.rmtree(meta_par)
    occ_par = tmp_path / "occ-par-inode"
    occ_par.mkdir()
    meta_par.mkdir()
    for fname, data in saved_par_files.items():
        (meta_par / fname).write_bytes(data)
    (meta_par / "keep-restored.txt").write_text("keep-restored-admin", encoding="utf-8")
    with pytest.raises(ContentError, match="identity changed"):
        store.purge_worktrees(slug)
    assert (meta_par / "keep-restored.txt").read_text(encoding="utf-8") == "keep-restored-admin"
    shutil.rmtree(meta_par)
    occ_par.rmdir()
    store.purge_worktrees(slug)
    assert ledger(store) == []

    # 119. Real Git commit leaving COMMIT_EDITMSG inside the admin directory recovers cleanly
    # when standalone purge is interrupted after removing commondir while COMMIT_EDITMSG remains.
    _, w_commit_adm, _ = store.worktree(wiki, "commit-admin-partial")
    (w_commit_adm / "wiki/note.md").write_text("# Note\n", encoding="utf-8")
    store.run(w_commit_adm, "add", "wiki/note.md")
    store.run(
        w_commit_adm,
        "-c", "user.name=Test", "-c", "user.email=test@example.com",
        "commit", "-m", "Real commit creating COMMIT_EDITMSG",
    )
    meta_ca = repo / ".git/worktrees/commit-admin-partial"
    assert (meta_ca / "COMMIT_EDITMSG").is_file()

    def fail_after_commondir_unlink(parent_p, name_p, *a, **kw):
        if name_p == "commit-admin-partial" and Path(parent_p) == repo / ".git/worktrees":
            (Path(parent_p) / name_p / "commondir").unlink(missing_ok=True)
            raise OSError("Synthetic interrupt leaving COMMIT_EDITMSG")
        return orig_srv(parent_p, name_p, *a, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(lifecycle, "safe_remove_verified", fail_after_commondir_unlink)
        with pytest.raises(OSError, match="COMMIT_EDITMSG"):
            store.purge_worktrees(slug)
    assert not w_commit_adm.exists() and (meta_ca / "COMMIT_EDITMSG").is_file()
    store.purge_worktrees(slug)
    assert not meta_ca.exists() and ledger(store) == []

    # 120. Committed PRUNING_STUB intent takes precedence over fresh early-stub matching:
    # replacing the admin directory with a new initializing stub (different inode) is refused by
    # both prune_stale_worktree_metadata() and purge_worktrees() without deleting the replacement.
    es_repl_adm = "pruning-stub-admin-repl"
    store._remember_worktree(slug, store.settings.workspace_dir / es_repl_adm, app_created=True)
    meta_esr = repo / ".git/worktrees" / es_repl_adm
    meta_esr.mkdir(parents=True)
    (meta_esr / "locked").write_text("initializing\n", encoding="utf-8")

    def fail_before_esr_rm(parent_p, name_p, *a, **kw):
        if name_p == es_repl_adm and Path(parent_p) == repo / ".git/worktrees":
            raise OSError("Synthetic interrupt after PRUNING_STUB commit")
        return orig_srv(parent_p, name_p, *a, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(lifecycle, "safe_remove_verified", fail_before_esr_rm)
        with pytest.raises(OSError, match="PRUNING_STUB commit"):
            store.prune_stale_worktree_metadata(slug, {es_repl_adm})
    shutil.rmtree(meta_esr)
    occ_esr = tmp_path / "occ-esr-inode"
    occ_esr.mkdir()
    meta_esr.mkdir()
    (meta_esr / "locked").write_text("initializing\n", encoding="utf-8")
    assert store.prune_stale_worktree_metadata(slug, {es_repl_adm}) == []
    assert meta_esr.is_dir()
    with pytest.raises(ContentError, match="identity changed"):
        store.purge_worktrees(slug)
    assert meta_esr.is_dir()
    shutil.rmtree(meta_esr)
    occ_esr.rmdir()
    assert store.prune_stale_worktree_metadata(slug, {es_repl_adm}) == [es_repl_adm]
    store.purge_worktrees(slug)
    assert ledger(store) == []

    # 121. Real Git `config.worktree` inside an admin directory resumes cleanly after interrupted
    # standalone purge EVEN when inode generation is unavailable (child-name snapshot in app_seal).
    with monkeypatch.context() as patch:
        patch.setattr(lifecycle, "_dir_generation", lambda _fd: None)
        _, w_wtcfg, _ = store.worktree(wiki, "wtcfg-nogen-resume")
        store.run(repo, "config", "extensions.worktreeConfig", "true")
        store.run(w_wtcfg, "config", "--worktree", "core.filemode", "true")
        meta_wtcfg = repo / ".git/worktrees/wtcfg-nogen-resume"
        assert (meta_wtcfg / "config.worktree").is_file()

        def fail_before_wtcfg_rm(parent_p, name_p, *a, **kw):
            if name_p == "wtcfg-nogen-resume" and Path(parent_p) == repo / ".git/worktrees":
                raise OSError("Synthetic interrupt before wtcfg admin removal")
            return orig_srv(parent_p, name_p, *a, **kw)

        with monkeypatch.context() as p2:
            p2.setattr(lifecycle, "safe_remove_verified", fail_before_wtcfg_rm)
            with pytest.raises(OSError, match="wtcfg admin removal"):
                store.purge_worktrees(slug)
        assert not w_wtcfg.exists() and (meta_wtcfg / "config.worktree").is_file()
        store.purge_worktrees(slug)
        assert not meta_wtcfg.exists() and ledger(store) == []

    # 122. Retention must NOT retire a committed PRUNING_MID intent when its recorded admin dir
    # name still exists on disk with a replacement whose gitdir points to a different checkout name.
    _, w_ret_repl, _ = store.worktree(wiki, "ret-intent-repl")
    meta_rr = repo / ".git/worktrees/ret-intent-repl"
    (meta_rr / "locked").write_text("initializing\n", encoding="utf-8")
    if (meta_rr / "index").exists():
        (meta_rr / "index").unlink()
    (meta_rr / "index.lock").write_text("", encoding="utf-8")
    with sqlite3.connect(store.worktree_ledger) as db, db:
        db.execute(
            "UPDATE app_worktrees SET work_dev=NULL, work_ino=NULL, gitfile_ino=NULL, gitfile_ctime_ns=NULL "
            "WHERE name='ret-intent-repl'"
        )
    shutil.rmtree(w_ret_repl)

    def fail_before_rr_rm(parent_p, name_p, *a, **kw):
        if name_p == "ret-intent-repl" and Path(parent_p) == repo / ".git/worktrees":
            raise OSError("Synthetic interrupt after ret-intent-repl PRUNING_MID")
        return orig_srv(parent_p, name_p, *a, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(lifecycle, "safe_remove_verified", fail_before_rr_rm)
        with pytest.raises(OSError, match="ret-intent-repl PRUNING_MID"):
            store.prune_stale_worktree_metadata(slug, {"ret-intent-repl"})
    shutil.rmtree(meta_rr)
    occ_rr = tmp_path / "occ-rr-inode"
    occ_rr.mkdir()
    meta_rr.mkdir()
    (meta_rr / "gitdir").write_text(f"{store.settings.workspace_dir / 'other-job' / '.git'}\n", encoding="utf-8")
    (meta_rr / "commondir").write_text("../..\n", encoding="utf-8")
    (meta_rr / "keep.txt").write_text("do-not-retire-intent", encoding="utf-8")
    assert store.prune_stale_worktree_metadata(slug, {"ret-intent-repl"}) == []
    assert (meta_rr / "keep.txt").read_text(encoding="utf-8") == "do-not-retire-intent"
    # Intent MUST still exist (not overwritten with CLEANED) so purge still rejects the replacement:
    with pytest.raises(ContentError, match="identity changed"):
        store.purge_worktrees(slug)
    assert (meta_rr / "keep.txt").read_text(encoding="utf-8") == "do-not-retire-intent"
    shutil.rmtree(meta_rr)
    occ_rr.rmdir()
    assert store.prune_stale_worktree_metadata(slug, {"ret-intent-repl"}) == ["ret-intent-repl"]
    store.purge_worktrees(slug)
    assert ledger(store) == []

    # 123. Without inode generation, a recycled-inode replacement admin directory carrying a
    # different birth time (even using a previously present subdirectory name like `logs`) is
    # rejected by committed PURGING_ADMIN recovery instead of being deleted.
    with monkeypatch.context() as patch:
        patch.setattr(lifecycle, "_dir_generation", lambda _fd: None)
        fake_btime = [1_700_000_000_000_000_001]
        patch.setattr(lifecycle, "_fd_birthtime_ns", lambda _fd: fake_btime[0])
        _, w_btime_adm, _ = store.worktree(wiki, "btime-admin-repl")
        meta_bt = repo / ".git/worktrees/btime-admin-repl"
        (meta_bt / "logs").mkdir(exist_ok=True)
        (meta_bt / "logs/HEAD").write_text("0" * 40 + "\n", encoding="utf-8")

        def fail_before_bt_rm(parent_p, name_p, *a, **kw):
            if name_p == "btime-admin-repl" and Path(parent_p) == repo / ".git/worktrees":
                raise OSError("Synthetic interrupt before btime-admin-repl removal")
            return orig_srv(parent_p, name_p, *a, **kw)

        with monkeypatch.context() as p2:
            p2.setattr(lifecycle, "safe_remove_verified", fail_before_bt_rm)
            with pytest.raises(OSError, match="btime-admin-repl removal"):
                store.purge_worktrees(slug)
        assert not w_btime_adm.exists() and meta_bt.is_dir()
        # Simulate recycled inode with a new birth time and unrelated content under `logs`:
        (meta_bt / "logs/unrelated.txt").write_text("do-not-delete-recycled-logs", encoding="utf-8")
        fake_btime[0] = 1_700_000_000_000_000_002
        with pytest.raises(ContentError, match="identity changed"):
            store.purge_worktrees(slug)
        assert (meta_bt / "logs/unrelated.txt").read_text(encoding="utf-8") == "do-not-delete-recycled-logs"
        # Restore original birth time & clean up:
        fake_btime[0] = 1_700_000_000_000_000_001
        shutil.rmtree(meta_bt)
        store.purge_worktrees(slug)
        assert ledger(store) == []

    # 124. On a non-generation filesystem, interrupting purge_worktrees(clear_identities=False)
    # on a committed PRUNING_MID intent containing real `config.worktree` preserves the app_seal
    # JSON snapshot across both the plan write and _retire_removed_worktree() so retry succeeds.
    with monkeypatch.context() as patch:
        patch.setattr(lifecycle, "_dir_generation", lambda _fd: None)
        _, w_mid_cfg, _ = store.worktree(wiki, "mid-cfg-a")
        _, w_mid_cfg_b, _ = store.worktree(wiki, "mid-cfg-b")
        store.run(repo, "config", "extensions.worktreeConfig", "true")
        store.run(w_mid_cfg, "config", "--worktree", "core.filemode", "true")
        meta_mc = repo / ".git/worktrees/mid-cfg-a"
        assert (meta_mc / "config.worktree").is_file()
        (meta_mc / "locked").write_text("initializing\n", encoding="utf-8")
        if (meta_mc / "index").exists():
            (meta_mc / "index").unlink()
        (meta_mc / "index.lock").write_text("", encoding="utf-8")
        with sqlite3.connect(store.worktree_ledger) as db, db:
            db.execute(
                "UPDATE app_worktrees SET work_dev=NULL, work_ino=NULL, gitfile_ino=NULL, gitfile_ctime_ns=NULL "
                "WHERE name='mid-cfg-a'"
            )
        shutil.rmtree(w_mid_cfg)

        def fail_before_mc_rm(parent_p, name_p, *a, **kw):
            if name_p == "mid-cfg-a" and Path(parent_p) == repo / ".git/worktrees":
                raise OSError("Synthetic interrupt after mid-cfg PRUNING_MID")
            return orig_srv(parent_p, name_p, *a, **kw)

        with monkeypatch.context() as p2:
            p2.setattr(lifecycle, "safe_remove_verified", fail_before_mc_rm)
            with pytest.raises(OSError, match="mid-cfg PRUNING_MID"):
                store.prune_stale_worktree_metadata(slug, {"mid-cfg-a"})
        # 1) Interrupt purge_worktrees(clear_identities=False) right after plan write (before retire):
        orig_retire = store._retire_removed_worktree

        def fail_before_retire(row, **kw):
            if row["name"] == "mid-cfg-a":
                raise OSError("Synthetic interrupt right after plan write")
            return orig_retire(row, **kw)

        with monkeypatch.context() as p2:
            p2.setattr(store, "_retire_removed_worktree", fail_before_retire)
            with pytest.raises(OSError, match="right after plan write"):
                store.purge_worktrees(slug, clear_identities=False)
        # 2) Let mid-cfg-a retire via _retire_removed_worktree(), then interrupt on mid-cfg-b
        # BEFORE WORKTREES_PURGED is written:
        def fail_on_second_wt(parent_p, name_p, *a, **kw):
            if name_p == "mid-cfg-b" and Path(parent_p) == store.settings.workspace_dir:
                raise OSError("Synthetic interrupt after mid-cfg-a retired")
            return orig_srv(parent_p, name_p, *a, **kw)

        with monkeypatch.context() as p2:
            p2.setattr(lifecycle, "safe_remove_verified", fail_on_second_wt)
            with pytest.raises(OSError, match="after mid-cfg-a retired"):
                store.purge_worktrees(slug, clear_identities=False)
        assert (meta_mc / "config.worktree").is_file() and w_mid_cfg_b.is_dir()
        # 3) Retry purge_worktrees() MUST accept the preserved PRUNING_MID app_seal snapshot:
        store.purge_worktrees(slug)
        assert not meta_mc.exists() and not w_mid_cfg_b.exists() and ledger(store) == []

    # 125. Hard crash right after GitStore.run() commits the ADDING_WORKTREE reservation (before
    # Git creates either the checkout or its admin dir) remains recoverable for creation retry,
    # permanent purge, and scheduled retention, while refusing an unrelated replacement directory.
    class _SimulatedCrash(BaseException):
        pass

    orig_sp_run = subprocess.run

    def crash_before_git(cmd, *a, **kw):
        if "worktree" in cmd and "add" in cmd:
            raise _SimulatedCrash("Simulated SIGKILL before git worktree add starts")
        return orig_sp_run(cmd, *a, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(subprocess, "run", crash_before_git)
        with pytest.raises(_SimulatedCrash):
            store.worktree(wiki, "crash-pre-git-retry")
    w_cpg = store.settings.workspace_dir / "crash-pre-git-retry"
    assert not w_cpg.exists() and not (repo / ".git/worktrees/crash-pre-git-retry").exists()
    assert [r["name"] for r in ledger(store)] == ["crash-pre-git-retry"]
    # Unrelated non-Git directory placed at the crashed reservation path MUST still be refused:
    w_cpg.mkdir()
    (w_cpg / "keep.txt").write_text("do-not-delete-cpg", encoding="utf-8")
    with pytest.raises(ContentError, match="identity changed"):
        store.purge_worktrees(slug)
    assert (w_cpg / "keep.txt").read_text(encoding="utf-8") == "do-not-delete-cpg"
    shutil.rmtree(w_cpg)
    # Retrying creation recovers cleanly:
    _, w_cpg_ok, _ = store.worktree(wiki, "crash-pre-git-retry")
    assert w_cpg_ok.is_dir() and (w_cpg_ok / ".git").is_file()
    store.cleanup(repo, w_cpg_ok)
    # Second pre-Git crash recovers cleanly under permanent purge:
    with monkeypatch.context() as patch:
        patch.setattr(subprocess, "run", crash_before_git)
        with pytest.raises(_SimulatedCrash):
            store.worktree(wiki, "crash-pre-git-purge")
    assert [r["name"] for r in ledger(store)] == ["crash-pre-git-purge"]
    store.purge_worktrees(slug)
    assert ledger(store) == []
    # Third pre-Git crash recovers cleanly under scheduled retention:
    with monkeypatch.context() as patch:
        patch.setattr(subprocess, "run", crash_before_git)
        with pytest.raises(_SimulatedCrash):
            store.worktree(wiki, "crash-pre-git-prune")
    assert [r["name"] for r in ledger(store)] == ["crash-pre-git-prune"]
    assert "crash-pre-git-prune" in store.pending_pruning_stub_names(slug)
    assert store.prune_stale_worktree_metadata(slug, {"crash-pre-git-prune"}) == ["crash-pre-git-prune"]
    assert ledger(store) == []

    # 126. An EIO during admin-directory snapshot enumeration propagates BEFORE committing
    # PURGING_ADMIN rather than persisting a poisoned empty allowlist that blocks retries.
    with monkeypatch.context() as patch:
        patch.setattr(lifecycle, "_dir_generation", lambda _fd: None)
        _, w_eio_adm, _ = store.worktree(wiki, "eio-admin-snap")
        store.run(repo, "config", "extensions.worktreeConfig", "true")
        store.run(w_eio_adm, "config", "--worktree", "core.filemode", "true")
        meta_eio = repo / ".git/worktrees/eio-admin-snap"
        assert (meta_eio / "config.worktree").is_file()
        orig_safe_children = lifecycle.safe_children
        eio_fired = [False]

        def eio_on_admin_snapshot(path):
            if Path(path) == meta_eio and not w_eio_adm.exists() and not eio_fired[0]:
                eio_fired[0] = True
                raise OSError(errno.EIO, "Synthetic EIO during admin snapshot")
            return orig_safe_children(path)

        with monkeypatch.context() as p2:
            p2.setattr(lifecycle, "safe_children", eio_on_admin_snapshot)
            with pytest.raises(OSError, match="Synthetic EIO"):
                store.purge_worktrees(slug)
        assert eio_fired[0] and not w_eio_adm.exists() and (meta_eio / "config.worktree").is_file()
        # No poisoned PURGING_ADMIN row was committed; retry succeeds cleanly:
        store.purge_worktrees(slug)
        assert not meta_eio.exists() and ledger(store) == []

    # 127. Without inode generation, a PRUNING_STUB recorded when birth time was unavailable
    # (`btime: null`) fails closed on retry even after birth-time lookup returns a numeric value.
    with monkeypatch.context() as patch:
        patch.setattr(lifecycle, "_dir_generation", lambda _fd: None)
        null_bt_name = "null-btime-stub"
        store._remember_worktree(slug, store.settings.workspace_dir / null_bt_name, app_created=True)
        meta_nbt = repo / ".git/worktrees" / null_bt_name
        meta_nbt.mkdir(parents=True)
        (meta_nbt / "locked").write_text("initializing\n", encoding="utf-8")

        def fail_before_nbt_rm(parent_p, name_p, *a, **kw):
            if name_p == null_bt_name and Path(parent_p) == repo / ".git/worktrees":
                raise OSError("Synthetic interrupt after null-btime PRUNING_STUB")
            return orig_srv(parent_p, name_p, *a, **kw)

        with monkeypatch.context() as p2:
            p2.setattr(lifecycle, "_fd_birthtime_ns", lambda _fd: None)
            p2.setattr(lifecycle, "safe_remove_verified", fail_before_nbt_rm)
            with pytest.raises(OSError, match="null-btime PRUNING_STUB"):
                store.prune_stale_worktree_metadata(slug, {null_bt_name})
        # Birth-time lookup is now restored; retry MUST still fail closed (neither gen nor recorded btime):
        assert store.prune_stale_worktree_metadata(slug, {null_bt_name}) == []
        assert meta_nbt.is_dir()
        with pytest.raises(ContentError, match="identity changed"):
            store.purge_worktrees(slug)
        assert meta_nbt.is_dir()
        shutil.rmtree(meta_nbt)
        assert store.prune_stale_worktree_metadata(slug, {null_bt_name}) == [null_bt_name]
        store.purge_worktrees(slug)
        assert ledger(store) == []

    # 128. First clean `git worktree add` failure (e.g. missing revision) writes a CLEANED
    # sentinel instead of emptying all tables, so a non-Git directory later placed at that
    # catalog job path is refused rather than adopted as MANAGED, while creation retry still works.
    bad_job = "first-clean-add-fail"
    w_bad_add = store.settings.workspace_dir / bad_job
    with pytest.raises(GitError):
        store.run(repo, "worktree", "add", "--detach", str(w_bad_add), "refs/heads/no-such-branch")
    assert not w_bad_add.exists() and ledger(store) == []
    w_bad_add.mkdir()
    (w_bad_add / "keep.txt").write_text("do-not-adopt-failed-job", encoding="utf-8")
    with pytest.raises(ContentError, match="identity changed"):
        store.purge_worktrees(slug, job_ids=(bad_job,))
    assert (w_bad_add / "keep.txt").read_text(encoding="utf-8") == "do-not-adopt-failed-job"
    shutil.rmtree(w_bad_add)
    # Creation retry on the same job name STILL succeeds cleanly:
    _, w_bad_retry, _ = store.worktree(wiki, bad_job)
    assert w_bad_retry.is_dir() and (w_bad_retry / ".git").is_file()
    store.cleanup(repo, w_bad_retry)
    store.purge_worktrees(slug)
    assert ledger(store) == []

    # 129. An EIO opening the admin directory during purge_worktrees() propagates BEFORE
    # committing an identity-less PRUNING_STUB or clearing ledgers while the admin dir survives.
    eio_open_stub = "eio-open-admin-stub"
    store._remember_worktree(slug, store.settings.workspace_dir / eio_open_stub, app_created=True)
    meta_eo = repo / ".git/worktrees" / eio_open_stub
    meta_eo.mkdir(parents=True)
    (meta_eo / "locked").write_text("initializing\n", encoding="utf-8")
    orig_os_open = os.open
    orig_admin_dir_id = store._admin_dir_identity
    eo_armed = [False]
    eo_fired = [False]

    def eio_on_admin_open(path, flags, *a, **kw):
        if eo_armed[0] and path == eio_open_stub and not eo_fired[0]:
            eo_fired[0] = True
            raise OSError(errno.EIO, "Synthetic EIO opening admin dir")
        return orig_os_open(path, flags, *a, **kw)

    def armed_admin_dir_id(*a, **kw):
        eo_armed[0] = True
        try:
            return orig_admin_dir_id(*a, **kw)
        finally:
            eo_armed[0] = False

    with monkeypatch.context() as patch:
        patch.setattr(os, "open", eio_on_admin_open)
        patch.setattr(store, "_admin_dir_identity", armed_admin_dir_id)
        with pytest.raises(OSError, match="Synthetic EIO opening admin dir"):
            store.purge_worktrees(slug, clear_identities=False)
    assert eo_fired[0] and meta_eo.is_dir()
    # Retry completes cleanly after I/O recovers (no identity-less PRUNING_STUB committed):
    store.purge_worktrees(slug)
    assert not meta_eo.exists() and ledger(store) == []
    # Standalone purge_worktrees(clear_identities=True) also propagates EIO opening an ordinary
    # admin directory instead of clearing ledgers while leaving the admin dir behind:
    _, w_eo2, _ = store.worktree(wiki, "eio-open-admin-ord")
    meta_eo2 = repo / ".git/worktrees/eio-open-admin-ord"
    eo2_fired = [False]

    def eio_on_ord_admin_open(path, flags, *a, **kw):
        if eo_armed[0] and path == "eio-open-admin-ord" and not w_eo2.exists() and not eo2_fired[0]:
            eo2_fired[0] = True
            raise OSError(errno.EIO, "Synthetic EIO opening ordinary admin dir")
        return orig_os_open(path, flags, *a, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(os, "open", eio_on_ord_admin_open)
        patch.setattr(store, "_admin_dir_identity", armed_admin_dir_id)
        with pytest.raises(OSError, match="Synthetic EIO opening ordinary admin dir"):
            store.purge_worktrees(slug)
    assert eo2_fired[0] and not w_eo2.exists() and meta_eo2.is_dir()
    store.purge_worktrees(slug)
    assert not meta_eo2.exists() and ledger(store) == []

    # 130. A PRUNING_STUB recorded while inode generation was unavailable (preserving real birth
    # time) recovers cleanly once inode generation becomes available again on both retention and purge.
    btime_rec_name = "btime-rec-gen-restored"
    store._remember_worktree(slug, store.settings.workspace_dir / btime_rec_name, app_created=True)
    meta_br = repo / ".git/worktrees" / btime_rec_name
    meta_br.mkdir(parents=True)
    (meta_br / "locked").write_text("initializing\n", encoding="utf-8")

    def fail_before_br_rm(parent_p, name_p, *a, **kw):
        if name_p == btime_rec_name and Path(parent_p) == repo / ".git/worktrees":
            raise OSError("Synthetic interrupt after nogen-btime PRUNING_STUB")
        return orig_srv(parent_p, name_p, *a, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(lifecycle, "_dir_generation", lambda _fd: None)
        patch.setattr(lifecycle, "safe_remove_verified", fail_before_br_rm)
        with pytest.raises(OSError, match="nogen-btime PRUNING_STUB"):
            store.prune_stale_worktree_metadata(slug, {btime_rec_name})
    # Generation lookup is now restored (ext4 returns real gen while recorded gen was None);
    # matching birth time MUST establish continuity so retention removes the stub cleanly:
    assert store.prune_stale_worktree_metadata(slug, {btime_rec_name}) == [btime_rec_name]
    assert not meta_br.exists()
    store.purge_worktrees(slug)
    assert ledger(store) == []

    # 131. A valid moved checkout retaining admin basename `same-name` (with bidirectional links to
    # `different/.git`) must NOT block creation retry or retention recovery of a separate pre-Git
    # ADDING_WORKTREE reservation at the now-absent `same-name`.
    _, w_moved_src, _ = store.worktree(wiki, "moved-same-name")
    w_moved_dst = store.settings.workspace_dir / "moved-different"
    store.run(repo, "worktree", "move", str(w_moved_src), str(w_moved_dst))
    assert not w_moved_src.exists() and w_moved_dst.is_dir()
    assert (repo / ".git/worktrees/moved-same-name").is_dir()
    # Retire old `moved-same-name` worktrees row to match the post-move state before fresh reservation:
    with sqlite3.connect(store.worktree_ledger) as db, db:
        db.execute("DELETE FROM worktrees WHERE name='moved-same-name'")
        db.execute("DELETE FROM worktree_identities WHERE name='moved-same-name'")
        db.execute("DELETE FROM app_worktrees WHERE name='moved-same-name'")
    with monkeypatch.context() as patch:
        patch.setattr(subprocess, "run", crash_before_git)
        with pytest.raises(_SimulatedCrash):
            store.worktree(wiki, "moved-same-name")
    # Retention recovers the crashed pre-Git reservation despite the moved checkout's admin basename:
    assert store.prune_stale_worktree_metadata(slug, {"moved-same-name"}) == ["moved-same-name"]
    # And a second crashed pre-Git reservation recovers cleanly on creation retry:
    with monkeypatch.context() as patch:
        patch.setattr(subprocess, "run", crash_before_git)
        with pytest.raises(_SimulatedCrash):
            store.worktree(wiki, "moved-same-name")
    _, w_moved_retry, _ = store.worktree(wiki, "moved-same-name")
    assert w_moved_retry.is_dir() and (w_moved_retry / ".git").is_file()
    store.cleanup(repo, w_moved_retry)
    store.purge_worktrees(slug)
    assert not w_moved_dst.exists() and ledger(store) == []

    # 132. Numbered Git early-initializing admin stub (e.g. `num-stub1` when `num-stub` is occupied
    # by a moved worktree) is properly pruned by Case 1 retention instead of retiring `num-stub` to
    # CLEANED while stranding `num-stub1` (which would break subsequent purge with FileNotFoundError).
    w_num_base = store.settings.workspace_dir / "num-stub"
    w_num_older = store.settings.workspace_dir / "num-older"
    store.run(repo, "worktree", "add", "--detach", str(w_num_base), "HEAD")
    store.run(repo, "worktree", "move", str(w_num_base), str(w_num_older))
    with sqlite3.connect(store.worktree_ledger) as db, db:
        db.execute("DELETE FROM worktrees WHERE name='num-stub'")
        db.execute("DELETE FROM worktree_identities WHERE name='num-stub'")
        db.execute("DELETE FROM app_worktrees WHERE name='num-stub'")
    store._remember_worktree(slug, w_num_base, app_created=True, adding_worktree=True)
    meta_num1 = repo / ".git/worktrees/num-stub1"
    meta_num1.mkdir(parents=True)
    (meta_num1 / "locked").write_text("initializing\n", encoding="utf-8")
    # _has_worktree_admin_entry MUST detect the numbered gitdir-less stub `num-stub1` for `num-stub`:
    assert store._has_worktree_admin_entry(repo, w_num_base) is True
    assert store.prune_stale_worktree_metadata(slug, {"num-stub"}) == ["num-stub1"]
    assert not meta_num1.exists()
    store.purge_worktrees(slug, job_ids=("num-stub",))
    assert not w_num_older.exists() and ledger(store) == []

    # 133. Transient EIO opening a committed PRUNING_STUB admin directory during purge retry
    # propagates as OSError rather than being misreported as ContentError("identity changed").
    eio_retry_name = "eio-retry-pstub"
    store._remember_worktree(
        slug, store.settings.workspace_dir / eio_retry_name, app_created=True, adding_worktree=True
    )
    meta_er = repo / ".git/worktrees" / eio_retry_name
    meta_er.mkdir(parents=True)
    (meta_er / "locked").write_text("initializing\n", encoding="utf-8")

    def fail_before_er_rm(parent_p, name_p, *a, **kw):
        if name_p == eio_retry_name and Path(parent_p) == repo / ".git/worktrees":
            raise OSError("Synthetic interrupt after eio-retry PRUNING_STUB")
        return orig_srv(parent_p, name_p, *a, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(lifecycle, "safe_remove_verified", fail_before_er_rm)
        with pytest.raises(OSError, match="eio-retry PRUNING_STUB"):
            store.prune_stale_worktree_metadata(slug, {eio_retry_name})
    er_fired = [False]

    def eio_on_retry_open(path, flags, *a, **kw):
        if eo_armed[0] and path == eio_retry_name and not er_fired[0]:
            er_fired[0] = True
            raise OSError(errno.EIO, "Synthetic EIO on committed admin retry")
        return orig_os_open(path, flags, *a, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(os, "open", eio_on_retry_open)
        patch.setattr(store, "_admin_dir_identity", armed_admin_dir_id)
        with pytest.raises(OSError, match="committed admin retry"):
            store.purge_worktrees(slug)
    assert er_fired[0] and meta_er.is_dir()
    store.purge_worktrees(slug)
    assert not meta_er.exists() and ledger(store) == []

    # 134. Case 1 retention MUST NOT remove an empty early-stub checkout directory that is also
    # recorded as a workspace root (e.g. for another wiki) or protected storage path.
    w_prot_root = store.settings.workspace_dir / "prot-root-stub"
    store._remember_worktree(slug, w_prot_root, app_created=True, adding_worktree=True)
    w_prot_root.mkdir()
    store._remember_worktree("beta", w_prot_root / "otherjob", workspace=w_prot_root, app_created=True)
    meta_pr = repo / ".git/worktrees/prot-root-stub1"
    meta_pr.mkdir(parents=True)
    (meta_pr / "locked").write_text("initializing\n", encoding="utf-8")
    assert store.prune_stale_worktree_metadata(slug, {"prot-root-stub"}) == []
    assert w_prot_root.is_dir() and meta_pr.is_dir()
    store._validate_all_workspace_roots()
    # Clean up fixture rows and dirs:
    with sqlite3.connect(store.worktree_ledger) as db, db:
        db.execute("DELETE FROM worktrees WHERE wiki='beta'")
        db.execute("DELETE FROM app_worktrees WHERE wiki='beta'")
        db.execute("DELETE FROM worktree_identities WHERE wiki='beta'")
    assert store.prune_stale_worktree_metadata(slug, {"prot-root-stub"}) == ["prot-root-stub1"]
    assert not w_prot_root.exists() and not meta_pr.exists()
    store.purge_worktrees(slug)
    assert ledger(store) == []

    # 135. Transient EIO from Linux statx(STATX_BTIME) while verifying a committed PRUNING_STUB
    # admin directory during purge propagates as OSError rather than ContentError("identity changed").
    if lifecycle._LIBC_STATX is not None:
        import ctypes

        stx_stub_name = "statx-eio-pstub"
        store._remember_worktree(
            slug, store.settings.workspace_dir / stx_stub_name, app_created=True, adding_worktree=True
        )
        meta_stx = repo / ".git/worktrees" / stx_stub_name
        meta_stx.mkdir(parents=True)
        (meta_stx / "locked").write_text("initializing\n", encoding="utf-8")

        def fail_before_stx_rm(parent_p, name_p, *a, **kw):
            if name_p == stx_stub_name and Path(parent_p) == repo / ".git/worktrees":
                raise OSError("Synthetic interrupt after statx-eio PRUNING_STUB")
            return orig_srv(parent_p, name_p, *a, **kw)

        with monkeypatch.context() as patch:
            patch.setattr(lifecycle, "safe_remove_verified", fail_before_stx_rm)
            with pytest.raises(OSError, match="statx-eio PRUNING_STUB"):
                store.prune_stale_worktree_metadata(slug, {stx_stub_name})
        orig_statx = lifecycle._LIBC_STATX
        stx_ino = meta_stx.stat().st_ino
        stx_fired = [False]

        def fail_statx_eio(fd, path, flags, mask, buf):
            if fd >= 0 and os.fstat(fd).st_ino == stx_ino and not stx_fired[0]:
                stx_fired[0] = True
                ctypes.set_errno(errno.EIO)
                return -1
            return orig_statx(fd, path, flags, mask, buf)

        with monkeypatch.context() as patch:
            patch.setattr(lifecycle, "_LIBC_STATX", fail_statx_eio)
            with pytest.raises(OSError) as exc_info:
                store.purge_worktrees(slug, clear_identities=False)
            assert exc_info.value.errno == errno.EIO
        assert stx_fired[0] and meta_stx.is_dir()
        store.purge_worktrees(slug)
        assert not meta_stx.exists() and ledger(store) == []

    # 136. Interrupted Case 1 retention on a job that still carries a prior positive checkout
    # identity (from before rollback) preserves the positive identity AND commits a separate
    # detached PRUNING_STUB intent before unlinking `locked`, so both retention retry and
    # permanent purge finish cleanly instead of failing with FileNotFoundError on `commondir`.
    _, w_rb_pos, _ = store.worktree(wiki, "rollback-pos-pstub")
    # Simulate rollback cleanup removing checkout + worktrees/app_worktrees while leaving positive identity:
    store.run(repo, "worktree", "remove", "--force", str(w_rb_pos))
    with sqlite3.connect(store.worktree_ledger) as db, db:
        db.execute("DELETE FROM worktrees WHERE name='rollback-pos-pstub'")
        db.execute("DELETE FROM app_worktrees WHERE name='rollback-pos-pstub'")
    # Older binary starts an add for the same job name and stops after writing locked=initializing:
    store._remember_worktree(slug, w_rb_pos, app_created=True)
    meta_rbp = repo / ".git/worktrees/rollback-pos-pstub"
    meta_rbp.mkdir(parents=True)
    (meta_rbp / "locked").write_text("initializing\n", encoding="utf-8")

    def interrupt_after_unlink_locked(parent_p, name_p, *a, **kw):
        if name_p == "rollback-pos-pstub" and Path(parent_p) == repo / ".git/worktrees":
            (Path(parent_p) / name_p / "locked").unlink(missing_ok=True)
            raise OSError("Synthetic interrupt after unlinking locked on rollback stub")
        return orig_srv(parent_p, name_p, *a, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(lifecycle, "safe_remove_verified", interrupt_after_unlink_locked)
        with pytest.raises(OSError, match="unlinking locked on rollback stub"):
            store.prune_stale_worktree_metadata(slug, {"rollback-pos-pstub"})
    assert meta_rbp.is_dir() and list(meta_rbp.iterdir()) == []
    # Positive identity at (root, rollback-pos-pstub) is STILL preserved while detached intent exists:
    pos_ident = store._worktree_identities(slug)[(str(store.settings.workspace_dir), "rollback-pos-pstub")]
    assert pos_ident[0] >= 0
    assert "rollback-pos-pstub" in store.pending_pruning_stub_names(slug)
    # Retention retry removes the empty admin directory cleanly:
    assert store.prune_stale_worktree_metadata(slug, {"rollback-pos-pstub"}) == ["rollback-pos-pstub"]
    assert not meta_rbp.exists()
    # Repeat with permanent purge taking over right after the interrupted unlink:
    _, w_rb_pos2, _ = store.worktree(wiki, "rollback-pos-pstub2")
    store.run(repo, "worktree", "remove", "--force", str(w_rb_pos2))
    with sqlite3.connect(store.worktree_ledger) as db, db:
        db.execute("DELETE FROM worktrees WHERE name='rollback-pos-pstub2'")
        db.execute("DELETE FROM app_worktrees WHERE name='rollback-pos-pstub2'")
    store._remember_worktree(slug, w_rb_pos2, app_created=True)
    meta_rbp2 = repo / ".git/worktrees/rollback-pos-pstub2"
    meta_rbp2.mkdir(parents=True)
    (meta_rbp2 / "locked").write_text("initializing\n", encoding="utf-8")

    def interrupt_after_unlink_locked2(parent_p, name_p, *a, **kw):
        if name_p == "rollback-pos-pstub2" and Path(parent_p) == repo / ".git/worktrees":
            (Path(parent_p) / name_p / "locked").unlink(missing_ok=True)
            raise OSError("Synthetic interrupt after unlinking locked2")
        return orig_srv(parent_p, name_p, *a, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(lifecycle, "safe_remove_verified", interrupt_after_unlink_locked2)
        with pytest.raises(OSError, match="unlinking locked2"):
            store.prune_stale_worktree_metadata(slug, {"rollback-pos-pstub2"})
    assert meta_rbp2.is_dir() and list(meta_rbp2.iterdir()) == []
    store.purge_worktrees(slug)
    assert not meta_rbp2.exists() and ledger(store) == []

    # 137. Transient EIO reading `.git` (or admin `commondir`/`gitdir`) during final
    # `_verify_open_worktree_fd()` propagates as OSError rather than ContentError("identity changed").
    _, w_vfy_eio, _ = store.worktree(wiki, "verify-fd-eio")
    vfy_fired = [False]

    def eio_on_verify_git(path, flags, *a, **kw):
        if path == ".git" and kw.get("dir_fd") is not None and not vfy_fired[0]:
            vfy_fired[0] = True
            raise OSError(errno.EIO, "Synthetic EIO on descriptor-relative .git open")
        return orig_os_open(path, flags, *a, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(os, "open", eio_on_verify_git)
        with pytest.raises(OSError) as exc_info:
            store.purge_worktrees(slug)
        assert exc_info.value.errno == errno.EIO
    assert vfy_fired[0] and w_vfy_eio.is_dir()
    store.purge_worktrees(slug)
    assert not w_vfy_eio.exists() and ledger(store) == []

    # 138. Present-checkout Case 1 retention reconciles any prior positive identity before
    # touching disk: an empty `.git`-less replacement at a positively bound path is refused,
    # AND a `.git`-bearing early checkout still scans for any relocated prior positive checkout.
    _, w_pos_pres, _ = store.worktree(wiki, "pos-present-stub")
    reloc_pos_pres = store.settings.workspace_dir / "relocated-pos-pres"
    w_pos_pres.rename(reloc_pos_pres)
    (reloc_pos_pres / ".git").unlink()
    store.run(repo, "worktree", "prune")
    with sqlite3.connect(store.worktree_ledger) as db, db:
        db.execute(
            "UPDATE app_worktrees SET work_dev=NULL, work_ino=NULL, gitfile_ino=NULL, gitfile_ctime_ns=NULL "
            "WHERE name='pos-present-stub'"
        )
    meta_pp = repo / ".git/worktrees/pos-present-stub"
    meta_pp.mkdir(parents=True)
    (meta_pp / "locked").write_text("initializing\n", encoding="utf-8")
    (meta_pp / "gitdir").write_text(f"{w_pos_pres / '.git'}\n", encoding="utf-8")
    # (a) Empty `.git`-less replacement at `pos-present-stub`: refused & positive binding kept:
    w_pos_pres.mkdir()
    assert store.prune_stale_worktree_metadata(slug, {"pos-present-stub"}) == []
    assert w_pos_pres.is_dir() and meta_pp.is_dir()
    assert store._worktree_identities(slug)[(str(store.settings.workspace_dir), "pos-present-stub")][0] >= 0
    # (b) Even with a `.git` pointer back to `meta_pp`, the relocated `.git`-less prior checkout
    # `reloc_pos_pres` MUST veto retention and preserve the positive binding:
    (w_pos_pres / ".git").write_text(f"gitdir: {meta_pp}\n", encoding="utf-8")
    assert store.prune_stale_worktree_metadata(slug, {"pos-present-stub"}) == []
    assert w_pos_pres.is_dir() and meta_pp.is_dir()
    assert store._worktree_identities(slug)[(str(store.settings.workspace_dir), "pos-present-stub")][0] >= 0
    # Once the relocated checkout is gone, retention cleanly removes the `.git`-bearing early stub:
    shutil.rmtree(reloc_pos_pres)
    assert store.prune_stale_worktree_metadata(slug, {"pos-present-stub"}) == ["pos-present-stub"]
    assert not w_pos_pres.exists() and not meta_pp.exists()
    store.purge_worktrees(slug)
    assert ledger(store) == []

    # 139. Retiring a detached `-8` prune intent happens in the SAME atomic SQLite transaction as
    # `_forget_cleaned_worktree()`: once `_forget_cleaned_worktree()` commits, zero `-8` rows
    # remain and `pending_pruning_stub_names()` is immediately empty.
    _, w_atom_det, _ = store.worktree(wiki, "atomic-detached-ret")
    store.run(repo, "worktree", "remove", "--force", str(w_atom_det))
    with sqlite3.connect(store.worktree_ledger) as db, db:
        db.execute("DELETE FROM worktrees WHERE name='atomic-detached-ret'")
        db.execute("DELETE FROM app_worktrees WHERE name='atomic-detached-ret'")
    store._remember_worktree(slug, w_atom_det, app_created=True)
    meta_ad = repo / ".git/worktrees/atomic-detached-ret"
    meta_ad.mkdir(parents=True)
    (meta_ad / "locked").write_text("initializing\n", encoding="utf-8")
    assert store.prune_stale_worktree_metadata(slug, {"atomic-detached-ret"}) == ["atomic-detached-ret"]
    assert store._detached_prune_intents(slug) == []
    assert store.pending_pruning_stub_names(slug) == []
    store.purge_worktrees(slug)
    assert ledger(store) == []

    # 140. Transient EIO reading `locked` inside an early-stub admin directory during final
    # `_verify_open_worktree_fd()` propagates as OSError (errno=EIO) rather than ContentError.
    eio_es_name = "early-stub-locked-eio"
    w_es_eio = store.settings.workspace_dir / eio_es_name
    store._remember_worktree(slug, w_es_eio, app_created=True, adding_worktree=True)
    meta_ese = repo / ".git/worktrees" / eio_es_name
    meta_ese.mkdir(parents=True)
    (meta_ese / "locked").write_text("initializing\n", encoding="utf-8")
    (meta_ese / "gitdir").write_text(f"{w_es_eio / '.git'}\n", encoding="utf-8")
    w_es_eio.mkdir()
    (w_es_eio / ".git").write_text(f"gitdir: {meta_ese}\n", encoding="utf-8")
    orig_local_meta = store._local_metadata
    orig_verify_fd = store._verify_open_worktree_fd
    in_verify = [False]
    locked_eio_fired = [False]

    def tracked_verify_fd(*a, **kw):
        in_verify[0] = True
        try:
            return orig_verify_fd(*a, **kw)
        finally:
            in_verify[0] = False

    def eio_on_locked_read(path):
        if in_verify[0] and Path(path) == meta_ese / "locked" and not locked_eio_fired[0]:
            locked_eio_fired[0] = True
            raise OSError(errno.EIO, "Synthetic EIO reading early-stub locked")
        return orig_local_meta(path)

    with monkeypatch.context() as patch:
        patch.setattr(store, "_verify_open_worktree_fd", tracked_verify_fd)
        patch.setattr(store, "_local_metadata", eio_on_locked_read)
        with pytest.raises(OSError) as exc_info:
            store.purge_worktrees(slug)
        assert exc_info.value.errno == errno.EIO
    assert locked_eio_fired[0] and w_es_eio.is_dir() and meta_ese.is_dir()
    store.purge_worktrees(slug)
    assert not w_es_eio.exists() and not meta_ese.exists() and ledger(store) == []

    # 141. Malformed early-stub admin directory containing a subdirectory named `HEAD` is
    # rejected by `_is_early_initializing_stub()` instead of recursively deleting its files.
    mal_name = "malformed-head-dir"
    store._remember_worktree(slug, store.settings.workspace_dir / mal_name, app_created=True)
    meta_mal = repo / ".git/worktrees" / mal_name
    meta_mal.mkdir(parents=True)
    (meta_mal / "locked").write_text("initializing\n", encoding="utf-8")
    (meta_mal / "HEAD").mkdir()
    (meta_mal / "HEAD/keep.txt").write_text("do-not-delete-head-dir", encoding="utf-8")
    assert store.prune_stale_worktree_metadata(slug, {mal_name}) == []
    assert (meta_mal / "HEAD/keep.txt").read_text(encoding="utf-8") == "do-not-delete-head-dir"
    shutil.rmtree(meta_mal)
    with sqlite3.connect(store.worktree_ledger) as db, db:
        db.execute("DELETE FROM worktrees WHERE name=?", (mal_name,))
        db.execute("DELETE FROM app_worktrees WHERE name=?", (mal_name,))

    # 142. One-way checkout `.git` pointer pointing to a `gitdir`-less early admin stub (no
    # backlink in `metadata/gitdir`) is refused rather than deleted by retention or purge.
    oneway_name = "oneway-early-stub"
    w_oneway = store.settings.workspace_dir / oneway_name
    store._remember_worktree(slug, w_oneway, app_created=True)
    meta_ow = repo / ".git/worktrees" / oneway_name
    meta_ow.mkdir(parents=True)
    (meta_ow / "locked").write_text("initializing\n", encoding="utf-8")
    w_oneway.mkdir()
    (w_oneway / ".git").write_text(f"gitdir: {meta_ow}\n", encoding="utf-8")
    assert store.prune_stale_worktree_metadata(slug, {oneway_name}) == []
    assert w_oneway.is_dir() and meta_ow.is_dir()
    with pytest.raises((ContentError, FileNotFoundError)):
        store.purge_worktrees(slug)
    assert w_oneway.is_dir() and meta_ow.is_dir()
    shutil.rmtree(w_oneway)
    shutil.rmtree(meta_ow)
    with sqlite3.connect(store.worktree_ledger) as db, db:
        db.execute("DELETE FROM worktrees WHERE name=?", (oneway_name,))
        db.execute("DELETE FROM app_worktrees WHERE name=?", (oneway_name,))

    # 143. Retention interrupted on either side of `.git` removal (before unlinking `.git` OR
    # after unlinking `.git` before `rmdir`) recovers cleanly under BOTH retention retry AND
    # direct permanent purge takeover (`purge_worktrees(..., clear_identities=False)` and
    # standalone `purge_worktrees()`), for BOTH inline `-5` intents and detached `-8` intents
    # preserving a prior positive checkout binding.
    orig_os_rmdir = os.rmdir

    def make_early_git_stub(name_s: str, *, with_prior_positive: bool):
        w_s = store.settings.workspace_dir / name_s
        if with_prior_positive:
            _, w_prev, _ = store.worktree(wiki, name_s)
            store.run(repo, "worktree", "remove", "--force", str(w_prev))
            with sqlite3.connect(store.worktree_ledger) as db, db:
                db.execute("DELETE FROM worktrees WHERE name=?", (name_s,))
                db.execute("DELETE FROM app_worktrees WHERE name=?", (name_s,))
        store._remember_worktree(slug, w_s, app_created=True)
        m_s = repo / ".git/worktrees" / name_s
        m_s.mkdir(parents=True)
        (m_s / "locked").write_text("initializing\n", encoding="utf-8")
        (m_s / "gitdir").write_text(f"{w_s / '.git'}\n", encoding="utf-8")
        w_s.mkdir()
        (w_s / ".git").write_text(f"gitdir: {m_s}\n", encoding="utf-8")
        return w_s, m_s

    # (a) Detached `-8` intent interrupted after `.git` unlink -> retention retry succeeds:
    w_ies, meta_ies = make_early_git_stub("int-early-rmdir", with_prior_positive=True)
    ies_fired = [False]

    def fail_rmdir_ies(path, *a, **kw):
        if path == "int-early-rmdir" and not ies_fired[0]:
            ies_fired[0] = True
            raise OSError(errno.EIO, "Synthetic EIO on early-stub checkout rmdir")
        return orig_os_rmdir(path, *a, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(os, "rmdir", fail_rmdir_ies)
        with pytest.raises(OSError) as exc_info:
            store.prune_stale_worktree_metadata(slug, {"int-early-rmdir"})
        assert exc_info.value.errno == errno.EIO
    assert ies_fired[0] and w_ies.is_dir() and list(w_ies.iterdir()) == [] and meta_ies.is_dir()
    assert store.prune_stale_worktree_metadata(slug, {"int-early-rmdir"}) == ["int-early-rmdir"]
    assert not w_ies.exists() and not meta_ies.exists()
    store.purge_worktrees(slug)
    assert ledger(store) == []

    # (b) Direct permanent purge takeover (both `clear_identities=False` and `True`) across all 4
    # combinations: {inline -5, detached -8} x {interrupted after .git unlink, before .git unlink}.
    for suffix, has_prior, stop_before_git in [
        ("purge-inline-after-git", False, False),
        ("purge-detached-after-git", True, False),
        ("purge-inline-before-git", False, True),
        ("purge-detached-before-git", True, True),
    ]:
        w_t, m_t = make_early_git_stub(suffix, with_prior_positive=has_prior)
        fired = [False]

        def fail_step(path_or_parent, *a, _s=suffix, _before=stop_before_git, _f=fired, **kw):
            if _before:
                name_arg = a[0] if a else ""
                if name_arg == _s and Path(path_or_parent) == store.settings.workspace_dir and not _f[0]:
                    _f[0] = True
                    raise OSError(errno.EIO, f"Synthetic interrupt before .git unlink on {_s}")
                return orig_srv(path_or_parent, *a, **kw)
            if path_or_parent == _s and not _f[0]:
                _f[0] = True
                raise OSError(errno.EIO, f"Synthetic interrupt after .git unlink on {_s}")
            return orig_os_rmdir(path_or_parent, *a, **kw)

        with monkeypatch.context() as patch:
            if stop_before_git:
                patch.setattr(lifecycle, "safe_remove_verified", fail_step)
            else:
                patch.setattr(os, "rmdir", fail_step)
            with pytest.raises(OSError) as exc_info:
                store.prune_stale_worktree_metadata(slug, {suffix})
            assert exc_info.value.errno == errno.EIO
        assert fired[0] and w_t.is_dir() and m_t.is_dir()
        assert (w_t / ".git").is_file() is stop_before_git
        # Production purge call (`clear_identities=False`) takes over directly from interrupted retention:
        store.purge_worktrees(slug, clear_identities=False)
        assert not w_t.exists() and store._purge_phase_done(slug)
        # Clear WORKTREES_PURGED and verify standalone purge cleanup as well:
        store.clear_purge_identities(slug)
        shutil.rmtree(m_t, ignore_errors=True)
        assert ledger(store) == []

    # 144. Interrupting purge takeover of an inline `-5` PRUNING_STUB right after the checkout plan
    # commits preserves the original admin identity/snapshot in a detached `-8` intent so retry
    # rejects a byte-identical replacement admin directory (different inode) before removing either dir.
    w_pveto, m_pveto = make_early_git_stub("inline-plan-veto", with_prior_positive=False)
    pv_rmdir_fired = [False]

    def fail_pv_rmdir(path, *a, **kw):
        if path == "inline-plan-veto" and not pv_rmdir_fired[0]:
            pv_rmdir_fired[0] = True
            raise OSError(errno.EIO, "Synthetic EIO on inline-plan-veto rmdir")
        return orig_os_rmdir(path, *a, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(os, "rmdir", fail_pv_rmdir)
        with pytest.raises(OSError):
            store.prune_stale_worktree_metadata(slug, {"inline-plan-veto"})
    assert pv_rmdir_fired[0] and w_pveto.is_dir() and list(w_pveto.iterdir()) == [] and m_pveto.is_dir()
    # Now interrupt purge_worktrees() right at its first safe_remove_verified (after plan commit):
    def fail_first_srv(parent_p, name_p, *a, **kw):
        if name_p == "inline-plan-veto":
            raise OSError("Synthetic interrupt after plan commit")
        return orig_srv(parent_p, name_p, *a, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(lifecycle, "safe_remove_verified", fail_first_srv)
        with pytest.raises(OSError, match="after plan commit"):
            store.purge_worktrees(slug)
    assert w_pveto.is_dir() and m_pveto.is_dir()
    # Move original admin aside and place a byte-identical replacement on a different inode:
    saved_m_pveto = tmp_path / "saved-inline-plan-veto"
    m_pveto.rename(saved_m_pveto)
    shutil.copytree(saved_m_pveto, m_pveto)
    with pytest.raises(ContentError, match="identity changed"):
        store.purge_worktrees(slug)
    assert w_pveto.is_dir() and m_pveto.is_dir()
    # Restore original admin directory -> retry completes cleanly:
    shutil.rmtree(m_pveto)
    saved_m_pveto.rename(m_pveto)
    store.purge_worktrees(slug)
    assert not w_pveto.exists() and not m_pveto.exists() and ledger(store) == []

    # 145. If an early-stub checkout interrupted right after `.git` unlink (before `rmdir`) is
    # relocated under another workspace directory (with a draft written inside it), BOTH
    # `prune_stale_worktree_metadata()` AND `purge_worktrees(..., clear_identities=False)` detect
    # the relocated `empty_work` identity and refuse to certify CLEANED or WORKTREES_PURGED.
    for reloc_name, has_prior in [("reloc-ew-inline", False), ("reloc-ew-detached", True)]:
        w_rew, m_rew = make_early_git_stub(reloc_name, with_prior_positive=has_prior)
        rew_fired = [False]

        def fail_rew_rmdir(path, *a, _n=reloc_name, _f=rew_fired, **kw):
            if path == _n and not _f[0]:
                _f[0] = True
                raise OSError(errno.EIO, f"Synthetic EIO on {_n} rmdir")
            return orig_os_rmdir(path, *a, **kw)

        with monkeypatch.context() as patch:
            patch.setattr(os, "rmdir", fail_rew_rmdir)
            with pytest.raises(OSError):
                store.prune_stale_worktree_metadata(slug, {reloc_name})
        assert rew_fired[0] and w_rew.is_dir() and list(w_rew.iterdir()) == [] and m_rew.is_dir()
        retained_dir = store.settings.workspace_dir / "retained-ew"
        retained_dir.mkdir(exist_ok=True)
        moved_ew = retained_dir / reloc_name
        w_rew.rename(moved_ew)
        (moved_ew / "draft.md").write_text("surviving draft", encoding="utf-8")
        # Retention refuses to retire the obligation while relocated empty_work exists:
        assert store.prune_stale_worktree_metadata(slug, {reloc_name}) == []
        assert m_rew.is_dir() and (moved_ew / "draft.md").read_text(encoding="utf-8") == "surviving draft"
        # Permanent purge also refuses WORKTREES_PURGED while relocated empty_work exists:
        with pytest.raises(ContentError, match="relocated"):
            store.purge_worktrees(slug, clear_identities=False)
        assert not store._purge_phase_done(slug) and m_rew.is_dir()
        # Once the relocated directory is removed, purge completes cleanly:
        shutil.rmtree(retained_dir)
        store.purge_worktrees(slug)
        assert not m_rew.exists() and ledger(store) == []

    # 146. Foreign-storage guard protects another wiki's saved `empty_work` directory (for both
    # inline `-5` and detached `-8` PRUNING_STUB intents, including when a detached `-8` intent
    # coexists with an older positive row at the same job name) even after `.git` has been unlinked
    # and the directory was relocated inside another wiki's cleanup or purge target.
    other_slug = "beta-foreign-ew"
    other_repo = store.repo(other_slug)
    shutil.copytree(repo, other_repo)
    shutil.rmtree(other_repo / ".git/worktrees", ignore_errors=True)
    other_wiki = {**wiki, "slug": other_slug}
    for f_name, f_prior in [("foreign-ew-detached", True), ("foreign-ew-inline", False)]:
        if f_prior:
            _, w_old, _ = store.worktree(other_wiki, f_name)
            shutil.rmtree(w_old)
            shutil.rmtree(other_repo / ".git/worktrees" / f_name, ignore_errors=True)
            with store._worktree_db() as db:
                db.execute("DELETE FROM worktrees WHERE wiki=? AND name=?", (other_slug, f_name))
                db.execute("DELETE FROM app_worktrees WHERE wiki=? AND name=?", (other_slug, f_name))
        w_f = store.settings.workspace_dir / f_name
        w_f.mkdir(parents=True, exist_ok=True)
        m_f = other_repo / ".git/worktrees" / f_name
        m_f.mkdir(parents=True, exist_ok=True)
        (m_f / "locked").write_text("initializing\n", encoding="utf-8")
        (m_f / "gitdir").write_text(str(w_f / ".git") + "\n", encoding="utf-8")
        (w_f / ".git").write_text(f"gitdir: {m_f}\n", encoding="utf-8")
        store._remember_worktree(other_slug, w_f, app_created=True)
        f_rmdir_fired = [False]

        def fail_f_rmdir(path, *a, _n=f_name, _f=f_rmdir_fired, **kw):
            if path == _n and not _f[0]:
                _f[0] = True
                raise OSError(errno.EIO, f"Synthetic EIO on {_n} rmdir")
            return orig_os_rmdir(path, *a, **kw)

        with monkeypatch.context() as patch:
            patch.setattr(os, "rmdir", fail_f_rmdir)
            with pytest.raises(OSError):
                store.prune_stale_worktree_metadata(other_slug, {f_name})
        assert f_rmdir_fired[0] and w_f.is_dir() and list(w_f.iterdir()) == [] and m_f.is_dir()
        # Relocate other_slug's `.git`-less interrupted checkout INSIDE pilot's live worktree:
        repo_a, w_a, _ = store.worktree(wiki, f"host-{f_name}")
        nested_foreign = w_a / "saved-foreign-draft"
        w_f.rename(nested_foreign)
        (nested_foreign / "draft.md").write_text("other wiki draft", encoding="utf-8")
        # Both normal cleanup() and permanent purge_worktrees() refuse to delete w_a:
        with pytest.raises(ContentError, match="encloses another wiki"):
            store.cleanup(repo_a, w_a)
        assert (nested_foreign / "draft.md").read_text(encoding="utf-8") == "other wiki draft"
        with pytest.raises(ContentError, match="encloses another wiki"):
            store.purge_worktrees(slug, clear_identities=False)
        assert (nested_foreign / "draft.md").read_text(encoding="utf-8") == "other wiki draft"
        # Move foreign draft out so cleanup and purge succeed cleanly:
        nested_foreign.rename(w_f)
        (w_f / "draft.md").unlink()
        store.cleanup(repo_a, w_a)
        assert store.prune_stale_worktree_metadata(other_slug, {f_name}) == [f_name]
        assert not w_f.exists() and not m_f.exists()
    store.purge_worktrees(other_slug)
    shutil.rmtree(other_repo, ignore_errors=True)
    store.purge_worktrees(slug)
    assert ledger(store) == []

    # 147. Managed preview cleanup interrupted at final `rmdir` (leaving a positive
    # `EMPTY_ONLY:MANAGED:...` identity after unlinking `.wiki-hub-workspace`): if that directory
    # is moved to either a nested path or a top-level sibling path and receives a draft, purge
    # refuses to certify `WORKTREES_PURGED` or adopt/delete the draft.
    for reloc_mode in ("nested", "top-level"):
        prev_dir_holder: list[Path] = []
        mp_fired = [False]

        def fail_mp_rmdir(path, *a, _h=prev_dir_holder, _f=mp_fired, **kw):
            if _h and path == _h[0].name and not _f[0]:
                _f[0] = True
                raise OSError(errno.EIO, "Synthetic EIO on managed preview rmdir")
            return orig_os_rmdir(path, *a, **kw)

        with monkeypatch.context() as patch:
            patch.setattr(os, "rmdir", fail_mp_rmdir)
            with pytest.raises(OSError, match="managed preview rmdir"):
                with store.managed_workspace(slug, "preview") as pw:
                    prev_dir_holder.append(pw)
                    (pw / "scratch.txt").write_text("temp", encoding="utf-8")
        pw = prev_dir_holder[0]
        assert mp_fired[0] and pw.is_dir() and list(pw.iterdir()) == []
        if reloc_mode == "nested":
            holder = store.settings.workspace_dir / "retained-managed-preview"
            holder.mkdir(exist_ok=True)
            moved_pw = holder / pw.name
        else:
            holder = None
            moved_pw = store.settings.workspace_dir / f"renamed-{pw.name}"
        pw.rename(moved_pw)
        (moved_pw / "draft.md").write_text("relocated preview draft", encoding="utf-8")
        # Even if a pre-ledger catalog job_id collides with the top-level renamed path, purge
        # refuses to adopt or delete the relocated EMPTY_ONLY directory and never certifies purge:
        with pytest.raises(ContentError, match="relocated|identity cannot be verified"):
            store.purge_worktrees(slug, job_ids={moved_pw.name}, clear_identities=False)
        assert not store._purge_phase_done(slug)
        assert (moved_pw / "draft.md").read_text(encoding="utf-8") == "relocated preview draft"
        shutil.rmtree(holder if holder is not None else moved_pw)
        store.purge_worktrees(slug)
        assert ledger(store) == []

    # 148. Relocating an interrupted managed preview (`EMPTY_ONLY:MANAGED:...`) beneath an
    # accounted purge target (such as a pre-ledger catalog job directory) MUST be caught by
    # descending into accounted targets in `_scan_nested_relocations()`, refusing recursive
    # removal and preserving the nested draft.
    cat_preview_holder: list[Path] = []
    cat_rmdir_fired = [False]

    def fail_cat_rmdir(path, *a, **kw):
        if cat_preview_holder and path == cat_preview_holder[0].name and not cat_rmdir_fired[0]:
            cat_rmdir_fired[0] = True
            raise OSError(errno.EIO, "Synthetic EIO on catalog-nested preview rmdir")
        return orig_os_rmdir(path, *a, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(os, "rmdir", fail_cat_rmdir)
        with pytest.raises(OSError, match="catalog-nested preview rmdir"):
            with store.managed_workspace(slug, "preview") as pw_cat:
                cat_preview_holder.append(pw_cat)
    pw_cat = cat_preview_holder[0]
    assert cat_rmdir_fired[0] and pw_cat.is_dir() and list(pw_cat.iterdir()) == []
    catalog_job = store.settings.workspace_dir / "legacy-cat-encloser"
    catalog_job.mkdir()
    nested_pw = catalog_job / pw_cat.name
    pw_cat.rename(nested_pw)
    (nested_pw / "draft.md").write_text("nested inside catalog job", encoding="utf-8")
    with pytest.raises(ContentError, match="relocated"):
        store.purge_worktrees(slug, job_ids={"legacy-cat-encloser"}, clear_identities=False)
    assert not store._purge_phase_done(slug)
    assert (nested_pw / "draft.md").read_text(encoding="utf-8") == "nested inside catalog job"
    shutil.rmtree(nested_pw)
    store.purge_worktrees(slug, job_ids={"legacy-cat-encloser"})
    assert not catalog_job.exists() and ledger(store) == []

    # 149. Interrupted managed preview (`EMPTY_ONLY:MANAGED:...`) whose `worktrees` row was lost
    # (e.g. rollback-era removal) while the empty directory remains at its recorded path: inventory
    # restores the `worktrees` row so `purge_worktrees(clear_identities=False)` removes the
    # directory before certifying `WORKTREES_PURGED`.
    lost_row_holder: list[Path] = []
    lost_rmdir_fired = [False]

    def fail_lost_rmdir(path, *a, **kw):
        if lost_row_holder and path == lost_row_holder[0].name and not lost_rmdir_fired[0]:
            lost_rmdir_fired[0] = True
            raise OSError(errno.EIO, "Synthetic EIO on lost-row preview rmdir")
        return orig_os_rmdir(path, *a, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(os, "rmdir", fail_lost_rmdir)
        with pytest.raises(OSError, match="lost-row preview rmdir"):
            with store.managed_workspace(slug, "preview") as pw_lost:
                lost_row_holder.append(pw_lost)
    pw_lost = lost_row_holder[0]
    assert lost_rmdir_fired[0] and pw_lost.is_dir() and list(pw_lost.iterdir()) == []
    with store._worktree_db() as db:
        db.execute("DELETE FROM worktrees WHERE wiki=? AND name=?", (slug, pw_lost.name))
    store.purge_worktrees(slug, clear_identities=False)
    assert not pw_lost.exists() and store._purge_phase_done(slug)
    store.clear_purge_identities(slug)
    assert ledger(store) == []

    # 150. Surviving `CREATING_MANAGED` (`work_device=-3`) identity with a lost `worktrees` row
    # enforces its persisted `(root_device, root_inode)` in BOTH current and former workspace
    # roots (whether the child path is present in a replacement root or absent), refusing to
    # delete an unrelated replacement empty directory or certify `WORKTREES_PURGED`.
    for root_case in ("current", "former"):
        cm_orig_ws = store.settings.workspace_dir
        cm_name = f"preview-{root_case}-0123456789abcdef"
        cm_child = cm_orig_ws / cm_name
        cm_child.mkdir()
        store._remember_worktree(slug, cm_child, workspace=cm_orig_ws, creating_managed=True)
        with store._worktree_db() as db:
            db.execute("DELETE FROM worktrees WHERE wiki=? AND name=?", (slug, cm_name))
        if root_case == "former":
            alt_ws = tmp_path / "alt-ws-cm"
            alt_ws.mkdir(exist_ok=True)
            alt_store = GitStore(
                type(store.settings)(**{**vars(store.settings), "workspace_dir": alt_ws}),
                store.forgejo,
            )
        else:
            alt_store = store
        moved_root = tmp_path / f"moved-root-{root_case}"
        cm_orig_ws.rename(moved_root)
        cm_orig_ws.mkdir(mode=0o700)
        # (a) Unrelated replacement empty child at same name in replaced root:
        repl_child = cm_orig_ws / cm_name
        repl_child.mkdir()
        with pytest.raises(ContentError, match="workspace root is missing or changed"):
            alt_store.purge_worktrees(slug, clear_identities=False)
        assert repl_child.is_dir() and (moved_root / cm_name).is_dir() and not alt_store._purge_phase_done(slug)
        # (b) Absent child in replaced root:
        repl_child.rmdir()
        with pytest.raises(ContentError, match="workspace root is missing or changed"):
            alt_store.purge_worktrees(slug, clear_identities=False)
        assert (moved_root / cm_name).is_dir() and not alt_store._purge_phase_done(slug)
        # Restore original root -> purge removes original empty child and completes cleanly:
        cm_orig_ws.rmdir()
        moved_root.rename(cm_orig_ws)
        alt_store.purge_worktrees(slug)
        assert not cm_child.exists() and ledger(store) == []

    # 151. Identity-only `ADDING_WORKTREE` (`work_device=-7`, `worktrees` row dropped) still
    # validates its persisted `(root_device, root_inode)`, admin-entry absence, and relocation
    # safety before a same-name `worktree()` add retry can reclaim or overwrite the row.
    add_orig_ws = store.settings.workspace_dir
    add_name = "ident-only-adding-retry"
    add_path = add_orig_ws / add_name
    store._remember_worktree(slug, add_path, app_created=True, adding_worktree=True)
    with store._worktree_db() as db:
        orig_root_row = db.execute(
            "SELECT root_device, root_inode FROM worktree_identities WHERE root=? AND name=? AND wiki=?",
            (str(add_orig_ws), add_name, slug),
        ).fetchone()
        db.execute("DELETE FROM worktrees WHERE wiki=? AND name=?", (slug, add_name))
        db.execute("DELETE FROM app_worktrees WHERE wiki=? AND name=?", (slug, add_name))
    # (a) If the recorded workspace root is moved aside and replaced, same-name add retry MUST
    # fail closed and preserve the original `(root_device, root_inode)` in worktree_identities:
    moved_add_root = tmp_path / "moved-add-root"
    add_orig_ws.rename(moved_add_root)
    add_orig_ws.mkdir(mode=0o700)
    with pytest.raises(ContentError, match="Unreconciled worktree obligation"):
        store.worktree(wiki, add_name)
    with store._worktree_db() as db:
        after_row = db.execute(
            "SELECT root_device, root_inode FROM worktree_identities WHERE root=? AND name=? AND wiki=?",
            (str(add_orig_ws), add_name, slug),
        ).fetchone()
    assert tuple(after_row) == tuple(orig_root_row)
    # Restore original workspace root:
    add_orig_ws.rmdir()
    moved_add_root.rename(add_orig_ws)
    # (b) Even on the intact original root, an existing Git admin entry blocks reclaiming the
    # identity-only `-7` row:
    add_meta = repo / ".git/worktrees" / add_name
    add_meta.mkdir(parents=True)
    (add_meta / "gitdir").write_text(str(add_path / ".git") + "\n", encoding="utf-8")
    (add_meta / "locked").write_text("initializing\n", encoding="utf-8")
    with pytest.raises(ContentError, match="Unreconciled worktree obligation"):
        store.worktree(wiki, add_name)
    shutil.rmtree(add_meta)
    # (c) With original root intact and no admin entry / relocated checkout, retry succeeds:
    _, w_reclaimed, _ = store.worktree(wiki, add_name)
    assert w_reclaimed.is_dir()
    store.cleanup(repo, w_reclaimed)
    store.purge_worktrees(slug)
    assert ledger(store) == []

    # 152. If the workspace root changes between `worktree add` preflight and `_remember_worktree()`
    # (so the atomic SQLite `ON CONFLICT ... WHERE` reservation matches 0 rows), `_remember_worktree()`
    # MUST raise inside the transaction, roll back `worktrees`/`app_worktrees`, and NEVER run Git.
    race_ws = store.settings.workspace_dir
    race_name = "add-reservation-zero-rows"
    race_path = race_ws / race_name
    store._remember_worktree(slug, race_path, app_created=True, adding_worktree=True)
    with store._worktree_db() as db:
        race_orig_root = db.execute(
            "SELECT root_device, root_inode FROM worktree_identities WHERE root=? AND name=? AND wiki=?",
            (str(race_ws), race_name, slug),
        ).fetchone()
        db.execute("DELETE FROM worktrees WHERE wiki=? AND name=?", (slug, race_name))
        db.execute("DELETE FROM app_worktrees WHERE wiki=? AND name=?", (slug, race_name))
    moved_race_ws = tmp_path / "moved-race-ws"
    orig_remember = store._remember_worktree
    swapped_ws = [False]

    def swap_root_before_remember(s, w, **kw):
        if kw.get("adding_worktree") and w.name == race_name and not swapped_ws[0]:
            swapped_ws[0] = True
            race_ws.rename(moved_race_ws)
            race_ws.mkdir(mode=0o700)
        return orig_remember(s, w, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(store, "_remember_worktree", swap_root_before_remember)
        with pytest.raises(ContentError, match="Unreconciled worktree obligation"):
            store.worktree(wiki, race_name)
    assert swapped_ws[0] and not race_path.exists()
    with store._worktree_db() as db:
        after_race_ident = db.execute(
            "SELECT work_device, meta_token, root_device, root_inode "
            "FROM worktree_identities WHERE root=? AND name=? AND wiki=?",
            (str(race_ws), race_name, slug),
        ).fetchone()
        after_race_wt = db.execute(
            "SELECT 1 FROM worktrees WHERE root=? AND name=?", (str(race_ws), race_name)
        ).fetchone()
    assert tuple(after_race_ident) == (-7, "ADDING_WORKTREE", race_orig_root[0], race_orig_root[1])
    assert after_race_wt is None
    race_ws.rmdir()
    moved_race_ws.rename(race_ws)
    store.purge_worktrees(slug)
    assert ledger(store) == []

    # 153. `_is_absent_add_safe()` validates all active recorded secondary workspace roots before
    # accepting a negative relocation scan: moving a secondary recorded root aside and placing an
    # empty directory at its pathname MUST block reclaiming an `ADDING_WORKTREE` `-7` reservation.
    sec_ws = tmp_path / "secondary-root-153"
    sec_ws.mkdir(mode=0o700)
    sec_store = GitStore(
        type(store.settings)(**{**vars(store.settings), "workspace_dir": sec_ws}),
        store.forgejo,
    )
    _, sec_work, _ = sec_store.worktree(wiki, "sec-stranded")
    shutil.rmtree(repo / ".git/worktrees" / sec_work.name)
    retry_name = "retry-secondary-root-check"
    store._remember_worktree(slug, store.settings.workspace_dir / retry_name, app_created=True, adding_worktree=True)
    # Displace the secondary root and put an empty directory at its path:
    moved_sec_ws = tmp_path / "moved-secondary-root-153"
    sec_ws.rename(moved_sec_ws)
    sec_ws.mkdir(mode=0o700)
    with pytest.raises(ContentError, match="Unreconciled worktree obligation"):
        store.worktree(wiki, retry_name)
    assert not (store.settings.workspace_dir / retry_name).exists()
    # Restore secondary root and clean up:
    sec_ws.rmdir()
    moved_sec_ws.rename(sec_ws)
    shutil.rmtree(sec_work)
    store.purge_worktrees(slug)
    assert not sec_work.exists() and ledger(store) == []

    # 154. Identity-only foreign `-7` (`ADDING_WORKTREE`) and `-3` (`CREATING_MANAGED`)
    # reservations block another wiki's `inventory_worktrees()` and `purge_worktrees()` catalog
    # adoption from claiming or deleting a directory at that reserved path.
    for res_kind, res_name in [("adding", "foreign-res-add"), ("creating", "foreign-res-cm")]:
        res_dir = store.settings.workspace_dir / res_name
        res_dir.mkdir()
        (res_dir / "draft.md").write_text("foreign reserved draft", encoding="utf-8")
        if res_kind == "adding":
            store._remember_worktree("beta-res", res_dir, app_created=True, adding_worktree=True)
        else:
            store._remember_worktree("beta-res", res_dir, creating_managed=True)
        with store._worktree_db() as db:
            db.execute("DELETE FROM worktrees WHERE wiki='beta-res' AND name=?", (res_name,))
            db.execute("DELETE FROM app_worktrees WHERE wiki='beta-res' AND name=?", (res_name,))
        with pytest.raises(ContentError, match="encloses another wiki|ownership"):
            store.inventory_worktrees(slug, [res_name])
        with pytest.raises(ContentError, match="encloses another wiki|ownership"):
            store.purge_worktrees(slug, job_ids={res_name}, clear_identities=False)
        assert (res_dir / "draft.md").read_text(encoding="utf-8") == "foreign reserved draft"
        assert store._owned_worktrees(slug) == []
        shutil.rmtree(res_dir)
        with store._worktree_db() as db:
            db.execute("DELETE FROM worktree_identities WHERE wiki='beta-res' AND name=?", (res_name,))
    assert ledger(store) == []

    # 155. A detached `-8` PRUNING_STUB intent (whether owned by another wiki or the same wiki)
    # blocks `worktree()` creation at its reserved `(root, work_name)` path in both preflight and
    # the `_remember_worktree()` transaction so Git never creates a checkout there.
    for det_owner in ("beta-detached-create", slug):
        det_name = f"det-reserved-{det_owner}"
        det_ws = store.settings.workspace_dir
        det_dev, det_ino = det_ws.lstat().st_dev, det_ws.lstat().st_ino
        det_snap = json.dumps({"children": ["locked"], "btime": None, "root": str(det_ws), "work_name": det_name})
        with store._worktree_db() as db:
            db.execute(
                "INSERT INTO worktree_identities"
                "(root,name,wiki,work_device,work_inode,work_gen,meta_token,root_device,root_inode,app_seal) "
                "VALUES('', ?, ?, -8, -8, NULL, ?, ?, ?, ?)",
                (f".pruning-stub-{det_name}", det_owner, f"PRUNING_STUB:{det_name}:1:2:3", det_dev, det_ino, det_snap),
            )
        with pytest.raises(ContentError, match="Unreconciled worktree obligation"):
            store.worktree(wiki, det_name)
        assert not (det_ws / det_name).exists()
        with pytest.raises(ContentError, match="Unreconciled worktree obligation"):
            store._remember_worktree(slug, det_ws / det_name, app_created=True, adding_worktree=True)
        assert store._owned_worktrees(slug) == []
        with store._worktree_db() as db:
            db.execute("DELETE FROM worktree_identities WHERE root='' AND name=?", (f".pruning-stub-{det_name}",))
    assert ledger(store) == []

    # 156. An interrupted purge holding a `-1` sentinel (including an inline `-1` PRUNING_STUB
    # intent or `''` purge sentinel) blocks another wiki from creating a checkout at that same
    # path until the interrupted purge finishes, while ordinary `(-1, 'CLEANED')` paths remain
    # reusable by another wiki.
    beta_slug = "beta-inline-purge-block"
    beta_repo = store.repo(beta_slug)
    shutil.copytree(repo, beta_repo)
    shutil.rmtree(beta_repo / ".git/worktrees", ignore_errors=True)
    beta_wiki = {**wiki, "slug": beta_slug}
    # Create an early stub + a second live worktree for pilot; interrupt pilot's purge on the
    # second worktree after retiring the early stub to `-1 PRUNING_STUB:...`:
    stub_w, stub_m = make_early_git_stub("aaa-inline-stub", with_prior_positive=False)
    _, second_w, _ = store.worktree(wiki, "zzz-second-wt")

    def stop_on_second(parent_p, name_p, *a, **kw):
        if name_p == "zzz-second-wt":
            raise OSError("Synthetic stop on second worktree")
        return orig_srv(parent_p, name_p, *a, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(lifecycle, "safe_remove_verified", stop_on_second)
        with pytest.raises(OSError, match="stop on second worktree"):
            store.purge_worktrees(slug)
    assert not stub_w.exists() and stub_m.is_dir() and second_w.is_dir()
    # beta MUST NOT be able to claim `aaa-inline-stub` while pilot's `-1 PRUNING_STUB` is active:
    with pytest.raises(ContentError, match="Unreconciled worktree obligation"):
        store.worktree(beta_wiki, "aaa-inline-stub")
    assert not stub_w.exists()
    # pilot's purge resumes and finishes cleanly:
    store.purge_worktrees(slug)
    assert not stub_m.exists() and not second_w.exists() and ledger(store) == []
    # Ordinary two-worktree purge interrupted after removing the first worktree (leaving `(-1, '')`)
    # also blocks another wiki from claiming that first path until the interrupted purge finishes:
    _, ord_w1, _ = store.worktree(wiki, "aaa-ord-wt1")
    _, ord_w2, _ = store.worktree(wiki, "zzz-ord-wt2")

    def stop_on_ord_w2(parent_p, name_p, *a, **kw):
        if name_p == "zzz-ord-wt2":
            raise OSError("Synthetic stop on second ordinary worktree")
        return orig_srv(parent_p, name_p, *a, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(lifecycle, "safe_remove_verified", stop_on_ord_w2)
        with pytest.raises(OSError, match="stop on second ordinary worktree"):
            store.purge_worktrees(slug)
    assert not ord_w1.exists() and ord_w2.is_dir()
    with pytest.raises(ContentError, match="Unreconciled worktree obligation"):
        store.worktree(beta_wiki, "aaa-ord-wt1")
    assert not ord_w1.exists()
    store.purge_worktrees(slug)
    assert not ord_w2.exists() and ledger(store) == []
    # Ordinary CLEANED path remains reusable by another wiki:
    _, cleaned_w, _ = store.worktree(wiki, "shared-cleaned-name")
    store.cleanup(repo, cleaned_w)
    _, beta_reused_w, _ = store.worktree(beta_wiki, "shared-cleaned-name")
    assert beta_reused_w.is_dir()
    store.cleanup(beta_repo, beta_reused_w)
    store.purge_worktrees(beta_slug)
    shutil.rmtree(beta_repo, ignore_errors=True)
    store.purge_worktrees(slug)
    assert ledger(store) == []

    # 157. Removing a purging wiki's repository directory BEFORE `finish_purge()` commits its
    # tombstone does NOT release the reserved path while `WORKTREES_PURGED` (`-2`) or an inline
    # `-1 PRUNING_STUB:...` sentinel remains; once `purge_tombstones` records finalization in
    # `wiki-hub.db`, another wiki may reuse the path in both the ordinary and interrupted-add cases.
    for case_name, is_stub in [("ordinary", False), ("pruning-stub", True)]:
        alpha_slug = f"alpha-post-repo-{case_name}"
        alpha_repo = store.repo(alpha_slug)
        shutil.copytree(repo, alpha_repo)
        shutil.rmtree(alpha_repo / ".git/worktrees", ignore_errors=True)
        alpha_wiki = {**wiki, "slug": alpha_slug}
        shared_name = f"post-repo-shared-{case_name}"
        if is_stub:
            alpha_w = store.settings.workspace_dir / shared_name
            alpha_w.mkdir()
            alpha_m = alpha_repo / ".git/worktrees" / shared_name
            alpha_m.mkdir(parents=True)
            (alpha_m / "locked").write_text("initializing\n", encoding="utf-8")
            (alpha_m / "gitdir").write_text(str(alpha_w / ".git") + "\n", encoding="utf-8")
            (alpha_w / ".git").write_text(f"gitdir: {alpha_m}\n", encoding="utf-8")
            store._remember_worktree(alpha_slug, alpha_w, app_created=True)
        else:
            _, alpha_w, _ = store.worktree(alpha_wiki, shared_name)
        store.purge_worktrees(alpha_slug, clear_identities=False)
        assert not alpha_w.exists() and store._purge_phase_done(alpha_slug)
        # Remove repos/alpha BEFORE finish_purge() tombstone is committed:
        shutil.rmtree(alpha_repo)
        with pytest.raises(ContentError, match="Unreconciled worktree obligation"):
            store.worktree(wiki, shared_name)
        assert not alpha_w.exists()
        # Retrying alpha's purge still succeeds:
        store.purge_worktrees(alpha_slug, clear_identities=False)
        # Once wiki-hub.db records alpha's committed purge tombstone, pilot can reuse the path:
        state_db = store.settings.state_dir / "wiki-hub.db"
        with sqlite3.connect(state_db) as sdb, sdb:
            sdb.execute(
                "CREATE TABLE IF NOT EXISTS purge_tombstones "
                "(slug TEXT PRIMARY KEY, owner_hash TEXT NOT NULL, purged_at TEXT NOT NULL)"
            )
            sdb.execute(
                "INSERT OR REPLACE INTO purge_tombstones VALUES(?, 'hash', '2026-01-01T00:00:00Z')",
                (alpha_slug,),
            )
        _, pilot_reused, _ = store.worktree(wiki, shared_name)
        assert pilot_reused.is_dir()
        store.cleanup(repo, pilot_reused)
        store.clear_purge_identities(alpha_slug)
        state_db.unlink()
        store.purge_worktrees(slug)
    assert ledger(store) == []

    # 158. Legacy Git-registered inventory adoption (`inventory_worktrees("beta")`) at a path
    # reserved by `alpha`'s active purge sentinel fails inside `_remember_worktree()` BEFORE
    # committing either a `worktrees` row or a `worktree_identities` row for `beta`.
    inv_alpha = "alpha-inv-block"
    inv_beta = "beta-inv-block"
    inv_alpha_repo = store.repo(inv_alpha)
    inv_beta_repo = store.repo(inv_beta)
    shutil.copytree(repo, inv_alpha_repo)
    shutil.rmtree(inv_alpha_repo / ".git/worktrees", ignore_errors=True)
    shutil.copytree(repo, inv_beta_repo)
    shutil.rmtree(inv_beta_repo / ".git/worktrees", ignore_errors=True)
    inv_alpha_wiki = {**wiki, "slug": inv_alpha}
    _, ia_w, _ = store.worktree(inv_alpha_wiki, "inv-reserved-path")
    store.purge_worktrees(inv_alpha, clear_identities=False)
    assert not ia_w.exists()
    # Create a legacy Git-registered checkout for beta directly via subprocess (bypassing ledger):
    subprocess.run(
        ["git", "worktree", "add", "--detach", str(ia_w), "HEAD"],
        cwd=inv_beta_repo,
        check=True,
        capture_output=True,
    )
    with pytest.raises(ContentError, match="ownership"):
        store.inventory_worktrees(inv_beta)
    assert store._owned_worktrees(inv_beta) == []
    assert store._worktree_identities(inv_beta) == {}
    subprocess.run(
        ["git", "worktree", "remove", "--force", str(ia_w)],
        cwd=inv_beta_repo,
        check=True,
        capture_output=True,
    )
    store.clear_purge_identities(inv_alpha)
    shutil.rmtree(inv_alpha_repo, ignore_errors=True)
    shutil.rmtree(inv_beta_repo, ignore_errors=True)
    assert ledger(store) == []

    # 159. An ordinary tracked `docs/.wiki-hub-workspace` file with user content inside a Git
    # checkout does NOT block `cleanup()` or `purge_worktrees()` even when another wiki repo
    # exists, while a nested directory carrying another wiki's real managed-workspace secret
    # marker nonce (even copied onto a different inode) is still rejected.
    sib_slug = "sibling-marker-check"
    sib_repo = store.repo(sib_slug)
    shutil.copytree(repo, sib_repo)
    shutil.rmtree(sib_repo / ".git/worktrees", ignore_errors=True)
    # (a) Ordinary user file named `.wiki-hub-workspace` under docs/ -> cleanup & purge succeed:
    _, w_doc_clean, _ = store.worktree(wiki, "user-marker-cleanup")
    (w_doc_clean / "docs").mkdir()
    (w_doc_clean / "docs/.wiki-hub-workspace").write_text("ordinary wiki documentation\n", encoding="utf-8")
    store.cleanup(repo, w_doc_clean)
    assert not w_doc_clean.exists()
    _, w_doc_purge, _ = store.worktree(wiki, "user-marker-purge")
    (w_doc_purge / "docs").mkdir()
    (w_doc_purge / "docs/.wiki-hub-workspace").write_text("ordinary wiki documentation\n", encoding="utf-8")
    store.purge_worktrees(slug)
    assert not w_doc_purge.exists() and ledger(store) == []
    # (b) Copied foreign managed workspace carrying a live foreign 256-bit nonce (both readable
    # and hidden beneath a mode-000 parent directory) -> STILL blocked in cleanup() and purge:
    _, w_real_foreign, _ = store.worktree(wiki, "real-foreign-marker-host")
    with store.managed_workspace(sib_slug, "preview") as sib_pw:
        copied_parent = w_real_foreign / "locked-parent"
        copied_parent.mkdir()
        copied_foreign = copied_parent / "copied-sib-preview"
        shutil.copytree(sib_pw, copied_foreign)
        with pytest.raises(ContentError, match="encloses another wiki"):
            store.cleanup(repo, w_real_foreign)
        with pytest.raises(ContentError, match="encloses another wiki"):
            store.purge_worktrees(slug, clear_identities=False)
        copied_parent.chmod(0o000)
        try:
            with pytest.raises(ContentError, match="unreadable subdirectory|encloses another wiki"):
                store.cleanup(repo, w_real_foreign)
            with pytest.raises(ContentError, match="unreadable subdirectory|encloses another wiki"):
                store.purge_worktrees(slug, clear_identities=False)
        finally:
            copied_parent.chmod(0o700)
        shutil.rmtree(copied_parent)
    store.cleanup(repo, w_real_foreign)
    # (c) Copied foreign Git worktree hidden beneath a mode-000 parent directory (with no foreign
    # managed workspace and the original foreign Git checkout still present) -> STILL blocked:
    sib_wiki = {**wiki, "slug": sib_slug}
    _, sib_git_wt, _ = store.worktree(sib_wiki, "sib-live-git-wt")
    _, w_git_foreign_host, _ = store.worktree(wiki, "git-foreign-mode000-host")
    locked_git_parent = w_git_foreign_host / "locked-git-parent"
    locked_git_parent.mkdir()
    copied_sib_git = locked_git_parent / "copied-sib-git"
    shutil.copytree(sib_git_wt, copied_sib_git)
    (copied_sib_git / "unique-draft.md").write_text("unique copied git draft", encoding="utf-8")
    locked_git_parent.chmod(0o000)
    try:
        with pytest.raises(ContentError, match="unreadable subdirectory|encloses another wiki"):
            store.purge_worktrees(slug, clear_identities=False)
        with pytest.raises(ContentError, match="unreadable subdirectory|encloses another wiki"):
            store.cleanup(repo, w_git_foreign_host)
    finally:
        locked_git_parent.chmod(0o700)
    assert (copied_sib_git / "unique-draft.md").read_text(encoding="utf-8") == "unique copied git draft"
    # (d) Unreadable mode-000 nested `.git` file (or unresolved relative `gitdir:` pointer)
    # inside a readable directory also blocks both cleanup() and purge_worktrees():
    (copied_sib_git / ".git").chmod(0o000)
    try:
        with pytest.raises(ContentError, match="unreadable Git metadata"):
            store.cleanup(repo, w_git_foreign_host)
        with pytest.raises(ContentError, match="unreadable Git metadata"):
            store.purge_worktrees(slug, clear_identities=False)
    finally:
        (copied_sib_git / ".git").chmod(0o600)
    (copied_sib_git / ".git").write_text("gitdir: ../state/repos/other/.git/worktrees/x\n", encoding="utf-8")
    with pytest.raises(ContentError, match="unresolved Git pointer"):
        store.cleanup(repo, w_git_foreign_host)
    with pytest.raises(ContentError, match="unresolved Git pointer"):
        store.purge_worktrees(slug, clear_identities=False)
    (copied_sib_git / ".git").write_text(
        "gitdir: /mnt/alt-bind/repos/other/.git/worktrees/x\n", encoding="utf-8"
    )
    with pytest.raises(ContentError, match="unresolved Git pointer"):
        store.cleanup(repo, w_git_foreign_host)
    with pytest.raises(ContentError, match="unresolved Git pointer"):
        store.purge_worktrees(slug, clear_identities=False)
    assert (copied_sib_git / "unique-draft.md").read_text(encoding="utf-8") == "unique copied git draft"
    # (e) A nested `.git` symlink (pointing at another wiki's live `.git` file) also blocks both
    # cleanup() and purge_worktrees() without following the symlink:
    (copied_sib_git / ".git").unlink()
    (copied_sib_git / ".git").symlink_to(sib_git_wt / ".git")
    with pytest.raises(ContentError, match="symlinked Git metadata"):
        store.cleanup(repo, w_git_foreign_host)
    with pytest.raises(ContentError, match="symlinked Git metadata"):
        store.purge_worktrees(slug, clear_identities=False)
    assert (copied_sib_git / "unique-draft.md").read_text(encoding="utf-8") == "unique copied git draft"
    shutil.rmtree(locked_git_parent)
    store.cleanup(repo, w_git_foreign_host)
    store.cleanup(sib_repo, sib_git_wt)
    store.purge_worktrees(sib_slug)
    shutil.rmtree(sib_repo, ignore_errors=True)
    store.purge_worktrees(slug)
    assert ledger(store) == []

    # 160. Copying an interrupted managed preview to a new directory inode (nested or top-level)
    # and removing the original directory still retains `.wiki-hub-workspace`; missing-worktree
    # reconciliation MUST match `target_managed_tokens` and refuse to certify `WORKTREES_PURGED`.
    for copy_mode in ("nested", "top-level"):
        orig_pw_holder: list[Path] = []
        with pytest.raises(RuntimeError, match="worker crash"):
            with monkeypatch.context() as patch:
                patch.setattr(
                    lifecycle,
                    "safe_remove_verified",
                    lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("worker crash")),
                )
                with store.managed_workspace(slug, "preview") as cp_pw:
                    orig_pw_holder.append(cp_pw)
                    (cp_pw / "draft.md").write_text("copied preview draft", encoding="utf-8")
        orig_pw = orig_pw_holder[0]
        if copy_mode == "nested":
            copy_holder = store.settings.workspace_dir / "holding-copy-160"
            copy_holder.mkdir(exist_ok=True)
            copied_pw = copy_holder / "saved"
        else:
            copy_holder = None
            copied_pw = store.settings.workspace_dir / "copied-preview-160"
        shutil.copytree(orig_pw, copied_pw)
        shutil.rmtree(orig_pw)
        with pytest.raises(ContentError, match="relocated"):
            store.purge_worktrees(slug, clear_identities=False)
        assert not store._purge_phase_done(slug)
        assert (copied_pw / "draft.md").read_text(encoding="utf-8") == "copied preview draft"
        shutil.rmtree(copy_holder if copy_holder is not None else copied_pw)
        store.purge_worktrees(slug)
        assert ledger(store) == []

    # 161. Restoring another wiki's live managed-workspace marker directly into the root of a
    # valid Git checkout (keeping the checkout's original inode and `.git` link) MUST be caught
    # by `_assert_no_nested_foreign_storage()` on the target directory itself in both cleanup()
    # and purge_worktrees().
    root_mk_sib = "sib-root-marker"
    _, w_root_mk_host, _ = store.worktree(wiki, "root-marker-host")
    with store.managed_workspace(root_mk_sib, "preview") as sib_root_pw:
        (w_root_mk_host / ".wiki-hub-workspace").write_bytes((sib_root_pw / ".wiki-hub-workspace").read_bytes())
        (w_root_mk_host / "restored-foreign-draft.md").write_text("keep foreign root data", encoding="utf-8")
        with pytest.raises(ContentError, match="encloses another wiki"):
            store.cleanup(repo, w_root_mk_host)
        with pytest.raises(ContentError, match="encloses another wiki"):
            store.purge_worktrees(slug, clear_identities=False)
        assert (w_root_mk_host / "restored-foreign-draft.md").read_text(encoding="utf-8") == "keep foreign root data"
        (w_root_mk_host / ".wiki-hub-workspace").unlink()
    store.cleanup(repo, w_root_mk_host)
    store.purge_worktrees(slug)
    assert ledger(store) == []

    # 162. Catalog adoption interrupted after flushing the nonce into `.wiki-hub-workspace.tmp.<id>`
    # (before final `os.link` publishes `.wiki-hub-workspace`): copying that directory to a new
    # inode and removing the original MUST still be caught by `_scan_nested_relocations()` via the
    # `PENDING_MANAGED` temporary marker, refusing `WORKTREES_PURGED`.
    cat_tmp_dir = store.settings.workspace_dir / "cat-pending-tmp-162"
    cat_tmp_dir.mkdir()
    (cat_tmp_dir / "job-data.txt").write_text("precious catalog data", encoding="utf-8")
    orig_os_link = os.link
    tmp_link_stopped = [False]

    def stop_on_marker_link(src, dst, *a, **kw):
        if dst == ".wiki-hub-workspace" and not tmp_link_stopped[0]:
            tmp_link_stopped[0] = True
            raise OSError(errno.EIO, "Synthetic crash right after tmp nonce flush")
        return orig_os_link(src, dst, *a, **kw)

    # Simulate crash BEFORE finally unlinks the tmp file by also intercepting os.unlink of tmp:
    orig_os_unlink = os.unlink

    def skip_tmp_unlink(path, *a, **kw):
        if isinstance(path, str) and path.startswith(".wiki-hub-workspace.tmp.") and tmp_link_stopped[0]:
            return None
        return orig_os_unlink(path, *a, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(os, "link", stop_on_marker_link)
        patch.setattr(os, "unlink", skip_tmp_unlink)
        with pytest.raises(OSError, match="tmp nonce flush"):
            store.purge_worktrees(slug, job_ids={"cat-pending-tmp-162"}, clear_identities=False)
    assert tmp_link_stopped[0]
    tmp_files = [p for p in cat_tmp_dir.iterdir() if p.name.startswith(".wiki-hub-workspace.tmp.")]
    assert len(tmp_files) == 1 and not (cat_tmp_dir / ".wiki-hub-workspace").exists()
    # Copy to a new inode under a holding directory and remove the original:
    tmp_copy_holder = store.settings.workspace_dir / "holding-tmp-162"
    tmp_copy_holder.mkdir()
    copied_tmp_dir = tmp_copy_holder / "restored-job"
    shutil.copytree(cat_tmp_dir, copied_tmp_dir)
    shutil.rmtree(cat_tmp_dir)
    with pytest.raises(ContentError, match="relocated"):
        store.purge_worktrees(slug, clear_identities=False)
    assert not store._purge_phase_done(slug)
    assert (copied_tmp_dir / "job-data.txt").read_text(encoding="utf-8") == "precious catalog data"
    shutil.rmtree(tmp_copy_holder)
    store.purge_worktrees(slug)
    assert ledger(store) == []

    # 163. Copying an interrupted managed preview into `workspace/restored/preview` while leaving
    # the original preview in place MUST still be caught before `purge_worktrees()` certifies
    # `WORKTREES_PURGED` or removes the original.
    orig_dup_holder: list[Path] = []
    with pytest.raises(RuntimeError, match="worker crash dup"):
        with monkeypatch.context() as patch:
            patch.setattr(
                lifecycle,
                "safe_remove_verified",
                lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("worker crash dup")),
            )
            with store.managed_workspace(slug, "preview") as dup_pw:
                orig_dup_holder.append(dup_pw)
                (dup_pw / "draft.md").write_text("retained duplicate draft", encoding="utf-8")
    orig_dup = orig_dup_holder[0]
    restored_parent = store.settings.workspace_dir / "restored-dup-163"
    restored_parent.mkdir()
    restored_copy = restored_parent / "preview"
    shutil.copytree(orig_dup, restored_copy)
    with pytest.raises(ContentError, match="relocated"):
        store.purge_worktrees(slug, clear_identities=False)
    assert not store._purge_phase_done(slug) and orig_dup.is_dir()
    assert (restored_copy / "draft.md").read_text(encoding="utf-8") == "retained duplicate draft"
    shutil.rmtree(restored_parent)
    store.purge_worktrees(slug)
    assert not orig_dup.exists() and ledger(store) == []

    # 164. Restoring a managed preview's marker and draft directly into the workspace root (`work/`)
    # and removing the original directory MUST be caught by `_scan_nested_relocations()` on the
    # scan root itself, refusing `WORKTREES_PURGED`.
    root_restore_holder: list[Path] = []
    with pytest.raises(RuntimeError, match="worker crash root"):
        with monkeypatch.context() as patch:
            patch.setattr(
                lifecycle,
                "safe_remove_verified",
                lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("worker crash root")),
            )
            with store.managed_workspace(slug, "preview") as rr_pw:
                root_restore_holder.append(rr_pw)
                (rr_pw / "draft.md").write_text("root restored draft", encoding="utf-8")
    rr_orig = root_restore_holder[0]
    root_marker = store.settings.workspace_dir / ".wiki-hub-workspace"
    root_draft = store.settings.workspace_dir / "draft.md"
    root_marker.write_bytes((rr_orig / ".wiki-hub-workspace").read_bytes())
    root_draft.write_bytes((rr_orig / "draft.md").read_bytes())
    shutil.rmtree(rr_orig)
    with pytest.raises(ContentError, match="relocated"):
        store.purge_worktrees(slug, clear_identities=False)
    assert not store._purge_phase_done(slug)
    assert root_draft.read_text(encoding="utf-8") == "root restored draft"
    root_marker.unlink()
    root_draft.unlink()
    store.purge_worktrees(slug)
    assert ledger(store) == []

    # 165. Restoring a missing identity-bound Git checkout's `.git` pointer and payload directly
    # into the workspace root (`work/`) MUST be caught by `_scan_nested_relocations()` on the
    # scan root descriptor itself, refusing `WORKTREES_PURGED`.
    _, w_git_root_src, _ = store.worktree(wiki, "git-root-restore-165")
    root_git_file = store.settings.workspace_dir / ".git"
    root_git_draft = store.settings.workspace_dir / "git-root-draft.md"
    root_git_file.write_bytes((w_git_root_src / ".git").read_bytes())
    root_git_draft.write_text("git payload at workspace root", encoding="utf-8")
    shutil.rmtree(w_git_root_src)
    with pytest.raises(ContentError, match="relocated"):
        store.purge_worktrees(slug, clear_identities=False)
    assert not store._purge_phase_done(slug)
    assert root_git_draft.read_text(encoding="utf-8") == "git payload at workspace root"
    root_git_file.unlink()
    root_git_draft.unlink()
    store.purge_worktrees(slug)
    assert ledger(store) == []

    # 166. Promoting a catalog job directory from `PENDING_MANAGED` to `MANAGED` still detects an
    # earlier snapshot carrying the full-nonce temporary marker `.wiki-hub-workspace.tmp.<id>`
    # restored elsewhere before retry.
    cat_prom_dir = store.settings.workspace_dir / "cat-promoted-tmp-166"
    cat_prom_dir.mkdir()
    (cat_prom_dir / "payload.txt").write_text("snapshot payload", encoding="utf-8")
    snap_holder = store.settings.workspace_dir / "holding-promoted-166"
    snap_holder.mkdir()
    snap_copy = snap_holder / "earlier-snapshot"
    captured_tmp_snap = [False]

    def snapshot_before_link(src, dst, *a, **kw):
        if dst == ".wiki-hub-workspace" and not captured_tmp_snap[0]:
            captured_tmp_snap[0] = True
            shutil.copytree(cat_prom_dir, snap_copy)
        return orig_os_link(src, dst, *a, **kw)

    def stop_after_promote(parent_p, name_p, *a, **kw):
        if name_p == "cat-promoted-tmp-166":
            raise OSError("Synthetic stop after MANAGED promotion")
        return orig_srv(parent_p, name_p, *a, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(os, "link", snapshot_before_link)
        patch.setattr(lifecycle, "safe_remove_verified", stop_after_promote)
        with pytest.raises(OSError, match="after MANAGED promotion"):
            store.purge_worktrees(slug, job_ids={"cat-promoted-tmp-166"}, clear_identities=False)
    assert captured_tmp_snap[0]
    assert not (snap_copy / ".wiki-hub-workspace").exists()
    assert any(p.name.startswith(".wiki-hub-workspace.tmp.") for p in snap_copy.iterdir())
    # Original is now promoted to MANAGED; both with original present and with original removed,
    # purge MUST detect the full-nonce temporary marker in `earlier-snapshot`:
    with pytest.raises(ContentError, match="relocated"):
        store.purge_worktrees(slug, clear_identities=False)
    assert not store._purge_phase_done(slug)
    shutil.rmtree(cat_prom_dir)
    with pytest.raises(ContentError, match="relocated"):
        store.purge_worktrees(slug, clear_identities=False)
    assert not store._purge_phase_done(slug)
    assert (snap_copy / "payload.txt").read_text(encoding="utf-8") == "snapshot payload"
    shutil.rmtree(snap_holder)
    store.purge_worktrees(slug)
    assert ledger(store) == []

    # 167. Copying a live identity-bound Git checkout (including `.git` and payload) into
    # `work/holding/snapshot` while the original stays in place MUST be caught by
    # `scan_live_own_git` before `purge_worktrees()` removes the original or sets `WORKTREES_PURGED`.
    _, w_live_git_167, _ = store.worktree(wiki, "live-git-snap-167")
    (w_live_git_167 / "draft.md").write_text("live git draft", encoding="utf-8")
    git_snap_holder = store.settings.workspace_dir / "holding-git-snap-167"
    git_snap_holder.mkdir()
    git_snap_copy = git_snap_holder / "snapshot"
    shutil.copytree(w_live_git_167, git_snap_copy)
    with pytest.raises(ContentError, match="relocated"):
        store.purge_worktrees(slug, clear_identities=False)
    assert not store._purge_phase_done(slug) and w_live_git_167.is_dir()
    assert (git_snap_copy / "draft.md").read_text(encoding="utf-8") == "live git draft"
    shutil.rmtree(git_snap_holder)
    store.purge_worktrees(slug)
    assert not w_live_git_167.exists() and ledger(store) == []

    # 168. Retiring a managed catalog workspace (`alpha`) during a purge that is then interrupted on
    # `beta` retains `PURGED_MANAGED:<nonce>` on `alpha`'s `(-1, -1)` sentinel so restoring a
    # marked snapshot of `alpha` under `work/restored` before retry blocks `WORKTREES_PURGED`.
    cat_a = store.settings.workspace_dir / "aaa-retire-nonce-168"
    cat_b = store.settings.workspace_dir / "zzz-retire-nonce-168"
    cat_a.mkdir()
    cat_b.mkdir()
    (cat_a / "a.txt").write_text("alpha payload", encoding="utf-8")
    (cat_b / "b.txt").write_text("beta payload", encoding="utf-8")
    restored_168 = store.settings.workspace_dir / "restored-alpha-168"
    captured_a = [False]

    def snap_a_and_stop_b(parent_p, name_p, *a, **kw):
        if name_p == "aaa-retire-nonce-168" and not captured_a[0]:
            captured_a[0] = True
            shutil.copytree(cat_a, restored_168)
        if name_p == "zzz-retire-nonce-168":
            raise OSError("Synthetic stop on beta after alpha retired")
        return orig_srv(parent_p, name_p, *a, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(lifecycle, "safe_remove_verified", snap_a_and_stop_b)
        with pytest.raises(OSError, match="after alpha retired"):
            store.purge_worktrees(
                slug, job_ids={"aaa-retire-nonce-168", "zzz-retire-nonce-168"}, clear_identities=False
            )
    assert captured_a[0] and not cat_a.exists() and cat_b.is_dir()
    # Retry MUST detect alpha's retained PURGED_MANAGED nonce in `restored-alpha-168`:
    with pytest.raises(ContentError, match="relocated"):
        store.purge_worktrees(slug, clear_identities=False)
    assert not store._purge_phase_done(slug) and cat_b.is_dir()
    assert (restored_168 / "a.txt").read_text(encoding="utf-8") == "alpha payload"
    shutil.rmtree(restored_168)
    store.purge_worktrees(slug)
    assert not cat_b.exists() and ledger(store) == []

    # 169. A second interrupted purge retry passing the same catalog job_ids MUST NOT
    # overwrite an already-retired PURGED_MANAGED:<nonce> sentinel back to '' (Review #86).
    cat_a2 = store.settings.workspace_dir / "aaa-retire-nonce-169"
    cat_b2 = store.settings.workspace_dir / "zzz-retire-nonce-169"
    cat_a2.mkdir()
    (cat_a2 / "a2.txt").write_text("alpha2 payload", encoding="utf-8")
    cat_b2.mkdir()
    (cat_b2 / "b2.txt").write_text("beta2 payload", encoding="utf-8")
    saved_outside_169 = tmp_path / "outside-alpha-169"
    captured_a2 = [False]

    def snap_outside_and_stop_b2(parent_p, name_p, *a, **kw):
        if name_p == "aaa-retire-nonce-169" and not captured_a2[0]:
            captured_a2[0] = True
            shutil.copytree(cat_a2, saved_outside_169)
        if name_p == "zzz-retire-nonce-169":
            raise OSError("Synthetic stop on beta2")
        return orig_srv(parent_p, name_p, *a, **kw)

    ids_169 = {"aaa-retire-nonce-169", "zzz-retire-nonce-169"}
    with monkeypatch.context() as patch:
        patch.setattr(lifecycle, "safe_remove_verified", snap_outside_and_stop_b2)
        with pytest.raises(OSError, match="Synthetic stop on beta2"):
            store.purge_worktrees(slug, job_ids=ids_169, clear_identities=False)
        # Second interrupted retry with the same job_ids must preserve PURGED_MANAGED:<nonce>:
        with pytest.raises(OSError, match="Synthetic stop on beta2"):
            store.purge_worktrees(slug, job_ids=ids_169, clear_identities=False)
    restored_169 = store.settings.workspace_dir / "holding-169" / "snapshot"
    shutil.copytree(saved_outside_169, restored_169)
    with pytest.raises(ContentError, match="relocated"):
        store.purge_worktrees(slug, job_ids=ids_169, clear_identities=False)
    assert not store._purge_phase_done(slug) and cat_b2.is_dir()
    assert (restored_169 / "a2.txt").read_text(encoding="utf-8") == "alpha2 payload"
    shutil.rmtree(restored_169.parent)
    store.purge_worktrees(slug, job_ids=ids_169)
    assert not cat_b2.exists() and ledger(store) == []

    # 170. Git snapshot detection MUST still catch a copied checkout even when its sole
    # Git admin registration was deleted (on ext4) OR after WORKTREES_PURGED was already
    # recorded while the canonical repo still exists (Review #86).
    snap_git_170 = store.settings.workspace_dir / "live-git-170"
    store.run(repo, "worktree", "add", "--detach", str(snap_git_170), "HEAD")
    (snap_git_170 / "draft170.txt").write_text("draft 170", encoding="utf-8")
    snap_copy_170 = store.settings.workspace_dir / "holding-170" / "snapshot"
    shutil.copytree(snap_git_170, snap_copy_170)
    # Remove sole admin registration: on ext4 (with inode generation) the live checkout is
    # still authorized by generation, so purge MUST still refuse due to the snapshot copy.
    fd170 = os.open(snap_git_170, os.O_RDONLY | os.O_DIRECTORY)
    try:
        has_gen_170 = lifecycle._dir_identity(fd170)[2] is not None
    finally:
        os.close(fd170)
    admin_170 = repo / ".git/worktrees/live-git-170"
    if has_gen_170:
        shutil.rmtree(admin_170)
        with pytest.raises(ContentError, match="relocated"):
            store.purge_worktrees(slug, clear_identities=False)
        assert not store._purge_phase_done(slug) and snap_git_170.is_dir()
        assert (snap_copy_170 / "draft170.txt").read_text(encoding="utf-8") == "draft 170"
    # Move snapshot aside, let clear_identities=False record WORKTREES_PURGED, then restore
    # the snapshot and verify a retry STILL fails closed instead of ignoring phase_done.
    outside_git_170 = tmp_path / "outside-git-170"
    shutil.move(str(snap_copy_170), str(outside_git_170))
    shutil.rmtree(snap_copy_170.parent)
    store.purge_worktrees(slug, clear_identities=False)
    assert store._purge_phase_done(slug) and not snap_git_170.exists()
    shutil.copytree(outside_git_170, snap_copy_170)
    with pytest.raises(ContentError, match="relocated"):
        store.purge_worktrees(slug, clear_identities=False)
    with pytest.raises(ContentError, match="relocated"):
        store.purge_worktrees(slug, clear_identities=True)
    assert (snap_copy_170 / "draft170.txt").read_text(encoding="utf-8") == "draft 170"
    shutil.rmtree(snap_copy_170.parent)
    if admin_170.exists():
        shutil.rmtree(admin_170)
    store.purge_worktrees(slug)
    assert ledger(store) == []

    # 171. When another wiki (`bravo`) has recorded WORKTREES_PURGED and removed its
    # canonical repo before finish_purge() commits, purging `alpha` MUST still refuse to
    # delete a Bravo snapshot placed inside an `alpha` target — both (a) a managed snapshot
    # carrying Bravo's retained PURGED_MANAGED:<nonce> and (b) a Git snapshot pointing to
    # `repos/bravo/.git/worktrees/...`, including directly at a managed `alpha` root (Review #87).
    bravo_slug = "bravo-unfinished-171"
    bravo_repo = store.repo(bravo_slug)
    shutil.copytree(repo, bravo_repo)
    bravo_git = store.settings.workspace_dir / "bravo-git-171"
    store.run(bravo_repo, "worktree", "add", "--detach", str(bravo_git), "HEAD")
    (bravo_git / "bravo_git_draft.txt").write_text("bravo git draft", encoding="utf-8")
    bravo_git_saved = tmp_path / "bravo-git-saved-171"
    shutil.copytree(bravo_git, bravo_git_saved)
    bravo_mgr_saved = tmp_path / "bravo-mgr-saved-171"
    bravo_mgr = store.settings.workspace_dir / "bravo-mgr-171"
    bravo_mgr.mkdir()
    (bravo_mgr / "bravo_mgr_draft.txt").write_text("bravo mgr draft", encoding="utf-8")
    captured_bm = [False]

    def snap_bravo_mgr(parent_p, name_p, *a, **kw):
        if name_p == "bravo-mgr-171" and not captured_bm[0]:
            captured_bm[0] = True
            shutil.copytree(bravo_mgr, bravo_mgr_saved)
        return orig_srv(parent_p, name_p, *a, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(lifecycle, "safe_remove_verified", snap_bravo_mgr)
        store.purge_worktrees(bravo_slug, job_ids={"bravo-mgr-171"}, clear_identities=False)
    assert captured_bm[0] and store._purge_phase_done(bravo_slug)
    # Remove Bravo's canonical repo (simulating crash before finish_purge() commits tombstone):
    shutil.rmtree(bravo_repo)
    assert not bravo_repo.exists()
    # (a) Bravo managed snapshot (PURGED_MANAGED nonce) inside an alpha catalog job:
    alpha_171a = store.settings.workspace_dir / "alpha-job-171a"
    alpha_171a.mkdir()
    shutil.copytree(bravo_mgr_saved, alpha_171a / "restored")
    with pytest.raises(ContentError, match="encloses another wiki"):
        store.purge_worktrees(slug, job_ids={"alpha-job-171a"}, clear_identities=False)
    assert (alpha_171a / "restored" / "bravo_mgr_draft.txt").read_text(encoding="utf-8") == "bravo mgr draft"
    shutil.rmtree(alpha_171a)
    # (b) Bravo Git snapshot (canonical repo already removed) inside an alpha catalog job:
    alpha_171b = store.settings.workspace_dir / "alpha-job-171b"
    alpha_171b.mkdir()
    shutil.copytree(bravo_git_saved, alpha_171b / "restored")
    with pytest.raises(ContentError, match="encloses another wiki"):
        store.purge_worktrees(slug, job_ids={"alpha-job-171b"}, clear_identities=False)
    assert (alpha_171b / "restored" / "bravo_git_draft.txt").read_text(encoding="utf-8") == "bravo git draft"
    shutil.rmtree(alpha_171b)
    # (c) Bravo Git snapshot pasted directly at the root of an alpha managed preview:
    with store.managed_workspace(slug, "preview") as preview_171c:
        (preview_171c / "p.txt").write_text("alpha", encoding="utf-8")
        shutil.copy2(bravo_git_saved / ".git", preview_171c / ".git")
        shutil.copy2(bravo_git_saved / "bravo_git_draft.txt", preview_171c / "bravo_git_draft.txt")
        with pytest.raises(ContentError, match="encloses another wiki"):
            store.purge_worktrees(slug, clear_identities=False)
        assert (preview_171c / "bravo_git_draft.txt").read_text(encoding="utf-8") == "bravo git draft"
        (preview_171c / ".git").unlink()
        (preview_171c / "bravo_git_draft.txt").unlink()
    # (d) Bravo 0-byte temporary marker snapshot (captured right after tmp creation, before
    # nonce write) restored under an alpha managed preview MUST veto preview exit cleanup
    # even after Bravo's token was promoted and retained as PURGED_MANAGED (Review #88):
    with store._worktree_db() as db:
        bravo_tok_row = db.execute(
            "SELECT meta_token FROM worktree_identities WHERE wiki=? AND name='bravo-mgr-171'",
            (bravo_slug,),
        ).fetchone()
    assert bravo_tok_row is not None and bravo_tok_row["meta_token"].startswith("PURGED_MANAGED:")
    bravo_nonce_171 = bravo_tok_row["meta_token"].removeprefix("PURGED_MANAGED:")
    bravo_tmp_name_171 = ".wiki-hub-workspace.tmp." + bravo_nonce_171[:16]
    preview_171d_path = None
    with pytest.raises(ContentError, match="encloses another wiki"):
        with store.managed_workspace(slug, "preview") as preview_171d:
            preview_171d_path = preview_171d
            restored_171d = preview_171d / "restored-tmp"
            restored_171d.mkdir()
            (restored_171d / bravo_tmp_name_171).write_bytes(b"")
            (restored_171d / "bravo_tmp_draft.txt").write_text("bravo zero-byte tmp draft", encoding="utf-8")
    assert preview_171d_path is not None
    assert (preview_171d_path / "restored-tmp" / "bravo_tmp_draft.txt").read_text(encoding="utf-8") == (
        "bravo zero-byte tmp draft"
    )
    shutil.rmtree(preview_171d_path / "restored-tmp")
    store.clear_purge_identities(bravo_slug)
    store.purge_worktrees(slug)
    assert ledger(store) == []

    # 172. Purging a PENDING_MANAGED workspace whose only remaining entry is its nonce-named
    # temporary marker MUST preserve the nonce via EMPTY_ONLY:MANAGED:<nonce> ->
    # PURGED_MANAGED:<nonce> instead of dropping it to EMPTY_ONLY:NONE / '' (Review #89).
    bravo_172 = "bravo-pending-empty-172"
    bravo_repo_172 = store.repo(bravo_172)
    shutil.copytree(repo, bravo_repo_172)
    bravo_cat_172 = store.settings.workspace_dir / "bravo-cat-172"
    bravo_cat_172.mkdir()
    (bravo_cat_172 / "draft172.txt").write_text("bravo pending draft 172", encoding="utf-8")
    bravo_snap_172 = tmp_path / "bravo-snap-172"

    def interrupt_after_tmp_write(work_fd, nonce):
        tmp_name = ".wiki-hub-workspace.tmp." + nonce[:16]
        tfd = os.open(tmp_name, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=work_fd)
        try:
            os.write(tfd, nonce.encode("ascii"))
        finally:
            os.close(tfd)
        shutil.copytree(bravo_cat_172, bravo_snap_172)
        raise OSError("Synthetic stop before rename in 172")

    with monkeypatch.context() as patch:
        patch.setattr(GitStore, "_write_managed_marker_fd", staticmethod(interrupt_after_tmp_write))
        with pytest.raises(OSError, match="Synthetic stop before rename in 172"):
            store.purge_worktrees(bravo_172, job_ids={"bravo-cat-172"}, clear_identities=False)
    # Remove draft from original so only the nonce-named temporary marker remains:
    (bravo_cat_172 / "draft172.txt").unlink()
    store.purge_worktrees(bravo_172, job_ids={"bravo-cat-172"}, clear_identities=False)
    assert store._purge_phase_done(bravo_172) and not bravo_cat_172.exists()
    with store._worktree_db() as db:
        row_172 = db.execute(
            "SELECT work_device, meta_token FROM worktree_identities WHERE wiki=? AND name='bravo-cat-172'",
            (bravo_172,),
        ).fetchone()
    assert row_172 is not None and row_172["work_device"] == -1
    assert row_172["meta_token"].startswith("PURGED_MANAGED:")
    # Restore snapshot beneath an alpha preview; exiting preview MUST raise and keep draft:
    preview_172_path = None
    with pytest.raises(ContentError, match="encloses another wiki"):
        with store.managed_workspace(slug, "preview") as preview_172:
            preview_172_path = preview_172
            shutil.copytree(bravo_snap_172, preview_172 / "restored-172")
    assert preview_172_path is not None
    assert (preview_172_path / "restored-172" / "draft172.txt").read_text(encoding="utf-8") == (
        "bravo pending draft 172"
    )
    shutil.rmtree(preview_172_path / "restored-172")
    shutil.rmtree(bravo_repo_172)
    store.clear_purge_identities(bravo_172)
    store.purge_worktrees(slug)
    assert ledger(store) == []

    # 173. When ownership verification fails on a mode-000 managed workspace whose
    # `.wiki-hub-workspace` marker is also mode-000 (raising PermissionError), both
    # `match_live_identity()` and `purge_worktrees()` MUST restore the directory's
    # original mode 000 before returning/raising (Review #90).
    if hasattr(os, "geteuid") and os.geteuid() != 0:
        with store.managed_workspace(slug, "preview") as preview_173:
            marker_173 = preview_173 / ".wiki-hub-workspace"
            # (a) At recorded path (exercises purge_worktrees() top-level repair):
            marker_173.chmod(0o000)
            preview_173.chmod(0o000)
            try:
                with pytest.raises((PermissionError, ContentError)):
                    store.purge_worktrees(slug, clear_identities=False)
                assert stat.S_IMODE(preview_173.lstat().st_mode) == 0o000
                # (b) Relocated to an unlisted name (exercises match_live_identity() repair):
                reloc_173 = store.settings.workspace_dir / "reloc-mode0-173"
                preview_173.rename(reloc_173)
                try:
                    with pytest.raises((PermissionError, ContentError)):
                        store.purge_worktrees(slug, clear_identities=False)
                    assert stat.S_IMODE(reloc_173.lstat().st_mode) == 0o000
                finally:
                    reloc_173.chmod(0o700)
                    reloc_173.rename(preview_173)
            finally:
                preview_173.chmod(0o700)
                marker_173.chmod(0o600)
        store.purge_worktrees(slug)
        assert ledger(store) == []

    # 174. If `_open_writable_dir()` fails while reopening `/proc/self/fd/<path_fd>` (e.g.
    # EMFILE) after temporarily chmod'ing a mode-000 directory to 0700, it MUST restore
    # mode 000 through `path_fd` before closing it (Review #91).
    if hasattr(os, "geteuid") and os.geteuid() != 0 and hasattr(os, "O_PATH"):
        mode0_174 = tmp_path / "mode0-reopen-fail-174"
        mode0_174.mkdir(mode=0o700)
        st_174 = mode0_174.lstat()
        mode0_174.chmod(0o000)
        parent_fd_174 = lifecycle._directory(mode0_174.parent)
        orig_os_open = os.open

        def fail_proc_reopen(path, flags, *a, **kw):
            if isinstance(path, str) and path.startswith("/proc/self/fd/"):
                raise OSError(errno.EMFILE, "Too many open files")
            return orig_os_open(path, flags, *a, **kw)

        try:
            with monkeypatch.context() as patch:
                patch.setattr(lifecycle.os, "open", fail_proc_reopen)
                with pytest.raises(OSError) as exc_174:
                    lifecycle._open_writable_dir(
                        parent_fd_174, mode0_174.name, require_id=(st_174.st_dev, st_174.st_ino)
                    )
                assert exc_174.value.errno == errno.EMFILE
            assert stat.S_IMODE(mode0_174.lstat().st_mode) == 0o000
        finally:
            os.close(parent_fd_174)
            mode0_174.chmod(0o700)
            shutil.rmtree(mode0_174)

    # 175. `_matches_managed_marker_fd()` and `_local_metadata_at()` MUST NOT leak file
    # descriptors when the target entry (`.wiki-hub-workspace` or `.git`) is a directory
    # (Review #92).
    if Path("/proc/self/fd").is_dir():
        fd_dir_175 = tmp_path / "fd-leak-check-175"
        fd_dir_175.mkdir()
        (fd_dir_175 / ".wiki-hub-workspace").mkdir()
        (fd_dir_175 / ".git").mkdir()
        wfd_175 = lifecycle._directory(fd_dir_175)
        try:
            before_fds = len(os.listdir("/proc/self/fd"))
            for _ in range(5):
                assert store._matches_managed_marker_fd(wfd_175, "MANAGED:" + ("a" * 64)) is False
                with pytest.raises(ContentError, match="Ambiguous legacy worktree ownership"):
                    store._local_metadata_at(wfd_175, ".git")
            after_fds = len(os.listdir("/proc/self/fd"))
            assert after_fds == before_fds
        finally:
            os.close(wfd_175)
            shutil.rmtree(fd_dir_175)


async def test_scheduled_prune_stale_workspaces_recovers_pending_pruning_stub(service, monkeypatch):
    """Scheduled maintenance discovers and finishes PRUNING_STUB rows even after admin dir removal."""
    await service.create("owner", "starter", "Starter")
    wiki = service.state.wiki("starter")
    repo = service.git.sync(wiki)
    service.state.add_job("pendingprune01", "starter", "owner", "doc.txt", "", "", kind="ingest")
    service.state.update_job("pendingprune01", "interrupted")
    stub_work = service.settings.workspace_dir / "pendingprune01"
    service.git._remember_worktree("starter", stub_work, app_created=True)
    stub_meta = repo / ".git/worktrees/pendingprune01"
    stub_meta.mkdir(parents=True)
    (stub_meta / "locked").write_text("initializing\n", encoding="utf-8")

    # Inject SQLite failure after admin-dir removal, before ledger retirement:
    with monkeypatch.context() as patch:
        patch.setattr(
            service.git,
            "_forget_cleaned_worktree",
            lambda _row: (_ for _ in ()).throw(sqlite3.OperationalError("injected sqlite failure")),
        )
        # prune_stale_workspaces logs and catches the per-wiki error; admin dir is removed while PRUNING_STUB persists.
        await service.prune_stale_workspaces()
    assert not stub_meta.exists()
    assert service.git.pending_pruning_stub_names("starter") == ["pendingprune01"]

    # Next scheduled prune_stale_workspaces() run discovers the pending intent even with no admin dir left:
    pruned = await service.prune_stale_workspaces()
    assert "pendingprune01" in pruned
    assert service.git.pending_pruning_stub_names("starter") == []
    assert service.git._owned_worktrees("starter") == []


async def test_maintain_trash_clears_post_purge_identities_after_tombstone(service, monkeypatch):
    """If clear_purge_identities() fails right after finish_purge(), maintain_trash() reconciles it."""
    monkeypatch.setattr(service.forgejo, "delete_repository", lambda *_a, **_kw: None, raising=False)
    await service.create("owner", "tombclean", "Tombstone Clean")
    wiki = service.state.wiki("tombclean")
    repo, work, _ = service.git.worktree(wiki, "tombjob01")
    service.git.cleanup(repo, work)
    await service.trash("owner", "tombclean")

    with monkeypatch.context() as patch:
        patch.setattr(
            service.git,
            "clear_purge_identities",
            lambda _s: (_ for _ in ()).throw(sqlite3.OperationalError("injected post-tombstone failure")),
        )
        with pytest.raises(sqlite3.OperationalError, match="post-tombstone failure"):
            await service.purge("owner", "tombclean", "tombclean")

    # Tombstone is committed, while worktree_identities still holds tombclean rows:
    assert service.state.wiki("tombclean") is None
    assert service.state.purge_tombstone("tombclean") is not None
    assert "tombclean" in service.git.purged_identity_wikis()

    # A transient SQLite error enumerating purged_identity_wikis must not crash maintain_trash():
    with monkeypatch.context() as patch:
        patch.setattr(
            service.git,
            "purged_identity_wikis",
            lambda: (_ for _ in ()).throw(sqlite3.OperationalError("transient ledger read error")),
        )
        await service.maintain_trash()
    assert "tombclean" in service.git.purged_identity_wikis()

    # Next maintain_trash() run scrubs the committed tombstone's leftover worktree_identities rows:
    await service.maintain_trash()
    assert "tombclean" not in service.git.purged_identity_wikis()
    assert service.git._worktree_identities("tombclean") == {}
