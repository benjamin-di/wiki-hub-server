"""Reference-only maintenance on synthetic accepted Git/LFS sources."""

import asyncio
import base64
import hashlib
import json
from email.message import EmailMessage

import httpx
import pytest
from fastmcp import Client
from test_http_mcp import FixtureVerifier
from test_images import image_bytes

from wiki_hub import cli, extraction
from wiki_hub.extraction_bundle import extract_bundle
from wiki_hub.extractor import END, MEMORY, ExtractionClient, frame
from wiki_hub.gitstore import ContentError, GitError
from wiki_hub.mcp import INSTRUCTIONS, create_mcp
from wiki_hub.references import backfill_reference
from wiki_hub.server import create_app
from wiki_hub.service import Denied, Service


async def finish(service):
    await asyncio.gather(*tuple(service.tasks))


def accept(service, files, wiki="starter"):
    row = service.state.wiki(wiki)
    git = service.git
    repo = git.sync(row)
    for name, data in files.items():
        target = repo / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    git.run(repo, "add", "--", *files)
    git.run(repo, "commit", "-m", "Preserve synthetic legacy sources")
    git.lfs(repo, row, "push", "origin", "HEAD")
    git.run(repo, "push", "origin", "HEAD:main")
    return git.revision(repo)


async def forbidden_model(*args):
    pytest.fail("Reference backfill must not run a model")


async def test_backfill_mcp_roundtrip_multipart_failures_idempotence_and_historical_hints(service):
    await service.create("owner", "starter", "Starter")
    first, second = "raw/" + "a" * 32 + "-first.txt", "raw/" + "a" * 32 + "-second.txt"
    combined = "reference/" + "a" * 32 + ".txt"
    old = {
        first: b"Existing first part", second: b"Existing second part",
        combined: f"Source: {first}\n\nExisting first part\n\nSource: {second}\n\nExisting second part\n".encode(),
        "raw/archive/café notes.md": b"The synthetic observatory opens at 10:45.",
        "raw/bad.txt": b"\x00\x01\x02\x03",
        "raw/last.txt": b"The synthetic greenhouse closes at 18:15.",
    }
    baseline = accept(service, old)
    service.runner = forbidden_model
    calls = []

    def extract(request):
        calls.append((request.work / request.filename).read_bytes())
        assert request.kind == "preview"
        return extract_bundle(request)

    service.extractor = extract
    source = "raw/archive/café notes.md"
    with pytest.raises(ContentError, match="No extracted text exists yet") as missing:
        await service.read_page("owner", "starter", source)
    assert "LFS" not in str(missing.value)
    async with Client(create_mcp(service, subject_provider=lambda: "owner")) as client:
        tools = {tool.name: tool for tool in await client.list_tools()}
        search = tools["wiki_search"]
        assert "result field `match`" in search.description and "not an input argument" in search.description
        assert "match" not in search.input_schema["properties"] and "match=any" not in INSTRUCTIONS
        started = (await client.call_tool("wiki_maintain", {
            "wiki": "starter", "instructions": "Backfill missing references.", "submission_id": "backfill-1",
            "backfill_references": True,
        })).data
        await finish(service)
        result = await service.job("owner", started["id"])
        assert result["status"] == "completed" and "1 sources did not complete" in result["error"]
        assert result["backfill"] == {"total": 3, "completed": 2, "failed": 1}
        reference = backfill_reference(source)
        pages = (await client.call_tool("wiki_pages", {"wiki": "starter"})).data
        assert reference in {file["path"] for file in pages["files"]}
        found = (await client.call_tool("wiki_search", {"wiki": "starter", "query": "observatory"})).data
        hit, = found["results"]
        assert hit["path"] == reference
        read = (await client.call_tool("wiki_read", {
            "wiki": "starter", "path": reference, "revision": hit["revision"],
        })).data
        assert "10:45" in read["content"] and f"Source: {source}" in read["content"]
    repo = service.git.repo("starter")
    for path, data in old.items():
        if path.startswith("raw/"):
            assert service.git.original(service.state.wiki("starter"), path).read_bytes() == data
        else:
            assert service.git.read(repo, path) == data
    changed = service.git.run(repo, "diff", "--name-status", baseline, "HEAD").decode().splitlines()
    assert len(changed) == 4 and all(line.startswith("A\treference/backfill-") for line in changed)
    accounting = json.loads(service.git.read(repo, backfill_reference(source).replace(".txt", ".json")))
    record, = accounting["sources"]
    assert record["source"] == source and record["status"] == "extracted"
    assert record["sha256"] == hashlib.sha256(old[source]).hexdigest()
    for raw, reference in ((first, combined), (second, combined), (source, backfill_reference(source))):
        with pytest.raises(ContentError, match=reference):
            await service.read_page("owner", "starter", raw)
    with pytest.raises(ContentError, match="No extracted text exists yet"):
        await service.read_page("owner", "starter", source, baseline)
    jobs = (await service.jobs("owner", "starter"))["jobs"]
    failed, = [job for job in jobs if job["kind"] == "reference-extract" and job["status"] == "failed"]
    assert failed["filename"] == "raw/bad.txt" and "conversion" in failed["error"]
    assert failed["extraction_manifest"]["sources"][0]["source"] == "raw/bad.txt"
    replay = await service.maintain("owner", "starter", "Backfill missing references.", "backfill-1", True)
    assert replay["id"] == started["id"] and len(calls) == 3 and not service.tasks
    head = service.git.revision(repo)
    retry = await service.maintain("owner", "starter", "Retry missing references.", "backfill-2", True)
    await finish(service)
    assert (await service.job("owner", retry["id"]))["backfill"] == {"total": 1, "failed": 1}
    assert len(calls) == 4 and calls[-1] == old["raw/bad.txt"] and service.git.revision(repo) == head


