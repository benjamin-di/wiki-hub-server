"""Fail-first tests for parallel cross-wiki ingest, WAL worktree ledger, and multi-part bundles."""

from __future__ import annotations

import asyncio
import base64
import json
import struct
import zlib
from contextlib import closing
from dataclasses import replace

import httpx
import pytest
from conftest import LocalForgejo
from fastmcp import Client
from test_refile import accept

from wiki_hub import extraction
from wiki_hub.config import Settings
from wiki_hub.mcp import create_mcp
from wiki_hub.service import Service


def _b64(data: bytes | str) -> str:
    raw = data.encode("utf-8") if isinstance(data, str) else data
    return base64.b64encode(raw).decode("ascii")


def _tiny_png() -> bytes:
    """Return a valid 1x1 RGB PNG without external image dependencies."""
    def chunk(kind: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(kind + payload) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + kind + payload + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    raw_scanline = b"\x00\xff\x00\x00"
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(raw_scanline))
        + chunk(b"IEND", b"")
    )


def _base_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key, value in {
        "WIKI_PUBLIC_URL": "https://wiki.example.test",
        "OIDC_ISSUER": "https://id.example.test",
        "WIKI_OIDC_CLIENT_ID": "wiki-cli",
        "FORGEJO_URL": "https://git.example.test",
        "FORGEJO_PUBLIC_URL": "https://git.example.test",
        "FORGEJO_USERNAME": "operator",
        "FORGEJO_PASSWORD": "synthetic-backend-password",
        "WIKI_INGEST_URL": "https://worker.example.test",
        "WIKI_EXTRACTION_URL": "https://extract.example.test",
    }.items():
        monkeypatch.setenv(key, value)


def test_max_concurrent_models_env_parsing(monkeypatch):
    _base_env(monkeypatch)
    monkeypatch.delenv("WIKI_MAX_CONCURRENT_MODELS", raising=False)
    assert Settings.from_env().max_concurrent_models == 1

    monkeypatch.setenv("WIKI_MAX_CONCURRENT_MODELS", "3")
    assert Settings.from_env().max_concurrent_models == 3

    for bad in ("0", "-1", "abc", ""):
        monkeypatch.setenv("WIKI_MAX_CONCURRENT_MODELS", bad)
        with pytest.raises(ValueError):
            Settings.from_env()


async def test_cross_wiki_model_slot_runs_concurrently_while_same_wiki_serializes(settings, tmp_path):
    active_by_wiki: dict[str, int] = {}
    max_concurrent_total = 0
    alpha_first_done = False
    alpha_second_started_before_first_done = False
    both_wikis_active = asyncio.Event()
    release_first_wave = asyncio.Event()
    entered_jobs: list[tuple[str, str]] = []

    async def runner(work, job, raw, reference):
        nonlocal max_concurrent_total, alpha_first_done, alpha_second_started_before_first_done
        wiki = job["wiki"]
        entered_jobs.append((wiki, job["id"]))
        active_by_wiki[wiki] = active_by_wiki.get(wiki, 0) + 1
        assert active_by_wiki[wiki] == 1, f"Same-wiki jobs overlapped on {wiki}"
        total = sum(active_by_wiki.values())
        max_concurrent_total = max(max_concurrent_total, total)
        if active_by_wiki.get("alpha", 0) == 1 and active_by_wiki.get("beta", 0) == 1:
            both_wikis_active.set()
        if wiki == "alpha" and job["filename"] == "alpha-2.txt" and not alpha_first_done:
            alpha_second_started_before_first_done = True
        try:
            if job["filename"] in {"alpha-1.txt", "beta-1.txt"}:
                await asyncio.wait_for(release_first_wave.wait(), timeout=5)
            (work / "wiki/notes.md").write_text(
                f"# Notes\n\nFact from `{raw}` and `{reference}`.\n",
                encoding="utf-8",
            )
            (work / "wiki/index.md").write_text("# Index\n\n- [Notes](notes.md)\n", encoding="utf-8")
        finally:
            if job["filename"] == "alpha-1.txt":
                alpha_first_done = True
            active_by_wiki[wiki] -= 1

    svc = Service(
        replace(settings, max_concurrent_models=3, upload_limit=1024 * 1024),
        LocalForgejo(tmp_path),
        runner=runner,
    )
    await svc.create("owner", "alpha", "Alpha")
    await svc.create("owner", "beta", "Beta")

    j_alpha_1 = await svc.ingest("owner", "alpha", "alpha-1.txt", _b64("Alpha one."))
    j_beta_1 = await svc.ingest("owner", "beta", "beta-1.txt", _b64("Beta one."))
    j_alpha_2 = await svc.ingest("owner", "alpha", "alpha-2.txt", _b64("Alpha two."))

    try:
        await asyncio.wait_for(both_wikis_active.wait(), timeout=5)
        assert max_concurrent_total == 2
        assert ("alpha", j_alpha_2["id"]) not in entered_jobs
    finally:
        release_first_wave.set()
        await asyncio.gather(*svc.tasks)

    assert not alpha_second_started_before_first_done
    for job_id in (j_alpha_1["id"], j_beta_1["id"], j_alpha_2["id"]):
        status = await svc.job("owner", job_id)
        assert status["status"] == "completed", status


