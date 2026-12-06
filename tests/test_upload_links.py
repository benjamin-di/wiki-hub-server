import asyncio
import base64
import shlex
from dataclasses import replace
from urllib.parse import urlsplit

import httpx
import pytest
from fastmcp import Client
from test_http_mcp import FixtureVerifier

from wiki_hub.cli import HTTPService
from wiki_hub.gitstore import ContentError
from wiki_hub.mcp import create_mcp
from wiki_hub.server import create_app
from wiki_hub.service import Service


def client_for(service):
    return httpx.AsyncClient(transport=httpx.ASGITransport(
        app=create_app(service.settings, service, FixtureVerifier())), base_url=service.settings.public_url)


async def link(service, subject="owner", filename="note.txt", submission_id="upload"):
    return await service.upload_link(subject, "starter", filename, submission_id=submission_id)


async def test_upload_and_base64_share_job_original_and_reference(service):
    await service.create("owner", "starter", "Starter")
    data = "Synthetic workshop opens at 09:30.\nUnicode café.\n".encode()
    async with Client(create_mcp(service, subject_provider=lambda: "owner")) as mcp:
        issued = (await mcp.call_tool("wiki_upload_link", {
            "wiki": "starter", "filename": "note.txt", "submission_id": "upload",
        })).data
    async with client_for(service) as client:
        responses = await asyncio.gather(*[client.put(issued["put_url"], content=data) for _ in range(3)])
        assert all(response.status_code == 202 for response in responses)
        assert all(response.headers["cache-control"] == "no-store" for response in responses)
        assert len({response.json()["id"] for response in responses}) == 1
        job_id = responses[0].json()["id"]
        assert (await service.ingest("owner", "starter", "note.txt", base64.b64encode(data).decode(),
                                     submission_id="upload"))["id"] == job_id
        different = await client.put(issued["put_url"], content=b"Other source")
        assert different.status_code == 400 and "different input" in different.json()["error"]
    await asyncio.gather(*tuple(service.tasks))
    assert (await service.job("owner", job_id))["status"] == "completed"
    repo = service.git.sync(service.state.wiki("starter"))
    original = service.git.original(service.state.wiki("starter"), "raw/unfiled/note.txt")
    assert original.read_bytes() == data
    assert data.decode().strip() in (repo / f"reference/{job_id}.txt").read_text()
    assert len((await service.jobs("owner", "starter"))["jobs"]) == 1


@pytest.mark.parametrize("stage", ["before", "stream", "admission"])
async def test_expired_upload_never_creates_job(service, monkeypatch, stage):
    await service.create("owner", "starter", "Starter")
    issued = await link(service)
    token = issued["put_url"].rsplit("/", 1)[1]
    grant = service.open_upload(token)
    clock = [grant.expires - 1]
    monkeypatch.setattr("wiki_hub.service.time.time", lambda: clock[0])
    if stage == "before":
        clock[0] = grant.expires
    async def chunks():
        yield b"first"
        if stage == "stream":
            clock[0] = grant.expires
        yield b"last"
    async with client_for(service) as client:
        if stage == "admission":
            async with service.admission_lock:
                request = asyncio.create_task(client.put(issued["put_url"], content=chunks()))
                await asyncio.sleep(0.05)
                clock[0] = grant.expires
            response = await request
        else:
            response = await client.put(issued["put_url"], content=chunks())
    assert response.status_code == 404
    assert (await service.jobs("owner", "starter"))["jobs"] == []


@pytest.mark.parametrize("during_stream", [False, True])
async def test_revoked_upload_cannot_admit_source(service, during_stream):
    await service.create("owner", "starter", "Starter")
    await service.share("owner", "starter", "stranger", "contribute")
    issued = await link(service, "stranger")
    if not during_stream:
        await service.share("owner", "starter", "stranger", "none")
    async def chunks():
        yield b"first"
        await service.share("owner", "starter", "stranger", "none")
        yield b"last"
    async with client_for(service) as client:
        response = await client.put(issued["put_url"], content=chunks())
    assert response.status_code == 403
    assert (await service.jobs("owner", "starter"))["jobs"] == []


