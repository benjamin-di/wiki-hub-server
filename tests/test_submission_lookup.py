import asyncio
import base64

import httpx
import pytest

from wiki_hub.gitstore import ContentError
from wiki_hub.server import create_app
from wiki_hub.service import Denied


async def test_submission_lookup_is_scoped_read_only_and_checks_current_access(service):
    await service.create("owner", "starter", "Starter")
    await service.share("owner", "starter", "reader", "contribute")
    job = await service.ingest(
        "owner", "starter", "note.txt", base64.b64encode(b"Source").decode(), submission_id="intake:retained-id"
    )
    await asyncio.gather(*tuple(service.tasks))
    result = await service.submission("owner", "starter", "intake:retained-id")
    assert result["id"] == job["id"] and result["status"] == "completed" and result["revision"]
    assert not {"source_path", "subject", "instructions", "fingerprint"} & result.keys()
    assert await service.submission("reader", "starter", "intake:retained-id") is None
    assert await service.submission("owner", "starter", "missing") is None
    assert len(service.state.jobs("starter")) == 1 and not service.tasks
    await service.share("owner", "starter", "reader", "none")
    with pytest.raises(Denied):
        await service.submission("reader", "starter", "intake:retained-id")
    for invalid in ("", "a/b", "a?b", "x" * 129):
        with pytest.raises(ContentError):
            await service.submission("owner", "starter", invalid)


async def test_submission_lookup_reconciles_existing_uncertainty_and_rechecks_access(service, monkeypatch):
    await service.create("owner", "starter", "Starter")
    job = await service.ingest(
        "owner", "starter", "note.txt", base64.b64encode(b"Source").decode(), submission_id="retained"
    )
    await asyncio.gather(*tuple(service.tasks))
    revision = service.state.job(job["id"])["revision"]
    service.state.update_job(job["id"], "uncertain", candidate_revision=revision)
    assert (await service.submission("owner", "starter", "retained"))["status"] == "completed"
    assert len(service.state.jobs("starter")) == 1 and not service.tasks

    reconcile = service.reconcile_publication

    async def suspend_during_observation(identifier):
        await reconcile(identifier)
        service.state.set_user_status("owner", True)

    monkeypatch.setattr(service, "reconcile_publication", suspend_during_observation)
    with pytest.raises(Denied):
        await service.submission("owner", "starter", "retained")


async def test_submission_lookup_http_never_creates_a_job(settings, service):
    from test_http_mcp import FixtureVerifier

    await service.create("owner", "starter", "Starter")
    app = create_app(settings, service, FixtureVerifier())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url=settings.public_url,
        headers={"Authorization": "Bearer owner-token"},
    ) as client:
        response = await client.get("/api/wikis/starter/submissions/intake:missing")
    assert response.status_code == 200 and response.json() == {"job": None}
    assert response.headers["cache-control"] == "no-store"
    assert not service.state.jobs("starter") and not service.tasks


async def test_http_lost_submission_reply_finds_same_job_without_another_worker(settings, service, monkeypatch):
    from test_http_mcp import FixtureVerifier

    await service.create("owner", "starter", "Starter")
    workers, publications = [], []
    runner, publish = service.runner, service.git.publish

    async def counted_runner(*args):
        workers.append(args[1]["id"])
        await runner(*args)

    def counted_publish(*args, **kwargs):
        publications.append(args)
        return publish(*args, **kwargs)

    class LoseSubmissionReply(httpx.ASGITransport):
        async def handle_async_request(self, request):
            response = await super().handle_async_request(request)
            if request.method == "POST" and request.url.path.endswith("/submissions"):
                await response.aclose()
                raise httpx.ReadTimeout("Synthetic lost reply after admission", request=request)
            return response

    service.runner = counted_runner
    monkeypatch.setattr(service.git, "publish", counted_publish)
    app = create_app(settings, service, FixtureVerifier())
    async with httpx.AsyncClient(
        transport=LoseSubmissionReply(app=app),
        base_url=settings.public_url,
        headers={"Authorization": "Bearer owner-token"},
    ) as client:
        with pytest.raises(httpx.ReadTimeout):
            await client.post(
                "/api/wikis/starter/submissions",
                json={
                    "filename": "note.txt",
                    "content_base64": base64.b64encode(b"Synthetic retained source").decode(),
                    "submission_id": "lost-http-reply",
                },
            )
        await asyncio.gather(*tuple(service.tasks))
        response = await client.get("/api/wikis/starter/submissions/lost-http-reply")
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    job = response.json()["job"]
    assert job["id"] == workers[0] and job["status"] == "completed" and job["revision"]
    assert not {"source_path", "subject", "instructions", "fingerprint"} & job.keys()
    assert len(workers) == len(publications) == len(service.state.jobs("starter")) == 1


