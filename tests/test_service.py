import asyncio
import base64
import json
import threading
from dataclasses import replace

import httpx
import pytest

from wiki_hub.gitstore import ContentError, GitError
from wiki_hub.service import Denied, Service, model_failure


def encoded(text):
    return base64.b64encode(text.encode()).decode()


async def complete(service, job):
    await asyncio.gather(*service.tasks)
    return await service.job("owner", job["id"])


async def test_source_to_git_search_read_and_rollback(service):
    created = await service.create("owner", "starter", "Starter")
    assert created["status"] == "ready"
    baseline = (await service.history("owner", "starter"))[0]["revision"]
    job = await service.ingest("owner", "starter", "workshop.txt", encoded("The workshop opens at 09:30."))
    finished = await complete(service, job)
    assert finished["status"] == "completed", finished
    assert finished["revision"] != baseline
    assert "source_path" not in finished
    result = await service.search("owner", "starter", "workshop 09:30")
    assert result["results"]
    assert result["revision"] == finished["revision"]
    page = await service.read_page("owner", "starter", "wiki/workshop.md")
    assert "09:30" in page["content"]
    assert "raw/" in page["content"] and "reference/" in page["content"]
    assert not (service.settings.workspace_dir / job["id"]).exists()
    restored = await service.rollback("owner", "starter", baseline)
    assert restored["revision"] not in (baseline, finished["revision"])
    assert (await service.pages("owner", "starter"))["pages"] == ["wiki/index.md"]
    assert not (await service.search("owner", "starter", "09:30"))["results"]


async def test_accepted_wiki_stays_readable_during_model_ingestion(service):
    await service.create("owner", "starter", "Starter")
    before = await service.read_page("owner", "starter", "wiki/index.md")
    entered, release = asyncio.Event(), asyncio.Event()
    runner = service.runner

    async def blocked_model(work, *args):
        (work / "wiki/index.md").write_text("# Unpublished draft\n", encoding="utf-8")
        entered.set()
        await release.wait()
        await runner(work, *args)

    service.runner = blocked_model
    job = await service.ingest("owner", "starter", "note.txt", encoded("The workshop opens at 09:30."))
    try:
        # These bounds detect deadlock, not a latency target. Git subprocesses
        # and index creation need scheduling time on contended test runners.
        await asyncio.wait_for(entered.wait(), timeout=30)
        accepted = await asyncio.wait_for(
            service.read_page("owner", "starter", "wiki/index.md"),
            timeout=30,
        )
        assert accepted == before
        search = await asyncio.wait_for(service.search("owner", "starter", "Unpublished"), timeout=30)
        assert search["results"] == []
    finally:
        release.set()
        await asyncio.gather(*service.tasks)
    finished = await service.job("owner", job["id"])
    assert finished["status"] == "completed"
    assert (await service.read_page("owner", "starter", "wiki/index.md"))["revision"] == finished["revision"]


async def test_unknown_identity_sees_nothing_and_cannot_retrieve_jobs(service):
    await service.create("owner", "starter", "Starter")
    job = await service.ingest("owner", "starter", "note.txt", encoded("private synthetic source"))
    await complete(service, job)
    assert await service.list_wikis("stranger") == []
    for operation in (
        service.pages("stranger", "starter"),
        service.search("stranger", "starter", "source"),
        service.read_page("stranger", "starter", "wiki/index.md"),
        service.history("stranger", "starter"),
        service.clone("stranger", "starter"),
        service.job("stranger", job["id"]),
    ):
        with pytest.raises(Denied):
            await operation
    await service.create("stranger", "other", "Other")
    assert [row["slug"] for row in await service.list_wikis("stranger")] == ["other"]


async def test_original_source_change_is_not_published(service):
    await service.create("owner", "starter", "Starter")
    before = (await service.history("owner", "starter"))[0]["revision"]

    async def corrupt(work, job, raw, reference):
        (work / raw).write_text("replaced original")

    service.runner = corrupt
    job = await service.ingest("owner", "starter", "note.txt", encoded("original"))
    finished = await complete(service, job)
    assert finished["status"] == "failed"
    assert "original source changed" in finished["error"]
    assert (await service.history("owner", "starter"))[0]["revision"] == before
    assert (service.settings.workspace_dir / job["id"]).is_dir()


