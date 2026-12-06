import base64
import hashlib
import json
import os
import stat
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest

from wiki_hub import cli


@pytest.fixture
def store(tmp_path):
    instance = cli.CredentialStore(tmp_path / "settings")
    class MemoryKeyring:
        values = {}

        def get_password(self, service, name):
            return self.values.get((service, name))

        def set_password(self, service, name, value):
            self.values[service, name] = value

        def delete_password(self, service, name):
            self.values.pop((service, name), None)

    instance.keyring = MemoryKeyring()
    return instance


def test_device_login_pending_slow_down_then_search_and_refresh(store, monkeypatch, capsys):
    polls = 0
    waits = []
    refreshes = []

    def handle(request):
        nonlocal polls
        if request.url.path == "/api/config":
            return httpx.Response(
                200,
                json={
                    "issuer": "https://id.example",
                    "client_id": "wiki-cli",
                    "resource": "https://wiki.example/mcp",
                    "scope": "openid offline_access",
                },
            )
        if request.url.path == "/.well-known/openid-configuration":
            return httpx.Response(
                200,
                json={
                    "device_authorization_endpoint": "https://id.example/device",
                    "token_endpoint": "https://id.example/token",
                },
            )
        body = parse_qs(request.content.decode())
        if request.url.path == "/device":
            assert body["resource"] == ["https://wiki.example/mcp"]
            return httpx.Response(
                200,
                json={
                    "device_code": "secret-device",
                    "user_code": "ABCD-EFGH",
                    "verification_uri": "https://id.example/activate",
                    "interval": 1,
                },
            )
        if request.url.path == "/token":
            assert body["client_id"] == ["wiki-cli"]
            assert body["resource"] == ["https://wiki.example/mcp"]
            if body["grant_type"] == ["refresh_token"]:
                refreshes.append(body["refresh_token"])
                return httpx.Response(200, json={"access_token": "secret-new-access", "expires_in": 300})
            polls += 1
            if polls == 1:
                return httpx.Response(400, json={"error": "authorization_pending"})
            if polls == 2:
                return httpx.Response(400, json={"error": "slow_down"})
            return httpx.Response(
                200, json={"access_token": "secret-access", "refresh_token": "secret-refresh", "expires_in": 300}
            )
        assert request.url.path == "/api/wikis/pilot/search"
        assert request.headers["Authorization"] == "Bearer secret-new-access"
        assert request.url.params["q"] == "opening hours"
        return httpx.Response(200, json=[{"path": "wiki/hours.md", "snippet": "opens at nine"}])

    monkeypatch.setattr(cli.time, "sleep", waits.append)
    client = cli.APIClient("https://wiki.example", store, httpx.Client(transport=httpx.MockTransport(handle)))
    client.login(open_browser=False)
    assert waits == [1, 1, 6]
    token = store.get(cli.oauth_key(client.server))
    token["expires_at"] = time.time() - 1
    store.put(cli.oauth_key(client.server), token)
    result = client.request("GET", "/api/wikis/pilot/search", params={"q": "opening hours"})
    assert result[0]["path"] == "wiki/hours.md"
    assert refreshes == [["secret-refresh"]]
    assert store.get(cli.oauth_key(client.server))["refresh_token"] == "secret-refresh"
    output = capsys.readouterr()
    assert "ABCD-EFGH" in output.out
    assert "Signed in." in output.out
    assert "secret-" not in output.out + output.err
    if os.name != "nt":
        assert stat.S_IMODE(store.path.stat().st_mode) == 0o600


@pytest.mark.surface("cli:wiki search")
def test_cli_search_uses_authenticated_api(store, monkeypatch, capsys):
    store.set_server("https://wiki.example")
    store.put(cli.oauth_key(store.server()), {"access_token": "secret-token", "expires_at": time.time() + 1000})

    def handle(request):
        assert request.headers["Authorization"] == "Bearer secret-token"
        assert request.url.params["q"] == "ferry"
        return httpx.Response(200, json=[{"path": "wiki/transport.md", "snippet": "Take the ferry."}])

    client = cli.APIClient(store.server(), store, httpx.Client(transport=httpx.MockTransport(handle)))
    monkeypatch.setattr(cli, "CredentialStore", lambda: store)
    monkeypatch.setattr(cli, "APIClient", lambda *args: client)
    assert cli.main(["search", "pilot", "ferry"]) == 0
    output = capsys.readouterr()
    assert json.loads(output.out)[0]["snippet"] == "Take the ferry."
    assert "secret-token" not in output.out + output.err


@pytest.mark.surface("cli:wiki whoami")
@pytest.mark.parametrize("agent", [False, True])
@pytest.mark.parametrize("access", [False, True])
def test_cli_identity_uses_the_configured_principal_and_optional_access_report(
    store, monkeypatch, capsys, agent, access
):
    server = "https://wiki.example"
    store.set_server(server)
    store.put(cli.oauth_key(server), {"access_token": "secret-human", "expires_at": time.time() + 1000})
    if agent:
        store.set_agent("agent:fixture")
        store.put(cli.agent_key(server, "agent:fixture"), {"access_token": "secret-agent"})

    def handle(request):
        assert request.url.path == ("/api/me/access" if access else "/api/me")
        assert request.headers["Authorization"] == ("Bearer secret-agent" if agent else "Bearer secret-human")
        return httpx.Response(200, json={"subject": "agent:fixture" if agent else "human"})

    client = cli.APIClient(server, store, httpx.Client(transport=httpx.MockTransport(handle)))
    monkeypatch.setattr(cli, "CredentialStore", lambda: store)
    monkeypatch.setattr(cli, "APIClient", lambda *args: client)
    assert cli.main(["whoami", *(["--access"] if access else [])]) == 0
    output = capsys.readouterr()
    assert json.loads(output.out)["subject"] == ("agent:fixture" if agent else "human")
    assert "secret-human" not in output.out + output.err and "secret-agent" not in output.out + output.err


def test_failed_api_response_does_not_print_body_with_secrets(store):
    store.put(cli.oauth_key("https://wiki.example"), {"access_token": "private", "expires_at": time.time() + 1000})
    client = cli.APIClient(
        "https://wiki.example",
        store,
        httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(500, text="internal token private"))),
    )
    with pytest.raises(cli.CLIError, match="HTTP 500") as exc:
        client.request("GET", "/api/wikis")
    assert "private" not in str(exc.value)


@pytest.mark.surface("cli:wiki docs get")
def test_cli_download_preserves_original_bytes_without_disclosing_credentials(store, monkeypatch, capsys, tmp_path):
    store.set_server("https://wiki.example")
    store.put(cli.oauth_key(store.server()), {"access_token": "secret-token", "expires_at": time.time() + 1000})
    original = b"%PDF-1.7\n\x00\xff\x80\r\noriginal document\n"

    def handle(request):
        assert request.headers["Authorization"] == "Bearer secret-token"
        assert request.url.path == "/api/wikis/pilot/document"
        assert request.url.params["path"] == "raw/synthetic source.pdf"
        return httpx.Response(200, content=original)

    client = cli.APIClient(store.server(), store, httpx.Client(transport=httpx.MockTransport(handle)))
    monkeypatch.setattr(cli, "CredentialStore", lambda: store)
    monkeypatch.setattr(cli, "APIClient", lambda *args: client)
    target = tmp_path / "downloads/source.pdf"
    assert cli.main(["docs", "get", "pilot", "raw/synthetic source.pdf", "--output", str(target)]) == 0
    assert target.read_bytes() == original
    with pytest.raises(cli.CLIError, match="already exists"):
        client.download("pilot", "raw/synthetic source.pdf", target)
    assert target.read_bytes() == original
    output = capsys.readouterr()
    assert "secret-token" not in output.out + output.err


def test_download_refreshes_an_expired_server_session(store, tmp_path):
    server = "https://wiki.example"
    store.put(cli.oauth_key(server), {
        "access_token": "stale-access", "refresh_token": "secret-refresh", "expires_at": time.time() + 1000,
        "token_endpoint": "https://id.example/token", "client_id": "wiki-cli", "resource": server + "/mcp",
    })
    attempts = []

    def handle(request):
        if request.url.path == "/token":
            assert parse_qs(request.content.decode())["grant_type"] == ["refresh_token"]
            return httpx.Response(200, json={"access_token": "fresh-access", "expires_in": 300})
        attempts.append(request.headers["Authorization"])
        return httpx.Response(401) if len(attempts) == 1 else httpx.Response(200, content=b"original")

    client = cli.APIClient(server, store, httpx.Client(transport=httpx.MockTransport(handle)))
    target = tmp_path / "original.txt"
    client.download("pilot", "raw/source.txt", target)
    assert target.read_bytes() == b"original"
    assert attempts == ["Bearer stale-access", "Bearer fresh-access"]


def test_interrupted_download_removes_the_incomplete_file(store, tmp_path):
    class InterruptedStream(httpx.SyncByteStream):
        def __iter__(self):
            yield b"incomplete document"
            raise httpx.ReadError("connection interrupted")

    server = "https://wiki.example"
    store.put(cli.oauth_key(server), {"access_token": "access", "expires_at": time.time() + 1000})
    client = cli.APIClient(server, store, httpx.Client(transport=httpx.MockTransport(
        lambda _: httpx.Response(200, stream=InterruptedStream())
    )))
    target = tmp_path / "source.pdf"
    with pytest.raises(httpx.ReadError):
        client.download("pilot", "raw/source.pdf", target)
    assert not target.exists()


@pytest.mark.parametrize("interrupted", [False, True])
def test_download_preserves_a_destination_created_during_transfer(store, tmp_path, interrupted):
    target = tmp_path / "source.txt"
    local = b"Independent local work must survive.\n"

    class CompetingStream(httpx.SyncByteStream):
        closed = False

        def __iter__(self):
            yield b"partial source"
            # An editor atomically saves at the requested output path mid-transfer.
            replacement = tmp_path / "local-save.txt"
            replacement.write_bytes(local)
            os.replace(replacement, target)
            if interrupted:
                raise httpx.ReadError("connection interrupted")
            yield b" remainder"

        def close(self):
            self.closed = True

    server = "https://wiki.example"
    store.put(cli.oauth_key(server), {"access_token": "access", "expires_at": time.time() + 1000})
    stream = CompetingStream()
    client = cli.APIClient(server, store, httpx.Client(transport=httpx.MockTransport(
        lambda _: httpx.Response(200, stream=stream)
    )))
    error = httpx.ReadError if interrupted else cli.CLIError
    with pytest.raises(error):
        client.download("pilot", "raw/source.txt", target)
    assert target.read_bytes() == local
    assert stream.closed
    assert set(tmp_path.iterdir()) == {target, store.directory}