@pytest.mark.parametrize("kind", ["declared", "chunked", "empty", "invalid", "tampered"])
async def test_invalid_or_oversize_upload_creates_no_job(service, kind):
    await service.create("owner", "starter", "Starter")
    service.settings = replace(service.settings, upload_limit=16)
    issued = await link(service)
    url = issued["put_url"]
    async def chunks():
        yield b"a" * 16
        yield b"b"
    if kind == "invalid":
        url = "/upload/invalid"
    if kind == "tampered":
        url = url[:-1] + ("A" if url[-1] != "A" else "B")
    data = chunks() if kind == "chunked" else b"a" * 17 if kind == "declared" else b""
    async with client_for(service) as client:
        response = await client.put(url, content=data)
    assert response.status_code == (413 if kind in ("declared", "chunked") else
                                    404 if kind in ("invalid", "tampered") else 400)
    assert (await service.jobs("owner", "starter"))["jobs"] == []


@pytest.mark.parametrize("fields", [dict(filename="../note.txt"), dict(instructions="x" * 4001),
                                    dict(submission_id="/bad"), dict(filename="")])
async def test_upload_metadata_is_validated_before_issuing(service, fields):
    await service.create("owner", "starter", "Starter")
    with pytest.raises(ContentError):
        await service.upload_link("owner", "starter", **{"filename": "note.txt", **fields})
    with service.state.connect() as db:
        assert db.execute("SELECT count(*) FROM upload_links").fetchone()[0] == 0


async def test_upload_link_survives_restart_and_never_stores_the_bearer(service):
    await service.create("owner", "starter", "Starter")
    issued = await link(service, filename="-odd ' file.txt", submission_id=None)
    token = urlsplit(issued["put_url"]).path.rsplit("/", 1)[1]
    command = shlex.split(issued["example"])
    assert command == ["curl", "--globoff", "--fail-with-body", "-T", "./-odd ' file.txt", issued["put_url"]]
    with service.state.connect() as db:
        assert token not in str(tuple(db.execute("SELECT * FROM upload_links").fetchone()))
    restarted = Service(service.settings, service.forgejo, runner=service.runner)
    async with client_for(restarted) as client:
        response = await client.put(issued["put_url"], content=b"Synthetic source")
    assert response.status_code == 202
    await asyncio.gather(*tuple(restarted.tasks))


async def test_rest_issuance_and_stdio_bridge_preserve_contract(service):
    await service.create("owner", "starter", "Starter")
    auth = {"Authorization": "Bearer owner-token"}
    data = b"Synthetic source"
    async with client_for(service) as client:
        assert (await client.post("/api/wikis/starter/upload-links", json={"filename": "note.txt"})).status_code == 401
        invalid = await client.post("/api/wikis/starter/upload-links", headers=auth,
                                    json={"filename": "note.txt", "folder": "raw/missing/notes"})
        assert invalid.status_code == 400 and "one new level" in invalid.json()["error"]
        issued = await client.post("/api/wikis/starter/upload-links", headers=auth, json={
            "filename": "note.txt", "folder": "raw/notes/", "submission_id": "exact-upload",
        })
        assert issued.status_code == 201 and issued.headers["cache-control"] == "no-store"
    restarted = Service(service.settings, service.forgejo, runner=service.runner)
    async with client_for(restarted) as client:
        result = await client.put(issued.json()["put_url"], content=data)
        assert result.status_code == 202
        assert restarted.state.job(result.json()["id"])["client_id"] == "test-cli"
    await asyncio.gather(*tuple(restarted.tasks))
    outcome = await restarted.job("owner", result.json()["id"])
    assert outcome["filed_path"] == "raw/notes/note.txt"
    assert outcome["placement"] == {"mode": "exact", "folder": "raw/notes"}
    content = base64.b64encode(data).decode()
    replay = await restarted.ingest("owner", "starter", "note.txt", content, submission_id="exact-upload",
                                    folder="raw/notes")
    assert replay["id"] == outcome["id"]
    with pytest.raises(ContentError, match="different input"):
        await restarted.ingest("owner", "starter", "note.txt", content, submission_id="exact-upload")

    class API:
        def request(self, method, path, **kwargs):
            assert (method, path) == ("POST", "/api/wikis/starter/upload-links")
            assert kwargs["json"] == {"filename": "note.txt", "instructions": "file this", "submission_id": "id",
                                      "folder": "raw/notes"}
            return issued.json()
    async with Client(create_mcp(HTTPService(API()), subject_provider=lambda: "owner")) as client:
        result = await client.call_tool("wiki_upload_link", {
            "wiki": "starter", "filename": "note.txt", "instructions": "file this", "submission_id": "id",
            "folder": "raw/notes",
        })
        assert result.data == issued.json()


@pytest.mark.parametrize("shell,filename", [("posix", "note.txt"), ("posix", "minutes[1-2].txt"),
                                           ("posix", "notes{draft}.txt"), ("powershell", "it's [1-2].txt"),
                                           ("powershell", "x\u2019; Set-Content injected.txt x; \u2018.txt"),
                                           ("powershell", "a\u201ab\u201bc.txt")])