async def test_backfill_restart_keeps_completed_file_and_resumes_missing_source(service):
    await service.create("owner", "starter", "Starter")
    accept(service, {"raw/first.txt": b"First synthetic source", "raw/second.txt": b"Second synthetic source"})
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []

    class BlockingExtractor(ExtractionClient):
        async def extract(self, request, **kwargs):
            data = (request.work / request.filename).read_bytes()
            calls.append(data)
            if data.startswith(b"Second"):
                entered.set()
                await release.wait()
            return extract_bundle(request)

    service.extractor = BlockingExtractor("https://extract.example.test")
    service.runner = forbidden_model
    job = await service.maintain("owner", "starter", "Backfill.", "first-run", True)
    await asyncio.wait_for(entered.wait(), 10)
    tasks = tuple(service.tasks)
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    assert (await service.job("owner", job["id"]))["status"] == "interrupted"
    assert not any(service.settings.workspace_dir.iterdir())
    assert not (service.settings.state_dir / "originals/starter").exists()
    assert "First synthetic source" in (await service.read_page(
        "owner", "starter", backfill_reference("raw/first.txt")))["content"]
    restarted = Service(service.settings, service.forgejo, runner=forbidden_model)
    replay = await restarted.maintain("owner", "starter", "Backfill.", "first-run", True)
    assert replay["id"] == job["id"] and replay["status"] == "interrupted" and not restarted.tasks
    restarted.extractor = lambda request: (calls.append((request.work / request.filename).read_bytes()),
                                          extract_bundle(request))[1]
    resumed = await restarted.maintain("owner", "starter", "Backfill.", "resumed-run", True)
    await finish(restarted)
    assert (await restarted.job("owner", resumed["id"]))["backfill"] == {"total": 1, "completed": 1}
    assert calls.count(b"First synthetic source") == 1 and calls.count(b"Second synthetic source") == 2


@pytest.mark.parametrize("role", ["read", "contribute", "write"])
async def test_backfill_requires_current_human_manager(service, role):
    await service.create("owner", "starter", "Starter")
    await service.share("owner", "starter", "person", role)
    with pytest.raises(Denied):
        await service.maintain("person", "starter", "Backfill.", "denied", True)
    agent = await service.add_agent("owner", "Synthetic helper")
    await service.share("owner", "starter", agent["id"], "contribute")
    with pytest.raises(Denied):
        await service.maintain(agent["id"], "starter", "Backfill.", "agent-denied", True)
    assert not service.tasks and service.state.pending_jobs() == 0


