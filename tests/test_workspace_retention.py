"""Bounded retention and hardened cleanup for failed/interrupted job working copies."""

import asyncio
import base64
import shutil
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from wiki_hub.config import (
    MAX_WORKSPACE_RETENTION_SECONDS,
    parse_max_retained_workspaces,
    parse_workspace_retention,
)
from wiki_hub.gitstore import ContentError, GitError
from wiki_hub.service import Service


def encoded(text: str) -> str:
    return base64.b64encode(text.encode()).decode()


async def _seed_job_worktree(
    service, slug, job_id, *, status, kind="ingest", age_hours=0, drive_prefix=False
):
    wiki = service.state.wiki(slug)
    work_name = ("drive-" + job_id) if drive_prefix else job_id
    repo, work, _ = service.git.worktree(wiki, work_name)
    source_file = service.settings.state_dir / "sources" / job_id / "orig.txt"
    source_file.parent.mkdir(parents=True, exist_ok=True)
    source_file.write_text("retained original", encoding="utf-8")
    service.state.add_job(job_id, slug, "owner", "orig.txt", str(source_file), "", kind=kind)
    service.state.update_job(
        job_id, status, error="synthetic failure" if status != "completed" else None
    )
    stamp = (datetime.now(UTC) - timedelta(hours=age_hours)).isoformat()
    with service.state.connect() as db:
        db.execute("UPDATE jobs SET created=?, updated=? WHERE id=?", (stamp, stamp, job_id))
    return repo, work, source_file


async def test_failed_workspaces_are_capped_by_count_and_age(service):
    bounded = Service(
        replace(service.settings, max_retained_workspaces=2, failed_workspace_retention_seconds=3600),
        service.forgejo,
        git=service.git,
    )
    await bounded.create("owner", "starter", "Starter")

    async def fail(*_args):
        raise RuntimeError("synthetic failure")

    bounded.runner = fail

    job_ids = []
    for index in range(4):
        job = await bounded.ingest("owner", "starter", f"note-{index}.txt", encoded(f"body-{index}"))
        for task in list(bounded.tasks):
            await task
        job_ids.append(job["id"])

    remaining = sorted(p.name for p in bounded.settings.workspace_dir.iterdir())
    assert len(remaining) == 2
    assert set(remaining) == set(job_ids[-2:])

    # Advancing clock past retention TTL prunes the remaining failed workspaces.
    future = datetime.now(UTC) + timedelta(seconds=3601)
    pruned = await bounded.prune_stale_workspaces(now=future)
    assert set(pruned) == set(job_ids[-2:])
    assert list(bounded.settings.workspace_dir.iterdir()) == []


async def test_prune_stale_workspaces_never_touches_active_or_uncertain_jobs(service):
    await service.create("owner", "starter", "Starter")
    for status in ("queued", "running", "publishing", "uncertain"):
        job_id = f"job-{status}"
        service.state.add_job(job_id, "starter", "owner", "note.txt", "/tmp/note.txt", "")
        service.state.update_job(job_id, status)
        (service.settings.workspace_dir / job_id).mkdir(parents=True, exist_ok=True)

    future = datetime.now(UTC) + timedelta(days=30)
    pruned = await service.prune_stale_workspaces(now=future)
    assert pruned == []
    for status in ("queued", "running", "publishing", "uncertain"):
        assert (service.settings.workspace_dir / f"job-{status}").is_dir()


