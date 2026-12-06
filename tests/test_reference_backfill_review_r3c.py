"""Adversarial synthetic round-three probes."""

import base64

import pytest
from test_reference_backfill import accept, finish

from wiki_hub.gitstore import ContentError, GitError


async def test_renamed_multipart_reference(service):
    await service.create("owner", "starter", "Starter")
    job = await service.ingest(
        "owner", "starter", "first.txt", base64.b64encode(b"Synthetic first source").decode(),
        attachments=[{"filename": "second.txt", "content_base64": base64.b64encode(
            b"Synthetic second source").decode()}],
    )
    await finish(service)
    assert (await service.job("owner", job["id"]))["status"] == "completed"
    git = service.git
    repo = git.sync(service.state.wiki("starter"))
    reference = "reference/archived-multipart.txt"
    git.run(repo, "mv", f"reference/{job['id']}.txt", reference)
    git.run(repo, "commit", "-m", "Archive synthetic multipart reference")
    git.run(repo, "push", "origin", "HEAD:main")
    source = (await service.job("owner", job["id"]))["filed_path"] + "/second.txt"
    with pytest.raises(ContentError) as error:
        await service.read_page("owner", "starter", source)
    print("SECOND_PART_HINT:", str(error.value))
    print("EXISTING_REFERENCE_HAS_SECOND_PART:", source in git.read(repo, reference).decode())
    backfill = await service.maintain("owner", "starter", "Backfill.", "renamed-multipart", True)
    await finish(service)
    summary = (await service.job("owner", backfill["id"]))["backfill"]
    print("BACKFILL:", summary)
    # The first source stays covered; later parts are extracted again rather than
    # risking a false match that would hide missing text.
    assert summary == {"total": 1, "completed": 1}


async def test_non_utf8_reference_does_not_abort_backfill(service):
    await service.create("owner", "starter", "Starter")
    accept(service, {
        "raw/legacy.txt": b"Synthetic original awaiting extraction",
        "reference/caf\udce9.txt": b"Synthetic unrelated archived reference",
    })
    job = await service.maintain("owner", "starter", "Backfill.", "reference-name", True)
    await finish(service)
    result = await service.job("owner", job["id"])
    print("PARENT:", result["status"], result["error"])
    print("BACKFILL:", result["backfill"])
    assert result["backfill"] == {"total": 1, "completed": 1}


async def test_late_reconciliation_cleans_worktree(service, monkeypatch):
    await service.create("owner", "starter", "Starter")
    accept(service, {"raw/legacy.txt": b"Synthetic late reconciliation source"})
    run, accepted = service.git.run, service.git.accepted

    def lost_reply(path, *args, **kwargs):
        result = run(path, *args, **kwargs)
        if path.parent == service.settings.workspace_dir and args[0] == "push":
            raise GitError("Synthetic lost acknowledgement")
        return result

    monkeypatch.setattr(service.git, "run", lost_reply)
    monkeypatch.setattr(service.git, "accepted", lambda *_: False)
    parent = await service.maintain("owner", "starter", "Backfill.", "late-reconcile", True)
    await finish(service)
    print("INITIAL_BACKFILL:", (await service.job("owner", parent["id"]))["backfill"])
    child, = service.state.jobs("starter", "uncertain")
    monkeypatch.setattr(service.git, "run", run)
    monkeypatch.setattr(service.git, "accepted", accepted)
    result = await service.job("owner", child["id"])
    print("RECONCILED_STATUS:", result["status"])
    print("RETAINED_WORKTREES:", len(list(service.settings.workspace_dir.iterdir())))
    resumed = await service.maintain("owner", "starter", "Backfill.", "after-reconcile", True)
    await finish(service)
    print("RESUMED_BACKFILL:", (await service.job("owner", resumed["id"]))["backfill"])
    print("RETAINED_AFTER_RESUME:", len(list(service.settings.workspace_dir.iterdir())))
    assert result["status"] == "completed"
    assert not any(service.settings.workspace_dir.iterdir())


async def test_crlf_migrated_reference(service):
    await service.create("owner", "starter", "Starter")
    source = "raw/archive/legacy.txt"
    reference = "reference/archive/legacy.txt"
    accept(service, {
        source: b"Synthetic original",
        reference: f"Source: {source}\r\n\r\nSynthetic original\r\n".encode(),
    })
    with pytest.raises(ContentError) as error:
        await service.read_page("owner", "starter", source)
    print("RAW_HINT:", str(error.value))
    job = await service.maintain("owner", "starter", "Backfill.", "crlf-reference", True)
    await finish(service)
    summary = (await service.job("owner", job["id"]))["backfill"]
    print("BACKFILL:", summary)
    assert summary == {"total": 0}
