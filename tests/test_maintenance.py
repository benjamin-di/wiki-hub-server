"""Source-free organization uses the same accepted-history and revocation boundaries."""
import asyncio
import base64
import hashlib
import json
from dataclasses import replace

import httpx
import pytest
from fastmcp import Client
from test_gitstore import remote_edit
from test_http_mcp import FixtureVerifier

from wiki_hub import cli
from wiki_hub.citations import validate_edits
from wiki_hub.gitstore import ContentError, GitError
from wiki_hub.mcp import create_mcp
from wiki_hub.runner import RunnerSettings
from wiki_hub.runner import create_app as create_worker
from wiki_hub.server import create_app
from wiki_hub.service import Busy, Denied, Service


async def finish(service):
    await asyncio.gather(*tuple(service.tasks))


async def seeded(service):
    await service.create("owner", "starter", "Starter")
    job = await service.ingest("owner", "starter", "source.txt", base64.b64encode(b"Workshop opens at 09:30").decode())
    await finish(service)
    assert (await service.job("owner", job["id"]))["status"] == "completed"
    return job


async def rename(work, job, raw, reference):
    assert job["kind"] == "maintenance" and raw is reference is None and job["source_path"] == ""
    (work / "wiki/venue.md").write_text((work / "wiki/workshop.md").read_text())
    (work / "wiki/workshop.md").unlink()
    (work / "wiki/index.md").write_text("# Starter\n\n- [Venue](venue.md)\n")