async def test_model_failure_is_visible_and_no_commit_is_published(service):
    await service.create("owner", "starter", "Starter")
    before = await service.history("owner", "starter")

    async def fail(*args):
        raise RuntimeError("provider diagnostic with synthetic-secret")

    service.runner = fail
    job = await service.ingest("owner", "starter", "note.txt", encoded("source"))
    finished = await complete(service, job)
    assert finished["status"] == "failed"
    assert "synthetic-secret" not in str(finished)
    assert await service.history("owner", "starter") == before


async def test_restart_marks_unfinished_job_without_automatic_model_retry(service):
    await service.create("owner", "starter", "Starter")
    service.state.add_job("pending", "starter", "owner", "note.txt", "/synthetic/source", "")
    restarted = Service(service.settings, service.forgejo, runner=service.runner)
    job = await restarted.job("owner", "pending")
    assert job["status"] == "interrupted"
    assert restarted.tasks == set()


@pytest.mark.parametrize("path", ["../secret", "raw/../../secret", "/etc/passwd", "AGENTS.md", "wiki/.git/config"])
async def test_content_reads_cannot_escape_allowed_roots(service, path):
    await service.create("owner", "starter", "Starter")
    with pytest.raises(ContentError):
        await service.read_page("owner", "starter", path)


async def test_bad_upload_leaves_no_job_or_publication(service):
    await service.create("owner", "starter", "Starter")
    for name, data in [("../outside.txt", encoded("source")), ("source.txt", "not base64!"), ("empty.txt", "")]:
        with pytest.raises(ContentError):
            await service.ingest("owner", "starter", name, data)
    assert not service.tasks


async def test_creation_retries_after_initial_push_failure(service, monkeypatch):
    run = service.git.run

    def reject_push(path, *args, **kwargs):
        if args[0] == "push":
            raise GitError("Test initial push failed.")
        return run(path, *args, **kwargs)

    monkeypatch.setattr(service.git, "run", reject_push)
    with pytest.raises(GitError):
        await service.create("owner", "starter", "Starter")
    assert service.state.wiki("starter")["status"] == "initializing"
    monkeypatch.setattr(service.git, "run", run)
    assert (await service.create("owner", "starter", "Starter"))["status"] == "ready"
    assert (await service.pages("owner", "starter"))["pages"] == ["wiki/index.md"]


async def test_existing_originals_and_references_remain_unchanged(service):
    await service.create("owner", "starter", "Starter")
    first = await service.ingest("owner", "starter", "first.txt", encoded("First source"))
    assert (await complete(service, first))["status"] == "completed"
    accepted = (await service.history("owner", "starter"))[0]["revision"]

    async def change_previous(work, job, raw, reference):
        previous = work / "reference" / (first["id"] + ".txt")
        previous.write_text("A changed older source", encoding="utf-8")

    service.runner = change_previous
    second = await service.ingest("owner", "starter", "second.txt", encoded("Second source"))
    finished = await complete(service, second)
    assert finished["status"] == "failed"
    assert "preserved source or reference changed" in finished["error"]
    assert (await service.history("owner", "starter"))[0]["revision"] == accepted


async def test_shutdown_interrupts_running_and_queued_ingestions(service):
    await service.create("owner", "starter", "Starter")
    entered = asyncio.Event()

    async def wait_for_stop(*args):
        entered.set()
        await asyncio.Event().wait()

    service.runner = wait_for_stop
    running = await service.ingest("owner", "starter", "running.txt", encoded("First source"))
    await asyncio.wait_for(entered.wait(), timeout=5)
    queued = await service.ingest("owner", "starter", "queued.txt", encoded("Second source"))
    await service.shutdown()
    assert (await service.job("owner", running["id"]))["status"] == "interrupted"
    assert (await service.job("owner", queued["id"]))["status"] == "interrupted"
    assert not service.tasks
    with pytest.raises(ContentError, match="server is stopping"):
        await service.ingest("owner", "starter", "later.txt", encoded("Later source"))


