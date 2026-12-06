"""Offline source qualification, not installed-device or real-auth acceptance.

Reuse the disposable GitStore repository. Two ordinary local clones get the
managed markers/credential records used by sync; only Hub HTTP identity/access
is faked. Git merges, failures, commits, LFS objects and transfers are real.
HTTP clone provisioning and backend Git/LFS token enforcement remain separate
acceptance obligations: file remotes do not authenticate their credentials.
"""

import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace

import httpx
import keyring
import pytest
from test_cli import git
from test_gitstore import empty_store as empty_store
from test_gitstore import setup_store as setup_store

from wiki_hub import cli
from wiki_hub.copy_lock import copy_lock
from wiki_hub.references import source_manifest

SERVER = "https://wiki.example.test"


@pytest.fixture
def managed_pair(setup_store, tmp_path, monkeypatch):
    _, _, remote = setup_store
    # Never consult a real desktop credential manager or inherited Git config.
    monkeypatch.setattr(keyring, "get_keyring", lambda: SimpleNamespace(priority=0))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_LFS_SKIP_SMUDGE", "1")
    monkeypatch.delenv("WIKI_SERVER_URL", raising=False)
    devices = []
    for name in ("alpha", "beta"):
        root = tmp_path / name
        root.mkdir()
        local = root / "handbook"
        git(root, "clone", remote.as_uri(), str(local))
        git(local, "config", "user.name", f"Test {name}")
        git(local, "config", "user.email", f"{name}@example.invalid")
        git(local, "config", "wikihub.server", SERVER)
        git(local, "config", "wikihub.wiki", "pilot")
        store = cli.CredentialStore(tmp_path / f"config-{name}")
        store.set_server(SERVER)
        store.put(cli.oauth_key(SERVER), {"access_token": f"synthetic-{name}", "expires_at": 4102444800})
        store.put(cli.repo_key(local), {
            "url": remote.as_uri(), "username": name, "token": f"synthetic-git-{name}-0",
            "write": True, "requested_write": True,
        })
        devices.append(SimpleNamespace(
            name=name, root=root, local=local, store=store, role="write", allowed=True,
            status=200, generation=0,
        ))

    calls = []
    catalog = ["pilot"]
    submissions = {}

    def hub(request):
        assert request.url.host == "wiki.example.test"
        if request.url.path == "/api/config":
            return httpx.Response(200, json={"upload_limit": 1024})
        device = next(d for d in devices if request.headers["Authorization"] == f"Bearer synthetic-{d.name}")
        calls.append((device.name, request.method, request.url.path))
        if device.status != 200:
            return httpx.Response(device.status, json={"error": "Synthetic access unavailable"})
        if request.url.path == "/api/me/access":
            return httpx.Response(200, json={"subject": device.name, "credential_type": "oauth"})
        if request.method == "GET" and request.url.path == "/api/wikis":
            return httpx.Response(200, json=[{"slug": name} for name in catalog])
        if request.method == "GET" and request.url.path.endswith("/copy-access"):
            return httpx.Response(200, json={"role": device.role, "local_copies": device.allowed})
        submission_path = "/api/wikis/pilot/submissions"
        if request.method == "POST" and request.url.path == submission_path:
            data = json.loads(request.content)
            job = {"id": "a" * 32, "status": "queued"}
            submissions[(device.name, data["submission_id"])] = job
            return httpx.Response(202, json=job)
        if request.method == "GET" and request.url.path.startswith(submission_path + "/"):
            return httpx.Response(200, json={"job": submissions.get((device.name, request.url.path.rsplit("/", 1)[1]))})
        assert request.method == "POST" and request.url.path == "/api/wikis/pilot/clone"
        write = json.loads(request.content)["write"]
        assert not write or device.role in {"write", "admin"}
        device.generation += 1
        return httpx.Response(200, json={
            "url": remote.as_uri(), "username": device.name, "write": write,
            "token": f"synthetic-git-{device.name}-{device.generation}",
        })

    client_class = httpx.Client
    clients = []

    def http_client(*args, **kwargs):
        client = client_class(*args, transport=httpx.MockTransport(hub), **kwargs)
        clients.append(client)
        return client

    monkeypatch.setattr(cli.httpx, "Client", http_client)
    yield SimpleNamespace(
        alpha=devices[0], beta=devices[1], remote=remote, calls=calls, catalog=catalog,
        monkeypatch=monkeypatch, submissions=submissions,
    )
    for client in clients:
        client.close()