@pytest.mark.parametrize("stage", ["wiki-lock", "extraction-slot", "running"])
async def test_backfill_rechecks_manager_authority_after_waits(service, stage):
    await service.create("owner", "starter", "Starter")
    baseline = accept(service, {"raw/legacy.txt": b"Synthetic archived source"})
    await service.share("owner", "starter", "manager", "admin")
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []

    class BlockingExtractor(ExtractionClient):
        async def extract(self, request, **kwargs):
            calls.append(request)
            entered.set()
            await release.wait()
            return extract_bundle(request)

    service.extractor = BlockingExtractor("https://extract.example.test")
    lock = {"wiki-lock": service.write_lock("starter"), "extraction-slot": service.extraction_slot}.get(stage)
    if lock:
        await lock.acquire()
    job = await service.maintain("manager", "starter", "Backfill.", "waiting", True)
    try:
        if stage == "running":
            await asyncio.wait_for(entered.wait(), 10)
        elif stage == "extraction-slot":
            for _ in range(1000):
                if service.state.backfill_summary(job["id"]).get("running"):
                    break
                await asyncio.sleep(.005)
            assert service.state.backfill_summary(job["id"]).get("running") == 1
        await service.share("owner", "starter", "manager", "write")
    finally:
        if lock:
            lock.release()
        release.set()
        await finish(service)
    assert (await service.job("owner", job["id"]))["status"] == "failed"
    assert service.git.revision(service.git.repo("starter")) == baseline
    assert len(calls) == int(stage == "running")


@pytest.mark.parametrize("path", ["wiki/index.md", "raw/legacy.txt", "reference/existing.txt"])
async def test_backfill_publisher_refuses_changes_outside_new_references(service, monkeypatch, path):
    await service.create("owner", "starter", "Starter")
    baseline = accept(service, {"raw/legacy.txt": b"Synthetic source", "reference/existing.txt": b"Existing text"})
    extract = service.extract_reference

    async def changed(work, *args):
        result = await extract(work, *args)
        (work / path).write_text("Changed preserved content")
        return result

    monkeypatch.setattr(service, "extract_reference", changed)
    job = await service.maintain("owner", "starter", "Backfill.", "preserve", True)
    await finish(service)
    assert (await service.job("owner", job["id"]))["backfill"] == {"total": 1, "failed": 1}
    assert service.git.revision(service.git.repo("starter")) == baseline


async def test_backfill_remote_memory_failure_is_retained_once_and_next_file_completes(service):
    await service.create("owner", "starter", "Starter")
    large, control = b"Memory-bound synthetic source", b"Control synthetic source"
    accept(service, {"raw/first.txt": large, "raw/last.txt": control})
    uploads = []

    async def handle(request):
        if request.method == "PUT":
            return httpx.Response(201, json={"reserved": True})
        assert request.method == "POST"
        payload = await request.aread()
        uploads.append(payload)
        if payload.endswith(large):
            return httpx.Response(200, content=frame({"outcome": "failed", "error": MEMORY, "accounting": []}) + END)
        assert payload.endswith(control)
        record = {"source": "source.txt", "bytes": len(control), "sha256": hashlib.sha256(control).hexdigest(),
                  "status": "extracted", "parts": []}
        return httpx.Response(200, content=frame({
            "outcome": "extracted", "texts": [{"bytes": len(control), "sha256": record["sha256"]}],
            "files": [], "accounting": [record],
        }) + control + END)

    service.runner = forbidden_model
    service.extractor = ExtractionClient("https://extract.example.test", transport=httpx.MockTransport(handle))
    job = await service.maintain("owner", "starter", "Backfill.", "bounded", True)
    await finish(service)
    assert (await service.job("owner", job["id"]))["backfill"] == {"total": 2, "failed": 1, "completed": 1}
    failed, = [row for row in (await service.jobs("owner", "starter"))["jobs"] if row["status"] == "failed"]
    assert failed["filename"] == "raw/first.txt" and failed["error"] == MEMORY
    record, = failed["extraction_manifest"]["sources"]
    assert record["source"] == "raw/first.txt" and record["sha256"] == hashlib.sha256(large).hexdigest()
    assert len(uploads) == 2
    assert "Control synthetic source" in (await service.read_page(
        "owner", "starter", backfill_reference("raw/last.txt")))["content"]