async def test_different_wikis_wait_for_the_single_model_worker_locally(service):
    await service.create("owner", "starter", "Starter")
    await service.create("owner", "second", "Second")
    entered, release = asyncio.Event(), asyncio.Event()
    runner = service.runner
    active = 0
    maximum = 0

    async def one_worker(*args):
        nonlocal active, maximum
        active += 1
        maximum = max(maximum, active)
        entered.set()
        try:
            await release.wait()
            await runner(*args)
        finally:
            active -= 1

    service.runner = one_worker
    first = await service.ingest("owner", "starter", "one.txt", encoded("Source one"))
    await asyncio.wait_for(entered.wait(), timeout=5)
    second = await service.ingest("owner", "second", "two.txt", encoded("Source two"))
    try:
        # The first model is blocked while the second wiki's working copy is prepared.
        for _ in range(100):
            if (service.settings.workspace_dir / second["id"] / "reference" / (second["id"] + ".txt")).exists():
                break
            await asyncio.sleep(0.01)
        assert active == maximum == 1
    finally:
        release.set()
        await asyncio.gather(*service.tasks)
    assert (await service.job("owner", first["id"]))["status"] == "completed"
    assert (await service.job("owner", second["id"]))["status"] == "completed"
    assert maximum == 1


async def test_shutdown_drains_publication_and_records_accepted_revision(service, monkeypatch):
    await service.create("owner", "starter", "Starter")
    entered, release = threading.Event(), threading.Event()
    publish = service.git.publish

    def delayed_publish(*args, **kwargs):
        entered.set()
        if not release.wait(timeout=10):
            raise RuntimeError("Test did not release publication")
        return publish(*args, **kwargs)

    monkeypatch.setattr(service.git, "publish", delayed_publish)
    job = await service.ingest("owner", "starter", "note.txt", encoded("The workshop opens at 09:30."))
    stopping = None
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        stopping = asyncio.create_task(service.shutdown())
        await asyncio.sleep(0)
        assert not stopping.done()
    finally:
        release.set()
        if stopping:
            await stopping
        else:
            await asyncio.gather(*service.tasks)
    finished = await service.job("owner", job["id"])
    assert finished["status"] == "completed"
    assert finished["revision"] == (await service.history("owner", "starter"))[0]["revision"]


async def test_shutdown_during_cleanup_does_not_downgrade_completed_job(service, monkeypatch):
    await service.create("owner", "starter", "Starter")
    entered, release, cleaned = threading.Event(), threading.Event(), threading.Event()
    draining = asyncio.Event()
    cleanup = service.git.cleanup
    drain = service._drain

    async def observed_drain(task):
        draining.set()
        return await drain(task)

    def delayed_cleanup(*args):
        entered.set()
        try:
            if not release.wait(timeout=30):
                raise RuntimeError("Test did not release cleanup")
            cleanup(*args)
        finally:
            cleaned.set()

    monkeypatch.setattr(service.git, "cleanup", delayed_cleanup)
    monkeypatch.setattr(service, "_drain", observed_drain)
    job = await service.ingest("owner", "starter", "note.txt", encoded("Source"))
    shutdown = None
    try:
        # Reaching cleanup includes a complete Git/LFS publication. This is a
        # synchronization barrier, not a five-second performance requirement.
        assert await asyncio.to_thread(entered.wait, 30)
        shutdown = asyncio.create_task(service.shutdown())
        await asyncio.wait_for(draining.wait(), 30)
        assert not shutdown.done() and not cleaned.is_set()
        assert (await service.job("owner", job["id"]))["status"] == "completed"
        release.set()
        await asyncio.wait_for(shutdown, 30)
        assert (await service.job("owner", job["id"]))["status"] == "completed"
    finally:
        release.set()
        assert await asyncio.to_thread(cleaned.wait, 30)
        if shutdown is not None:
            await shutdown