def command(pair, device, capsys, *arguments, expected=0):
    pair.monkeypatch.setenv("WIKI_CONFIG_DIR", str(device.store.directory))
    assert cli.main(list(arguments)) == expected
    output = capsys.readouterr()
    assert "synthetic-git-" not in output.out + output.err
    assert "Bearer synthetic-" not in output.out + output.err
    return output


def sync(pair, device, capsys, *, expected=0, refresh=False):
    return command(pair, device, capsys, "sync", str(device.local),
                   *(["--refresh-credential"] if refresh else []), expected=expected)


def converged(pair):
    revision = git(pair.remote, "rev-parse", "main")
    tree = git(pair.remote, "rev-parse", "main^{tree}")
    for device in (pair.alpha, pair.beta):
        assert git(device.local, "rev-parse", "HEAD") == revision
        assert git(device.local, "rev-parse", "HEAD^{tree}") == tree
    return revision


def test_two_identities_converge_repeatedly_with_real_lfs_bytes(managed_pair, capsys):
    pair = managed_pair
    a, b = pair.alpha, pair.beta
    assert a.store.directory != b.store.directory
    assert a.store.get(cli.repo_key(b.local)) is None
    assert b.store.get(cli.repo_key(a.local)) is None
    assert a.store.get(cli.repo_key(a.local))["token"] != b.store.get(cli.repo_key(b.local))["token"]
    baseline = converged(pair)
    original = b"Synthetic original evidence\x00\xff\x80\n"
    (a.local / "raw").mkdir()
    (a.local / "raw/source.bin").write_bytes(original)
    (a.local / "wiki/alpha.md").write_text("Alpha page\n", encoding="utf-8")
    command(pair, a, capsys, "sync", str(a.local), "--quiet", "0")
    assert len(pair.submissions) == 1
    assert "raw/source.bin" not in git(pair.remote, "ls-tree", "-r", "--name-only", "main").splitlines()
    job = next(iter(pair.submissions.values()))
    publisher = a.root / "publisher"
    git(a.root, "clone", pair.remote.as_uri(), str(publisher))
    git(publisher, "config", "user.name", "Test publisher")
    git(publisher, "config", "user.email", "publisher@example.invalid")
    git(publisher, "lfs", "install", "--local", "--skip-smudge")
    (publisher / "raw/filed").mkdir(parents=True)
    filed = "raw/filed/source.bin"
    (publisher / filed).write_bytes(original)
    (publisher / "reference").mkdir()
    (publisher / "reference" / f"{job['id']}.json").write_text(
        source_manifest(job["id"], {filed: hashlib.sha256(original).digest()}), encoding="utf-8")
    git(publisher, "add", "--all")
    git(publisher, "commit", "-m", "Publish synthetic ingestion")
    git(publisher, "push")
    job.update(status="completed", revision=git(publisher, "rev-parse", "HEAD"), filed_path=filed)
    sync(pair, a, capsys)
    sync(pair, b, capsys)
    accepted = converged(pair)
    assert accepted != baseline
    oid = hashlib.sha256(original).hexdigest()
    pointer = git(pair.remote, "show", f"main:{filed}")
    assert f"oid sha256:{oid}\nsize {len(original)}" in pointer
    assert (pair.remote / "lfs/objects" / oid[:2] / oid[2:4] / oid).read_bytes() == original
    assert not (a.local / "raw/source.bin").exists()
    assert (b.local / filed).read_text() == pointer + "\n"
    git(b.local, "lfs", "fetch", "origin", "main")
    git(b.local, "lfs", "checkout", filed)
    assert (b.local / filed).read_bytes() == original
    (b.local / "wiki/beta.md").write_text("Beta page\n", encoding="utf-8")
    sync(pair, b, capsys)
    sync(pair, a, capsys)
    final = converged(pair)
    assert final != accepted
    for device in (a, b):
        assert (device.local / "wiki/alpha.md").read_bytes() == b"Alpha page\n"
        assert (device.local / "wiki/beta.md").read_bytes() == b"Beta page\n"
        assert git(device.local, "status", "--porcelain") == ""
        sync(pair, device, capsys)
    assert converged(pair) == final  # Repeated scheduling creates no empty commits.
    assert {name for name, _, _ in pair.calls} == {"alpha", "beta"}