async def test_backfill_http_and_local_adapter_validate_mode_and_attribute_jobs(service):
    await service.create("owner", "starter", "Starter")
    accept(service, {"raw/legacy.txt": b"Synthetic legacy record"})
    service.runner = forbidden_model
    app = create_app(service.settings, service, FixtureVerifier())
    async with (app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=service.settings.public_url,
        headers={"Authorization": "Bearer owner-token"},
    ) as client):
        for invalid in ("true", 1, None, [], {}):
            response = await client.post("/api/wikis/starter/maintenance", json={
                "instructions": "Backfill.", "submission_id": "http", "backfill_references": invalid,
            })
            assert response.status_code == 400 and not service.tasks
        response = await client.post("/api/wikis/starter/maintenance", json={
            "instructions": "Backfill.", "submission_id": "http", "backfill_references": True,
        })
        assert response.status_code == 202 and response.headers["cache-control"] == "no-store"
        await finish(service)
        parent = response.json()
        jobs = (await service.jobs("owner", "starter"))["jobs"]
        assert len(jobs) == 2 and all(job["client_id"] == "test-cli" for job in jobs)
        with pytest.raises(ContentError, match="different input"):
            await service.maintain("owner", "starter", "Backfill.", "http")

    class Adapter:
        def request(self, method, path, **kwargs):
            assert (method, path) == ("POST", "/api/wikis/starter/maintenance")
            assert kwargs["json"] == {"instructions": "Backfill.", "submission_id": "retained",
                                      "backfill_references": True}
            return parent

    assert await cli.HTTPService(Adapter()).maintain("owner", "starter", "Backfill.", "retained", True) == parent


async def test_overlapping_backfills_publish_one_reference_without_repeating_extraction(service):
    await service.create("owner", "starter", "Starter")
    accept(service, {"raw/legacy.txt": b"Synthetic legacy record"})
    calls = []

    def extract(request):
        calls.append(request)
        return extract_bundle(request)

    service.extractor = extract
    jobs = await asyncio.gather(*(service.maintain("owner", "starter", "Backfill.", identifier, True)
                                  for identifier in ("first", "second")))
    await finish(service)
    assert len(calls) == 1
    results = await asyncio.gather(*(service.job("owner", job["id"]) for job in jobs))
    assert all(result["status"] == "completed" for result in results)


async def test_backfill_uncertain_file_reconciles_and_resumption_does_not_repeat_extraction(service, monkeypatch):
    await service.create("owner", "starter", "Starter")
    accept(service, {"raw/legacy.txt": b"Synthetic legacy record"})
    run, accepted = service.git.run, service.git.accepted
    calls = []

    def lost_reply(path, *args, **kwargs):
        result = run(path, *args, **kwargs)
        if path.parent == service.settings.workspace_dir and args[0] == "push":
            raise GitError("Synthetic lost acknowledgement")
        return result

    def extract(request):
        calls.append(request)
        return extract_bundle(request)

    service.extractor = extract
    monkeypatch.setattr(service.git, "run", lost_reply)
    monkeypatch.setattr(service.git, "accepted", lambda *_: False)
    job = await service.maintain("owner", "starter", "Backfill.", "lost", True)
    await finish(service)
    assert (await service.job("owner", job["id"]))["backfill"] == {"total": 1, "uncertain": 1}
    uncertain, = [row for row in (await service.jobs("owner", "starter"))["jobs"] if row["status"] == "uncertain"]
    assert uncertain["candidate_revision"] and not uncertain["revision"]
    monkeypatch.setattr(service.git, "run", run)
    monkeypatch.setattr(service.git, "accepted", accepted)
    assert (await service.job("owner", uncertain["id"]))["status"] == "completed"
    resumed = await service.maintain("owner", "starter", "Backfill.", "resume", True)
    await finish(service)
    assert (await service.job("owner", resumed["id"]))["backfill"] == {"total": 0} and len(calls) == 1


