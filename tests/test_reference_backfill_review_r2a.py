"""Round-2 adversarial repros (synthetic data only)."""

import pytest
from test_reference_backfill import accept, finish, forbidden_model

from wiki_hub.gitstore import ContentError


async def test_docs_source_header_inventory_claim(service):
    await service.create("owner", "starter", "Starter")
    accept(service, {
        "raw/legacy.txt": b"The synthetic pump room key is K-77.",
        "reference/legacy.txt": b"Source: raw/legacy.txt\n\nThe synthetic pump room key is K-77.\n",
    })
    service.runner = forbidden_model
    try:
        await service.read_page("owner", "starter", "raw/legacy.txt")
    except ContentError as exc:
        print("READ", exc)
    job = await service.maintain("owner", "starter", "Backfill.", "doc-claim", True)
    await finish(service)
    summary = (await service.job("owner", job["id"]))["backfill"]
    print("BACKFILL", summary)
    found = await service.search("owner", "starter", "K-77")
    print("HITS", sorted(hit["path"] for hit in found["results"]))
    assert summary == {"total": 0}


async def test_missing_raw_path_reports_no_extracted_text(service):
    await service.create("owner", "starter", "Starter")
    accept(service, {"raw/report-2026.pdf.txt": b"Synthetic"})
    with pytest.raises(ContentError) as exc:
        await service.read_page("owner", "starter", "raw/report-2025.txt")
    print("READ", exc.value)
    with pytest.raises(ContentError) as other:
        await service.read_page("owner", "starter", "wiki/missing.md")
    print("PAGE", other.value)
    assert "No file" in str(exc.value)


async def test_parent_failure_message_names_working_copy(service, monkeypatch):
    from wiki_hub.gitstore import GitError
    await service.create("owner", "starter", "Starter")
    accept(service, {"raw/legacy.txt": b"Synthetic"})
    service.runner = forbidden_model

    def unavailable(*_args):
        raise GitError("Synthetic backend outage")

    monkeypatch.setattr(service.git, "sync", unavailable)
    job = await service.maintain("owner", "starter", "Backfill.", "outage", True)
    await finish(service)
    result = await service.job("owner", job["id"])
    print("PARENT", result["kind"], result["status"], result["error"], result["backfill"])
    print("WORKSPACES", sorted(p.name for p in service.settings.workspace_dir.iterdir()))
    assert "working copy" not in result["error"]