async def test_worktree_ownership_db_uses_wal_mode(service):
    await service.create("owner", "starter", "Starter")
    with closing(service.git._worktree_db()) as db:
        mode = db.execute("PRAGMA journal_mode").fetchone()[0]
        timeout = db.execute("PRAGMA busy_timeout").fetchone()[0]
    assert str(mode).lower() == "wal"
    assert int(timeout) == 30000


async def test_non_drive_multipart_bundle_filing_v1_extensionless_and_run_model_prompts(service, monkeypatch):
    monkeypatch.setattr(extraction, "command", lambda *a, **k: b"")
    await service.create("owner", "starter", "Starter")
    accept(service, {"raw/projects/existing.txt": b"Existing project note."})
    service.settings = replace(service.settings, ingest_url="https://worker.example.test")
    service.runner = service.run_model

    prompts: list[str] = []
    run_calls = 0

    def receive(request: httpx.Request) -> httpx.Response:
        nonlocal run_calls
        if request.url.path == "/health":
            return httpx.Response(200, json={"capabilities": ["filing-v1", "image-input-v1"]})
        run_calls += 1
        body = json.loads(request.content)
        prompts.append(body["prompt"])
        work = service.settings.workspace_dir / body["vault"]
        job_id = body["run_id"].removesuffix("-retry")
        reference = f"reference/{job_id}.txt"
        raw_notes = f"raw/{job_id}-notes.md"
        raw_photo = f"raw/{job_id}-photo.png"
        raw_dwg = f"raw/{job_id}-floorplan.dwg"
        if run_calls == 1:
            (work / ".wiki-job/filing.json").write_text(
                json.dumps({
                    "schema": "wiki-filing/v1",
                    "folder": "raw/projects",
                    "name": "2026-11-30_kitchen-quote",
                    "reason": "Kitchen quote bundle.",
                }),
                encoding="utf-8",
            )
            # Trigger citation validation retry with a nonexistent file citation on attempt 1.
            (work / "wiki/kitchen.md").write_text(
                f"# Kitchen\n\nSee `raw/projects/nonexistent-quote.pdf` and `{raw_notes}` (`{reference}`).\n",
                encoding="utf-8",
            )
        else:
            (work / "wiki/kitchen.md").write_text(
                f"# Kitchen\n\nNotes `{raw_notes}`, photo `{raw_photo}`, drawing `{raw_dwg}`, ref `{reference}`.\n",
                encoding="utf-8",
            )
        return httpx.Response(200, json={"outcome": "success", "exit_code": 0})

    native = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: native(transport=httpx.MockTransport(receive), **kwargs))

    dwg_bytes = b"AC1032\x00\x00\x01\x02synthetic dwg"
    receipt = await service.ingest(
        "owner",
        "starter",
        "notes.md",
        _b64("# Kitchen quote\n\nCountertop estimate EUR 4,200.\n"),
        attachments=[
            {"filename": "photo.png", "content_base64": _b64(_tiny_png())},
            {"filename": "floorplan.dwg", "content_base64": _b64(dwg_bytes)},
        ],
        on_unsupported="archive",
    )
    await asyncio.gather(*service.tasks)
    result = await service.job("owner", receipt["id"])

    assert result["status"] == "completed", result
    assert result["extraction_status"] == "partial"
    assert result["filed_path"] == "raw/projects/2026-11-30_kitchen-quote"
    assert "filing_note" not in result

    expected_provisional = [
        f"raw/{receipt['id']}-floorplan.dwg",
        f"raw/{receipt['id']}-notes.md",
        f"raw/{receipt['id']}-photo.png",
    ]
    assert len(prompts) == 2
    for prompt in prompts:
        for path in expected_provisional:
            assert path in prompt

    repo = service.git.repo("starter")
    files = set(service.git.list_files(repo, result["revision"]))
    assert "raw/projects/2026-11-30_kitchen-quote/notes.md" in files
    assert "raw/projects/2026-11-30_kitchen-quote/photo.png" in files
    assert "raw/projects/2026-11-30_kitchen-quote/floorplan.dwg" in files