async def test_prune_stale_workspaces_handles_readonly_mode000_and_drive_worktrees(service):
    await service.create("owner", "starter", "Starter")
    service.settings = replace(
        service.settings,
        failed_workspace_retention_seconds=24 * 3600,
        max_retained_workspaces=10,
    )

    # Expired failed ingest (with both read-only 0500 non-empty subdir and unreadable 000 non-empty subdir),
    # interrupted maintenance, expired drive-edit, expired workspace-edit, leftover completed -> pruned.
    _, old_failed, old_src = await _seed_job_worktree(
        service, "starter", "joboldfail", status="failed", age_hours=30
    )
    readonly_dir = old_failed / "locked-subdir"
    readonly_dir.mkdir()
    (readonly_dir / "file.txt").write_text("locked", encoding="utf-8")
    readonly_dir.chmod(0o500)
    zero_dir = old_failed / "nonempty-000"
    zero_dir.mkdir()
    (zero_dir / "hidden.txt").write_text("zero", encoding="utf-8")
    zero_dir.chmod(0o000)

    _, old_int, _ = await _seed_job_worktree(
        service, "starter", "joboldint", status="interrupted", kind="maintenance", age_hours=48
    )
    _, old_drive, _ = await _seed_job_worktree(
        service, "starter", "jobolddrv", status="failed", kind="drive-edit", age_hours=30, drive_prefix=True
    )
    _, old_ws_edit, _ = await _seed_job_worktree(
        service, "starter", "joboldwse", status="failed", kind="workspace-edit", age_hours=30, drive_prefix=True
    )
    _, leftover_done, _ = await _seed_job_worktree(
        service, "starter", "jobdone01", status="completed", age_hours=0
    )

    # Recent failed + active running + uncertain + unknown dir + symlink -> preserved.
    _, fresh_failed, _ = await _seed_job_worktree(
        service, "starter", "jobfreshfail", status="failed", age_hours=2
    )
    _, active_run, _ = await _seed_job_worktree(
        service, "starter", "jobrunning", status="running", age_hours=72
    )
    _, uncertain, _ = await _seed_job_worktree(
        service, "starter", "jobuncertain", status="uncertain", age_hours=72
    )
    unknown = service.settings.workspace_dir / "preview-unknown01"
    unknown.mkdir()
    (unknown / "keep.txt").write_text("keep", encoding="utf-8")
    symlink_entry = service.settings.workspace_dir / "joblink01"
    symlink_entry.symlink_to(unknown)

    removed = await service.prune_stale_workspaces()
    assert set(removed) == {
        "joboldfail",
        "joboldint",
        "drive-jobolddrv",
        "drive-joboldwse",
        "jobdone01",
    }

    for path in (old_failed, old_int, old_drive, old_ws_edit, leftover_done):
        assert not path.exists()
    # Uploaded originals and catalog job rows remain preserved for failed/interrupted jobs.
    assert old_src.is_file()
    assert service.state.job("joboldfail")["status"] == "failed"

    # Active, uncertain, recent failed, unknown, and symlink entries remain untouched.
    for path in (fresh_failed, active_run, uncertain, unknown):
        assert path.is_dir()
    assert symlink_entry.is_symlink()

    admin_root = service.git.repo("starter") / ".git/worktrees"
    remaining_admin = {p.name for p in admin_root.iterdir()} if admin_root.exists() else set()
    assert not (
        {"joboldfail", "joboldint", "drive-jobolddrv", "drive-joboldwse", "jobdone01"}
        & remaining_admin
    )
    assert {"jobfreshfail", "jobrunning", "jobuncertain"} <= remaining_admin


async def test_prune_skips_busy_and_trashing_wiki(service):
    await service.create("owner", "starter", "Starter")
    service.settings = replace(service.settings, failed_workspace_retention_seconds=0)
    _, work, _ = await _seed_job_worktree(
        service, "starter", "jobbusy01", status="failed", age_hours=48
    )

    async with service.write_lock("starter"):
        assert await service.prune_stale_workspaces() == []
        async with service.copy_lock:
            pass
        assert work.is_dir()
    async with service.access_lock("starter"):
        assert await service.prune_stale_workspaces() == []
        async with service.copy_lock:
            pass
        assert work.is_dir()

    service.state.lifecycle_status("starter", "trashing")
    assert await service.prune_stale_workspaces() == []
    assert work.is_dir()

    service.state.lifecycle_status("starter", "active")
    assert await service.prune_stale_workspaces() == ["jobbusy01"]
    assert not work.exists()


async def test_trash_loop_exits_without_sleeping_when_closing_on_cleanup_error(service, monkeypatch):
    async def noop():
        return None

    async def failing_workspaces():
        service.closing = True
        raise RuntimeError("synthetic cleanup error")

    slept = False

    async def fail_sleep(_seconds):
        nonlocal slept
        slept = True

    monkeypatch.setattr(service, "maintain_trash", noop)
    monkeypatch.setattr(service, "reconcile_uncertain_publications", noop)
    monkeypatch.setattr(service, "prune_stale_workspaces", failing_workspaces)
    monkeypatch.setattr(asyncio, "sleep", fail_sleep)
    await service.trash_loop()
    assert not slept


@pytest.mark.parametrize("bad", ["-1", str(MAX_WORKSPACE_RETENTION_SECONDS + 1), str(10**12)])
def test_parse_workspace_retention_rejects_out_of_range_values(bad):
    with pytest.raises(ValueError, match="WIKI_FAILED_WORKSPACE_RETENTION_SECONDS"):
        parse_workspace_retention(bad)


def test_parse_workspace_retention_and_max_retained_accept_bounds():
    assert parse_workspace_retention("0") == 0
    assert parse_workspace_retention("86400") == 86400
    assert parse_workspace_retention(str(MAX_WORKSPACE_RETENTION_SECONDS)) == MAX_WORKSPACE_RETENTION_SECONDS
    assert parse_max_retained_workspaces("0") == 0
    assert parse_max_retained_workspaces("5") == 5
    with pytest.raises(ValueError, match="WIKI_MAX_RETAINED_WORKSPACES"):
        parse_max_retained_workspaces("-1")