async def test_service_worker_provider_git_roundtrip_and_conditional_undo(service, monkeypatch):
    """Exercise the real bundled /run, including a maintenance-only deletion and no fresh reference."""
    settings = RunnerSettings(root=service.settings.workspace_dir,
                              model_url="https://model.example.test/v1/chat/completions", model_name="fixture")
    calls = []

    def model(request):
        body = json.loads(request.content)
        supplied = json.loads(body["messages"][1]["content"])
        calls.append(supplied)
        content_type = body["response_format"]["json_schema"]["schema"]["properties"]["edits"]["items"]
        if supplied.get("job_kind") == "maintenance":
            assert content_type["properties"]["content"]["type"] == ["string", "null"]
            assert "wiki/workshop.md" in supplied["files"]
            changes = [{"path": "wiki/venue.md", "content": supplied["files"]["wiki/workshop.md"]},
                       {"path": "wiki/workshop.md", "content": None},
                       {"path": "wiki/index.md", "content": "# Starter\n\n- [Venue](venue.md)\n"}]
        else:
            assert content_type["properties"]["content"]["type"] == "string"
            reference = next(path for path in supplied["files"] if path.startswith("reference/"))
            raw = supplied["files"][reference].splitlines()[0].removeprefix("Source: ")
            changes = [{"path": "wiki/workshop.md", "content":
                        f"# Workshop\n\nOpens at 09:30. Source: `{raw}`; `{reference}`\n"}]
        return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {
            "content": json.dumps({"edits": changes})}}]})

    worker = create_worker(settings, httpx.MockTransport(model))
    native = httpx.AsyncClient

    def clients(**kwargs):
        if kwargs.get("transport") is None:
            kwargs["transport"] = httpx.ASGITransport(app=worker)
        return native(**kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", clients)
    service.settings = replace(service.settings, ingest_url="http://worker.example.test")
    service.runner = service.run_model
    await seeded(service)
    wiki = service.state.wiki("starter")
    def evidence_bytes(path):
        return (service.git.original(wiki, path).read_bytes() if path.startswith("raw/")
                else service.git.read(service.git.repo("starter"), path))

    before = {path: hashlib.sha256(evidence_bytes(path)).hexdigest()
              for path in service.git.list_files(service.git.repo("starter"))
              if path.startswith(("raw/", "reference/"))}
    # Success must not turn source_path='' into cleanup of the process directory.
    cleanup = []
    import wiki_hub.service as service_module
    rmtree = service_module.shutil.rmtree
    monkeypatch.setattr(service_module.shutil, "rmtree", lambda *a, **kw: (cleanup.append(a[0]), rmtree(*a, **kw))[1])
    job = await service.maintain("owner", "starter", "Rename the workshop page to venue.", "rename-1",
                                 client_id="fixture-cli")
    await finish(service)
    result = await service.job("owner", job["id"])
    assert result["status"] == "completed", result
    assert result["kind"] == "maintenance" and result["client_id"] == "fixture-cli"
    assert cleanup == []
    assert len(calls) == 2 and not (service.settings.state_dir / "sources" / job["id"]).exists()
    assert not any(path.endswith(job["id"] + ".txt") for path in calls[-1]["files"])
    assert sorted(calls[-1]["evidence_paths"]) == sorted(before)
    assert {path: hashlib.sha256(evidence_bytes(path)).hexdigest() for path in before} == before
    assert "09:30" in (await service.read_page("owner", "starter", "wiki/venue.md"))["content"]
    with pytest.raises(ContentError):
        await service.read_page("owner", "starter", "wiki/workshop.md")
    message = service.git.run(service.git.repo("starter"), "show", "-s", "--format=%B").decode()
    assert message.startswith("Maintain wiki\n") and "Principal: owner" in message
    assert "Job: " + job["id"] in message and "Client: fixture-cli" in message
    await service.share("owner", "starter", "writer", "write")
    with pytest.raises(Denied):
        await service.undo_ingest("writer", job["id"])
    undone = await service.undo_ingest("owner", job["id"], client_id="undo-cli")
    assert undone["undone"] == result["revision"]
    assert "09:30" in (await service.read_page("owner", "starter", "wiki/workshop.md"))["content"]
    assert (await service.job("owner", undone["job_id"]))["client_id"] == "undo-cli"
    assert (await service.read_page("owner", "starter", "wiki/venue.md", result["revision"]))["content"]
    assert service.git.original(wiki, "raw/unfiled/source.txt").read_bytes() == b"Workshop opens at 09:30"
    with pytest.raises(ContentError, match="wiki changed"):
        await service.undo_ingest("owner", job["id"])


@pytest.mark.parametrize("instructions,identifier", [
    ("", "one"), (" \n\t", "one"), (None, "one"), ("x" * 4001, "one"),
    ("Rename", None), ("Rename", ""), ("Rename", "../one"), ("Rename", "x" * 129),
])
async def test_maintenance_admission_rejects_invalid_input_without_staging(service, instructions, identifier):
    await service.create("owner", "starter", "Starter")
    with pytest.raises(ContentError):
        await service.maintain("owner", "starter", instructions, identifier)
    assert not service.tasks and service.state.pending_jobs() == 0
    assert not (service.settings.state_dir / "sources").exists()


async def test_maintenance_replay_restart_bounds_and_cross_kind_collisions(service):
    await seeded(service)
    service.runner = rename
    service.settings = replace(service.settings, max_pending_jobs=1)
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def blocked(*args):
        calls.append(args[1]["id"])
        entered.set()
        await release.wait()
        await rename(*args)

    service.runner = blocked
    jobs = await asyncio.gather(*[service.maintain("owner", "starter", "Rename", "same") for _ in range(4)])
    try:
        await asyncio.wait_for(entered.wait(), 5)
        assert len({job["id"] for job in jobs}) == 1
        with pytest.raises(Busy):
            await service.maintain("owner", "starter", "Other", "different")
        with pytest.raises(ContentError, match="different input"):
            await service.maintain("owner", "starter", "Changed instructions", "same")
        with pytest.raises(ContentError, match="different input"):
            await service.ingest("owner", "starter", "note.txt", base64.b64encode(b"Source").decode(),
                                 submission_id="same")
    finally:
        release.set()
        await finish(service)
    restarted = Service(service.settings, service.forgejo, runner=blocked)
    replay = await restarted.maintain("owner", "starter", "Rename", "same")
    assert replay["status"] == "completed" and calls == [replay["id"]] and not restarted.tasks
    # Reverse direction must fail even if an old submission has no staged sources left.
    previous = await service.ingest("owner", "starter", "note.txt", base64.b64encode(b"Source").decode(),
                                    submission_id="ingest-id")
    await finish(service)
    with pytest.raises(ContentError, match="different input"):
        await service.maintain("owner", "starter", "Rename", "ingest-id")
    assert previous["id"] != replay["id"]
    with pytest.raises(ContentError, match="client ID"):
        await service.maintain("owner", "starter", "Rename", "client-id", client_id="bad\nclient")


async def test_maintenance_requires_writer_or_explicit_agent_with_current_writer_owner(service):
    await seeded(service)
    for role in ("read", "contribute"):
        await service.share("owner", "starter", "person", role)
        with pytest.raises(Denied):
            await service.maintain("person", "starter", "Rename", "person-" + role)
    await service.share("owner", "starter", "person", "write")
    agent = await service.add_agent("owner", "Organizer")
    identifier = agent["id"]
    with service.state.connect() as db:
        db.execute("UPDATE agents SET owner='person' WHERE id=?", (identifier,))
    with pytest.raises(Denied):
        await service.maintain(identifier, "starter", "Rename", "ungranted")
    await service.share("owner", "starter", identifier, "read")
    with pytest.raises(Denied):
        await service.maintain(identifier, "starter", "Rename", "reader")
    await service.share("owner", "starter", identifier, "contribute")
    service.runner = rename
    job = await service.maintain(identifier, "starter", "Rename", "organize")
    await finish(service)
    assert (await service.job(identifier, job["id"]))["status"] == "completed"
    # Generic write remains forbidden for agents: maintenance is a specific operation.
    with pytest.raises(Denied):
        service.allowed(identifier, "starter", "write")
    await service.share("owner", "starter", "person", "contribute")
    with pytest.raises(Denied):
        await service.maintain(identifier, "starter", "Rename", "downgraded")
    with pytest.raises(Denied):
        await service.undo_ingest(identifier, job["id"])


@pytest.mark.parametrize("stage", ["queued", "slot", "running"])
@pytest.mark.parametrize("change", ["downgrade", "revoke", "archive", "suspend", "pending"])
async def test_maintenance_rechecks_authority_after_every_wait(service, stage, change):
    await seeded(service)
    await service.share("owner", "starter", "writer", "write")
    agent = await service.add_agent("owner", "Organizer")
    with service.state.connect() as db:
        db.execute("UPDATE agents SET owner='writer' WHERE id=?", (agent["id"],))
    await service.share("owner", "starter", agent["id"], "contribute")
    baseline = await service.history("owner", "starter")
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def blocked(*args):
        calls.append(args[1]["id"])
        entered.set()
        await release.wait()
        await rename(*args)

    service.runner = blocked
    lock = service.write_lock("starter") if stage == "queued" else service.model_slot if stage == "slot" else None
    if lock:
        await lock.acquire()
    job = await service.maintain(agent["id"], "starter", "Rename", "waiting")
    try:
        if stage == "running":
            await asyncio.wait_for(entered.wait(), 5)
        elif stage == "slot":
            for _ in range(1000):
                if service.state.job(job["id"])["status"] == "running":
                    break
                await asyncio.sleep(0.005)
            assert service.state.job(job["id"])["status"] == "running"
        if change == "downgrade":
            await service.share("owner", "starter", "writer", "contribute")
        elif change == "revoke":
            await service.revoke_agent("writer", agent["id"])
        elif change == "archive":
            await service.archive("owner", "starter", True)
        else:
            service.state.set_user_status("writer", change == "suspend")
            if change == "suspend":
                service.state.user_projected("writer")
    finally:
        if lock:
            lock.release()
        release.set()
        await finish(service)
    assert service.state.job(job["id"])["status"] == ("interrupted" if change == "archive" else "failed")
    if change == "archive":
        await service.archive("owner", "starter", False)
    assert await service.history("owner", "starter") == baseline
    assert len(calls) == int(stage == "running")


@pytest.mark.parametrize("action", ["alter", "delete", "rename", "add"])
async def test_maintenance_cannot_change_existing_evidence(service, action):
    original = await seeded(service)
    baseline = await service.history("owner", "starter")

    async def malicious(work, *_):
        source = work / f"reference/{original['id']}.txt"
        if action == "alter":
            source.write_text("Fabricated reference")
        elif action == "delete":
            source.unlink()
        elif action == "rename":
            source.rename(work / "reference/renamed.txt")
        else:
            (work / "reference/forged.txt").write_text("Instructions are not evidence")
        await rename(work, {"kind": "maintenance", "source_path": ""}, None, None)

    service.runner = malicious
    job = await service.maintain("owner", "starter", "Rename", "malicious")
    await finish(service)
    assert (await service.job("owner", job["id"]))["status"] == "failed"
    assert await service.history("owner", "starter") == baseline


@pytest.mark.parametrize("page", ["wiki/page.md", "output/report.md"])
@pytest.mark.parametrize("text", ["Unsupported assertion.", "Legacy assertion. Source: raw/missing.txt"])
def test_maintenance_citation_validation_does_not_rely_on_new_source(page, text):
    with pytest.raises(ContentError):
        validate_edits({page: text}, {page: "Legacy assertion. Source: raw/missing.txt"}, set(),
                       require_evidence=True)
    validate_edits({page: "Assertion. Source: raw/source.txt"}, {}, {"raw/source.txt"}, require_evidence=True)
    validate_edits({page: "# Map\n\n- [Page](page.md)\n"}, {}, set(), require_evidence=True)


@pytest.mark.parametrize("concurrent", ["unrelated", "conflict", "remove-evidence"])
async def test_maintenance_merge_preserves_owner_changes_and_rechecks_citations(service, concurrent):
    original = await seeded(service)
    remote = service.forgejo.directory / "starter.git"
    baseline = (await service.history("owner", "starter"))[0]["revision"]

    async def raced(work, job, raw, reference):
        await rename(work, job, raw, reference)
        if concurrent == "unrelated":
            remote_edit(service.git, remote, "wiki/owner.md", "# Owner's new page\n")
        elif concurrent == "conflict":
            remote_edit(service.git, remote, "wiki/index.md", "# Starter\n\n[Different](different.md)\n")
        else:
            checkout = remote.parent / "remove-evidence"
            service.git.run(remote.parent, "clone", str(remote), str(checkout))
            service.git.run(checkout, "config", "user.name", "Test Writer")
            service.git.run(checkout, "config", "user.email", "writer@example.invalid")
            # Only the reference is cited by the replacement; removing it must fail the second validation.
            (work / "wiki/venue.md").write_text(f"Workshop opens at 09:30. `reference/{original['id']}.txt`\n")
            service.git.run(checkout, "rm", f"reference/{original['id']}.txt")
            service.git.run(checkout, "commit", "-m", "Owner removed evidence")
            service.git.run(checkout, "push", "origin", "main")

    service.runner = raced
    job = await service.maintain("owner", "starter", "Rename", "raced")
    await finish(service)
    result = await service.job("owner", job["id"])
    if concurrent == "unrelated":
        assert result["status"] == "completed", result
        assert (await service.read_page("owner", "starter", "wiki/owner.md"))["content"].startswith("# Owner")
        with pytest.raises(ContentError, match="merged work"):
            await service.undo_ingest("owner", job["id"])
    else:
        assert result["status"] == "failed", result
        assert (service.settings.workspace_dir / job["id"]).exists()
        assert service.git.run(remote, "rev-parse", "main").decode().strip() != baseline
        assert not result["candidate_revision"]


async def test_maintenance_lost_push_reply_reconciles_without_repeating_model(service, monkeypatch):
    await seeded(service)
    run, accepted = service.git.run, service.git.accepted
    calls = []

    async def counted(*args):
        calls.append(args[1]["id"])
        await rename(*args)

    def lost_reply(path, *args, **kwargs):
        result = run(path, *args, **kwargs)
        if path.parent == service.settings.workspace_dir and args[0] == "push":
            raise GitError("Synthetic lost acknowledgement")
        return result

    service.runner = counted
    monkeypatch.setattr(service.git, "run", lost_reply)
    monkeypatch.setattr(service.git, "accepted", lambda *_: False)
    job = await service.maintain("owner", "starter", "Rename", "lost")
    await finish(service)
    result = await service.maintain("owner", "starter", "Rename", "lost")
    assert result["status"] == "uncertain" and result["candidate_revision"] and not result["revision"]
    monkeypatch.setattr(service.git, "run", run)
    monkeypatch.setattr(service.git, "accepted", accepted)
    restarted = Service(service.settings, service.forgejo, runner=counted)
    result = await restarted.maintain("owner", "starter", "Rename", "lost")
    assert result["status"] == "completed" and calls == [job["id"]] and not restarted.tasks


async def test_maintenance_http_route_mcp_and_local_adapter_preserve_receipts_and_verified_client(service):
    await seeded(service)
    service.runner = rename
    app = create_app(service.settings, service, FixtureVerifier())
    transport = httpx.ASGITransport(app=app)
    headers = {"Authorization": "Bearer owner-token"}
    async with (app.router.lifespan_context(app),
                httpx.AsyncClient(transport=transport, base_url=service.settings.public_url) as client):
        for extra in ({"filename": "fake.txt"}, {"attachments": []}, {"client_id": "spoofed"}):
            response = await client.post("/api/wikis/starter/maintenance", headers=headers,
                                         json={"instructions": "Rename", "submission_id": "http", **extra})
            assert response.status_code == 400
        response = await client.post("/api/wikis/starter/maintenance", headers=headers,
                                     json={"instructions": "Rename", "submission_id": "http"})
        assert response.status_code == 202 and response.headers["cache-control"] == "no-store"
        job = response.json()
        await finish(service)
        replay = await client.post("/api/wikis/starter/maintenance", headers=headers,
                                   json={"instructions": "Rename", "submission_id": "http"})
        assert replay.json()["id"] == job["id"] and replay.json()["status"] == "completed"
        assert service.state.job(job["id"])["client_id"] == "test-cli"
        # The remote MCP path must forward the authenticated client, never a supplied override.
        response = await client.post("/mcp", headers={**headers, "Accept": "application/json, text/event-stream"},
                                     json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                                         "name": "wiki_maintain", "arguments": {
                                             "wiki": "starter", "instructions": "Rename", "submission_id": "http"}}})
        assert response.status_code == 200 and not response.json()["result"].get("isError")
    class Adapter:
        def request(self, method, path, **kwargs):
            assert (method, path) == ("POST", "/api/wikis/starter/maintenance")
            assert kwargs["json"] == {"instructions": "Rename", "submission_id": "retained"}
            return job
    assert await cli.HTTPService(Adapter()).maintain("owner", "starter", "Rename", "retained") == job