def test_download_publishes_only_the_complete_private_file(store, tmp_path):
    target = tmp_path / "source.txt"

    class InspectedStream(httpx.SyncByteStream):
        def __iter__(self):
            yield b"first part\n"
            assert not target.exists(), "The final output must not expose an incomplete download."
            yield b"second part\n"

    server = "https://wiki.example"
    store.put(cli.oauth_key(server), {"access_token": "access", "expires_at": time.time() + 1000})
    client = cli.APIClient(server, store, httpx.Client(transport=httpx.MockTransport(
        lambda _: httpx.Response(200, stream=InspectedStream())
    )))
    client.download("pilot", "raw/source.txt", target)
    assert target.read_bytes() == b"first part\nsecond part\n"
    assert set(tmp_path.iterdir()) == {target, store.directory}
    if os.name != "nt":
        assert stat.S_IMODE(target.stat().st_mode) == 0o600


@pytest.mark.parametrize("operation", ["fsync", "install"])
def test_download_storage_failure_cleans_staging_and_closes_response(store, tmp_path, monkeypatch, operation):
    class SourceStream(httpx.SyncByteStream):
        closed = False

        def __iter__(self):
            yield b"complete original\n"

        def close(self):
            self.closed = True

    def failed(*args, **kwargs):
        raise OSError("Synthetic download storage failure")

    function = "fsync" if operation == "fsync" else "rename" if cli.WINDOWS else "link"
    monkeypatch.setattr(cli.os, function, failed)
    server = "https://wiki.example"
    store.put(cli.oauth_key(server), {"access_token": "access", "expires_at": time.time() + 1000})
    stream = SourceStream()
    client = cli.APIClient(server, store, httpx.Client(transport=httpx.MockTransport(
        lambda _: httpx.Response(200, stream=stream)
    )))
    target = tmp_path / "source.txt"
    with pytest.raises(OSError, match="download storage failure"):
        client.download("pilot", "raw/source.txt", target)
    assert not target.exists()
    assert stream.closed
    assert set(tmp_path.iterdir()) == {store.directory}


@pytest.mark.parametrize("body,detail", [(b'{"error":"No access to this wiki."}', "No access"),
                                         (b"x" * 10000, "HTTP 403")], ids=["denied", "large-error-page"])
def test_refused_streaming_download_reports_error_and_closes_response(store, tmp_path, body, detail):
    class ErrorStream(httpx.SyncByteStream):
        closed = False

        def __iter__(self):
            yield body

        def close(self):
            self.closed = True

    server = "https://wiki.example.test"
    store.put(cli.oauth_key(server), {"access_token": "synthetic", "expires_at": time.time() + 1000})
    stream = ErrorStream()
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(403, stream=stream))) as http:
        client = cli.APIClient(server, store, http)
        target = tmp_path / "refused.txt"
        with pytest.raises(cli.CLIError, match=detail):
            client.download("starter", "raw/note.txt", target)
    assert stream.closed and not target.exists()


@pytest.mark.surface("cli:wiki drive disconnect", "cli:wiki drive revoke")
@pytest.mark.parametrize("pending", [True, False])
@pytest.mark.parametrize("command", [["drive", "disconnect"], ["drive", "revoke", "drive-test"]])
def test_cli_drive_revocation_exit_requires_server_confirmation(store, monkeypatch, command, pending):
    from wiki_hub import drive_client

    class Client:
        server = "https://wiki.example.test"

        def request(self, method, path):
            assert (method, path) == ("POST", "/api/drive/devices/drive-test/revoke")
            return {"id": "drive-test", "revoked": True, "pending": pending}

    client = Client()
    store.set_server(client.server)
    drive_client._save_record(store, client.server, {"device": "drive-test", "unc": "\\\\files.example.test\\wikis"})
    monkeypatch.setattr(drive_client, "WINDOWS", False)
    monkeypatch.setattr(cli, "CredentialStore", lambda: store)
    monkeypatch.setattr(cli, "APIClient", lambda *_args: client)
    assert cli.main(command) == (1 if pending else 0)


def git(directory, *arguments):
    return subprocess.run(["git", *arguments], cwd=directory, text=True, check=True, capture_output=True).stdout.strip()


@pytest.fixture
def copies(tmp_path, store, monkeypatch):
    remote = tmp_path / "remote.git"
    remote.mkdir()
    git(remote, "init", "--bare", "--initial-branch=main")
    writer = tmp_path / "writer"
    writer.mkdir()
    git(writer, "init", "--initial-branch=main")
    git(writer, "config", "user.name", "Test Writer")
    git(writer, "config", "user.email", "writer@example.invalid")
    (writer / "notes.md").write_text("Opening time: nine\n")
    git(writer, "add", "notes.md")
    git(writer, "commit", "-m", "Initial page")
    git(writer, "remote", "add", "origin", str(remote))
    git(writer, "push", "-u", "origin", "main")
    local = tmp_path / "local"
    git(tmp_path, "clone", str(remote), str(local))
    git(local, "config", "user.name", "Test Reader")
    git(local, "config", "user.email", "reader@example.invalid")
    git(local, "config", "wikihub.server", "https://wiki.example")
    git(local, "config", "wikihub.wiki", "pilot")
    store.put(cli.repo_key(local), {"url": str(remote), "username": "test-user", "token": "secret-repo-token"})

    def policy(self, method, path):
        assert method == "GET" and path == "/api/wikis/pilot/copy-access"
        return {"wiki": "pilot", "role": "write", "local_copies": True}

    monkeypatch.setattr(cli.APIClient, "request", policy)
    return remote, writer, local


@pytest.mark.surface("cli:wiki sync")
def test_sync_commits_local_edits_and_merges_remote_edits(copies, store, capsys):
    remote, writer, local = copies
    (writer / "remote.md").write_text("Remote page\n")
    git(writer, "add", "remote.md")
    git(writer, "commit", "-m", "Remote edit")
    git(writer, "push")
    (local / "local.md").write_text("Local page\n")
    cli.sync(local, store)
    assert (local / "remote.md").read_text() == "Remote page\n"
    assert git(local, "status", "--porcelain") == ""
    assert git(remote, "show", "main:local.md") == "Local page"
    assert git(remote, "show", "main:remote.md") == "Remote page"
    assert "secret-repo-token" not in capsys.readouterr().out


def test_read_only_sync_fetches_without_committing_or_publishing_local_edits(copies, store, capsys):
    remote, writer, local = copies
    credential = store.get(cli.repo_key(local))
    credential["write"] = False
    store.put(cli.repo_key(local), credential)
    (writer / "remote.md").write_text("Updated source-backed page\n")
    git(writer, "add", "remote.md")
    git(writer, "commit", "-m", "Remote update")
    git(writer, "push")
    accepted = git(remote, "rev-parse", "main")
    (local / "private-note.md").write_text("This local note must remain unpublished.\n")
    cli.sync(local, store)
    assert git(local, "rev-parse", "HEAD") == accepted
    assert git(remote, "rev-parse", "main") == accepted
    assert (local / "remote.md").read_text() == "Updated source-backed page\n"
    assert "private-note.md" in git(local, "status", "--porcelain")
    assert "Read-only local copy updated" in capsys.readouterr().out


def test_agent_sync_forces_readonly_even_with_saved_write_token_and_server_write_role(copies, store, monkeypatch):
    remote, writer, local = copies
    store.set_agent("agent:fixture")
    before = store.get(cli.repo_key(local))
    store.put(cli.repo_key(local), {**before, "write": True, "requested_write": True})
    (writer / "remote.md").write_text("Accepted update\n")
    git(writer, "add", "remote.md")
    git(writer, "commit", "-m", "Remote update")
    git(writer, "push")
    (local / "private-note.md").write_text("Preserve without publishing\n")
    calls = []

    def request(self, method, path, **kwargs):
        assert self.agent_id == "agent:fixture"
        calls.append((method, path))
        if method == "GET":
            return {"role": "admin", "local_copies": True}
        assert kwargs["json"] == {"write": False}
        return {**before, "write": False}

    monkeypatch.setattr(cli.APIClient, "request", request)
    monkeypatch.setattr(cli, "CredentialStore", lambda: store)
    assert cli.main(["sync", str(local)]) == 0
    assert len(calls) == 2
    assert (local / "remote.md").read_text() == "Accepted update\n"
    assert git(local, "rev-parse", "HEAD") == git(remote, "rev-parse", "main")
    assert git(local, "status", "--porcelain") == "?? private-note.md"
    saved = store.get(cli.repo_key(local))
    assert saved["write"] is False and saved["requested_write"] is False


def test_revoked_agent_sync_stops_before_fetch_and_preserves_local_files(copies, store, monkeypatch):
    remote, writer, local = copies
    store.set_agent("agent:fixture")
    previous = git(local, "rev-parse", "HEAD")
    (writer / "remote.md").write_text("Update after revocation\n")
    git(writer, "add", "remote.md")
    git(writer, "commit", "-m", "Remote update")
    git(writer, "push")
    (local / "private-note.md").write_text("Retained local work\n")

    def denied(*args, **kwargs):
        raise cli.CLIError("This agent is revoked")

    monkeypatch.setattr(cli.APIClient, "request", denied)
    with pytest.raises(cli.CLIError, match="revoked"):
        cli.sync(local, store)
    assert git(local, "rev-parse", "HEAD") == previous
    assert not (local / "remote.md").exists()
    assert (local / "private-note.md").read_text() == "Retained local work\n"


def test_sync_stops_on_conflict_without_pushing(copies, store):
    remote, writer, local = copies
    (writer / "notes.md").write_text("Opening time: ten\n")
    git(writer, "add", "notes.md")
    git(writer, "commit", "-m", "Remote change")
    git(writer, "push")
    original_remote = git(remote, "rev-parse", "main")
    (local / "notes.md").write_text("Opening time: eleven\n")
    with pytest.raises(cli.CLIError, match="Git stopped"):
        cli.sync(local, store)
    assert git(remote, "rev-parse", "main") == original_remote
    assert "<<<<<<<" in (local / "notes.md").read_text()
    with pytest.raises(cli.CLIError, match="existing merge conflicts"):
        cli.sync(local, store)


def test_sync_keeps_excluded_application_work_local(copies, store):
    remote, _, local = copies
    (local / ".autocommit-pathspec").write_text(".\n:(exclude,glob)*.py\n")
    (local / "held.py").write_text("print('unreleased application')\n")
    (local / "page.md").write_text("Accepted local knowledge\n")
    cli.sync(local, store)
    assert git(remote, "show", "main:page.md") == "Accepted local knowledge"
    assert "held.py" not in git(remote, "ls-tree", "--name-only", "main").splitlines()
    assert "held.py" in git(local, "status", "--porcelain")
    git(local, "add", "held.py")
    before = git(remote, "rev-parse", "main")
    with pytest.raises(cli.CLIError, match="staged changes are excluded"):
        cli.sync(local, store)
    assert git(remote, "rev-parse", "main") == before
    assert git(local, "diff", "--cached", "--name-only") == "held.py"