def test_offline_edits_converge_without_publishing_excluded_work(managed_pair, capsys):
    pair = managed_pair
    a, b = pair.alpha, pair.beta
    rules = ".\n:(exclude)held.txt\n"
    (a.local / ".autocommit-pathspec").write_text(rules)
    (a.local / "held.txt").write_text("Unpublished application state\n")
    (a.local / "wiki/alpha.md").write_text("Offline alpha\n")
    baseline = converged(pair)
    offline = pair.remote.with_name("offline.git")
    pair.remote.rename(offline)  # Real fetch failure; permission endpoint remains reachable.
    try:
        assert "Git stopped" in sync(pair, a, capsys, expected=1).err
        local_commit = git(a.local, "rev-parse", "HEAD")
        assert local_commit != baseline
        assert git(offline, "rev-parse", "main") == baseline
        assert (a.local / "held.txt").read_text() == "Unpublished application state\n"
    finally:
        offline.rename(pair.remote)
    (b.local / "wiki/beta.md").write_text("Concurrent beta\n")
    sync(pair, b, capsys)
    beta_commit = git(pair.remote, "rev-parse", "main")
    sync(pair, a, capsys)
    sync(pair, b, capsys)
    accepted = converged(pair)
    assert git(pair.remote, "rev-list", "--parents", "-n", "1", accepted).split() == [
        accepted, local_commit, beta_commit,
    ]
    assert "held.txt" not in git(pair.remote, "ls-tree", "-r", "--name-only", "main").splitlines()
    git(a.local, "add", "held.txt")
    output = sync(pair, a, capsys, expected=1)
    assert "staged changes are excluded" in output.err
    assert git(a.local, "diff", "--cached", "--name-only") == "held.txt"
    assert git(pair.remote, "rev-parse", "main") == accepted
    git(a.local, "restore", "--staged", "held.txt")
    sync(pair, a, capsys)
    assert (a.local / "held.txt").read_text() == "Unpublished application state\n"


@pytest.mark.parametrize("role", ["write", "read"])
@pytest.mark.parametrize("autostash", [False, True])
def test_incoming_edit_cannot_overwrite_excluded_local_work(managed_pair, capsys, role, autostash):
    pair = managed_pair
    a, b = pair.alpha, pair.beta
    (a.local / "wiki/held.md").write_text("Accepted initial account\n")
    sync(pair, a, capsys)
    sync(pair, b, capsys)
    converged(pair)
    (a.local / ".autocommit-pathspec").write_text(".\n:(exclude)wiki/held.md\n")
    (a.local / "wiki/held.md").write_text("Held-back local account\n")
    (b.local / "wiki/held.md").write_text("New accepted account\n")
    sync(pair, b, capsys)
    a.role = role
    git(a.local, "config", "merge.autoStash", str(autostash).lower())
    accepted = git(pair.remote, "rev-parse", "main")
    assert "would be overwritten by merge" in sync(pair, a, capsys, expected=1).err
    assert git(pair.remote, "rev-parse", "main") == accepted
    assert git(pair.remote, "show", "main:wiki/held.md") == "New accepted account"
    assert (a.local / "wiki/held.md").read_text() == "Held-back local account\n"
    assert git(a.local, "show", "HEAD:wiki/held.md") == "Accepted initial account"
    assert git(a.local, "diff", "--cached", "--name-only") == ""
    assert "wiki/held.md" in git(a.local, "diff", "--name-only")
    assert git(a.local, "ls-files", "-u") == ""
    assert git(a.local, "stash", "list") == ""


