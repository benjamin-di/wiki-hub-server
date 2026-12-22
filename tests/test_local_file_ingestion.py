"""Source qualification for docs/local-file-ingestion.md; not installed acceptance."""

import asyncio
import base64
import json
import re
from types import SimpleNamespace

import httpx
import pytest
from docx import Document
from fastmcp import Client
from starlette.testclient import TestClient
from test_http_mcp import FixtureVerifier

from wiki_hub import cli
from wiki_hub.mcp import create_mcp
from wiki_hub.server import create_app

SERVER = "https://wiki.example.test"
OWNER = {"Authorization": "Bearer owner-token"}
PHRASE = "Lantern rehearsal moves to the east hall"


class FileStore(cli.CredentialStore):
    def __init__(self, directory=None, **kwargs):
        super().__init__(directory, **kwargs)
        self.keyring = None


class HubClient(TestClient):
    lose_next_submission_reply = False

    def send(self, request, **kwargs):
        response = super().send(request, **kwargs)
        if self.lose_next_submission_reply and request.method == "POST" and request.url.path.endswith("/submissions"):
            self.lose_next_submission_reply = False
            response.close()
            raise httpx.ReadTimeout("Synthetic lost reply after admission", request=request)
        return response


@pytest.fixture
def hub(settings, service, tmp_path, monkeypatch):
    hub = SimpleNamespace(service=service, workers=[], publications=[], config=tmp_path / "agent-config")
    publish = service.git.publish

    async def counted_runner(work, job, raw, reference):
        hub.workers.append(job["id"])
        (work / "wiki/lantern.md").write_text(
            "# Lantern rehearsal\n\nThe rehearsal takes place in the eastern hall.\n\n"
            f"Source: `{raw}`\n\nExtracted reference: [{reference}](../{reference})\n"
        )
        (work / "wiki/index.md").write_text("# Starter\n\n[Lantern rehearsal](lantern.md)\n")

    def counted_publish(*args, **kwargs):
        hub.publications.append(args)
        return publish(*args, **kwargs)

    service.runner = counted_runner
    monkeypatch.setattr(service.git, "publish", counted_publish)
    api_client = cli.APIClient
    with HubClient(create_app(settings, service, FixtureVerifier())) as http:
        hub.http = hub.cli_http = http
        http.post(SERVER + "/api/wikis", headers=OWNER, json={"slug": "starter", "title": "Starter"}).raise_for_status()
        hub.agent = http.post(SERVER + "/api/agents", headers=OWNER, json={"name": "Laptop filer"}).json()
        http.post(SERVER + "/api/wikis/starter/share", headers=OWNER,
                  json={"subject": hub.agent["id"], "role": "contribute"}).raise_for_status()
        store = FileStore(hub.config)
        store.set_server(SERVER)
        store.set_agent(hub.agent["id"])
        store.put(cli.agent_key(SERVER, hub.agent["id"]), {"access_token": hub.agent["credential"]})
        monkeypatch.setenv("WIKI_CONFIG_DIR", str(hub.config))
        monkeypatch.setattr(cli, "CredentialStore", FileStore)
        monkeypatch.setattr(cli, "APIClient", lambda server, saved: api_client(server, saved, hub.cli_http))

        async def drain():
            await asyncio.gather(*tuple(service.tasks))

        hub.settle = lambda: http.portal.call(drain)
        yield hub


@pytest.fixture
def source(tmp_path):
    path = tmp_path / "laptop" / "lantern-notes.docx"
    path.parent.mkdir()
    document = Document()
    document.add_heading("Lantern notes", level=1)
    document.add_paragraph(PHRASE + " on Thursday.")
    document.save(path)
    return path


def wiki(capsys, *arguments):
    code = cli.main(list(arguments))
    captured = capsys.readouterr()
    try:
        value = json.loads(captured.out)
    except ValueError:
        value = captured.out
    return code, value, captured.err