@pytest.mark.parametrize("multipart", [False, True])
async def test_backfill_skips_ingested_email_images_and_all_source_parts(service, monkeypatch, multipart):
    await service.create("owner", "starter", "Starter")
    message = EmailMessage()
    message.set_content("The synthetic instrument label is attached.")
    message.add_attachment(image_bytes(), maintype="image", subtype="png", filename="label.png")
    monkeypatch.setattr(extraction, "command", lambda *_args, **_kwargs: b"SYNTHETIC LABEL 12345")
    attachments = ([{"filename": "notes.txt", "content_base64": base64.b64encode(b"Synthetic notes").decode()}]
                   if multipart else [])
    ingested = await service.ingest("owner", "starter", "message.eml",
                                    base64.b64encode(message.as_bytes()).decode(), attachments=attachments)
    await finish(service)
    outcome = await service.job("owner", ingested["id"])
    assert outcome["status"] == "completed", outcome
    reference = f"reference/{ingested['id']}.txt"
    text = (await service.read_page("owner", "starter", reference))["content"]
    folder = outcome["filed_path"]
    image = f"{folder}/images/1.png"
    assert f"Visual input: {image}" in text and "SYNTHETIC LABEL 12345" in text
    originals = [image, f"{folder}/message.eml"]
    if multipart:
        originals.append(f"{folder}/notes.txt")
    for source in originals:
        with pytest.raises(ContentError, match=reference):
            await service.read_page("owner", "starter", source)
    baseline = service.git.revision(service.git.repo("starter"))
    service.runner = forbidden_model
    service.extractor = lambda _request: pytest.fail("Covered sources must not be extracted again")
    job = await service.maintain("owner", "starter", "Backfill.", "covered-images", True)
    await finish(service)
    assert (await service.job("owner", job["id"]))["backfill"] == {"total": 0}
    assert service.git.revision(service.git.repo("starter")) == baseline


@pytest.mark.parametrize("existing", ["ingest", "backfill"])
async def test_quoted_source_line_is_not_extraction_coverage(service, existing):
    await service.create("owner", "starter", "Starter")
    source = "raw/missing.txt"
    listing = b"Documents awaiting extraction:\nSource: raw/missing.txt\n"
    missing = {source: b"The synthetic telescope serial number is OBS-4242."}
    if existing == "ingest":
        baseline = accept(service, missing)
        ingested = await service.ingest("owner", "starter", "index.txt", base64.b64encode(listing).decode())
        await finish(service)
        assert (await service.job("owner", ingested["id"]))["status"] == "completed"
    else:
        accept(service, {"raw/index.txt": listing})
        first = await service.maintain("owner", "starter", "Backfill.", "index", True)
        await finish(service)
        assert (await service.job("owner", first["id"]))["backfill"] == {"total": 1, "completed": 1}
        baseline = accept(service, missing)
    with pytest.raises(ContentError, match="No extracted text exists yet"):
        await service.read_page("owner", "starter", source)
    job = await service.maintain("owner", "starter", "Backfill.", "quoted-source", True)
    await finish(service)
    result = await service.job("owner", job["id"])
    assert result["backfill"] == {"total": 1, "completed": 1}
    reference = backfill_reference(source)
    with pytest.raises(ContentError, match=reference):
        await service.read_page("owner", "starter", source)
    with pytest.raises(ContentError, match="No extracted text exists yet"):
        await service.read_page("owner", "starter", source, baseline)
    found = await service.search("owner", "starter", "OBS-4242")
    assert [hit["path"] for hit in found["results"]] == [reference]