@pytest.mark.parametrize("merge_config", [
    None, ("branch.main.mergeOptions", "-X theirs"), ("branch.main.mergeOptions", "-s ours"),
    ("pull.twohead", "ours"),
], ids=["default", "branch-favors-theirs", "branch-uses-ours", "default-strategy-ours"])
def test_concurrent_conflict_keeps_both_versions_until_explicit_resolution(managed_pair, capsys, merge_config):
    pair = managed_pair
    a, b = pair.alpha, pair.beta
    initial = (a.local / "wiki/index.md").read_text()
    (a.local / "wiki/index.md").write_text("Alpha account\n")
    (b.local / "wiki/index.md").write_text("Beta account\n")
    if merge_config:
        git(b.local, "config", *merge_config)
    sync(pair, a, capsys)
    accepted = git(pair.remote, "rev-parse", "main")
    assert "CONFLICT" in sync(pair, b, capsys, expected=1).err
    assert git(pair.remote, "rev-parse", "main") == accepted
    assert git(b.local, "show", ":1:wiki/index.md") == initial.strip()
    assert git(b.local, "show", ":2:wiki/index.md") == "Beta account"
    assert git(b.local, "show", ":3:wiki/index.md") == "Alpha account"
    conflict = (b.local / "wiki/index.md").read_bytes()
    assert b"<<<<<<<" in conflict
    assert "existing merge conflicts" in sync(pair, b, capsys, expected=1).err
    assert (b.local / "wiki/index.md").read_bytes() == conflict
    (b.local / "wiki/index.md").write_text("Alpha account\nBeta account\n")
    git(b.local, "add", "wiki/index.md")
    git(b.local, "commit", "-m", "Resolve both accounts explicitly")
    sync(pair, b, capsys)
    sync(pair, a, capsys)
    converged(pair)
    assert (a.local / "wiki/index.md").read_bytes() == b"Alpha account\nBeta account\n"


@pytest.mark.parametrize("merge_options", [None, "--squash"], ids=["default", "branch-squash"])
def test_read_only_transition_and_archive_reopen_preserve_local_edits(managed_pair, capsys, merge_options):
    pair = managed_pair
    a, b = pair.alpha, pair.beta
    baseline = converged(pair)
    (b.local / "wiki/local.md").write_text("Work held through read-only state\n")
    if merge_options:
        git(b.local, "config", "branch.main.mergeOptions", merge_options)
    b.role = "read"  # Fake Hub archive/effective-role transition, not a real archive operation.
    assert "Read-only" in sync(pair, b, capsys).out
    credential = b.store.get(cli.repo_key(b.local))
    assert credential["write"] is False and credential["requested_write"] is True
    assert git(b.local, "rev-parse", "HEAD") == git(pair.remote, "rev-parse", "main") == baseline
    (a.local / "wiki/remote.md").write_text("Remote page while beta is read-only\n")
    sync(pair, a, capsys)
    sync(pair, b, capsys)
    converged(pair)
    assert (b.local / "wiki/local.md").read_text() == "Work held through read-only state\n"
    assert "wiki/local.md" not in git(pair.remote, "ls-tree", "-r", "--name-only", "main").splitlines()
    b.role = "write"
    sync(pair, b, capsys)
    sync(pair, a, capsys)
    reopened = converged(pair)
    assert b.generation == 2
    assert b.store.get(cli.repo_key(b.local))["write"] is True
    # An intentionally read-only copy cannot be upgraded by effective permissions.
    credential = b.store.get(cli.repo_key(b.local))
    credential.update(write=False, requested_write=False)
    b.store.put(cli.repo_key(b.local), credential)
    (b.local / "wiki/private.md").write_text("Keep local\n")
    assert "Read-only" in sync(pair, b, capsys, refresh=True).out
    assert b.store.get(cli.repo_key(b.local))["requested_write"] is False
    assert git(pair.remote, "rev-parse", "main") == reopened
    assert (b.local / "wiki/private.md").read_text() == "Keep local\n"