async def test_cleanup_refuses_reused_or_swapped_path(service, monkeypatch):
    await service.create("owner", "starter", "Starter")
    repo, work, _ = await _seed_job_worktree(
        service, "starter", "jobmoved01", status="failed", age_hours=48
    )
    moved = service.settings.workspace_dir / "jobmoved01-relocated"
    service.git.run(repo, "worktree", "move", str(work), str(moved))
    work.mkdir()
    sentinel = work / "unrelated.txt"
    sentinel.write_text("do-not-delete", encoding="utf-8")

    with pytest.raises((ContentError, FileNotFoundError)):
        service.git.cleanup(repo, work)
    assert sentinel.read_text(encoding="utf-8") == "do-not-delete"
    assert moved.is_dir()

    # Even if a checkout is swapped with an unrelated directory between ownership verification
    # and permission preparation, cleanup must fail closed without touching the replacement.
    repo2, work2, _ = await _seed_job_worktree(
        service, "starter", "jobswap02", status="failed", age_hours=48
    )
    relocated2 = service.settings.workspace_dir / "jobswap02-relocated"
    original_make = service.git._make_tree_writable

    def swap_before_chmod(root, name, *, expected_id):
        service.git.run(repo2, "worktree", "move", str(work2), str(relocated2))
        work2.mkdir()
        (work2 / "keep.txt").write_text("untouched", encoding="utf-8")
        return original_make(root, name, expected_id=expected_id)

    monkeypatch.setattr(service.git, "_make_tree_writable", swap_before_chmod)
    with pytest.raises((ContentError, GitError)):
        service.git.cleanup(repo2, work2)
    assert (work2 / "keep.txt").read_text(encoding="utf-8") == "untouched"


async def test_prune_does_not_stall_copy_lock_behind_queued_write_lock_handoff(service):
    await service.create("owner", "starter", "Starter")
    service.settings = replace(service.settings, failed_workspace_retention_seconds=0)
    _, work, _ = await _seed_job_worktree(
        service, "starter", "jobhandoff01", status="failed", age_hours=48
    )
    write_lock = service.write_lock("starter")
    model_entered = asyncio.Event()
    release_model = asyncio.Event()

    async def queued_model_job():
        async with write_lock:
            model_entered.set()
            await release_model.wait()

    await service.copy_lock.__aenter__()
    try:
        sweep_task = asyncio.create_task(service.prune_stale_workspaces())
        for _ in range(100):
            if getattr(service.copy_lock.local, "_waiters", None):
                break
            await asyncio.sleep(0.01)
        assert service.copy_lock.local._waiters

        await write_lock.acquire()
        model_task = asyncio.create_task(queued_model_job())
        await asyncio.sleep(0)

        # Release copy_lock then write_lock in the same event-loop turn (pending handoff).
        await service.copy_lock.__aexit__(None, None, None)
        write_lock.release()
    except BaseException:
        if service.copy_lock.held is not None:
            await service.copy_lock.__aexit__(None, None, None)
        raise

    removed = await asyncio.wait_for(sweep_task, timeout=2.0)
    assert removed == []
    assert work.is_dir()
    await asyncio.wait_for(model_entered.wait(), timeout=2.0)
    release_model.set()
    await model_task


async def test_count_based_prune_recomputes_rank_and_ignores_plain_dirs(service):
    await service.create("owner", "starter", "Starter")
    service.settings = replace(
        service.settings,
        max_retained_workspaces=1,
        failed_workspace_retention_seconds=24 * 3600,
    )
    _, older_work, _ = await _seed_job_worktree(
        service, "starter", "jobrecent01", status="failed", age_hours=2
    )
    _, newer_work, _ = await _seed_job_worktree(
        service, "starter", "jobrecent02", status="failed", age_hours=1
    )

    async with service.copy_lock:
        sweep_task = asyncio.create_task(service.prune_stale_workspaces())
        for _ in range(100):
            if getattr(service.copy_lock.local, "_waiters", None):
                break
            await asyncio.sleep(0.01)
        assert service.copy_lock.local._waiters

        # Replace newer_work with an unrelated plain directory -> must NOT occupy a retention slot.
        shutil.rmtree(newer_work)
        newer_work.mkdir()
        (newer_work / "plain.txt").write_text("not a worktree", encoding="utf-8")

    removed = await sweep_task
    assert removed == []
    assert older_work.is_dir()
    assert (newer_work / "plain.txt").is_file()


async def test_cleanup_preserves_locked_worktree_and_handles_deep_and_malformed_pointers(service):
    await service.create("owner", "starter", "Starter")
    service.settings = replace(service.settings, failed_workspace_retention_seconds=0)

    # Git-locked worktrees must stay preserved without mutating permissions even when expired.
    repo, locked_work, _ = await _seed_job_worktree(
        service, "starter", "joblocked01", status="failed", age_hours=48
    )
    locked_ro = locked_work / "ro"
    locked_ro.mkdir()
    locked_ro.chmod(0o500)
    service.git.run(repo, "worktree", "lock", str(locked_work))

    # A malformed .git pointer under the canonical repo with an embedded NUL in the final
    # component raises ValueError in _legacy_worktree_owner and must not abort healthy siblings.
    _, malformed_work, _ = await _seed_job_worktree(
        service, "starter", "jobnul01", status="failed", age_hours=48
    )
    (malformed_work / ".git").write_bytes(f"gitdir: {repo / '.git/worktrees'}/bad\x00name\n".encode())

    # Deep nested directory (>1000 levels) must clean up without hitting RecursionError.
    _, deep_work, _ = await _seed_job_worktree(
        service, "starter", "jobdeep01", status="failed", age_hours=48
    )
    cur = deep_work
    for _ in range(1050):
        cur = cur / "a"
        cur.mkdir()

    removed = await service.prune_stale_workspaces()
    assert removed == ["jobdeep01"]
    assert not deep_work.exists()
    assert locked_work.is_dir()
    assert (locked_ro.stat().st_mode & 0o777) == 0o500
    assert malformed_work.is_dir()
    locked_ro.chmod(0o700)