async def test_curl_uploads_real_file_and_receives_job(service, tmp_path, shell, filename):
    import json
    import os
    import shutil
    import socket

    import uvicorn

    if not shutil.which("curl"):
        pytest.skip("curl is not installed")
    powershell = shutil.which("pwsh") or shutil.which("powershell")
    if shell == "powershell" and not powershell:
        pytest.skip("PowerShell is not installed")
    await service.create("owner", "starter", "Starter")
    source = tmp_path / filename
    source.write_bytes(b"Synthetic workshop opens at 09:30.\n")
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    service.settings = replace(service.settings, public_url=f"http://127.0.0.1:{listener.getsockname()[1]}")
    server = uvicorn.Server(uvicorn.Config(create_app(service.settings, service, FixtureVerifier()),
                                          lifespan="off", access_log=False, log_level="error"))
    task = asyncio.create_task(server.serve(sockets=[listener]))
    try:
        async with asyncio.timeout(5):
            while not server.started:
                await asyncio.sleep(0.01)
        issued = await link(service, filename=filename)
        if shell == "posix":
            command = shlex.split(issued["example"]) + ["--silent", "--show-error"]
        else:
            alias = "" if os.name == "nt" else "Set-Alias curl.exe '" + shutil.which("curl").replace("'", "''") + "'; "
            command = [powershell, "-NoProfile", "-NonInteractive", "-Command", alias + issued["powershell_example"]]
        process = await asyncio.create_subprocess_exec(
            *command, cwd=tmp_path, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        output, error = await asyncio.wait_for(process.communicate(), 10)
        assert process.returncode == 0, error.decode()
        job = json.loads(output)
        assert job["submission_id"] == "upload"
        await asyncio.gather(*tuple(service.tasks))
        assert (await service.job("owner", job["id"]))["status"] == "completed"
        original = service.git.original(service.state.wiki("starter"), f"raw/unfiled/{filename}")
        assert original.read_bytes() == source.read_bytes()
        assert not (tmp_path / "injected.txt").exists()
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, 5)
        listener.close()


async def test_stalled_body_releases_capacity_at_expiry_for_another_user(service, monkeypatch):
    import time

    await service.create("owner", "starter", "Starter")
    await service.share("owner", "starter", "stranger", "contribute")
    stalled = await link(service, subject="stranger", filename="slow.txt", submission_id="slow")
    clock = [time.time()]
    monkeypatch.setattr("wiki_hub.service.time.time", lambda: clock[0])
    with service.state.connect() as db:
        db.execute("UPDATE upload_links SET expires=? WHERE submission_id='slow'", (clock[0] + 0.3,))
    entered = asyncio.Event()
    async def chunks():
        yield b"first"
        entered.set()
        await asyncio.Event().wait()
    async with client_for(service) as client:
        slow = asyncio.create_task(client.put(stalled["put_url"], content=chunks()))
        await asyncio.wait_for(entered.wait(), 2)
        clock[0] += 0.3
        issued = await link(service)
        response = await asyncio.wait_for(client.put(issued["put_url"], content=b"Synthetic source"), 2)
        assert response.status_code == 202
        assert (await slow).status_code == 404
    await asyncio.gather(*tuple(service.tasks))
    assert not service.upload_slot.locked()
    assert len((await service.jobs("owner", "starter"))["jobs"]) == 1


async def test_purge_removes_only_that_wikis_upload_metadata(service, monkeypatch):
    from wiki_hub.lifecycle import safe_remove

    monkeypatch.setattr(service.forgejo, "delete_repository",
                        lambda _owner, slug, _id: safe_remove(service.forgejo.directory, slug + ".git"), raising=False)
    await service.create("owner", "handbook", "Handbook")
    await service.upload_link("owner", "handbook", "private.txt", "Synthetic private instruction")
    await service.create("owner", "starter", "Starter")
    retained = await link(service)
    async with client_for(service) as client:
        headers = {"Authorization": "Bearer owner-token"}
        assert (await client.post("/api/wikis/handbook/trash", headers=headers)).status_code == 200
        response = await client.request("DELETE", "/api/wikis/handbook", headers=headers, json={"confirm": "handbook"})
        assert response.status_code == 200 and response.json()["status"] == "purged"
    with service.state.connect() as db:
        assert [row[0] for row in db.execute("SELECT wiki FROM upload_links")] == ["starter"]
    assert service.open_upload(retained["put_url"].rsplit("/", 1)[1]).wiki == "starter"