@pytest.mark.parametrize("denial", ["policy", "pending", "unauthorized", "forbidden", "unavailable"])
def test_current_denial_stops_before_staging_and_other_identity_still_syncs(managed_pair, capsys, denial):
    pair = managed_pair
    a, b = pair.alpha, pair.beta
    baseline = converged(pair)
    (b.local / "wiki/offline.md").write_text("Retain uncommitted work\n")
    if denial in {"policy", "pending"}:
        b.allowed = False  # Backend-pending and disabled both refuse copy access.
    else:
        b.status = {"unauthorized": 401, "forbidden": 403, "unavailable": 503}[denial]
    output = sync(pair, b, capsys, expected=1)
    assert "awaiting a permission update" in output.err if not b.allowed else f"HTTP {b.status}" in output.err
    assert b.generation == 0
    assert git(b.local, "rev-parse", "HEAD") == baseline
    assert git(b.local, "diff", "--cached", "--name-only") == ""
    assert (b.local / "wiki/offline.md").read_text() == "Retain uncommitted work\n"
    (a.local / "wiki/available.md").write_text("Independent identity can continue\n")
    sync(pair, a, capsys)
    assert git(pair.remote, "show", "main:wiki/available.md") == "Independent identity can continue"
    b.allowed, b.status = True, 200
    sync(pair, b, capsys)
    sync(pair, a, capsys)
    converged(pair)


def test_saved_credentials_are_copy_and_config_specific_and_refresh_is_explicit(managed_pair, capsys):
    pair = managed_pair
    a, b = pair.alpha, pair.beta
    baseline = converged(pair)
    (b.local / "wiki/offline.md").write_text("Keep my edits\n")
    assert "no saved wiki credential" in command(
        pair, a, capsys, "sync", str(b.local), expected=1,
    ).err
    assert git(b.local, "rev-parse", "HEAD") == baseline
    original = b.store.get(cli.repo_key(b.local))
    # A revoked backend token cannot be enforced by a file remote. Qualify the
    # explicit renewal path and identity isolation, without claiming rejection.
    sync(pair, b, capsys, refresh=True)
    renewed = b.store.get(cli.repo_key(b.local))
    assert renewed["token"] != original["token"]
    assert renewed["username"] == "beta" and renewed["requested_write"] is True
    assert a.store.get(cli.repo_key(a.local))["token"] == "synthetic-git-alpha-0"
    sync(pair, a, capsys)
    converged(pair)


def test_discovery_deduplicates_managed_metadata_and_preserves_occupied_destination(managed_pair, capsys):
    pair = managed_pair
    a = pair.alpha
    pair.catalog.append("occupied")
    occupied = a.root / "occupied"
    occupied.mkdir()
    (occupied / "local.txt").write_text("Do not adopt\n")
    output = command(pair, a, capsys, "sync", "--all", "--discover", "--root", str(a.root), "--json", expected=1)
    report = json.loads(output.out)
    assert report["ok"] is False
    assert [(Path(r["directory"]).name, r["status"]) for r in report["copies"]] == [
        ("handbook", "synced"), ("occupied", "failed"),
    ]
    assert "already exists" in report["copies"][1]["error"]
    assert not (a.root / "pilot").exists()  # The differently named managed copy was discovered.
    assert (occupied / "local.txt").read_text() == "Do not adopt\n"
    assert not any(method == "POST" for _, method, _ in pair.calls)
    pair.catalog.remove("occupied")
    output = command(pair, a, capsys, "sync", "--all", "--discover", "--root", str(a.root), "--json")
    assert json.loads(output.out)["ok"] is True