@pytest.mark.parametrize("concurrent_publication", [False, True])
def test_scoped_agent_files_an_outside_original_and_proves_the_accepted_evidence(
        hub, source, tmp_path, capsys, concurrent_publication):
    original = source.read_bytes()
    agent = hub.agent
    git = hub.service.git
    if concurrent_publication:
        runner = hub.service.runner

        async def publish_unrelated_edit(work, job, raw, reference):
            await runner(work, job, raw, reference)
            origin = git.run(work, "remote", "get-url", "origin").decode().strip()
            writer = tmp_path / "person-copy"
            git.run(tmp_path, "clone", "--quiet", origin, str(writer))
            (writer / "wiki/person-note.md").write_text("# Unrelated note\n")
            git.run(writer, "add", "wiki/person-note.md")
            git.run(writer, "-c", "user.name=Synthetic Person", "-c", "user.email=person@example.invalid",
                    "commit", "--quiet", "-m", "Unrelated edit")
            git.run(writer, "push", "origin", "HEAD:main")

        hub.service.runner = publish_unrelated_edit

    code, identity, _ = wiki(capsys, "whoami", "--access")
    assert code == 0 and identity["subject"] == agent["id"] and identity["credential_type"] == "agent_key"
    assert [(w["slug"], w["permissions"]) for w in identity["wikis"]] == [("starter", ["read", "contribute"])]
    saved = (hub.config / "config.json").read_text()
    assert "owner-token" not in saved and "oauth:" not in saved

    code, receipt, err = wiki(capsys, "contribute", "starter", str(source), "--submission-id", "lantern-2026-11")
    assert code == 0 and receipt["submission_id"] == "lantern-2026-11" and "lantern-2026-11" in err
    hub.settle()

    code, job, _ = wiki(capsys, "status", receipt["id"])
    assert code == 0 and job["status"] == "completed"
    revision = job["revision"]
    code, listing, _ = wiki(capsys, "jobs", "starter", "--status", "completed")
    assert [(j["id"], j["revision"]) for j in listing["jobs"]] == [(job["id"], revision)]

    code, found, _ = wiki(capsys, "search", "starter", PHRASE)
    assert code == 0 and all(
        hit.get("missing") or not hit["path"].startswith("wiki/") for hit in found["results"])
    reference = next(hit["path"] for hit in found["results"] if hit["path"].startswith("reference/"))
    code, index, _ = wiki(capsys, "read", "starter", "wiki/index.md", "--revision", revision)
    assert code == 0
    page_path = "wiki/" + re.search(r"\]\(([^)]+)\)", index).group(1)
    code, page, _ = wiki(capsys, "read", "starter", page_path, "--revision", revision)
    assert code == 0 and PHRASE not in page
    raw = re.search(r"`(raw/[^`]+)`", page).group(1)

    downloaded = tmp_path / "check" / "accepted.docx"
    code, _, _ = wiki(capsys, "docs", "get", "starter", raw, "--revision", revision, "--output", str(downloaded))
    assert code == 0 and downloaded.read_bytes() == original == source.read_bytes()
    code, extracted, _ = wiki(capsys, "read", "starter", reference, "--revision", revision)
    assert code == 0 and extracted.startswith(f"Source: {raw}\n") and PHRASE in extracted

    repo = git.repo("starter")
    paths = git.run(repo, "ls-tree", "-r", "--name-only", revision, "--", "raw/", "reference/", "wiki/")
    assert {raw, reference, page_path}.issubset(paths.decode().splitlines())
    if concurrent_publication:
        assert len(git.run(repo, "rev-list", "--parents", "-n", "1", revision).split()) == 3
        assert "wiki/person-note.md" in paths.decode().splitlines()

    as_agent = cli.APIClient(SERVER, FileStore(hub.config))
    with pytest.raises(cli.CLIError, match="HTTP 403"):
        as_agent.request("POST", "/api/wikis/starter/clone", json={"write": True})
    assert as_agent.request("POST", "/api/wikis/starter/clone", json={"write": False})["write"] is False

    hub.http.post(SERVER + f"/api/agents/{agent['id']}/revoke", headers=OWNER).raise_for_status()
    code, out, err = wiki(capsys, "read", "starter", reference, "--revision", revision)
    assert code == 1 and out == "" and "HTTP 401" in err


def test_remote_mcp_ingest_uses_its_own_cli_identity_to_verify_original_bytes(hub, source, tmp_path, capsys):
    original = source.read_bytes()

    async def submit_and_read():
        mcp = create_mcp(hub.service, subject_provider=lambda: hub.agent["id"])
        async with Client(mcp) as client:
            receipt = (await client.call_tool("wiki_ingest", {
                "wiki": "starter", "filename": source.name,
                "content_base64": base64.b64encode(original).decode(), "submission_id": "lantern-mcp",
            })).data
            await asyncio.gather(*tuple(hub.service.tasks))
            job = (await client.call_tool("wiki_ingest_status", {"job_id": receipt["id"]})).data
            assert job["status"] == "completed"
            index = (await client.call_tool("wiki_read", {
                "wiki": "starter", "path": "wiki/index.md", "revision": job["revision"],
            })).data["content"]
            page_path = "wiki/" + re.search(r"\]\(([^)]+)\)", index).group(1)
            page = (await client.call_tool("wiki_read", {
                "wiki": "starter", "path": page_path, "revision": job["revision"],
            })).data["content"]
            raw = re.search(r"`(raw/[^`]+)`", page).group(1)
            refused = await client.call_tool("wiki_read", {
                "wiki": "starter", "path": raw, "revision": job["revision"],
            }, raise_on_error=False)
            assert refused.is_error
            return job, raw

    job, raw = hub.http.portal.call(submit_and_read)
    code, identity, _ = wiki(capsys, "whoami", "--access")
    assert code == 0 and identity["subject"] == hub.agent["id"] and identity["credential_type"] == "agent_key"
    downloaded = tmp_path / "check" / "mcp-original.docx"
    code, _, _ = wiki(capsys, "docs", "get", "starter", raw, "--revision", job["revision"],
                      "--output", str(downloaded))
    assert code == 0 and downloaded.read_bytes() == original == source.read_bytes()