API_REQUEST = cli.APIClient.request


@pytest.fixture
def sync_intake(copies, store, monkeypatch):
    remote, _, local = copies
    posts, jobs = [], {}
    flags = {"lose_reply": False, "role": "write"}
    server = "https://wiki.example"
    token = "synthetic-person-token"
    store.set_server(server)
    store.put(cli.oauth_key(server), {"access_token": token, "expires_at": 4102444800})

    def request(request):
        path = request.url.path
        if path == "/api/config":
            return httpx.Response(200, json={"upload_limit": 128})
        assert request.headers["Authorization"] == f"Bearer {token}"
        if path == "/api/me/access":
            return httpx.Response(200, json={"subject": "fixture-person", "credential_type": "oauth"})
        if path.endswith("/copy-access"):
            return httpx.Response(200, json={"role": flags["role"], "local_copies": True})
        if path.endswith("/clone"):
            return httpx.Response(200, json={**store.get(cli.repo_key(local)), "write": False})
        if request.method == "GET":
            return httpx.Response(200, json={"job": jobs.get(path.rsplit("/", 1)[-1])})
        assert path == "/api/wikis/pilot/submissions"
        data = json.loads(request.content)
        posts.append(data)
        identifier = data["submission_id"]
        job = jobs.setdefault(identifier, {"id": f"{len(jobs) + 1:032x}", "status": "queued"})
        if flags["lose_reply"]:
            raise httpx.ReadError("Lost synthetic reply")
        return httpx.Response(202, json=job)

    http = httpx.Client(transport=httpx.MockTransport(request))
    api_client = cli.APIClient
    monkeypatch.setattr(cli.APIClient, "request", API_REQUEST)
    monkeypatch.setattr(cli, "APIClient", lambda server, store: api_client(server, store, http))
    monkeypatch.setattr(cli, "CredentialStore", lambda: store)
    yield posts, jobs, flags
    http.close()


def publish_fixture(writer, files):
    for path, data in files.items():
        target = writer / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    git(writer, "add", "--all")
    git(writer, "commit", "-m", "Publish synthetic fixture")
    git(writer, "push")
    return git(writer, "rev-parse", "HEAD")