def test_batch_lock_failure_is_per_copy_and_retry_does_not_adopt_unmanaged_repos(managed_pair, capsys):
    pair = managed_pair
    a = pair.alpha
    ordinary = a.root / "ordinary"
    git(a.root, "clone", pair.remote.as_uri(), str(ordinary))
    (ordinary / "local.txt").write_text("An independent Git workflow owns this\n")
    broken = a.root / "broken"
    git(a.root, "clone", pair.remote.as_uri(), str(broken))
    git(broken, "config", "wikihub.server", SERVER)
    (a.local / "wiki/retry.md").write_text("Publish after lock release\n")
    baseline = converged(pair)
    lock = a.local / ".git/wiki-hub-sync.lock"
    with copy_lock(lock):
        output = command(pair, a, capsys, "sync", "--all", "--root", str(a.root), "--json", expected=1)
    report = json.loads(output.out)
    assert [r["status"] for r in report["copies"]] == ["failed", "failed"]
    assert "incomplete Wiki Hub metadata" in report["copies"][0]["error"]
    assert "Another wiki sync" in report["copies"][1]["error"]
    assert git(a.local, "rev-parse", "HEAD") == git(pair.remote, "rev-parse", "main") == baseline
    assert pair.calls == []  # The sync lock covers the permission check too.
    output = command(pair, a, capsys, "sync", "--all", "--root", str(a.root), "--json", expected=1)
    assert [r["status"] for r in json.loads(output.out)["copies"]] == ["failed", "synced"]
    assert lock.exists()
    assert git(pair.remote, "show", "main:wiki/retry.md") == "Publish after lock release"
    assert git(ordinary, "rev-parse", "HEAD") == baseline
    assert git(ordinary, "diff", "--cached", "--name-only") == ""
    assert (ordinary / "local.txt").read_text() == "An independent Git workflow owns this\n"
    sync(pair, pair.beta, capsys)
    converged(pair)


@pytest.mark.parametrize("policy", ["default-driver", "attribute-driver", "union-attribute", "union-default"])
def test_unsupported_merge_policy_refuses_before_publishing_a_chosen_side(managed_pair, capsys, policy):
    pair = managed_pair
    a, b = pair.alpha, pair.beta
    (a.local / "wiki/index.md").write_text("Alpha account\n")
    (b.local / "wiki/index.md").write_text("Beta account\n")
    if policy in {"default-driver", "attribute-driver"}:
        git(b.local, "config", "merge.keep-local.driver", "true")
    if policy == "default-driver":
        git(b.local, "config", "merge.default", "keep-local")
    elif policy in {"attribute-driver", "union-attribute"}:
        info = b.local / ".git/info/attributes"
        info.write_text("wiki/index.md merge=" + ("union" if policy == "union-attribute" else "keep-local") + "\n")
    else:
        git(b.local, "config", "merge.default", "union")
    sync(pair, a, capsys)
    accepted = git(pair.remote, "rev-parse", "main")
    output = sync(pair, b, capsys, expected=1)
    assert "merge" in output.err.lower()
    assert git(pair.remote, "rev-parse", "main") == accepted
    assert git(pair.remote, "show", "main:wiki/index.md") == "Alpha account"
    assert "Beta account" in (b.local / "wiki/index.md").read_text()