def test_lost_reply_replays_the_same_submission_to_one_job_and_publication(hub, source, capsys):
    hub.http.lose_next_submission_reply = True
    command = ("contribute", "starter", str(source), "--submission-id", "lantern-lost-reply", "--to", "raw/notes/")
    code, _, err = wiki(capsys, *command)
    assert code == 1 and "lantern-lost-reply" in err
    hub.settle()
    code, listing, _ = wiki(capsys, "jobs", "starter")
    [observed] = listing["jobs"]

    code, receipt, _ = wiki(capsys, *command)
    assert code == 0 and receipt["id"] == observed["id"]
    hub.settle()
    code, job, _ = wiki(capsys, "status", receipt["id"])
    assert job["status"] == "completed" and job["revision"]
    assert job["filed_path"] == "raw/notes/" + source.name
    code, _, error = wiki(capsys, *command[:-1], "raw/other")
    assert code == 1 and "different saved input" in error
    assert hub.workers == [job["id"]] and len(hub.publications) == 1
    assert len(hub.service.state.jobs("starter")) == 1


def test_cli_rejects_a_folder_with_two_trailing_slashes(hub, source, capsys):
    code, _, error = wiki(capsys, "contribute", "starter", str(source), "--to", "raw/notes//")
    assert code == 1 and "HTTP 400" in error
    assert not hub.service.state.jobs("starter") and not hub.workers


def test_successful_cli_exit_can_report_a_failed_job_without_retrying_it(hub, source, capsys):
    original = source.read_bytes()
    history = hub.http.get(SERVER + "/api/wikis/starter/history", headers=OWNER).json()

    async def refused_worker(*args):
        hub.workers.append(args[1]["id"])
        raise RuntimeError("Synthetic worker refusal")

    hub.service.runner = refused_worker
    command = ("contribute", "starter", str(source), "--submission-id", "lantern-failed-job")
    code, receipt, _ = wiki(capsys, *command)
    assert code == 0
    hub.settle()
    code, job, _ = wiki(capsys, "status", receipt["id"])
    assert code == 0 and job["status"] == "failed" and job["revision"] is None and job["error"]
    code, replay, _ = wiki(capsys, *command)
    assert code == 0 and replay["id"] == job["id"] and replay["status"] == "failed"
    hub.settle()
    assert hub.workers == [job["id"]] and not hub.publications
    assert hub.http.get(SERVER + "/api/wikis/starter/history", headers=OWNER).json() == history
    assert source.read_bytes() == original


@pytest.mark.parametrize("failure", ["offline", "refused"])
def test_offline_or_refused_submission_is_not_a_save_and_keeps_the_source(hub, source, capsys, failure):
    original = source.read_bytes()
    paths = []
    if failure == "offline":
        def unreachable(request):
            paths.append(request.url.path)
            raise httpx.ConnectError("Synthetic offline laptop", request=request)

        hub.cli_http = httpx.Client(transport=httpx.MockTransport(unreachable))
    else:
        hub.http.post(SERVER + "/api/wikis/starter/share", headers=OWNER,
                      json={"subject": hub.agent["id"], "role": "read"}).raise_for_status()
    command = ("contribute", "starter", str(source), "--submission-id", "lantern-" + failure)
    code, out, err = wiki(capsys, *command)
    assert code == 1 and out == "" and "lantern-" + failure in err
    assert ("Synthetic offline laptop" in err) if failure == "offline" else ("HTTP 403" in err)
    assert source.read_bytes() == original
    assert not hub.service.state.jobs("starter") and not hub.workers
    if failure == "offline":
        assert paths == ["/api/wikis/starter/submissions"]
    records = list((hub.config / "submissions").glob("*.json"))
    assert len(records) == 1 and "content_base64" not in records[0].read_text()

    hub.cli_http = hub.http
    hub.http.post(SERVER + "/api/wikis/starter/share", headers=OWNER,
                  json={"subject": hub.agent["id"], "role": "contribute"}).raise_for_status()
    code, receipt, _ = wiki(capsys, *command)
    hub.settle()
    code, job, _ = wiki(capsys, "status", receipt["id"])
    assert job["status"] == "completed" and hub.workers == [job["id"]]