async def test_transient_refile_failure_does_not_occupy_retention_slot(service):
    await service.create("owner", "starter", "Starter")
    await service.create("owner", "other", "Other")
    service.settings = replace(
        service.settings,
        max_retained_workspaces=1,
        failed_workspace_retention_seconds=24 * 3600,
    )
    _, ingest_work, _ = await _seed_job_worktree(
        service, "starter", "jobingest01", status="failed", kind="ingest", age_hours=2
    )
    _, refile_work, _ = await _seed_job_worktree(
        service, "other", "jobrefile01", status="failed", kind="refile", age_hours=1
    )

    removed = await service.prune_stale_workspaces()
    assert removed == []
    assert ingest_work.is_dir()
    assert refile_work.is_dir()


async def test_prune_covers_rollback_and_undo_without_touching_operator_checkouts(service, monkeypatch):
    import subprocess

    from wiki_hub.gitstore import GitError

    await service.create("owner", "starter", "Starter")
    await service.create("owner", "other", "Other")
    service.settings = replace(
        service.settings,
        max_retained_workspaces=0,
        failed_workspace_retention_seconds=3600,
    )
    wiki = service.state.wiki("starter")
    head = service.git.revision(service.git.sync(wiki))

    # Failed rollback push retains rollback-<job_id> tied to the journal row.
    original_push = service.git._push_commit

    def fail_push(*_args, **_kwargs):
        raise GitError("synthetic push failure")

    monkeypatch.setattr(service.git, "_push_commit", fail_push)
    with pytest.raises(GitError):
        await service.rollback("owner", "starter", head)
    rollback_job = next(row for row in service.state.jobs("starter", limit=10) if row["kind"] == "rollback")
    assert (service.settings.workspace_dir / f"rollback-{rollback_job['id']}").is_dir()
    monkeypatch.setattr(service.git, "_push_commit", original_push)

    # Terminal undo-<job_id> and uncertain undo-<job_id>.
    service.state.add_job("undojob01", "starter", "owner", "orig", "", "", kind="undo")
    service.state.update_job("undojob01", "failed")
    service.git.worktree(wiki, "undo-undojob01")

    service.state.add_job("uncertainundo", "starter", "owner", "orig", "", "", kind="undo")
    service.state.update_job("uncertainundo", "uncertain")
    service.git.worktree(wiki, "undo-uncertainundo")

    # Operator-created checkouts (even named `rollback-<completed-job-id>` or `dav-troubleshooting`)
    # must NEVER be removed, even when previously backfilled into `worktrees` by an older release or
    # after another wiki's purge_worktrees() runs.
    service.state.add_job("completedrb01", "starter", "owner", head, "", "", kind="rollback")
    service.state.update_job("completedrb01", "completed")
    op_rb = service.settings.workspace_dir / "rollback-completedrb01"
    subprocess.run(
        ["git", "-C", str(service.git.repo("starter")), "worktree", "add", "--detach", str(op_rb), "HEAD"],
        check=True,
    )
    (op_rb / "operator-wip.txt").write_text("do not delete\n", encoding="utf-8")
    # Simulate an upgraded DB where an older release backfilled this operator checkout into `worktrees`.
    service.git._remember_worktree("starter", op_rb)

    op_dav = service.settings.workspace_dir / "dav-troubleshooting"
    subprocess.run(
        ["git", "-C", str(service.git.repo("starter")), "worktree", "add", "--detach", str(op_dav), "HEAD"],
        check=True,
    )
    (op_dav / "unsaved-notes.txt").write_text("operator wip\n", encoding="utf-8")
    service.git.purge_worktrees("other", [])

    # Operator checkout reusing a path where an earlier app rollback failed (unsealed app_worktrees row)
    # or cleanup stopped before clearing a sealed row must NEVER inherit the old app row.
    service.state.add_job("reusedrb01", "starter", "owner", head, "", "", kind="rollback")
    service.state.update_job("reusedrb01", "failed")
    reused_rb = service.settings.workspace_dir / "rollback-reusedrb01"
    service.git._remember_worktree("starter", reused_rb, app_created=True)  # failed add -> work_dev IS NULL
    subprocess.run(
        ["git", "-C", str(service.git.repo("starter")), "worktree", "add", "--detach", str(reused_rb), "HEAD"],
        check=True,
    )
    (reused_rb / "reused-wip.txt").write_text("operator reused failed path\n", encoding="utf-8")

    service.state.add_job("reusedundo01", "starter", "owner", "orig", "", "", kind="undo")
    service.state.update_job("reusedundo01", "failed")
    repo, old_undo, _ = service.git.worktree(wiki, "undo-reusedundo01")
    # Simulate interrupted cleanup removing the worktree without forgetting the sealed app_worktrees row.
    subprocess.run(["git", "-C", str(repo), "worktree", "remove", "--force", str(old_undo)], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "worktree", "add", "--detach", str(old_undo), "HEAD"],
        check=True,
    )
    (old_undo / "reused-undo-wip.txt").write_text("operator reused cleaned path\n", encoding="utf-8")

    future = datetime.now(UTC) + timedelta(days=2)
    pruned_first = await service.prune_stale_workspaces(now=future)
    assert f"rollback-{rollback_job['id']}" in pruned_first
    assert "undo-undojob01" in pruned_first
    assert "rollback-completedrb01" not in pruned_first
    assert "rollback-reusedrb01" not in pruned_first
    assert "undo-reusedundo01" not in pruned_first
    assert "dav-troubleshooting" not in pruned_first
    assert (op_rb / "operator-wip.txt").is_file()
    assert (reused_rb / "reused-wip.txt").is_file()
    assert (old_undo / "reused-undo-wip.txt").is_file()
    assert (op_dav / "unsaved-notes.txt").is_file()
    assert (service.settings.workspace_dir / "undo-uncertainundo").is_dir()

    # Once the uncertain job completes, it prunes cleanly while operator checkouts stay untouched.
    service.state.update_job("uncertainundo", "completed")
    pruned_second = await service.prune_stale_workspaces(now=future)
    assert "undo-uncertainundo" in pruned_second
    assert sorted(p.name for p in service.settings.workspace_dir.iterdir()) == [
        "dav-troubleshooting",
        "rollback-completedrb01",
        "rollback-reusedrb01",
        "undo-reusedundo01",
    ]