async def test_backfill_non_utf8_source_is_one_failed_file_and_other_sources_complete(service):
    await service.create("owner", "starter", "Starter")
    source = "raw/0-caf\udce9.txt"
    accept(service, {source: b"Synthetic legacy name", "raw/z-last.txt": b"The synthetic library opens at 08:15."})
    job = await service.maintain("owner", "starter", "Backfill.", "legacy-names", True)
    await finish(service)
    result = await service.job("owner", job["id"])
    assert result["status"] == "completed"
    assert result["backfill"] == {"total": 2, "failed": 1, "completed": 1}
    failed, = [row for row in (await service.jobs("owner", "starter"))["jobs"] if row["status"] == "failed"]
    assert "UTF-8" in failed["error"] and "rename" in failed["error"]
    assert "0-caf" in failed["filename"] and "\udce9" not in failed["filename"]
    json.dumps(failed, ensure_ascii=False).encode("utf-8")
    repo = service.git.repo("starter")
    assert source in service.git.list_files(repo)
    found = await service.search("owner", "starter", "library")
    assert [hit["path"] for hit in found["results"]] == [backfill_reference("raw/z-last.txt")]


@pytest.mark.parametrize("data,status", [(b"Synthetic source", "completed"), (b"\x00\x01\x02\x03", "failed")])
async def test_backfill_retries_leave_no_working_copies_or_cached_originals(service, data, status):
    await service.create("owner", "starter", "Starter")
    source = "raw/legacy.txt" if status == "completed" else "raw/legacy.bin"
    accept(service, {source: data, "wiki/large.md": b"# Synthetic page\n\n" + b"x" * 20_000})
    for run in ("first", "retry"):
        job = await service.maintain("owner", "starter", "Backfill.", run, True)
        await finish(service)
        expected = (
            {"total": 0} if status == "completed" and run == "retry"
            else {"total": 1, "unsupported" if status == "failed" else status: 1}
        )
        assert (await service.job("owner", job["id"]))["backfill"] == expected
        children = [row for row in (await service.jobs("owner", "starter"))["jobs"]
                    if row["kind"] == "reference-extract"]
        assert all(child["status"] == status for child in children)
        if status == "failed":
            assert all(child["extraction_manifest"]["sources"][0]["source"] == source for child in children)
        assert not any(service.settings.workspace_dir.iterdir())
        cache = service.settings.state_dir / "originals/starter"
        assert not cache.exists() or not any(cache.iterdir())
        worktrees = service.git.run(service.git.repo("starter"), "worktree", "list", "--porcelain")
        assert worktrees.count(b"worktree ") == 1


async def test_backfill_preserves_cached_original_used_by_downloads(service):
    await service.create("owner", "starter", "Starter")
    data = b"Synthetic downloadable source"
    accept(service, {"raw/legacy.txt": data})
    cached = service.git.original(service.state.wiki("starter"), "raw/legacy.txt")
    job = await service.maintain("owner", "starter", "Backfill.", "download", True)
    await finish(service)
    assert (await service.job("owner", job["id"]))["backfill"] == {"total": 1, "completed": 1}
    assert cached.read_bytes() == data


async def test_backfill_does_not_resurrect_interrupted_job(service):
    await service.create("owner", "starter", "Starter")
    accept(service, {"raw/legacy.txt": b"Synthetic source"})
    calls = []
    service.extractor = lambda request: (calls.append(request), extract_bundle(request))[1]
    lock = service.write_lock("starter")
    await lock.acquire()
    try:
        job = await service.maintain("owner", "starter", "Backfill.", "interrupted-queued", True)
        service.state.update_job(job["id"], "interrupted", error="Interrupted while queued.")
    finally:
        lock.release()
    await finish(service)
    assert service.state.job(job["id"])["status"] == "interrupted"
    assert calls == []
    assert service.state.backfill_summary(job["id"]) == {"total": 0}


async def test_backfill_handles_raw_file_whose_suffix_exceeds_source_name_limit(service):
    await service.create("owner", "starter", "Starter")
    long_dotted = "raw/v1." + ("a" * 116)
    accept(service, {long_dotted: b"Synthetic backfilled text"})
    job = await service.maintain("owner", "starter", "Backfill.", "long-dotted", True)
    await finish(service)
    assert (await service.job("owner", job["id"]))["backfill"] == {"total": 1, "completed": 1}