async def test_accepted_publish_is_completed_when_canonical_refresh_needs_retry(service, monkeypatch):
    await service.create("owner", "starter", "Starter")
    repo = service.git.repo("starter")
    run = service.git.run
    pushed = False

    def reject_refresh(path, *args, **kwargs):
        nonlocal pushed
        if pushed and path == repo and args[0] == "fetch":
            raise GitError("Test canonical refresh failed.")
        result = run(path, *args, **kwargs)
        if path.parent == service.settings.workspace_dir and args[0] == "push":
            pushed = True
        return result

    monkeypatch.setattr(service.git, "run", reject_refresh)
    job = await service.ingest("owner", "starter", "note.txt", encoded("Source"))
    finished = await complete(service, job)
    assert pushed
    assert finished["status"] == "completed"
    monkeypatch.setattr(service.git, "run", run)
    assert (await service.history("owner", "starter"))[0]["revision"] == finished["revision"]


@pytest.mark.parametrize(
    "outcome,exit_code,accepted",
    [
        ("success", 0, True),
        ("error", 0, False),
        ("success", 1, False),
    ],
)
async def test_model_relay_contract_uses_job_workspace_and_checks_result(
    service,
    monkeypatch,
    outcome,
    exit_code,
    accepted,
):
    service.settings = replace(service.settings, ingest_url="http://sandbox.example.test:8100")
    job = {"id": "a" * 32, "kind": "ingest", "instructions": "Keep the date"}
    client_type = httpx.AsyncClient

    def receive(request):
        assert request.url == "http://sandbox.example.test:8100/run"
        body = json.loads(request.content)
        assert body["run_id"] == job["id"]
        assert body["vault"] == job["id"]
        assert body["allowed_providers"] == ["claude", "codex"]
        assert body["tier"] == service.settings.ingest_tier
        assert body["timeout_seconds"] == 600
        assert body["log_stdout"] == "ingest-" + job["id"] + ".stdout.log"
        assert "reference/source.txt" in body["prompt"]
        assert "Cite the original and extracted reference" in body["prompt"]
        assert "including wiki/index.md and its overview" in body["prompt"]
        assert "must include a direct source citation on that page" in body["prompt"]
        assert "Linking to a cited detail page does not cite the overview" in body["prompt"]
        assert "`raw/source.pdf` and `reference/source.txt`" in body["prompt"]
        return httpx.Response(200, json={"outcome": outcome, "exit_code": exit_code})

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: client_type(
            transport=httpx.MockTransport(receive),
            **kwargs,
        ),
    )
    operation = service.run_model(
        service.settings.workspace_dir / job["id"], job, "raw/source.pdf", "reference/source.txt"
    )
    if accepted:
        await operation
    else:
        with pytest.raises(ContentError, match="nothing was published"):
            await operation


QUOTA_RESULT = {
    "provider": "claude", "exit_code": 1, "timed_out": False, "outcome": "rate_limited",
    "attempts": [
        {"provider": "claude", "outcome": "rate_limited", "exit_code": 1, "duration_s": 3.3,
         "evidence": "claude api_error_status=429 result=\"weekly limit\" resets_at=1794337200"},
        {"provider": "codex", "outcome": "rate_limited", "exit_code": 1, "duration_s": 5.6,
         "evidence": "codex error='usage limit, try again at 10:49 PM. Visit https://provider.example.test'"},
    ],
}


def test_model_failure_names_usage_limits_and_known_reset_times_without_provider_text():
    message, summary = model_failure("j" * 32, QUOTA_RESULT)
    assert message == (
        "No model completed this job, so nothing was published: "
        "claude is at its usage limit until 2026-11-10 19:00 UTC; "
        "codex is at its usage limit (no reset time reported). "
        "Resubmit after a limit resets; resubmitting sooner fails the same way."
    )
    assert "provider.example.test" not in message and "weekly" not in message
    assert summary == "outcome=rate_limited attempts=claude:rate_limited:1:3.3s,codex:rate_limited:1:5.6s"
    assert "provider.example.test" not in summary