def test_zero_merge_exit_with_unresolved_index_never_pushes_or_reports_success(managed_pair, capsys):
    pair = managed_pair
    a, b = pair.alpha, pair.beta
    (a.local / "wiki/index.md").write_text("Alpha account\n")
    (b.local / "wiki/index.md").write_text("Beta account\n")
    sync(pair, a, capsys)
    accepted = git(pair.remote, "rev-parse", "main")
    run = cli.git_run

    def misleading_merge(arguments, directory, *args, **kwargs):
        if "merge" in arguments and "check-attr" not in arguments:
            kwargs["check"] = False
            result = run(arguments, directory, *args, **kwargs)
            assert result.returncode != 0
            result.returncode = 0
            return result
        return run(arguments, directory, *args, **kwargs)

    pair.monkeypatch.setattr(cli, "git_run", misleading_merge)
    output = sync(pair, b, capsys, expected=1)
    assert "incomplete merge" in output.err.lower()
    assert git(pair.remote, "rev-parse", "main") == accepted
    assert git(b.local, "ls-files", "-u")
    assert "Alpha account" in (b.local / "wiki/index.md").read_text()
    assert "Beta account" in (b.local / "wiki/index.md").read_text()


def test_incoming_unsupported_attributes_stop_before_push(managed_pair, capsys):
    pair = managed_pair
    a, b = pair.alpha, pair.beta
    (a.local / ".gitattributes").write_text("*.md merge=union\n")
    (a.local / "wiki/remote.md").write_text("External accepted update\n")
    git(a.local, "add", ".")
    git(a.local, "commit", "-m", "Synthetic external Git update")
    git(a.local, "push", "origin", "HEAD:main")
    accepted = git(pair.remote, "rev-parse", "main")
    (b.local / "wiki/local.md").write_text("Keep unpublished local update\n")
    output = sync(pair, b, capsys, expected=1)
    assert "merge attribute" in output.err
    assert git(pair.remote, "rev-parse", "main") == accepted
    assert (b.local / "wiki/local.md").read_text() == "Keep unpublished local update\n"
    assert (b.local / "wiki/remote.md").read_text() == "External accepted update\n"
    assert "wiki/local.md" not in git(pair.remote, "ls-tree", "-r", "--name-only", "main").splitlines()


@pytest.mark.parametrize("flag", ["--assume-unchanged", "--skip-worktree"])
@pytest.mark.parametrize("role", ["read", "write"])
@pytest.mark.parametrize("refresh", [False, True])
def test_index_flags_cannot_hide_held_local_edits_during_failed_sync(managed_pair, capsys, flag, role, refresh):
    pair = managed_pair
    a, b = pair.alpha, pair.beta
    page = a.local / "wiki/index.md"
    (a.local / ".autocommit-pathspec").write_text(".\n:(exclude)wiki/index.md\n")
    git(a.local, "update-index", flag, "wiki/index.md")
    page.write_text("Held local account\n")
    (b.local / "wiki/index.md").write_text("Accepted remote account\n")
    sync(pair, b, capsys)
    a.role = role
    head = git(a.local, "rev-parse", "HEAD")
    index = (a.local / ".git/index").read_bytes()
    flags = git(a.local, "ls-files", "-v", "wiki/index.md")
    calls = list(pair.calls)
    sync(pair, a, capsys, expected=1, refresh=refresh)
    assert page.read_text() == "Held local account\n"
    assert git(a.local, "rev-parse", "HEAD") == head
    assert (a.local / ".git/index").read_bytes() == index
    assert git(a.local, "ls-files", "-v", "wiki/index.md") == flags
    assert git(a.local, "diff", "--cached", "--name-only") == ""
    assert pair.calls == calls
    assert git(pair.remote, "show", "main:wiki/index.md") == "Accepted remote account"


@pytest.mark.parametrize("flag", ["--assume-unchanged", "--skip-worktree"])
def test_flag_refusal_supports_unusual_index_names_without_clearing_them(managed_pair, capsys, flag):
    pair = managed_pair
    a = pair.alpha
    filename = "wiki/held\naccount.md"
    path = a.local / filename
    path.write_text("Accepted account\n")
    sync(pair, a, capsys)
    git(a.local, "update-index", flag, filename)
    path.write_text("Held account\n")
    output = sync(pair, a, capsys, expected=1)
    assert "assume-unchanged or skip-worktree" in output.err
    assert path.read_text() == "Held account\n"