async def test_prune_removes_stale_initializing_stubs_without_touching_siblings_or_locked_checkouts(
    service, tmp_path
):
    import subprocess

    from wiki_hub.gitstore import GitError

    await service.create("owner", "starter", "Starter")
    await service.create("owner", "zebra", "Zebra")
    await service.create("owner", "purger", "Purger")
    wiki = service.state.wiki("starter")
    zebra = service.state.wiki("zebra")

    def add_terminal_job(slug: str, job_id: str, kind: str = "ingest") -> None:
        service.state.add_job(job_id, slug, "owner", "doc.txt", "", "", kind=kind)
        service.state.update_job(job_id, "interrupted")

    # 1. Mid-checkout interrupted stub for a terminal job: unsealed app_worktrees row (worktree add
    # never returned 0), missing checkout dir, locked='initializing', 0-byte index.lock, no index.
    add_terminal_job("starter", "interruptedstub01")
    repo, stale_work, _ = service.git.worktree(wiki, "interruptedstub01")
    with service.git._worktree_db() as db:
        db.execute("UPDATE app_worktrees SET work_dev=NULL, work_ino=NULL WHERE name='interruptedstub01'")
    stub_meta = repo / ".git/worktrees/interruptedstub01"
    (stub_meta / "index").unlink(missing_ok=True)
    (stub_meta / "locked").write_text("initializing\n", encoding="utf-8")
    (stub_meta / "index.lock").write_bytes(b"")
    shutil.rmtree(stale_work)

    # 2. Early-crash stubs for terminal jobs: killed right after locked='initializing', between gitdir
    # and commondir, and after checkout/.git pointer creation before commondir.
    add_terminal_job("starter", "earlycrash01")
    service.git._remember_worktree("starter", service.settings.workspace_dir / "earlycrash01", app_created=True)
    early_meta = repo / ".git/worktrees/earlycrash01"
    early_meta.mkdir(parents=True)
    (early_meta / "locked").write_text("initializing\n", encoding="utf-8")

    add_terminal_job("starter", "earlygitdir01")
    early_gitdir_work = service.settings.workspace_dir / "earlygitdir01"
    service.git._remember_worktree("starter", early_gitdir_work, app_created=True)
    early_gitdir_meta = repo / ".git/worktrees/earlygitdir01"
    early_gitdir_meta.mkdir(parents=True)
    (early_gitdir_meta / "locked").write_text("initializing\n", encoding="utf-8")
    (early_gitdir_meta / "gitdir").write_text(f"{early_gitdir_work / '.git'}\n", encoding="utf-8")
    (early_gitdir_meta / "HEAD").write_text(service.git.revision(repo) + "\n", encoding="utf-8")
    early_gitdir_work.mkdir()
    (early_gitdir_work / ".git").write_text(f"gitdir: {early_gitdir_meta}\n", encoding="utf-8")

    add_terminal_job("starter", "earlyempty01")
    early_empty_work = service.settings.workspace_dir / "earlyempty01"
    service.git._remember_worktree("starter", early_empty_work, app_created=True)
    early_empty_work.mkdir()
    early_empty_meta = repo / ".git/worktrees/earlyempty01"
    early_empty_meta.mkdir(parents=True)
    (early_empty_meta / "locked").write_text("initializing\n", encoding="utf-8")

    # 3. Completed checkout locked by operator (even with reason 'initializing') must NEVER be removed.
    _, op_locked_work, _ = service.git.worktree(wiki, "op-locked-init")
    op_locked_meta = repo / ".git/worktrees/op-locked-init"
    (op_locked_meta / "locked").write_text("initializing\n", encoding="utf-8")
    with pytest.raises(GitError, match="locked"):
        service.git.cleanup(repo, op_locked_work)
    assert op_locked_work.is_dir()

    # 4. Operator worktree with `--no-checkout --lock --reason initializing` must stay preserved EVEN
    # AFTER another wiki's purge_worktrees() backfills it into worktree-ownership.db and a stale
    # `index.lock` is left behind.
    no_checkout_work = service.settings.workspace_dir / "op-no-checkout"
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "worktree",
            "add",
            "--detach",
            "--no-checkout",
            "--lock",
            "--reason",
            "initializing",
            str(no_checkout_work),
            "HEAD",
        ],
        check=True,
    )
    service.git.purge_worktrees("purger", [])
    no_checkout_meta = repo / ".git/worktrees/op-no-checkout"
    (no_checkout_meta / "index.lock").write_bytes(b"")
    shutil.rmtree(no_checkout_work)

    # 4b. Operator reuses a failed app checkout's path (unsealed app_worktrees row) to create a
    # real unlocked checkout and later moves it away before repairing Git's backlink -> must stay preserved.
    add_terminal_job("starter", "opmoved01")
    op_moved_work = service.settings.workspace_dir / "opmoved01"
    service.git._remember_worktree("starter", op_moved_work, app_created=True)  # failed app add (unsealed)
    subprocess.run(
        ["git", "-C", str(repo), "worktree", "add", "--detach", str(op_moved_work), "HEAD"],
        check=True,
    )
    op_moved_meta = repo / ".git/worktrees/opmoved01"
    assert (op_moved_meta / "index").is_file()
    op_moved_work.rename(tmp_path / "opmoved01-relocated")

    # 5. Unlocked legacy entry pointing outside current workspace_dir (e.g. unmounted volume)
    # must NOT be pruned by a sibling stub sweep (no repo-wide `git worktree prune`).
    legacy_meta = repo / ".git/worktrees/unmounted-legacy"
    legacy_meta.mkdir()
    (legacy_meta / "commondir").write_text("../..\n", encoding="utf-8")
    (legacy_meta / "gitdir").write_text(f"{tmp_path / 'unmounted-vol' / 'old-job' / '.git'}\n", encoding="utf-8")
    (legacy_meta / "HEAD").write_text(service.git.revision(repo) + "\n", encoding="utf-8")

    # 6. A symlinked .git on an unrelated sibling repo must NOT abort pruning for later healthy repos.
    bad_repo = service.git.root / "aaa-broken-symlink"
    bad_repo.mkdir()
    fake_git = tmp_path / "external-git"
    (fake_git / "worktrees" / "dummy").mkdir(parents=True)
    (bad_repo / ".git").symlink_to(fake_git)

    add_terminal_job("zebra", "zebrastub01", kind="drive-edit")
    zrepo, zstale, _ = service.git.worktree(zebra, "drive-zebrastub01")
    with service.git._worktree_db() as db:
        db.execute("UPDATE app_worktrees SET work_dev=NULL, work_ino=NULL WHERE name='drive-zebrastub01'")
    zmeta = zrepo / ".git/worktrees/drive-zebrastub01"
    (zmeta / "index").unlink(missing_ok=True)
    (zmeta / "locked").write_text("initializing\n", encoding="utf-8")
    (zmeta / "index.lock").write_bytes(b"")
    shutil.rmtree(zstale)

    pruned = await service.prune_stale_workspaces()
    assert "interruptedstub01" in pruned
    assert "earlycrash01" in pruned
    assert "earlygitdir01" in pruned
    assert "earlyempty01" in pruned
    assert "drive-zebrastub01" in pruned
    assert not stub_meta.exists()
    assert not early_meta.exists()
    assert not early_gitdir_meta.exists()
    assert not early_gitdir_work.exists()
    assert not early_empty_meta.exists()
    assert not early_empty_work.exists()
    assert not zmeta.exists()
    # Preserved entries:
    assert op_locked_work.is_dir()
    assert op_locked_meta.is_dir()
    assert no_checkout_meta.is_dir()
    assert op_moved_meta.is_dir()
    assert (op_moved_meta / "index").is_file()
    assert legacy_meta.is_dir()
    assert "op-no-checkout" not in pruned
    assert "opmoved01" not in pruned
    assert "unmounted-legacy" not in pruned