@pytest.mark.parametrize(
    "outcomes,expected",
    [
        (("timeout", "timeout"), "claude ran out of time; codex ran out of time. Resubmit with a smaller source"),
        (("auth_failed", "rate_limited"), "claude was refused sign-in; codex is at its usage limit (no reset time "
                                          "reported). An operator must renew the worker's model sign-in"),
        (("geo_blocked", "error"), "An operator must correct the worker's network route"),
        (("error", "error"), "claude failed; codex failed. An operator can inspect the worker's run log and "
                             "retained working copy for job " + "j" * 32),
        (("<script>", "rate_limited"), "claude failed; codex is at its usage limit"),
    ],
)
def test_model_failure_distinguishes_each_outcome(outcomes, expected):
    attempts = [{"provider": provider, "outcome": outcome, "exit_code": 1, "evidence": "raw provider detail"}
                for provider, outcome in zip(("claude", "codex"), outcomes, strict=True)]
    message, _ = model_failure("j" * 32, {"outcome": outcomes[-1], "exit_code": 1, "attempts": attempts})
    assert expected in message
    assert "raw provider detail" not in message and "<script>" not in message


def test_model_failure_without_attempts_or_with_untrusted_names_stays_generic():
    message, summary = model_failure("j" * 32, {"outcome": "error", "exit_code": 1, "provider": "Evil Name!"})
    assert message.startswith("No model completed this job, so nothing was published: a model failed.")
    assert "Evil" not in message and summary == "outcome=error attempts=a model:error:1"


async def test_failed_model_run_logs_the_attempt_summary(service, monkeypatch, caplog):
    service.settings = replace(service.settings, ingest_url="http://sandbox.example.test:8100")
    job = {"id": "b" * 32, "kind": "ingest", "instructions": ""}
    client_type = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: client_type(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json=QUOTA_RESULT)), **kwargs))
    with caplog.at_level("WARNING", logger="wiki_hub.service"):
        with pytest.raises(ContentError, match="claude is at its usage limit until 2026-11-10 19:00 UTC"):
            await service.run_model(service.settings.workspace_dir / job["id"], job, "raw/s.md", "reference/s.txt")
    assert f"Model run for job {job['id']} failed: outcome=rate_limited attempts=claude:rate_limited" in caplog.text


async def test_agent_overview_uses_effective_grants_and_preserves_revoked_history(service):
    await service.create('owner', 'starter', 'Starter')
    await service.share('owner', 'starter', 'person', 'contribute')
    agent = await service.add_workload_agent('owner', 'Old name', 'helper', 'person')
    await service.share('owner', 'starter', agent['id'], 'contribute')
    result = (await service.agents('person'))[0]
    assert result['wikis'] == [{'slug': 'starter', 'title': 'Starter', 'role': 'contribute'}]
    assert result['credential_type'] == 'workload'
    await service.update_agent('person', agent['id'], 'Archive helper', 'Reads retained sources')
    with pytest.raises(Denied):
        await service.update_agent('owner', agent['id'], 'Not mine', '')
    await service.share('owner', 'starter', 'person', 'read')
    assert (await service.agents('person'))[0]['wikis'][0]['role'] == 'read'
    service.state.set_grant('starter', agent['id'], 'contribute')  # pending is not effective
    assert (await service.agents('person'))[0]['wikis'] == []
    service.state.projected('starter', agent['id'])
    service.state.set_user_status('person', True)
    assert (await service.agents('owner')) == []  # only own registrations
    with pytest.raises(Denied):
        await service.agents('person')
    service.state.set_user_status('person', False)
    service.state.user_projected('person')
    await service.revoke_agent('person', agent['id'])
    result = (await service.agents('person'))[0]
    assert result['revoked'] and result['name'] == 'Archive helper' and result['wikis'] == []
    assert result['purpose'] == 'Reads retained sources'