@pytest.mark.parametrize("staged", [False, True])
def test_sync_submits_new_raw_bytes_without_a_git_commit(copies, sync_intake, capsys, monkeypatch, staged):
    remote, _, local = copies
    posts, jobs, _ = sync_intake
    baseline = git(remote, "rev-parse", "main")
    path = "raw/new data.txt"
    (local / "raw").mkdir()
    (local / path).write_bytes(b"Source to file\n")
    if staged:
        monkeypatch.setattr(cli, "WINDOWS", True)
        git(local, "add", path)
    assert cli.main(["sync", str(local), "--quiet", "0", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert len(posts) == len(jobs) == 1
    assert posts[0]["placement"] == {"mode": "auto"}
    assert base64.b64decode(posts[0]["content_base64"]) == b"Source to file\n"
    identifier = posts[0]["submission_id"]
    assert report["submissions"] == [{"wiki": "pilot", "path": path, "submission_id": identifier,
                                       "job": jobs[identifier]["id"], "state": "queued"}]
    assert git(remote, "rev-parse", "main") == git(local, "rev-parse", "HEAD") == baseline
    assert git(local, "diff", "--cached", "--name-only") == ""
    assert (local / path).read_bytes() == b"Source to file\n"


def test_completed_sync_removes_empty_bundle_folders(copies, sync_intake):
    _, writer, local = copies
    _, jobs, _ = sync_intake
    original = b"Source fixture\n"
    drop = local / "raw/drop/nested"
    drop.mkdir(parents=True)
    (drop / "notes.txt").write_bytes(original)
    assert cli.main(["sync", str(local), "--quiet", "0"]) == 0
    job = next(iter(jobs.values()))
    filed = "raw/filed/drop/notes.txt"
    manifest = {"schema": "wiki-reference-sources/v1", "job": job["id"], "sources": [
        {"path": filed, "sha256": hashlib.sha256(original).hexdigest(), "reference": f"reference/{job['id']}.txt"},
    ]}
    revision = publish_fixture(writer, {filed: original, f"reference/{job['id']}.json": json.dumps(manifest).encode()})
    job.update(status="completed", revision=revision, filed_path="raw/filed/drop")
    assert cli.main(["sync", str(local), "--quiet", "0"]) == 0
    assert (local / filed).read_bytes() == original
    assert not drop.parent.exists()


def test_contribute_sync_unstages_a_drop_and_clears_it_after_acceptance(copies, sync_intake, capsys):
    _, writer, local = copies
    posts, jobs, flags = sync_intake
    flags["role"] = "contribute"
    source = local / "raw/source.txt"
    source.parent.mkdir()
    original = b"Staged source"
    source.write_bytes(original)
    git(local, "add", "raw/source.txt")
    args = ["sync", str(local), "--quiet", "0", "--json"]
    assert cli.main(args) == 0
    assert json.loads(capsys.readouterr().out)["submissions"][0]["state"] == "queued"

    job = next(iter(jobs.values()))
    filed = "raw/filed/source.txt"
    manifest = {"schema": "wiki-reference-sources/v1", "job": job["id"], "sources": [
        {"path": filed, "sha256": hashlib.sha256(original).hexdigest(), "reference": f"reference/{job['id']}.txt"},
    ]}
    revision = publish_fixture(writer, {filed: original, f"reference/{job['id']}.json": json.dumps(manifest).encode()})
    job.update(status="completed", revision=revision)
    assert cli.main(args) == 0
    assert json.loads(capsys.readouterr().out)["submissions"][0]["state"] == "completed"
    assert cli.main(args) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["submissions"] == report["warnings"] == []
    assert git(local, "status", "--porcelain") == ""
    assert not source.exists()
    assert (local / filed).read_bytes() == original
    assert len(posts) == 1


def test_contribute_sync_keeps_differing_staged_and_working_bytes(copies, sync_intake, capsys):
    _, _, local = copies
    posts, _, flags = sync_intake
    flags["role"] = "contribute"
    source = local / "raw/source.txt"
    source.parent.mkdir()
    source.write_bytes(b"Staged source")
    git(local, "add", "raw/source.txt")
    source.write_bytes(b"Working source")
    assert cli.main(["sync", str(local), "--quiet", "0", "--json"]) == 1
    assert "Staged raw/ additions differ" in json.loads(capsys.readouterr().out)["error"]
    assert git(local, "show", ":raw/source.txt") == "Staged source"
    assert source.read_bytes() == b"Working source"
    assert not posts


def test_sync_recovers_a_lost_reply_and_keeps_original_placement(copies, sync_intake, capsys):
    _, writer, local = copies
    posts, jobs, flags = sync_intake
    flags["lose_reply"] = True
    (local / "raw/new").mkdir(parents=True)
    (local / "raw/new/notes.txt").write_bytes(b"Lost reply fixture\n")
    assert cli.main(["sync", str(local), "--quiet", "0", "--json"]) == 1
    first = json.loads(capsys.readouterr().out)["submissions"][0]
    assert first["job"] is None
    ledger = json.loads((local / ".git/wiki-submissions.json").read_text(encoding="utf-8"))
    assert first["submission_id"] in ledger
    publish_fixture(writer, {"raw/new/another.txt": b"Newly accepted folder\n"})
    flags["lose_reply"] = False
    assert cli.main(["sync", str(local), "--quiet", "0", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)["submissions"]
    assert report == [{**first, "job": jobs[first["submission_id"]]["id"], "state": "queued"}]
    assert len(posts) == 1


def test_sync_groups_new_folders_and_uses_accepted_folders_exactly(copies, sync_intake, capsys):
    remote, writer, local = copies
    posts, _, _ = sync_intake
    baseline = publish_fixture(writer, {"raw/known/accepted.txt": b"Old source\n", ".gitignore": b"*.scratch\n"})
    assert cli.main(["sync", str(local), "--quiet", "0"]) == 0
    capsys.readouterr()
    for path, data in {"known/new.txt": b"Exact", "known/visit/scan.txt": b"Visit",
                       "20261119/scan.txt": b"Date folder", "drop/a.txt": b"First", "drop/nested/b.txt": b"Second",
                       "drop/Thumbs.db": b"noise", "drop/nested/skip.scratch": b"noise",
                       "~$temporary.txt": b"noise", "drop/.hidden/file.txt": b"noise"}.items():
        target = local / "raw" / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    git(local, "add", "-f", "raw/drop/nested/skip.scratch")
    assert cli.main(["sync", "--all", "--root", str(local.parent), "--quiet", "0", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)["copies"][0]["submissions"]
    assert [row["path"] for row in report] == ["raw/20261119", "raw/drop", "raw/known/new.txt", "raw/known/visit"]
    dated, bundle, single, visit = posts
    assert dated["bundle_name"] == "20261119"
    assert dated["placement"] == {"mode": "auto"}
    assert visit["bundle_name"] == "visit"
    assert visit["placement"] == {"mode": "exact", "folder": "raw/known"}
    assert bundle["placement"] == {"mode": "auto"}
    assert bundle["bundle_name"] == "drop"
    assert bundle["filename"] == "a.txt"
    assert bundle["attachments"] == [{"filename": "b.txt", "content_base64": "U2Vjb25k"}]
    assert single["placement"] == {"mode": "exact", "folder": "raw/known"}
    assert git(remote, "rev-parse", "main") == baseline


@pytest.mark.parametrize("case", ["contribute", "read", "too many", "too large"])
def test_sync_applies_human_permission_and_bundle_limits(copies, sync_intake, capsys, case):
    remote, _, local = copies
    posts, _, flags = sync_intake
    baseline = git(remote, "rev-parse", "main")
    if case in {"read", "contribute"}:
        flags["role"] = case
    (local / "raw/drop").mkdir(parents=True)
    for number in range(21 if case == "too many" else 2):
        (local / f"raw/drop/file-{number}.txt").write_bytes(b"a" * (65 if case == "too large" else 1))
    (local / "notes.md").write_bytes(b"Keep this edit local\n")
    assert cli.main(["sync", str(local), "--quiet", "0", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert len(posts) == int(case == "contribute")
    assert report["status"] == ("synced" if case.startswith("too") else "read-only")
    if case != "contribute":
        assert len(report["skipped"]) == (21 if case == "too many" else 2)
        assert all(row["reason"] for row in report["skipped"])
    assert git(local, "rev-parse", "HEAD") == git(remote, "rev-parse", "main")
    if not case.startswith("too"):
        assert git(remote, "rev-parse", "main") == baseline
    assert "raw/drop/" not in git(remote, "ls-tree", "-r", "--name-only", "main")


@pytest.mark.parametrize("case", ["modified", "deleted", "renamed", "committed", "reference", "new reference"])
def test_sync_refuses_protected_changes_before_any_commit(copies, store, case):
    remote, writer, local = copies
    baseline = publish_fixture(writer, {"raw/source.txt": b"Original\n", "reference/read.txt": b"Reference\n"})
    cli.sync(local, store, quiet=True)
    path = "raw/source.txt"
    if case == "renamed":
        git(local, "mv", path, "raw/renamed.txt")
    elif case == "deleted":
        (local / path).unlink()
    else:
        if case == "reference":
            path = "reference/read.txt"
        if case == "new reference":
            path = "reference/new.txt"
        (local / path).write_bytes(b"Not accepted\n")
        if case in {"committed", "new reference"}:
            git(local, "add", path)
        if case == "committed":
            git(local, "commit", "-m", "Unpublished protected edit")
    (local / "page.md").write_bytes(b"Unrelated edit\n")
    git(local, "add", "page.md")
    before = git(local, "rev-parse", "HEAD")
    with pytest.raises(cli.CLIError, match=f"{path}.*wiki refile"):
        cli.sync(local, store)
    assert git(local, "rev-parse", "HEAD") == before
    assert git(remote, "rev-parse", "main") == baseline
    assert "page.md" in git(local, "diff", "--cached", "--name-only")


@pytest.mark.parametrize("changed", [False, True])
@pytest.mark.parametrize("same_path", [False, True])
def test_sync_cleans_only_verified_accepted_bytes(copies, sync_intake, capsys, changed, same_path):
    remote, writer, local = copies
    original = b"Original binary evidence\x00\xff\x80\n"
    publish_fixture(writer, {".gitattributes": b"raw/** filter=lfs diff=lfs merge=lfs -text\n"})
    original_path = "raw/source.bin"
    filed = original_path if same_path else "raw/filed/source.bin"
    (local / "raw").mkdir()
    (local / original_path).write_bytes(original)
    assert cli.main(["sync", str(local), "--quiet", "0"]) == 0
    posts, jobs, _ = sync_intake
    job = next(iter(jobs.values()))
    assert job["id"] in capsys.readouterr().out
    if changed:
        (local / original_path).write_bytes(b"Preserve edited drop\n")
    oid = hashlib.sha256(original).hexdigest()
    manifest = {"schema": "wiki-reference-sources/v1", "job": job["id"], "sources": [
        {"path": filed, "sha256": oid, "reference": f"reference/{job['id']}.txt"},
    ]}
    revision = publish_fixture(writer, {filed: original, f"reference/{job['id']}.json": json.dumps(manifest).encode()})
    job.update(status="completed", revision=revision, filed_path=filed)
    assert cli.main(["sync", str(local), "--quiet", "0"]) == int(changed and same_path)
    output = capsys.readouterr()
    if changed:
        assert (local / original_path).read_bytes() == b"Preserve edited drop\n"
        assert "differs from the accepted original" in output.err
        if not same_path:
            assert cli.main(["sync", str(local), "--quiet", "0", "--json"]) == 0
            report = json.loads(capsys.readouterr().out)
            assert report["submissions"][0]["state"] == "completed"
            assert len(report["warnings"]) == 1
            warning = report["warnings"][0]
            assert warning["path"] == original_path
            assert "differs from the accepted original" in warning["reason"]
    elif not same_path:
        assert not (local / original_path).exists()
    if not (changed and same_path):
        assert (local / filed).is_file()
        assert git(local, "rev-parse", "HEAD") == revision
        assert f"oid sha256:{oid}" in git(local, "show", f"HEAD:{filed}")
    assert (remote / "lfs/objects" / oid[:2] / oid[2:4] / oid).read_bytes() == original
    assert len(posts) == 1


@pytest.mark.surface("cli:wiki status")
@pytest.mark.parametrize("state,expected", [("completed", 0), ("succeeded", 0), ("failed", 1),
                                           ("cancelled", 1), ("interrupted", 1), ("uncertain", 3), ("running", 2)])
def test_status_wait_returns_last_job_and_exit_code(store, monkeypatch, capsys, state, expected):
    store.set_server("https://wiki.example")
    now = [0.0]
    monkeypatch.setattr(cli, "CredentialStore", lambda: store)
    monkeypatch.setattr(cli.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(cli.time, "sleep", lambda delay: now.__setitem__(0, now[0] + delay))
    replies = iter(["queued", state, state])

    def request(self, method, path, **kwargs):
        assert (method, path) == ("GET", "/api/jobs/synthetic-job")
        return {"id": "synthetic-job", "status": next(replies)}

    monkeypatch.setattr(cli.APIClient, "request", request)
    assert cli.main(["status", "synthetic-job", "--wait", "--timeout", "2", "--json"]) == expected
    output = capsys.readouterr()
    assert json.loads(output.out) == {"id": "synthetic-job", "status": state}
    assert ("Timed out" in output.err) == (expected == 2)


def test_sync_uses_current_role_without_upgrading_a_read_only_copy(copies, store, monkeypatch):
    remote, _, local = copies
    def request(self, method, path, **kwargs):
        if method == "GET":
            return {"role": "read", "local_copies": True}
        assert path.endswith("/clone") and kwargs["json"] == {"write": False}
        return {"url": str(remote), "username": "test-user", "token": "fresh-read-token", "write": False}

    monkeypatch.setattr(cli.APIClient, "request", request)
    before = git(remote, "rev-parse", "main")
    (local / "local.md").write_text("Local edits remain local after a downgrade\n")
    assert cli.sync(local, store) == "read-only"
    assert git(local, "rev-parse", "HEAD") == before
    assert "local.md" in git(local, "status", "--porcelain")
    assert git(remote, "rev-parse", "main") == before


def test_sync_archive_and_reopen_refresh_credentials_without_losing_local_edits(copies, store, monkeypatch):
    remote, _, local = copies
    role, renewed = "read", []

    def request(self, method, path, **kwargs):
        if method == "GET":
            return {"role": role, "local_copies": True}
        write = kwargs["json"]["write"]
        renewed.append(write)
        return {"url": str(remote), "username": "test-user", "token": "fresh-token", "write": write}

    monkeypatch.setattr(cli.APIClient, "request", request)
    before = git(remote, "rev-parse", "main")
    (local / "local.md").write_text("Offline work must survive archival\n")
    assert cli.sync(local, store) == "read-only"
    assert git(remote, "rev-parse", "main") == before
    assert store.get(cli.repo_key(local))["requested_write"] is True
    role = "admin"
    assert cli.sync(local, store) == "synced"
    assert git(remote, "show", "main:local.md") == "Offline work must survive archival"
    assert renewed == [False, True]
    # An explicit read-only clone stays read-only, including after renewal.
    credential = store.get(cli.repo_key(local))
    credential.update(write=False, requested_write=False)
    store.put(cli.repo_key(local), credential)
    (local / "other.md").write_text("Keep this local\n")
    assert cli.sync(local, store, refresh_credential=True) == "read-only"
    assert renewed == [False, True, False]
    assert "other.md" in git(local, "status", "--porcelain")


def test_sync_refuses_changed_credential_remote_before_committing(copies, store, monkeypatch):
    remote, _, local = copies
    def request(self, method, path, **kwargs):
        if method == "GET":
            return {"role": "write", "local_copies": True}
        return {"url": "https://other.example.test/other.git", "write": True}

    monkeypatch.setattr(cli.APIClient, "request", request)
    (local / "local.md").write_text("Preserve without committing\n")
    before = git(remote, "rev-parse", "main")
    with pytest.raises(cli.CLIError, match="different Git-copy details"):
        cli.sync(local, store, refresh_credential=True)
    assert git(local, "rev-parse", "HEAD") == before
    assert "local.md" in git(local, "status", "--porcelain")


@pytest.mark.parametrize("response", [{"role": "write", "local_copies": False}, {"local_copies": True}])
def test_denied_or_invalid_copy_policy_does_not_commit_local_work(copies, store, monkeypatch, response):
    remote, _, local = copies
    monkeypatch.setattr(cli.APIClient, "request", lambda *a: response)
    (local / "local.md").write_text("Do not publish without fresh permission\n")
    before = git(local, "rev-parse", "HEAD")
    with pytest.raises(cli.CLIError, match="Local work was preserved"):
        cli.sync(local, store)
    assert git(local, "rev-parse", "HEAD") == git(remote, "rev-parse", "main") == before
    assert git(local, "diff", "--cached", "--name-only") == ""


def test_sync_does_not_publish_to_a_changed_push_remote(copies, store):
    remote, _, local = copies
    before = git(remote, "rev-parse", "main")
    git(local, "config", "remote.origin.pushurl", str(remote.parent / "different.git"))
    (local / "local.md").write_text("Preserve work\n")
    with pytest.raises(cli.CLIError, match="remote differs"):
        cli.sync(local, store)
    assert git(local, "rev-parse", "HEAD") == before
    assert git(local, "diff", "--cached", "--name-only") == ""


def test_sync_stops_during_a_rebase_or_on_a_different_branch(copies, store):
    _, _, local = copies
    state = local / ".git/rebase-merge"
    state.mkdir()
    try:
        with pytest.raises(cli.CLIError, match="existing Git operation"):
            cli.sync(local, store)
    finally:
        state.rmdir()
    git(local, "switch", "-c", "unrelated-work")
    with pytest.raises(cli.CLIError, match="on main tracking"):
        cli.sync(local, store)


def test_manual_sync_uses_the_same_lock_as_a_scheduled_run(copies, store):
    from wiki_hub.copy_lock import copy_lock

    _, _, local = copies
    with copy_lock(local / ".git/wiki-hub-sync.lock"):
        with pytest.raises(cli.CLIError, match="Another wiki sync"):
            cli.sync(local, store)
    assert cli.sync(local, store) == "synced"


def test_batch_sync_reports_each_failure_and_still_updates_other_copies(copies, store, monkeypatch, capsys):
    remote, _, local = copies
    broken = local.parent / "a-incomplete-copy"
    git(local.parent, "clone", str(remote), str(broken))
    git(broken, "config", "wikihub.server", "https://wiki.example")
    (local / "local.md").write_text("Batch sync must reach this copy\n")
    monkeypatch.setattr(cli, "CredentialStore", lambda: store)
    assert cli.main(["sync", "--all", "--root", str(local.parent), "--json"]) == 1
    output = capsys.readouterr()
    report = json.loads(output.out)
    assert report["ok"] is False
    assert [(Path(row["directory"]).name, row["status"]) for row in report["copies"]] == [
        (broken.name, "failed"), (local.name, "synced")]
    assert git(remote, "show", "main:local.md") == "Batch sync must reach this copy"
    assert "secret-repo-token" not in output.out + output.err


@pytest.mark.parametrize("failure", [cli.CLIError("Synthetic Git probe timed out"),
                                   OSError("Synthetic Git probe could not start")], ids=["timeout", "filesystem"])
def test_batch_sync_isolates_marker_probe_errors(copies, store, monkeypatch, capsys, failure):
    remote, _, local = copies
    broken = local.parent / "a-broken-copy"
    git(local.parent, "clone", str(remote), str(broken))
    (local / "local.md").write_text("This independent copy must still sync.\n")
    git_run = cli.git_run

    def probe(arguments, directory, *args, **kwargs):
        if directory == broken and "--get-regexp" in arguments:
            raise failure
        return git_run(arguments, directory, *args, **kwargs)

    monkeypatch.setattr(cli, "git_run", probe)
    monkeypatch.setattr(cli, "CredentialStore", lambda: store)
    assert cli.main(["sync", "--all", "--root", str(local.parent), "--json"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] is False
    assert [(Path(row["directory"]).name, row["status"]) for row in report["copies"]] == [
        (broken.name, "failed"), (local.name, "synced")]
    assert report["copies"][0]["error"] == str(failure)
    assert git(remote, "show", "main:local.md") == "This independent copy must still sync."


def test_batch_sync_ignores_unmanaged_repos_and_does_not_need_a_default_server(copies, store, monkeypatch, capsys):
    remote, _, local = copies
    unmanaged = local.parent / "ordinary-repository"
    git(local.parent, "clone", str(remote), str(unmanaged))
    (unmanaged / "do-not-commit.md").write_text("Managed elsewhere\n")
    monkeypatch.setattr(cli, "CredentialStore", lambda: store)
    assert cli.main(["sync", "--all", "--root", str(local.parent), "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] and len(report["copies"]) == 1
    assert git(unmanaged, "diff", "--cached", "--name-only") == ""
    assert "do-not-commit.md" in git(unmanaged, "status", "--porcelain")


@pytest.mark.parametrize("agent", [False, True])
@pytest.mark.parametrize("role,read_only", [("read", True), ("contribute", True), ("write", False), ("admin", False)])
def test_discovery_clones_once_with_current_role_and_reuses_a_renamed_copy(copies, store, tmp_path, monkeypatch, capsys,
                                                                         role, read_only, agent):
    remote, _, _ = copies
    if agent:
        store.set_agent("agent:fixture")
        read_only = True
    root = tmp_path / "discovered"
    root.mkdir()
    requests = []
    url = "https://git.example.test/operator/pilot.git"

    def request(self, method, path, **kwargs):
        requests.append((method, path))
        if path == "/api/wikis":
            return [{"slug": "pilot"}]
        if path.endswith("/copy-access"):
            return {"wiki": "pilot", "role": role, "local_copies": True}
        assert path.endswith("/clone") and kwargs["json"] == {"write": not read_only}
        return {"url": url, "wiki": "pilot", "username": "reader", "token": "secret-discovery", "write": not read_only}

    run = cli.git_run

    def local_clone(arguments, directory, credentials=None, **kwargs):
        if arguments[0] == "clone":
            assert credentials["write"] is not read_only
            result = run(["clone", str(remote), arguments[2]], directory)
            run(["config", "remote.origin.url", url], Path(arguments[2]))
            return result
        return run(arguments, directory, credentials, **kwargs)

    monkeypatch.setattr(cli.APIClient, "request", request)
    monkeypatch.setattr(cli, "git_run", local_clone)
    client = cli.APIClient("https://wiki.example", store)
    result = cli.discover_copies(root, client)
    assert [r["status"] for r in result] == ["cloned"]
    assert (root / "pilot/notes.md").read_text() == "Opening time: nine\n"
    assert store.get(cli.repo_key(root / "pilot"))["write"] is not read_only
    assert cli.copy_metadata(root / "pilot") == (client.server, "pilot")
    # Metadata, rather than a parallel registry or folder name, is authoritative.
    (root / "pilot").rename(root / "renamed-local-copy")
    before = len(requests)
    assert cli.discover_copies(root, client) == []
    assert requests[before:] == [("GET", "/api/wikis")]
    assert not (root / "pilot").exists()
    assert capsys.readouterr().out == ""


def test_discovery_preserves_existing_folders_and_continues_after_a_denial(tmp_path, store, monkeypatch):
    root = tmp_path / "copies"
    (root / "occupied").mkdir(parents=True)
    note = root / "occupied/personal-note.txt"
    note.write_text("Keep my local work\n")
    created = []

    def request(self, method, path):
        assert method == "GET"
        if path == "/api/wikis":
            return [{"slug": name} for name in ("occupied", "denied", "disabled", "valid")]
        if path.endswith("denied/copy-access"):
            raise cli.CLIError("HTTP 403")
        return {"role": "read", "local_copies": "/disabled/" not in path}

    monkeypatch.setattr(cli.APIClient, "request", request)
    monkeypatch.setattr(cli, "clone", lambda _client, slug, directory, **kwargs: created.append((slug, kwargs)))
    result = cli.discover_copies(root, cli.APIClient("https://wiki.example", store))
    assert [r["status"] for r in result] == ["failed", "failed", "skipped", "cloned"]
    assert created == [("valid", {"read_only": True, "requested_write": True, "quiet": True})]
    assert note.read_text() == "Keep my local work\n"
    assert list((root / "occupied").iterdir()) == [note]


def test_discovery_does_not_follow_an_existing_destination_symlink(tmp_path, store, monkeypatch):
    if os.name == "nt":
        pytest.skip("Unprivileged Windows symlinks require Developer Mode")
    target = tmp_path / "keep"
    target.mkdir()
    root = tmp_path / "copies"
    root.mkdir()
    (root / "pilot").symlink_to(target, target_is_directory=True)
    monkeypatch.setattr(cli.APIClient, "request", lambda *_args: [{"slug": "pilot"}])
    result = cli.discover_copies(root, cli.APIClient("https://wiki.example", store))
    assert result[0]["status"] == "failed" and "already exists" in result[0]["error"]
    assert list(target.iterdir()) == []


@pytest.mark.parametrize("catalog", [[{"slug": "../escape"}], [{"slug": "pilot"}, {"slug": "BAD"}], [None], {}])
def test_invalid_discovery_catalog_creates_nothing(tmp_path, store, monkeypatch, catalog):
    monkeypatch.setattr(cli.APIClient, "request", lambda *_args: catalog)
    with pytest.raises(cli.CLIError, match="invalid wiki name"):
        cli.discover_copies(tmp_path, cli.APIClient("https://wiki.example", store))
    assert not (tmp_path / "pilot").exists()


def test_discovery_root_lock_prevents_overlapping_clone_attempts(tmp_path, store, monkeypatch):
    from wiki_hub.copy_lock import file_lock

    monkeypatch.setattr(cli.APIClient, "request", lambda *_args: pytest.fail("Must lock before requesting a catalog"))
    with file_lock(tmp_path / ".wiki-hub-discovery.lock"):
        with pytest.raises(cli.CLIError, match="Another discovery"):
            cli.discover_copies(tmp_path, cli.APIClient("https://wiki.example", store))


def test_failed_discovery_still_syncs_existing_copies_and_returns_valid_json(copies, store, monkeypatch, capsys):
    remote, _, local = copies
    original_request = cli.APIClient.request

    def request(self, method, path):
        if path == "/api/wikis":
            raise cli.CLIError("HTTP 503")
        return original_request(self, method, path)

    monkeypatch.setattr(cli.APIClient, "request", request)
    monkeypatch.setattr(cli, "CredentialStore", lambda: store)
    store.set_server("https://wiki.example")
    (local / "local.md").write_text("Offline work survives discovery failure\n")
    assert cli.main(["sync", "--all", "--discover", "--root", str(local.parent), "--json"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert not report["ok"]
    assert [r["status"] for r in report["copies"]] == ["synced", "failed"]
    assert git(remote, "show", "main:local.md") == "Offline work survives discovery failure"


def test_discovery_requires_explicit_batch_mode(store, monkeypatch, capsys):
    monkeypatch.setattr(cli, "CredentialStore", lambda: store)
    assert cli.main(["sync", "--discover"]) == 1
    assert "require wiki sync --all" in capsys.readouterr().err


def test_git_credentials_use_ephemeral_askpass_not_arguments(tmp_path, monkeypatch):
    observed = {}

    def run(arguments, **kwargs):
        observed.update(arguments=arguments, **kwargs)
        helper = Path(kwargs["env"]["GIT_ASKPASS"])
        assert helper.exists()
        assert "secret-repo-token" not in helper.read_text()
        return subprocess.CompletedProcess(arguments, 0, "", "")

    monkeypatch.setattr(cli.subprocess, "run", run)
    cli.git_run(["fetch", "origin"], tmp_path, {"url": "https://git.example.test/repo",
                                            "username": "test-user", "token": "secret-repo-token"})
    assert "secret-repo-token" not in " ".join(observed["arguments"])
    assert observed["env"]["WIKI_GIT_TOKEN"] == "secret-repo-token"
    assert not Path(observed["env"]["GIT_ASKPASS"]).exists()


def test_timed_out_git_returns_a_safe_error_for_batch_reporting(tmp_path, monkeypatch):
    def timeout(arguments, **kwargs):
        raise subprocess.TimeoutExpired(arguments, kwargs["timeout"], stderr="private diagnostic")

    monkeypatch.setattr(cli.subprocess, "run", timeout)
    with pytest.raises(cli.CLIError, match="Git timed out") as error:
        cli.git_run(["fetch", "origin"], tmp_path)
    assert "private diagnostic" not in str(error.value)


def test_client_askpass_refuses_foreign_lfs_hosts(tmp_path, monkeypatch):
    native_run = subprocess.run

    def fake_git(arguments, **kwargs):
        helper = Path(kwargs["env"]["GIT_ASKPASS"]).parent / "askpass.py"
        denied = native_run([sys.executable, str(helper), "Password for 'https://untrusted.example.test': "],
                            env=kwargs["env"], text=True, capture_output=True)
        assert denied.returncode != 0 and "synthetic-secret" not in denied.stdout + denied.stderr
        allowed = native_run([sys.executable, str(helper), "Password for 'https://git.example.test': "],
                             env=kwargs["env"], text=True, capture_output=True)
        assert allowed.returncode == 0 and allowed.stdout.strip() == "synthetic-secret"
        return subprocess.CompletedProcess(arguments, 0, "", "")

    monkeypatch.setattr(cli.subprocess, "run", fake_git)
    cli.git_run(["fetch", "origin"], tmp_path, {"url": "https://git.example.test/repo",
                                             "username": "fixture-user", "token": "synthetic-secret"})

def test_cli_workload_binding_uses_a_distinct_endpoint_and_writes_no_agent_key(tmp_path, monkeypatch, capsys):
    store = cli.CredentialStore(tmp_path / "operator")
    store.keyring = None
    store.set_server("https://wiki.example.test")

    class Caller:
        def request(self, method, path, **kwargs):
            assert method == "POST" and path == "/api/agents/workloads"
            if not kwargs["json"]["client_id"]:
                raise cli.CLIError("The workload client ID is empty.")
            assert kwargs["json"] == {"name": "Source filer", "client_id": "source-filer"}
            return {"id": "agent:fixture", "name": "Source filer", "workload": {"client_id": "source-filer"}}

    monkeypatch.setattr(cli, "CredentialStore", lambda *_args: store)
    monkeypatch.setattr(cli, "APIClient", lambda *_args: Caller())
    assert cli.main(["agent", "add", "Source filer", "--workload-client", "source-filer"]) == 0
    assert '"id": "agent:fixture"' in capsys.readouterr().out
    assert not (store.directory / "agents").exists()
    assert cli.main(["agent", "add", "Source filer", "--workload-client", "source-filer",
                     "--directory", str(tmp_path / "unwanted")]) == 1
    assert not (tmp_path / "unwanted").exists()
    assert cli.main(["agent", "add", "Source filer", "--workload-client", ""]) == 1
    assert not (store.directory / "agents").exists()


def test_submission_id_is_retained_before_a_lost_reply_and_reuses_input(store, capsys, monkeypatch):
    requests = []
    store.put(cli.oauth_key("https://wiki.example.test"),
              {"access_token": "synthetic-access", "expires_at": time.time()+300})

    def handle(request):
        body = json.loads(request.content)
        requests.append(body)
        records = list((store.directory / "submissions").glob("*.json"))
        assert len(records) == 1
        saved = json.loads(records[0].read_text())
        assert saved["submission_id"] == body["submission_id"]
        assert "synthetic-access" not in records[0].read_text()
        if len(requests) == 1:
            raise httpx.ReadTimeout("Synthetic lost reply", request=request)
        return httpx.Response(200, json={"id": "same-job", "submission_id": body["submission_id"]})

    client = cli.APIClient("https://wiki.example.test", store, httpx.Client(transport=httpx.MockTransport(handle)))
    with pytest.raises(httpx.ReadTimeout):
        client.submit("starter", "source.txt", "c291cmNl", submission_id="retained-id")
    def no_more_space(*args, **kwargs):
        raise OSError("Synthetic full disk after the lost reply")

    with monkeypatch.context() as patch:
        patch.setattr(cli.tempfile, "mkstemp", no_more_space)
        result = client.submit("starter", "source.txt", "c291cmNl", submission_id="retained-id")
    assert result["id"] == "same-job" and requests[0] == requests[1]
    with pytest.raises(cli.CLIError, match="different saved input"):
        client.submit("starter", "source.txt", "ZGlmZmVyZW50", submission_id="retained-id")
    assert len(requests) == 2
    assert "retained-id" in capsys.readouterr().err


def test_failed_submission_record_write_can_retry_without_sending(store, monkeypatch):
    calls = []
    store.put(cli.oauth_key("https://wiki.example.test"),
              {"access_token": "synthetic-access", "expires_at": time.time() + 300})
    def handle(request):
        calls.append(request)
        return httpx.Response(200, json={"id": "job"})

    client = cli.APIClient("https://wiki.example.test", store, httpx.Client(transport=httpx.MockTransport(handle)))
    dump = cli.json.dump

    def interrupted(value, stream, *args, **kwargs):
        if isinstance(value, dict) and value.get("submission_id") == "retained-id":
            stream.write('{"server":')
            raise OSError("Synthetic full disk")
        return dump(value, stream, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(cli.json, "dump", interrupted)
        with pytest.raises(OSError, match="full disk"):
            client.submit("pilot", "source.txt", "c291cmNl", submission_id="retained-id")
    assert not calls
    assert list((store.directory / "submissions").iterdir()) == []
    assert client.submit("pilot", "source.txt", "c291cmNl", submission_id="retained-id") == {"id": "job"}
    assert len(calls) == 1


@pytest.mark.parametrize("operation", ["fsync", "publish"])
def test_submission_storage_failure_leaves_no_final_record(store, monkeypatch, operation):
    path = store.directory / "submissions/record.json"
    path.parent.mkdir(parents=True)

    def failed(*args, **kwargs):
        raise OSError("Synthetic submission storage failure")

    monkeypatch.setattr(cli.os, "fsync" if operation == "fsync" else ("rename" if cli.WINDOWS else "link"), failed)
    with pytest.raises(OSError, match="submission storage failure"):
        cli.APIClient._save_submission(path, {"submission_id": "retained-id"})
    assert list(path.parent.iterdir()) == []


def test_submission_record_never_replaces_another_writers_record(store, monkeypatch):
    path = store.directory / "submissions/record.json"
    path.parent.mkdir(parents=True)
    publish = cli.os.rename if cli.WINDOWS else cli.os.link

    def raced(source, destination):
        path.write_text('{"submission_id":"another-input"}', encoding="utf-8")
        return publish(source, destination)

    monkeypatch.setattr(cli.os, "rename" if cli.WINDOWS else "link", raced)
    with pytest.raises(cli.CLIError, match="different saved input"):
        cli.APIClient._save_submission(path, {"submission_id": "retained-id"})
    assert json.loads(path.read_text()) == {"submission_id": "another-input"}
    assert list(path.parent.iterdir()) == [path]


@pytest.mark.parametrize("returned", ["b" * 40, None])
async def test_pinned_cli_read_refuses_an_older_server_ignoring_revision(store, returned):
    server = "https://wiki.example"
    store.put(cli.oauth_key(server), {"access_token": "synthetic", "expires_at": time.time() + 1000})
    wanted = "a" * 40

    def handle(request):
        assert request.url.params["revision"] == wanted
        return httpx.Response(200, json={"path": "wiki/note.md", "content": "Current, unconfirmed text",
                                         **({"revision": returned} if returned else {})})

    client = cli.APIClient(server, store, httpx.Client(transport=httpx.MockTransport(handle)))
    with pytest.raises(cli.CLIError, match="did not confirm the requested revision"):
        await cli.HTTPService(client).read_page("cli", "pilot", "wiki/note.md", wanted)


async def test_pinned_cli_read_returns_confirmed_evidence(store):
    server = "https://wiki.example"
    store.put(cli.oauth_key(server), {"access_token": "synthetic", "expires_at": time.time() + 1000})
    wanted = "a" * 40
    evidence = {"path": "wiki/note.md", "content": "Historical, confirmed text", "revision": wanted}
    client = cli.APIClient(server, store, httpx.Client(transport=httpx.MockTransport(
        lambda request: httpx.Response(200, json=evidence))))
    assert await cli.HTTPService(client).read_page("cli", "pilot", "wiki/note.md", wanted) == evidence


@pytest.mark.parametrize("acknowledged", [None, "b" * 40, "a" * 40])
def test_pinned_original_requires_matching_server_ack_before_creating_a_file(store, tmp_path, acknowledged):
    server = "https://wiki.example"
    store.put(cli.oauth_key(server), {"access_token": "synthetic", "expires_at": time.time() + 1000})
    wanted = "a" * 40
    original = b"Synthetic historical source bytes\x00\xff"

    def handle(request):
        assert request.url.params["revision"] == wanted
        headers = {"X-Wiki-Revision": acknowledged} if acknowledged is not None else {}
        return httpx.Response(200, content=original, headers=headers)

    client = cli.APIClient(server, store, httpx.Client(transport=httpx.MockTransport(handle)))
    target = tmp_path / "new-folder/original.bin"
    if acknowledged == wanted:
        client.download("pilot", "raw/original.bin", target, wanted)
        assert target.read_bytes() == original
    else:
        with pytest.raises(cli.CLIError, match="No original was saved"):
            client.download("pilot", "raw/original.bin", target, wanted)
        assert not target.exists() and not target.parent.exists()


def test_replay_required_submission_never_uses_an_older_servers_legacy_ingest(store):
    server = "https://wiki.example"
    store.put(cli.oauth_key(server), {"access_token": "synthetic", "expires_at": time.time() + 1000})
    calls = []
    model_calls = []

    def older_server(request):
        calls.append(request.url.path)
        if request.url.path.endswith("/ingest"):
            model_calls.append(True)
            return httpx.Response(202, json={"id": "unsafe-unkeyed-job"})
        return httpx.Response(404)

    client = cli.APIClient(server, store, httpx.Client(transport=httpx.MockTransport(older_server)))
    with pytest.raises(cli.CLIError, match="HTTP 404"):
        client.submit("pilot", "note.txt", "eA==", submission_id="retained-id")
    assert calls == ["/api/wikis/pilot/submissions"] and model_calls == []
    assert len(list((store.directory / "submissions").glob("*.json"))) == 1


async def test_cli_bridge_routes_cross_wiki_search_and_refuses_unconfirmed_ranges(store):
    server = "https://wiki.example"
    store.put(cli.oauth_key(server), {"access_token": "synthetic", "expires_at": time.time() + 1000})
    seen = []

    def handle(request):
        seen.append(request.url.path)
        return httpx.Response(200, json={"path": "wiki/note.md", "content": "Whole page", "revision": "a" * 40})

    bridge = cli.HTTPService(cli.APIClient(server, store, httpx.Client(transport=httpx.MockTransport(handle))))
    await bridge.search("cli", None, "aisle")
    await bridge.search("cli", "pilot", "aisle")
    assert seen == ["/api/search", "/api/wikis/pilot/search"]
    with pytest.raises(cli.CLIError, match="line-range reads"):
        await bridge.read_page("cli", "pilot", "wiki/note.md", None, 2, 3)


async def test_cli_bridge_reports_server_error_text_and_old_server_search(store):
    server = "https://wiki.example"
    store.put(cli.oauth_key(server), {"access_token": "synthetic", "expires_at": time.time() + 1000})

    def handle(request):
        if request.url.path == "/api/search":
            return httpx.Response(404, json={"error": "No such operation."})
        return httpx.Response(400, json={"error": "No file wiki/x.md exists. Close matches: wiki/y.md."})

    bridge = cli.HTTPService(cli.APIClient(server, store, httpx.Client(transport=httpx.MockTransport(handle))))
    with pytest.raises(cli.CLIError, match="Close matches: wiki/y.md"):
        await bridge.read_page("cli", "pilot", "wiki/x.md")
    with pytest.raises(cli.CLIError, match="cannot search all wikis"):
        await bridge.search("cli", None, "aisle")


def bridge(store, seen):
    server = "https://wiki.example"
    store.put(cli.oauth_key(server), {"access_token": "synthetic", "expires_at": time.time() + 1000})

    def handle(request):
        seen.append(request.url.path)
        return httpx.Response(200, json={"wiki": "pilot", "revision": "a" * 40, "pages": []})

    return cli.HTTPService(cli.APIClient(server, store, httpx.Client(transport=httpx.MockTransport(handle))))


@pytest.mark.parametrize("wiki", ["starter/clone?", "../agents/abc/revoke?", "pilot#x", "pilot/../jobs", ".."])
async def test_cli_bridge_refuses_names_that_reach_other_endpoints(store, wiki):
    seen = []
    with pytest.raises(cli.CLIError, match="valid wiki"):
        await bridge(store, seen).pages("cli", wiki)
    with pytest.raises(cli.CLIError, match="valid wiki"):
        await bridge(store, seen).job("cli", "../me/access")
    assert seen == []


async def test_cli_bridge_still_reaches_ordinary_names(store):
    seen = []
    await bridge(store, seen).pages("cli", "pilot-2")
    assert seen == ["/api/wikis/pilot-2/pages"]


def test_cli_writes_utf8_to_a_narrow_code_page_pipe(monkeypatch):
    import io
    import sys
    narrow = io.TextIOWrapper(io.BytesIO(), encoding="cp1252")
    monkeypatch.setattr(sys, "stdout", narrow)
    monkeypatch.setattr(cli, "CredentialStore", lambda: (_ for _ in ()).throw(cli.CLIError("stop")))
    cli.main(["list"])
    assert sys.stdout.encoding.lower().replace("-", "") == "utf8"


def test_version_is_reported(capsys):
    from wiki_hub import __version__

    with pytest.raises(SystemExit) as stopped:
        cli.main(["--version"])
    assert stopped.value.code == 0 and capsys.readouterr().out.strip() == f"wiki {__version__}"


def test_conversation_lost_reply_keeps_ids_without_automatic_replay_or_prompt_storage(store):
    store.put(cli.oauth_key("https://wiki.example"), {"access_token": "synthetic", "expires_at": time.time() + 600})
    calls = []

    def handle(request):
        calls.append(json.loads(request.content))
        [receipt] = (store.directory / "conversations").glob("*.json")
        saved = json.loads(receipt.read_text())
        assert saved["request_id"] == "a" * 32
        assert "Synthetic private prompt" not in receipt.read_text()
        if len(calls) == 1:
            raise httpx.ReadTimeout("Synthetic response lost after broker acceptance")
        return httpx.Response(200, json={"turn": "b" * 32, "state": "accepted"})

    client = cli.APIClient("https://wiki.example", store, httpx.Client(transport=httpx.MockTransport(handle)))
    data = {"request_id": "a" * 32, "conversation": "c" * 32, "prompt": "Synthetic private prompt"}
    with pytest.raises(httpx.ReadTimeout):
        client.conversation_request("d" * 16, "submit", data)
    assert len(calls) == 1
    assert client.conversation_request("d" * 16, "submit", data)["turn"] == "b" * 32
    assert calls[0] == calls[1]
    with pytest.raises(cli.CLIError, match="different saved input"):
        client.conversation_request("d" * 16, "submit", {**data, "prompt": "Changed input"})
    assert len(calls) == 2


def test_hosted_parser_has_complete_controls_and_requires_retry_identity():
    parser = cli.parser()
    for arguments in (["conversation", "a" * 16], ["submit", "a" * 16, "b" * 32, "Prompt"],
                      ["events", "a" * 16, "b" * 32], ["cancel", "a" * 16, "b" * 32, "c" * 32]):
        with pytest.raises(SystemExit):
            parser.parse_args(["session", *arguments])
        parsed = parser.parse_args(["session", *arguments, "--request-id", "d" * 32])
        assert parsed.request_id == "d" * 32
    with pytest.raises(SystemExit):
        parser.parse_args(["session", "connect", "a" * 16])


def test_sync_waits_for_the_whole_bundle_to_stop_changing(copies, sync_intake, capsys, monkeypatch):
    _, _, local = copies
    posts, _, _ = sync_intake
    folder = local / "raw/drop"
    folder.mkdir(parents=True)
    (folder / "a.txt").write_bytes(b"First half")
    now = [cli.time.time_ns()]
    monkeypatch.setattr(cli.time, "time_ns", lambda: now[0])

    def sync():
        assert cli.main(["sync", str(local), "--json"]) == 0
        return json.loads(capsys.readouterr().out)["submissions"][0]["state"]

    assert sync() == "waiting"
    assert not posts
    now[0] += 20_000_000_000
    (folder / "a.txt").write_bytes(b"Full source")
    (folder / "b.txt").write_bytes(b"Second source")
    assert sync() == "waiting"
    assert not posts
    now[0] += 20_000_000_000
    assert sync() == "waiting"
    assert not posts
    now[0] += 20_000_000_000
    assert sync() == "queued"
    assert len(posts) == 1
    assert base64.b64decode(posts[0]["content_base64"]) == b"Full source"
    assert [part["filename"] for part in posts[0]["attachments"]] == ["b.txt"]


@pytest.mark.parametrize("status", [None, "failed", "cancelled", "interrupted"])
def test_sync_resubmits_changed_unadmitted_or_failed_drop(copies, sync_intake, capsys, status):
    _, _, local = copies
    posts, jobs, flags = sync_intake
    source = local / "raw/source.txt"
    source.parent.mkdir()
    source.write_bytes(b"Original")
    flags["lose_reply"] = status is None
    args = ["sync", str(local), "--quiet", "0", "--json"]
    assert cli.main(args) == int(status is None)
    capsys.readouterr()
    job = next(iter(jobs.values()))
    if status is None:
        jobs.clear()
        flags["lose_reply"] = False
    else:
        job["status"] = status
        assert cli.main(args) == 0
        row = json.loads(capsys.readouterr().out)["submissions"][0]
        assert row["state"] == "failed" and row["job"] == job["id"]
        assert "rename or edit the file to resubmit" in row["reason"].lower()
    source.write_bytes(b"Replacement")
    assert cli.main(args) == 0
    assert len(posts) == 2
    assert posts[0]["submission_id"] != posts[1]["submission_id"]
    assert base64.b64decode(posts[1]["content_base64"]) == b"Replacement"


@pytest.mark.parametrize("role", ["read", "contribute", "agent"])
def test_read_only_sync_preserves_protected_edits_during_fast_forward(copies, sync_intake, store, capsys, role):
    _, writer, local = copies
    _, _, flags = sync_intake
    flags["role"] = "contribute" if role == "agent" else role
    if role == "agent":
        store.set_agent("agent:fixture")
        store.put(cli.agent_key("https://wiki.example", "agent:fixture"),
                  {"access_token": "synthetic-person-token"})
    publish_fixture(writer, {"raw/edited.txt": b"Original", "reference/removed.txt": b"Original"})
    assert cli.main(["sync", str(local)]) == 0
    capsys.readouterr()
    (local / "raw/edited.txt").write_bytes(b"Staged edit")
    git(local, "add", "raw/edited.txt")
    (local / "raw/edited.txt").write_bytes(b"Unstaged edit")
    (local / "reference/removed.txt").unlink()
    revision = publish_fixture(writer, {"raw/edited.txt": b"Published edit", "reference/removed.txt": b"Updated",
                                        "wiki/new.md": b"# Published"})
    assert cli.main(["sync", str(local), "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "read-only"
    assert {row["path"] for row in report["warnings"]} == {"raw/edited.txt", "reference/removed.txt"}
    assert git(local, "rev-parse", "HEAD") == revision
    assert git(local, "show", ":raw/edited.txt") == "Staged edit"
    assert (local / "raw/edited.txt").read_bytes() == b"Unstaged edit"
    assert (local / "reference/removed.txt").read_bytes() == b"Updated"
    assert (local / "wiki/new.md").read_bytes() == b"# Published"


def test_read_only_fast_forward_updates_a_touched_clean_file(copies, sync_intake):
    _, writer, local = copies
    _, _, flags = sync_intake
    flags["role"] = "read"
    publish_fixture(writer, {"raw/source.txt": b"Original", "wiki/page.md": b"Base page"})
    assert cli.main(["sync", str(local)]) == 0
    source = local / "raw/source.txt"
    source.write_bytes(b"Local edit")
    page = local / "wiki/page.md"
    os.utime(page, (1_600_000_000, 1_600_000_000))
    revision = publish_fixture(writer, {"raw/source.txt": b"Updated", "wiki/page.md": b"Incoming"})
    assert cli.main(["sync", str(local)]) == 0
    assert git(local, "rev-parse", "HEAD") == revision
    assert page.read_bytes() == b"Incoming"
    assert source.read_bytes() == b"Local edit"


@pytest.mark.parametrize("staged_removal", [False, True])
def test_contribute_sync_never_submits_an_edit_of_a_refiled_original(copies, sync_intake, capsys, staged_removal):
    _, writer, local = copies
    posts, _, flags = sync_intake
    flags["role"] = "contribute"
    path = "raw/source.txt"
    base = publish_fixture(writer, {path: b"Original"})
    assert cli.main(["sync", str(local)]) == 0
    capsys.readouterr()
    source = local / path
    if staged_removal:
        git(local, "rm", "--cached", path)
    source.write_bytes(b"Local annotations")
    (writer / path).unlink()
    filed = "raw/moved/source.txt"
    revision = publish_fixture(writer, {filed: b"Original"})
    args = ["sync", str(local), "--quiet", "0", "--json"]
    for _ in range(2):
        assert cli.main(args) == 1
        report = json.loads(capsys.readouterr().out)
        assert path in report["error"]
        assert report["warnings"][0]["path"] == path
        assert git(local, "rev-parse", "HEAD") == base
        assert source.read_bytes() == b"Local annotations"
        assert not posts
    source.rename(local / "annotations.txt")
    assert cli.main(args) == 0
    assert git(local, "rev-parse", "HEAD") == revision
    assert (local / filed).read_bytes() == b"Original"
    assert (local / "annotations.txt").read_bytes() == b"Local annotations"
    assert not posts


@pytest.mark.parametrize("final", ["completed", None])
def test_status_wait_retries_network_and_server_errors(store, monkeypatch, capsys, final):
    server = "https://wiki.example"
    store.set_server(server)
    store.put(cli.oauth_key(server), {"access_token": "fixture", "expires_at": 4102444800})
    monkeypatch.setattr(cli, "CredentialStore", lambda: store)
    now = [0.0]
    monkeypatch.setattr(cli.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(cli.time, "sleep", lambda delay: now.__setitem__(0, now[0] + delay))
    attempts = []

    def reply(request):
        attempts.append(now[0])
        if len(attempts) == 1:
            return httpx.Response(200, json={"id": "fixture-job", "status": "running"})
        if len(attempts) == 2:
            raise httpx.ConnectError("Synthetic disconnect")
        if len(attempts) == 3 or final is None:
            return httpx.Response(503)
        return httpx.Response(200, json={"id": "fixture-job", "status": final})

    api_client = cli.APIClient
    with httpx.Client(transport=httpx.MockTransport(reply)) as http:
        monkeypatch.setattr(cli, "APIClient", lambda server, store: api_client(server, store, http))
        assert cli.main(["status", "fixture-job", "--wait", "--timeout", "7"]) == (0 if final else 4)
    assert attempts[:4] == [0, 1, 2, 4]
    output = capsys.readouterr()
    assert json.loads(output.out)["status"] == (final or "running")
    assert ("Could not observe" in output.err) == (final is None)


def test_sync_refuses_lfs_pointer_as_an_original(copies, sync_intake, capsys):
    _, _, local = copies
    posts, _, _ = sync_intake
    (local / "raw").mkdir()
    (local / "raw/copied.txt").write_bytes(
        b"version https://git-lfs.github.com/spec/v1\noid sha256:" + b"a" * 64 + b"\nsize 123\n")
    assert cli.main(["sync", str(local), "--quiet", "0", "--json"]) == 1
    assert "Git LFS pointer" in json.loads(capsys.readouterr().out)["error"]
    assert not posts


@pytest.mark.parametrize("batch", [False, True])
def test_sync_reports_ignored_raw_paths_in_read_only_agents(copies, sync_intake, store, capsys, batch):
    _, _, local = copies
    posts, _, flags = sync_intake
    flags["role"] = "contribute"
    store.set_agent("agent:fixture")
    store.put(cli.agent_key("https://wiki.example", "agent:fixture"),
              {"access_token": "synthetic-person-token"})
    ignored = {"Raw/wrong.txt": "lowercase", "raw/deadbeef": "temporary",
               "raw/notes.bak": "temporary", "raw/report.download/piece.txt": "temporary",
               "raw/report.crdownload": "temporary", "raw/report.part": "temporary",
               "raw/report.partial": "temporary", "raw/noise.scratch": "Git ignore",
               "raw/large.txt": "upload limit", "raw/new.txt": "contribute access"}
    (local / ".git/info/exclude").write_text("*.scratch\n")
    for path in ignored:
        target = local / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"a" * (129 if path.endswith("large.txt") else 1))

    args = ["sync", "--all", "--root", str(local.parent)] if batch else ["sync", str(local)]
    assert cli.main([*args, "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    report = result["copies"][0] if batch else result
    assert report["status"] == "read-only"
    assert {row["path"] for row in report["skipped"]} == ignored.keys()
    assert all(ignored[row["path"]] in row["reason"] for row in report["skipped"])
    assert cli.main(args) == 0
    stderr = capsys.readouterr().err
    assert all(path in stderr and reason in stderr for path, reason in ignored.items())
    assert not posts


def test_sync_waits_for_same_size_copy_with_fixed_timestamps(copies, sync_intake, capsys, monkeypatch):
    _, _, local = copies
    posts, _, _ = sync_intake
    source = local / "raw/source.txt"
    source.parent.mkdir()
    source.write_bytes(b"\0" * 64)
    pinned = 1_600_000_000
    os.utime(source, (pinned, pinned))
    creation = source.stat().st_ctime_ns
    fields = cli._stat_fields

    def windows_fields(info):
        size, mtime, ctime, inode = fields(info)
        if inode == source_inode:
            ctime = creation
        return [size, mtime, ctime, inode]

    source_inode = source.stat().st_ino
    now = [cli.time.time_ns()]
    monkeypatch.setattr(cli, "_stat_fields", windows_fields)
    monkeypatch.setattr(cli.time, "time_ns", lambda: now[0])

    def sync():
        assert cli.main(["sync", str(local), "--json"]) == 0
        return json.loads(capsys.readouterr().out)["submissions"][0]["state"]

    assert sync() == "waiting"
    assert sync() == "waiting"
    with source.open("r+b") as stream:
        stream.write(b"A" * 32)
    os.utime(source, (pinned, pinned))
    now[0] += 21_000_000_000
    assert sync() == "waiting"
    assert not posts

    with source.open("r+b") as stream:
        stream.seek(32)
        stream.write(b"B" * 32)
    os.utime(source, (pinned, pinned))
    now[0] += 21_000_000_000
    assert sync() == "waiting"
    assert not posts
    now[0] += 21_000_000_000
    assert sync() == "queued"
    assert len(posts) == 1
    assert base64.b64decode(posts[0]["content_base64"]) == b"A" * 32 + b"B" * 32


def test_sync_defers_a_file_that_changes_during_read_even_with_zero_quiet(copies, sync_intake, capsys, monkeypatch):
    _, _, local = copies
    posts, _, _ = sync_intake
    source = local / "raw/source.txt"
    source.parent.mkdir()
    source.write_bytes(b"Partial")
    git(local, "config", "--local", "wikihub.quietSeconds", "0")
    original_open = Path.open

    class ChangingStream:
        def __enter__(self):
            self.stream = original_open(source, "rb")
            return self

        def __exit__(self, *_):
            self.stream.close()

        def fileno(self):
            return self.stream.fileno()

        def read(self, limit):
            partial = self.stream.read(limit)
            with original_open(source, "wb") as replacement:
                replacement.write(b"Complete")
            return partial

    def open_path(path, mode="r", *args, **kwargs):
        if path == source and mode == "rb":
            return ChangingStream()
        return original_open(path, mode, *args, **kwargs)

    with monkeypatch.context() as nested:
        nested.setattr(Path, "open", open_path)
        assert cli.main(["sync", str(local), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["submissions"][0]["state"] == "waiting"
    assert not posts
    assert cli.main(["sync", str(local), "--json"]) == 0
    assert base64.b64decode(posts[0]["content_base64"]) == b"Complete"


@pytest.mark.parametrize("change", ["delete", "to-folder", "to-file"])
@pytest.mark.parametrize("staged", [False, True])
def test_read_only_sync_refuses_to_replace_edited_originals(copies, sync_intake, capsys, change, staged):
    _, writer, local = copies
    _, _, flags = sync_intake
    flags["role"] = "read"
    path = "raw/node/child.txt" if change == "to-file" else "raw/node"
    base = publish_fixture(writer, {path: b"Original"})
    assert cli.main(["sync", str(local)]) == 0
    capsys.readouterr()
    (local / path).write_bytes(b"Staged original" if staged else b"Local bytes")
    if staged:
        git(local, "add", path)
        (local / path).write_bytes(b"Local bytes")
    (writer / path).unlink()
    if change == "to-file":
        (writer / "raw/node").rmdir()
    changes = {"wiki/new.md": b"# Accepted"}
    if change != "delete":
        changes["raw/node" if change == "to-file" else "raw/node/child.txt"] = b"Incoming"
    publish_fixture(writer, changes)
    assert cli.main(["sync", str(local), "--json"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["warnings"][0]["path"] == path
    assert path in report["error"]
    assert git(local, "rev-parse", "HEAD") == base
    assert (local / path).read_bytes() == b"Local bytes"
    assert not (local / "wiki/new.md").exists()
    if staged:
        assert git(local, "show", f":{path}") == "Staged original"


def test_read_only_overlap_keeps_the_index_if_an_unrelated_file_blocks_sync(copies, sync_intake, capsys):
    _, writer, local = copies
    _, _, flags = sync_intake
    flags["role"] = "read"
    base = publish_fixture(writer, {"raw/source.txt": b"Original"})
    assert cli.main(["sync", str(local)]) == 0
    capsys.readouterr()
    source = local / "raw/source.txt"
    source.write_bytes(b"Staged")
    git(local, "add", "raw/source.txt")
    source.write_bytes(b"Local")
    (local / ".git/info/exclude").write_text("/held.txt\n")
    (local / "held.txt").write_bytes(b"Untracked and ignored")
    publish_fixture(writer, {"raw/source.txt": b"Updated", "held.txt": b"Incoming"})
    assert cli.main(["sync", str(local), "--json"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert "held.txt" in report["error"]
    assert git(local, "rev-parse", "HEAD") == base
    assert git(local, "show", ":raw/source.txt") == "Staged"
    assert source.read_bytes() == b"Local"
    assert (local / "held.txt").read_bytes() == b"Untracked and ignored"


@pytest.mark.parametrize("corrupted", [
    "not-json{",
    "null",
    "[]",
    '{"_wiki_hub_keyring": 1, "generation": "bad", "count": 999}',
])
def test_put_keyring_overwrites_corrupted_previous_entry(store, corrupted):
    store.keyring.set_password("wiki-hub", "oauth:test", corrupted)
    store._put_keyring("oauth:test", {"access_token": "fresh-token"})
    assert store.get("oauth:test") == {"access_token": "fresh-token"}


@pytest.mark.parametrize("agent,role,expected_requested_write", [
    (False, "read", True),
    (False, "contribute", True),
    (True, "write", False),
])
def test_discovery_sets_requested_write_for_humans_even_when_initial_role_is_read_only(
    copies, store, tmp_path, monkeypatch, agent, role, expected_requested_write
):
    remote, _, _ = copies
    if agent:
        store.set_agent("agent:fixture")
    root = tmp_path / "discovered"
    root.mkdir()
    url = "https://git.example.test/operator/pilot.git"

    def request(self, method, path, **kwargs):
        if path == "/api/wikis":
            return [{"slug": "pilot"}]
        if path.endswith("/copy-access"):
            return {"wiki": "pilot", "role": role, "local_copies": True}
        assert path.endswith("/clone") and kwargs["json"] == {"write": False}
        return {"url": url, "wiki": "pilot", "username": "reader", "token": "secret-discovery", "write": False}

    run = cli.git_run

    def local_clone(arguments, directory, credentials=None, **kwargs):
        if arguments[0] == "clone":
            result = run(["clone", str(remote), arguments[2]], directory)
            run(["config", "remote.origin.url", url], Path(arguments[2]))
            return result
        return run(arguments, directory, credentials, **kwargs)

    monkeypatch.setattr(cli.APIClient, "request", request)
    monkeypatch.setattr(cli, "git_run", local_clone)
    client = cli.APIClient("https://wiki.example", store)
    result = cli.discover_copies(root, client)
    assert [r["status"] for r in result] == ["cloned"]
    saved = store.get(cli.repo_key(root / "pilot"))
    assert saved["write"] is False
    assert saved["requested_write"] is expected_requested_write

    if not agent and role == "read":
        explicit_dir = tmp_path / "explicit-ro"
        cli.clone(client, "pilot", explicit_dir, read_only=True, quiet=True)
        explicit_saved = store.get(cli.repo_key(explicit_dir))
        assert explicit_saved["write"] is False
        assert explicit_saved["requested_write"] is False
