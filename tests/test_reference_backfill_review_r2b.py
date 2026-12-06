"""Synthetic review probes; not product changes."""

import base64

from test_reference_backfill import accept, finish

from wiki_hub.gitstore import ContentError, GitError


async def test_migrated_reference_mapping(service):
    await service.create("owner", "starter", "Starter")
    source = "raw/archive/legacy-notes.txt"
    reference = "reference/archive/legacy-notes.txt"
    accept(service, {
        source: b"Synthetic telescope serial number OBS-4242.",
        reference: f"Source: {source}\n\nSynthetic telescope serial number OBS-4242.\n".encode(),
    })
    try:
        await service.read_page("owner", "starter", source)
    except ContentError as error:
        print("RAW_HINT:", str(error))
    job = await service.maintain("owner", "starter", "Backfill.", "migrated", True)
    await finish(service)
    print("BACKFILL:", (await service.job("owner", job["id"]))["backfill"])
    print("REFERENCE_PATHS:", sorted(hit["path"] for hit in (
        await service.search("owner", "starter", "OBS-4242"))["results"]))
    assert (await service.job("owner", job["id"]))["backfill"] == {"total": 0}


async def test_reference_renamed_by_human(service):
    await service.create("owner", "starter", "Starter")
    job = await service.ingest("owner", "starter", "source.txt", base64.b64encode(
        b"Synthetic telescope serial number OBS-4242.").decode())
    await finish(service)
    assert (await service.job("owner", job["id"]))["status"] == "completed"
    row, git = service.state.wiki("starter"), service.git
    repo = git.sync(row)
    renamed = "reference/archived-source.txt"
    git.run(repo, "mv", f"reference/{job['id']}.txt", renamed)
    git.run(repo, "commit", "-m", "Archive synthetic reference")
    git.run(repo, "push", "origin", "HEAD:main")
    source = (await service.job("owner", job["id"]))["filed_path"]
    try:
        await service.read_page("owner", "starter", source)
    except ContentError as error:
        print("RAW_HINT:", str(error))
    backfill = await service.maintain("owner", "starter", "Backfill.", "renamed", True)
    await finish(service)
    result = await service.job("owner", backfill["id"])
    print("BACKFILL:", result["backfill"])
    assert result["backfill"] == {"total": 0}


async def test_failure_cleanup_keeps_ingest_evidence(service):
    await service.create("owner", "starter", "Starter")
    ingested = await service.ingest("owner", "starter", "bad.bin", "AAECAw==")
    await finish(service)
    before = service.settings.workspace_dir / ingested["id"]
    assert before.is_dir()
    accept(service, {"raw/backfill-bad.bin": b"\x00\x01\x02\x03"})
    backfill = await service.maintain("owner", "starter", "Backfill.", "bad", True)
    await finish(service)
    assert (await service.job("owner", backfill["id"]))["backfill"] == {"total": 1, "unsupported": 1}
    assert before.is_dir()
    assert (service.settings.state_dir / "sources" / ingested["id"] / "bad.bin").read_bytes() == b"\x00\x01\x02\x03"


async def test_reconciled_backfill_cleans_completed_worktree(service, monkeypatch):
    await service.create("owner", "starter", "Starter")
    accept(service, {"raw/first.txt": b"First synthetic original OBS-4242.",
                     "raw/second.txt": b"Second synthetic original OBS-4243."})
    run = service.git.run

    def lost_reply(path, *args, **kwargs):
        result = run(path, *args, **kwargs)
        if path.parent == service.settings.workspace_dir and args[0] == "push":
            raise GitError("Synthetic lost acknowledgement after accepted push")
        return result

    monkeypatch.setattr(service.git, "run", lost_reply)
    job = await service.maintain("owner", "starter", "Backfill.", "lost-reply", True)
    await finish(service)
    print("BACKFILL:", (await service.job("owner", job["id"]))["backfill"])
    print("RETAINED_WORKTREES:", len(list(service.settings.workspace_dir.iterdir())))
    retry = await service.maintain("owner", "starter", "Backfill.", "after-lost-reply", True)
    await finish(service)
    print("RETRY:", (await service.job("owner", retry["id"]))["backfill"])
    print("RETAINED_AFTER_RETRY:", len(list(service.settings.workspace_dir.iterdir())))
    assert not any(service.settings.workspace_dir.iterdir())