async def test_prune_metadata_fails_closed_on_changed_workspace_root_and_purge_tolerates_early_stub(service):
    from wiki_hub.gitstore import ContentError

    await service.create("owner", "starter", "Starter")
    await service.create("owner", "other", "Other")
    wiki = service.state.wiki("starter")
    other = service.state.wiki("other")
    repo, work, _ = service.git.worktree(wiki, "vol-check-stub")
    stub_meta = repo / ".git/worktrees/vol-check-stub"
    (stub_meta / "index").unlink(missing_ok=True)
    (stub_meta / "locked").write_text("initializing\n", encoding="utf-8")
    (stub_meta / "index.lock").write_bytes(b"")
    shutil.rmtree(work)

    # Another wiki with an unledgered stub must also fail closed when starter's ledger sees a replaced volume.
    orepo = service.git.sync(other)
    other_stub = orepo / ".git/worktrees/other-unledgered"
    other_stub.mkdir(parents=True)
    (other_stub / "commondir").write_text("../..\n", encoding="utf-8")
    (other_stub / "gitdir").write_text(
        f"{service.settings.workspace_dir / 'other-unledgered' / '.git'}\n", encoding="utf-8"
    )

    # Simulate an unmounted/replaced workspace directory with a guaranteed distinct inode.
    ws_dir = service.settings.workspace_dir
    ws_old = ws_dir.with_name("workspaces-unmounted")
    ws_dir.rename(ws_old)
    ws_dir.mkdir()
    assert ws_dir.stat().st_ino != ws_old.stat().st_ino
    with pytest.raises(ContentError, match="workspace root"):
        service.git.prune_stale_worktree_metadata("starter", allowed_work_names={"vol-check-stub"})
    with pytest.raises(ContentError, match="workspace root"):
        service.git.prune_stale_worktree_metadata("other", allowed_work_names={"other-unledgered"})
    assert stub_meta.is_dir()
    assert other_stub.is_dir()

    # Restore original workspace volume and verify purge handles early-crash stubs including a checkout
    # directory that already contains `.git` pointer before `commondir` was written, while refusing:
    # (a) a colliding unledgered drive-<job-id> owned by another wiki,
    # (b) a non-empty unrelated directory at an early stub's recorded path, and
    # (c) a separate directory with a copied `.git` pointer to an early stub.
    import subprocess

    ws_dir.rmdir()
    ws_old.rename(ws_dir)
    await service.create("owner", "purgeme", "Purge Me")
    prepo = service.git.sync(service.state.wiki("purgeme"))

    # (a) Colliding unledgered drive-<job_id> owned by `other` must fail closed during `purgeme` purge,
    # AND a stale `worktrees` row on `purgeme` whose path was reused by `other` (e.g. rollback-*) must also fail closed.
    colliding = ws_dir / "drive-collidejob01"
    subprocess.run(["git", "-C", str(orepo), "worktree", "add", "--detach", str(colliding), "HEAD"], check=True)
    (colliding / "neighbor.txt").write_text("keep\n", encoding="utf-8")
    with pytest.raises(ContentError, match="another wiki"):
        service.git.purge_worktrees("purgeme", ["collidejob01"])
    assert (colliding / "neighbor.txt").is_file()
    subprocess.run(["git", "-C", str(orepo), "worktree", "remove", "--force", str(colliding)], check=True)

    stale_reused = ws_dir / "rollback-reusedbyother"
    service.git._remember_worktree("purgeme", stale_reused)
    subprocess.run(["git", "-C", str(orepo), "worktree", "add", "--detach", str(stale_reused), "HEAD"], check=True)
    (stale_reused / "other-data.txt").write_text("keep other\n", encoding="utf-8")
    with pytest.raises(ContentError, match="another wiki"):
        service.git.purge_worktrees("purgeme", [])
    assert (stale_reused / "other-data.txt").is_file()
    subprocess.run(["git", "-C", str(orepo), "worktree", "remove", "--force", str(stale_reused)], check=True)
    with service.git._worktree_db() as db:
        db.execute("DELETE FROM worktrees WHERE name='rollback-reusedbyother'")

    # (b) Non-empty unrelated directory at an early stub's recorded path must fail closed and stay intact.
    early_work = ws_dir / "early-purge-stub"
    service.git._remember_worktree("purgeme", early_work, app_created=True)
    early = prepo / ".git/worktrees/early-purge-stub"
    early.mkdir(parents=True)
    (early / "locked").write_text("initializing\n", encoding="utf-8")
    early_work.mkdir()
    (early_work / "unrelated.txt").write_text("keep me\n", encoding="utf-8")
    with pytest.raises(ContentError, match="early worktree"):
        service.git.purge_worktrees("purgeme", [])
    assert (early_work / "unrelated.txt").is_file()
    shutil.rmtree(early_work)

    early_gd_work = ws_dir / "early-purge-gitdir"
    service.git._remember_worktree("purgeme", early_gd_work, app_created=True)
    early_gd = prepo / ".git/worktrees/early-purge-gitdir"
    early_gd.mkdir(parents=True)
    (early_gd / "locked").write_text("initializing\n", encoding="utf-8")
    (early_gd / "gitdir").write_text(f"{early_gd_work / '.git'}\n", encoding="utf-8")
    (early_gd / "HEAD").write_text(service.git.revision(prepo) + "\n", encoding="utf-8")
    early_gd_work.mkdir()
    (early_gd_work / ".git").write_text(f"gitdir: {early_gd}\n", encoding="utf-8")

    # (c) A separate directory with a copied `.git` pointer to an early stub must fail closed and NEVER be deleted.
    copied_dir = ws_dir / "copied-pointer-dir"
    copied_dir.mkdir()
    (copied_dir / ".git").write_text(f"gitdir: {early_gd}\n", encoding="utf-8")
    (copied_dir / "keep.txt").write_text("do not delete\n", encoding="utf-8")
    with pytest.raises(FileNotFoundError):
        service.git.purge_worktrees("purgeme", [])
    assert (copied_dir / "keep.txt").is_file()
    shutil.rmtree(copied_dir)

    service.git.purge_worktrees("purgeme", [])
    assert not (ws_dir / "early-purge-stub").exists()
    assert not early_gd_work.exists()