async def test_authenticated_client_is_retained_in_ingest_job_and_commit(service):
    await service.create('owner', 'starter', 'Starter')
    job = await service.ingest('owner', 'starter', 'workshop.txt', encoded('Workshop source'),
                               submission_id='app-request', client_id='wiki-example-app')
    finished = await complete(service, job)
    assert finished['status'] == 'completed', finished
    assert finished['client_id'] == 'wiki-example-app'
    repo = service.git.sync(service.state.wiki('starter'))
    message = service.git.run(repo, 'show', '-s', '--format=%B', finished['revision']).decode()
    assert '\nPrincipal: owner\n' in message and '\nClient: wiki-example-app\n' in message
    replay = await service.ingest('owner', 'starter', 'workshop.txt', encoded('Workshop source'),
                                  submission_id='app-request', client_id='another-app')
    assert replay['client_id'] == 'wiki-example-app'
    with pytest.raises(ContentError):
        await service.ingest('owner', 'starter', 'workshop.txt', encoded('source'), client_id='app\nPrincipal: forged')


async def test_new_wiki_has_clean_seed_purpose_and_no_inherited_access(service):
    await service.create("owner", "handbook", "Team handbook", "Keep workshop plans")
    pages = await service.pages("owner", "handbook")
    assert pages["pages"] == ["wiki/index.md"] and not pages["has_sources"]
    index = await service.read_page("owner", "handbook", "wiki/index.md")
    assert "Keep workshop plans" in index["content"]
    assert "09:30" not in index["content"] and "community-workshop" not in index["content"]
    assert service.state.grants("handbook") == []
    assert await service.list_wikis("reader") == []
    revision = pages["revision"]
    # Existing API creation remains idempotent and does not rewrite any accepted seed.
    await service.create("owner", "handbook", "Changed title", "Changed purpose")
    assert (await service.pages("owner", "handbook"))["revision"] == revision
    from wiki_hub.state import AccessConflict
    with pytest.raises(AccessConflict, match="short name"):
        await service.create("owner", "handbook", "New wiki", new=True)
    with pytest.raises(ContentError, match="purpose"):
        await service.create("owner", "oversize", "Oversize", "x" * 1001)
    assert service.state.wiki("oversize") is None


async def test_strict_creation_never_adopts_another_unfinished_wiki(service, monkeypatch):
    from wiki_hub.state import AccessConflict
    seed = service.git.seed
    def refuse(*args):
        raise GitError("Synthetic seed unavailable")
    monkeypatch.setattr(service.git, "seed", refuse)
    with pytest.raises(GitError):
        await service.create("owner", "unfinished", "Original title", "Original purpose", new=True)
    monkeypatch.setattr(service.git, "seed", seed)
    with pytest.raises(AccessConflict):
        await service.create("owner", "unfinished", "Different title", "Different purpose", new=True)
    assert service.state.wiki("unfinished")["status"] == "initializing"
    assert not service.git.repo("unfinished").exists()
    await service.create("owner", "unfinished", "Original title", "Original purpose")
    content = (await service.read_page("owner", "unfinished", "wiki/index.md"))["content"]
    assert "Original title" in content and "Original purpose" in content and "Different" not in content


async def test_ingest_completes_with_unchanged_large_accepted_artifact(service):
    from test_gitstore import accepted_file

    await service.create("owner", "starter", "Starter")
    wiki = service.state.wiki("starter")
    baseline = accepted_file(service.git, wiki, "output/legacy.pdf",
                             b"x" * (service.settings.upload_limit + 1))
    runner, calls = service.runner, []

    async def counted(*args):
        calls.append(1)
        await runner(*args)

    service.runner = counted
    original = "Small synthetic source"
    job = await service.ingest("owner", "starter", "notes.txt", encoded(original))
    result = await complete(service, job)
    assert result["status"] == "completed" and result["revision"] != baseline
    assert calls == [1]
    repo = service.git.repo("starter")
    assert service.git.run(repo, "rev-parse", "HEAD:output/legacy.pdf") == service.git.run(
        repo, "rev-parse", baseline + ":output/legacy.pdf")
    downloaded = service.git.original(wiki, result["filed_path"])
    assert downloaded.read_text() == original
    assert not (service.settings.state_dir / "sources" / result["id"]).exists()