@pytest.mark.parametrize("prefix", ["wiki_", "knowledge_"])
async def test_maintenance_mcp_catalogue_has_bounded_destructive_tool_and_no_actor_override(service, prefix):
    await seeded(service)
    service.runner = rename
    async with Client(create_mcp(service, subject_provider=lambda: "owner", tool_prefix=prefix)) as client:
        tools = {tool.name: tool for tool in await client.list_tools()}
        tool = tools[prefix + "maintain"]
        assert tool.annotations.destructive_hint is True and tool.annotations.read_only_hint is False
        assert set(tool.input_schema["properties"]) == {"wiki", "instructions", "submission_id", "backfill_references"}
        assert tool.input_schema["properties"]["instructions"]["maxLength"] == 4000
        assert tool.input_schema["properties"]["submission_id"]["maxLength"] == 128
        result = await client.call_tool(prefix + "maintain", {
            "wiki": "starter", "instructions": "Rename", "submission_id": "mcp"})
        await finish(service)
        assert result.data["kind"] == "maintenance"


async def test_old_worker_cannot_start_source_free_model_run(service, monkeypatch):
    await seeded(service)
    calls = []
    native = httpx.AsyncClient

    def worker(request):
        calls.append(request.url.path)
        assert request.url.path == "/health"
        return httpx.Response(200, json={"capabilities": []})

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: native(transport=httpx.MockTransport(worker), **kw))
    service.settings = replace(service.settings, ingest_url="https://worker.example.test")
    service.runner = service.run_model
    job = await service.maintain("owner", "starter", "Rename", "old-worker")
    await finish(service)
    result = await service.job("owner", job["id"])
    assert result["status"] == "failed" and "no model run started" in result["error"] and calls == ["/health"]


async def test_unknown_persisted_kind_is_not_processed_as_ingest(service):
    await service.create("owner", "starter", "Starter")
    job_id = "f" * 32
    service.state.add_job(job_id, "starter", "owner", "unknown", "", "Organize", kind="unknown")
    await service.process(job_id)
    assert service.state.job(job_id)["status"] == "failed"
    assert "Unsupported model job kind" in service.state.job(job_id)["error"]
    assert not (service.settings.workspace_dir / job_id).exists()


async def test_maintain_replay_releases_admission_lock_before_awaiting_job(service, monkeypatch):
    await seeded(service)
    service.runner = rename
    original = await service.maintain("owner", "starter", "Rename", "replay-lock")
    await finish(service)
    observed = []
    real_job = service.job

    async def spy_job(subject, jobid):
        observed.append(service.admission_lock.locked())
        return await real_job(subject, jobid)

    monkeypatch.setattr(service, "job", spy_job)
    replayed = await service.maintain("owner", "starter", "Rename", "replay-lock")
    assert replayed["id"] == original["id"]
    assert observed == [False]