async def test_cleanup_removes_path_max_over_4096_worktree_without_stranding_git_pointer(service):
    import os

    await service.create("owner", "starter", "Starter")
    service.settings = replace(service.settings, failed_workspace_retention_seconds=0)
    repo, deep_work, _ = await _seed_job_worktree(
        service, "starter", "jobpathmax01", status="failed", age_hours=48
    )
    # Create a nested path exceeding PATH_MAX (4,096 bytes) via dir_fd, including a mode-000 leaf dir.
    fd = os.open(deep_work, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for idx in range(30):
            segment = f"p{idx:02d}-" + ("x" * 156)
            os.mkdir(segment, dir_fd=fd)
            nxt = os.open(segment, os.O_RDONLY | os.O_DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = nxt
        leaf = os.open("payload.txt", os.O_CREAT | os.O_WRONLY, dir_fd=fd)
        try:
            os.write(leaf, b"deep-payload")
        finally:
            os.close(leaf)
        os.fchmod(fd, 0o000)
    finally:
        os.close(fd)

    removed = await service.prune_stale_workspaces()
    assert removed == ["jobpathmax01"]
    assert not deep_work.exists()
    assert not (repo / ".git/worktrees/jobpathmax01").exists()


async def test_orphaned_legacy_worktrees_row_does_not_deadlock_other_wiki_cleanup(service, caplog):
    import logging

    await service.create("owner", "alpha", "Alpha")
    await service.create("owner", "beta", "Beta")

    # Seed a legacy pre-hardening `worktrees`-only row for a terminal job on `beta`
    # whose checkout directory and `.git/worktrees/<name>` admin dir are already gone.
    legacy_id = "legacydead0000000000000000000001"
    service.state.add_job(legacy_id, "beta", "owner", "old.txt", "/tmp/old.txt", "")
    service.state.update_job(legacy_id, "failed", error="historical failure")
    legacy_path = service.settings.workspace_dir / legacy_id
    service.git._remember_worktree("beta", legacy_path)
    assert not legacy_path.exists()
    assert not (service.git.repo("beta") / ".git/worktrees" / legacy_id).exists()

    # Also seed a live `completed` job worktree on `alpha` that must be cleaned up.
    alpha_repo, alpha_work, _ = await _seed_job_worktree(
        service, "alpha", "alphadone00000000000000000000001", status="completed"
    )
    assert alpha_work.is_dir()

    # Also seed an active (`running`) job's legacy `worktrees` row on `beta` and verify
    # active jobs are NOT pruned by orphaned-row reconciliation.
    # (Wait: run prune with only the terminal legacy row first to prove it unblocks `alpha`.)
    with caplog.at_level(logging.WARNING, logger="wiki_hub.service"):
        removed = await service.prune_stale_workspaces()

    assert "alphadone00000000000000000000001" in removed
    assert not alpha_work.exists()
    assert not (alpha_repo / ".git/worktrees/alphadone00000000000000000000001").exists()
    # The orphaned legacy terminal-job row on `beta` should have been reconciled.
    with service.git._worktree_db() as db:
        rows = db.execute("SELECT name FROM worktrees WHERE wiki='beta' AND name=?", (legacy_id,)).fetchall()
    assert rows == []
    assert "Could not prune stale workspace alphadone" not in caplog.text

    # Negative/boundary cases: active job, non-job `preview-*` row, and terminal job whose
    # checkout still exists on disk must NEVER be dropped by orphaned-row reconciliation,
    # and when cleanup is genuinely blocked by an unresolved preview row, the log includes
    # the ContentError detail (not only the class name).
    active_id = "legacyactv0000000000000000000002"
    service.state.add_job(active_id, "beta", "owner", "act.txt", "/tmp/act.txt", "")
    service.state.update_job(active_id, "running")
    service.git._remember_worktree("beta", service.settings.workspace_dir / active_id)

    preview_name = "preview-00000000000000000000000000000001"
    service.git._remember_worktree("beta", service.settings.workspace_dir / preview_name)

    present_id = "legacypres0000000000000000000003"
    service.state.add_job(present_id, "beta", "owner", "pres.txt", "/tmp/pres.txt", "")
    service.state.update_job(present_id, "failed", error="still on disk")
    present_dir = service.settings.workspace_dir / present_id
    present_dir.mkdir()
    service.git._remember_worktree("beta", present_dir)

    _, blocked_work, _ = await _seed_job_worktree(
        service, "alpha", "alphablkd00000000000000000000002", status="completed"
    )
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="wiki_hub.service"):
        removed2 = await service.prune_stale_workspaces()
    assert "alphablkd00000000000000000000002" not in removed2
    assert blocked_work.is_dir()
    assert "unresolved missing checkout" in caplog.text
    with service.git._worktree_db() as db:
        kept = {
            r[0]
            for r in db.execute(
                "SELECT name FROM worktrees WHERE wiki='beta' AND name IN (?,?,?)",
                (active_id, preview_name, present_id),
            ).fetchall()
        }
    assert kept == {active_id, preview_name, present_id}