async def test_lookup_null_during_delayed_admission_does_not_preclude_later_acceptance(settings, service):
    from test_http_mcp import FixtureVerifier

    await service.create("owner", "starter", "Starter")
    entered, release = asyncio.Event(), asyncio.Event()
    workers, runner = [], service.runner

    async def counted(*args):
        workers.append(args[1]["id"])
        await runner(*args)

    class DelayAdmission(httpx.ASGITransport):
        async def handle_async_request(self, request):
            if request.method == "POST" and request.url.path.endswith("/submissions"):
                entered.set()
                await release.wait()
            return await super().handle_async_request(request)

    service.runner = counted
    app = create_app(settings, service, FixtureVerifier())
    async with httpx.AsyncClient(
        transport=DelayAdmission(app=app),
        base_url=settings.public_url,
        headers={"Authorization": "Bearer owner-token"},
    ) as client:
        pending = asyncio.create_task(
            client.post(
                "/api/wikis/starter/submissions",
                json={
                    "filename": "note.txt",
                    "content_base64": base64.b64encode(b"Synthetic delayed source").decode(),
                    "submission_id": "delayed-admission",
                },
            )
        )
        try:
            await asyncio.wait_for(entered.wait(), 5)
            absent = await client.get("/api/wikis/starter/submissions/delayed-admission")
            assert absent.status_code == 200 and absent.json() == {"job": None}
            assert not workers and not service.state.jobs("starter")
        finally:
            release.set()
            accepted = await pending
        assert accepted.status_code == 202
        await asyncio.gather(*tuple(service.tasks))
        observed = await client.get("/api/wikis/starter/submissions/delayed-admission")
    assert observed.json()["job"]["id"] == accepted.json()["id"] == workers[0]
    assert observed.json()["job"]["status"] == "completed" and observed.json()["job"]["revision"]
    assert len(workers) == len(service.state.jobs("starter")) == 1


async def test_lookup_reconciles_initially_null_revision_without_a_second_push(service, monkeypatch):
    from wiki_hub.gitstore import GitError

    await service.create("owner", "starter", "Starter")
    run, accepted, runner = service.git.run, service.git.accepted, service.runner
    pushes, workers = [], []

    async def counted(*args):
        workers.append(args[1]["id"])
        await runner(*args)

    def lost_ack(path, *args, **kwargs):
        result = run(path, *args, **kwargs)
        if path.parent == service.settings.workspace_dir and args[0] == "push":
            pushes.append(args)
            raise GitError("Synthetic publication accepted with a lost reply")
        return result

    service.runner = counted
    monkeypatch.setattr(service.git, "run", lost_ack)
    monkeypatch.setattr(service.git, "accepted", lambda *args: False)
    admitted = await service.ingest(
        "owner", "starter", "note.txt", base64.b64encode(b"Source").decode(), submission_id="unknown-publication"
    )
    await asyncio.gather(*tuple(service.tasks))
    uncertain = await service.submission("owner", "starter", "unknown-publication")
    assert uncertain["status"] == "uncertain" and uncertain["revision"] is None
    assert uncertain["id"] == admitted["id"] and uncertain["candidate_revision"]
    monkeypatch.setattr(service.git, "accepted", accepted)
    completed = await service.submission("owner", "starter", "unknown-publication")
    assert completed["id"] == uncertain["id"] and completed["status"] == "completed"
    assert completed["revision"] == uncertain["candidate_revision"]
    assert len(pushes) == len(workers) == len(service.state.jobs("starter")) == 1


async def test_identical_retained_ids_are_isolated_between_wikis(service):
    await service.create("owner", "starter", "Starter")
    await service.create("owner", "other", "Other")
    source = base64.b64encode(b"Source").decode()
    first = await service.ingest("owner", "starter", "note.txt", source, submission_id="same-id")
    await asyncio.gather(*tuple(service.tasks))
    assert await service.submission("owner", "other", "same-id") is None
    second = await service.ingest("owner", "other", "note.txt", source, submission_id="same-id")
    await asyncio.gather(*tuple(service.tasks))
    assert first["id"] != second["id"]
    assert (await service.submission("owner", "starter", "same-id"))["id"] == first["id"]
    assert (await service.submission("owner", "other", "same-id"))["id"] == second["id"]


@pytest.mark.parametrize("status", ["queued", "running", "failed", "interrupted"])
async def test_lookup_observes_existing_states_without_starting_work(service, status):
    await service.create("owner", "starter", "Starter")
    service.state.add_job(
        "retained-job", "starter", "owner", "note.txt", "", "private instructions", submission_id="existing-state"
    )
    service.state.update_job("retained-job", status)
    job = await service.submission("owner", "starter", "existing-state")
    assert job["id"] == "retained-job" and job["status"] == status and job["revision"] is None
    assert not {"source_path", "subject", "instructions", "fingerprint"} & job.keys()
    assert len(service.state.jobs("starter")) == 1 and not service.tasks


async def test_lookup_respects_agent_owner_caps_and_revocation(service):
    await service.create("owner", "starter", "Starter")
    agent = await service.add_agent("owner", "Synthetic filer")
    identifier = agent["id"]
    with service.state.connect() as db:
        db.execute("UPDATE agents SET owner='reader' WHERE id=?", (identifier,))
    await service.share("owner", "starter", "reader", "contribute")
    await service.share("owner", "starter", identifier, "contribute")
    admitted = await service.ingest(
        identifier, "starter", "note.txt", base64.b64encode(b"Source").decode(), submission_id="agent-retained"
    )
    await asyncio.gather(*tuple(service.tasks))
    await service.share("owner", "starter", "reader", "read")
    assert (await service.submission(identifier, "starter", "agent-retained"))["id"] == admitted["id"]
    await service.share("owner", "starter", "reader", "none")
    for key in ("agent-retained", "missing"):
        with pytest.raises(Denied):
            await service.submission(identifier, "starter", key)
    await service.share("owner", "starter", "reader", "contribute")
    await service.revoke_agent("reader", identifier)
    with pytest.raises(Denied):
        await service.submission(identifier, "starter", "agent-retained")
    assert len(service.state.jobs("starter")) == 1 and not service.tasks