async def test_invalid_job_cursor_and_non_utf8_read_page_raise_content_error(service, monkeypatch):
    await service.create("owner", "starter", "Starter")
    with pytest.raises(ContentError, match="Invalid job cursor"):
        service.state.jobs("starter", before="nonexistent-cursor")
    with pytest.raises(ContentError, match="Invalid job cursor"):
        await service.jobs("owner", "starter", before="nonexistent-cursor")

    read = service.git.read

    def bad_utf8(repo, path, revision=None):
        if path == "wiki/index.md":
            return b"\xff\xfe\xfd"
        return read(repo, path, revision)

    monkeypatch.setattr(service.git, "read", bad_utf8)
    with pytest.raises(ContentError):
        await service.read_page("owner", "starter", "wiki/index.md")


async def test_rename_undo_and_rollback_handle_purged_job_row_on_failure(service, monkeypatch):
    await service.create("owner", "starter", "Starter")
    baseline = (await service.history("owner", "starter"))[0]["revision"]
    job = await service.ingest("owner", "starter", "note.txt", encoded("The workshop opens at 09:30."))
    finished = await complete(service, job)
    assert finished["status"] == "completed"

    def fail_and_delete(job_id):
        with service.state.connect() as db:
            db.execute("DELETE FROM rename_intents WHERE job=?", (job_id,))
            db.execute("DELETE FROM jobs WHERE id=?", (job_id,))
        raise GitError("Synthetic publication failure after purge")

    monkeypatch.setattr(service, "_rename_index", lambda _w, _s, _t, jid: fail_and_delete(jid))
    with pytest.raises(GitError, match="Synthetic publication failure after purge"):
        await service.rename("owner", "starter", "Renamed", "Starter", update_index=True)

    monkeypatch.setattr(service.git, "undo_ingest", lambda _r, _rev, _s, _cb, jid: fail_and_delete(jid))
    with pytest.raises(GitError, match="Synthetic publication failure after purge"):
        await service.undo_ingest("owner", finished["id"])

    monkeypatch.setattr(service.git, "rollback", lambda _r, _rev, _s, _cb, jid: fail_and_delete(jid))
    with pytest.raises(GitError, match="Synthetic publication failure after purge"):
        await service.rollback("owner", "starter", baseline)


async def test_undo_ingest_allows_completed_drive_origin_when_local_copies_disabled(service):
    await service.create("owner", "starter", "Starter")
    job = await service.ingest("owner", "starter", "note.txt", encoded("The workshop opens at 09:30."))
    finished = await complete(service, job)
    assert finished["status"] == "completed"
    with service.state.connect() as db:
        db.execute("UPDATE jobs SET drive_origin=1 WHERE id=?", (finished["id"],))
    await service.wiki_settings("owner", "starter", False)
    undone = await service.undo_ingest("owner", finished["id"])
    assert undone["undone"] == finished["revision"]


@pytest.mark.parametrize("bad_revision", ["", "not-a-hash", "HEAD", "123456", "g" * 40, None, 1234567])
async def test_rollback_validates_revision_and_closing_before_locking_or_recording_job(service, bad_revision):
    await service.create("owner", "starter", "Starter")
    baseline = (await service.history("owner", "starter"))[0]["revision"]
    lock = service.write_lock("starter")
    await lock.acquire()
    try:
        with pytest.raises(ContentError):
            await asyncio.wait_for(service.rollback("owner", "starter", bad_revision), timeout=1.0)
        assert service.state.jobs("starter") == []
        service.closing = True
        with pytest.raises(ContentError, match="stopping"):
            await asyncio.wait_for(service.rollback("owner", "starter", baseline), timeout=1.0)
        assert service.state.jobs("starter") == []
    finally:
        service.closing = False
        lock.release()


async def test_list_wikis_excludes_wiki_archived_during_describe(service, monkeypatch):
    await service.create("owner", "starter", "Starter")
    original_describe = service.describe

    def archive_during_describe(slug, deadline):
        service.state.archive_transition(slug, "archived")
        return original_describe(slug, deadline)

    monkeypatch.setattr(service, "describe", archive_during_describe)
    assert await service.list_wikis("owner", include_archived=False, include_descriptions=True) == []
    listed = await service.list_wikis("owner", include_archived=True, include_descriptions=False)
    assert [w["slug"] for w in listed] == ["starter"]