@pytest.mark.parametrize("declared_name", [None, "2026-11-30_site-visit"])
async def test_non_drive_multipart_bundle_preserves_explicit_bundle_name(service, declared_name):
    await service.create("owner", "starter", "Starter")
    accept(service, {"raw/projects/existing.txt": b"Existing."})

    async def worker(work, _job, raw, reference):
        payload = {"schema": "wiki-filing/v1", "folder": "raw/projects", "reason": "Site visit."}
        if declared_name is not None:
            payload["name"] = declared_name
        (work / ".wiki-job/filing.json").write_text(json.dumps(payload), encoding="utf-8")
        (work / "wiki/visit.md").write_text(f"# Visit\n\nSource `{raw}` (`{reference}`).\n", encoding="utf-8")

    service.runner = worker
    receipt = await service.ingest(
        "owner",
        "starter",
        "notes.md",
        _b64("Site visit notes."),
        attachments=[{"filename": "checklist.txt", "content_base64": _b64("Checklist item 1.")}],
        bundle_name="2026-11-30_site-visit",
    )
    await asyncio.gather(*service.tasks)
    result = await service.job("owner", receipt["id"])
    assert result["status"] == "completed", result
    assert result["filed_path"] == "raw/projects/2026-11-30_site-visit"
    assert "filing_note" not in result


async def test_mcp_wiki_ingest_accepts_attachments_and_bundle_name(service):
    await service.create("owner", "starter", "Starter")
    accept(service, {"raw/notes/existing.txt": b"Existing."})

    async with Client(create_mcp(service, subject_provider=lambda: "owner")) as client:
        bundled = (await client.call_tool("wiki_ingest", {
            "wiki": "starter",
            "filename": "summary.md",
            "content_base64": _b64("# Summary\n\nBundled summary.\n"),
            "attachments": [
                {"filename": "detail.txt", "content_base64": _b64("Companion detail.")},
            ],
            "bundle_name": "2026-11-30_site-notes",
            "folder": "raw/notes",
            "submission_id": "mcp-bundle-1",
        })).data
        single = (await client.call_tool("wiki_ingest", {
            "wiki": "starter",
            "filename": "solo.txt",
            "content_base64": _b64("Single file backwards compat."),
            "folder": "raw/notes",
            "submission_id": "mcp-solo-1",
        })).data

    await asyncio.gather(*service.tasks)
    bundled_job = await service.job("owner", bundled["id"])
    assert bundled_job["status"] == "completed", bundled_job
    assert bundled_job["filed_path"] == "raw/notes/2026-11-30_site-notes"
    repo = service.git.repo("starter")
    bundled_files = set(service.git.list_files(repo, bundled_job["revision"]))
    assert "raw/notes/2026-11-30_site-notes/summary.md" in bundled_files
    assert "raw/notes/2026-11-30_site-notes/detail.txt" in bundled_files

    single_job = await service.job("owner", single["id"])
    assert single_job["status"] == "completed", single_job
    assert single_job["filed_path"] == "raw/notes/solo.txt"
