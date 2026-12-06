import hashlib
import json
import os
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from wiki_hub.gitstore import ContentError, GitError, GitStore


@pytest.fixture
def empty_store(tmp_path):
    if not shutil.which("git-lfs"):
        pytest.skip("Git LFS is required for repository integration tests.")
    remote = tmp_path / "remote.git"
    settings = SimpleNamespace(
        state_dir=tmp_path / "state",
        workspace_dir=tmp_path / "work",
        forgejo_username="test-user",
        forgejo_password="private-test-credential",
        upload_limit=4096,
    )
    forgejo = SimpleNamespace(repository_url=lambda owner, slug: remote.as_uri())
    store = GitStore(settings, forgejo)
    store.run(tmp_path, "init", "--bare", "--initial-branch=main", str(remote))
    wiki = {"slug": "pilot", "title": "Pilot wiki", "repo_owner": "owner"}
    return store, wiki, remote


@pytest.fixture
def setup_store(empty_store):
    store, wiki, remote = empty_store
    store.seed(wiki)
    return store, wiki, remote


def remote_edit(store, remote, filename, content):
    writer = remote.parent / "writer"
    store.run(remote.parent, "clone", remote.as_uri(), str(writer))
    store.run(writer, "config", "user.name", "Test Writer")
    store.run(writer, "config", "user.email", "writer@example.invalid")
    target = writer / filename
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    store.run(writer, "add", "--", filename)
    store.run(writer, "commit", "-m", "Laptop edit")
    store.run(writer, "push", "origin", "HEAD:main")
    return store.revision(writer)


@pytest.mark.parametrize("separator", ["\u0085", "\u2028", "\u2029"])
def test_history_preserves_unicode_separators_inside_commit_titles(setup_store, separator):
    store, wiki, remote = setup_store
    repo = store.repo(wiki["slug"])
    baseline = store.revision(repo)
    title = "Recorded before" + separator + "recorded after — café"
    store.run(repo, "commit", "--allow-empty", "-m", title)
    revision = store.revision(repo)
    store.run(repo, "push", "origin", "HEAD:main")

    history = store.history(wiki)

    assert [entry["revision"] for entry in history] == [revision, baseline]
    assert history[0]["message"] == title
    assert history[0]["date"] == store.run(repo, "show", "-s", "--format=%aI", revision).decode().strip()
    assert store.run(remote, "rev-parse", "main").decode().strip() == revision


def test_history_displays_legacy_message_without_rewriting_accepted_commit(setup_store):
    store, wiki, remote = setup_store
    repo = store.repo(wiki["slug"])
    baseline = store.revision(repo)
    # Historical Git imports can contain undeclared non-UTF-8 messages. Build
    # one directly because `git commit` normally repairs invalid message bytes.
    previous = store.run(repo, "cat-file", "commit", baseline)
    tree, metadata = previous.split(b"\n\n", 1)[0].split(b"\n", 1)
    metadata = tree + b"\nparent " + baseline.encode() + b"\n" + metadata
    original = metadata + b"\n\nLegacy caf\xe9 title\n"
    revision = store.run(repo, "hash-object", "-t", "commit", "-w", "--stdin", input_data=original).decode().strip()
    store.run(repo, "update-ref", "refs/heads/main", revision)
    store.run(repo, "push", "origin", "HEAD:main")

    history = store.history(wiki)

    assert [entry["revision"] for entry in history] == [revision, baseline]
    assert history[0]["message"] == "Legacy caf\ufffd title"
    assert store.run(remote, "cat-file", "commit", revision) == original
    assert store.run(remote, "rev-parse", "main").decode().strip() == revision


def test_seed_retries_a_previously_rejected_initial_push(empty_store, monkeypatch):
    store, wiki, remote = empty_store
    run = store.run

    def reject_push(path, *args, **kwargs):
        if args[0] == "push":
            raise GitError("Test initial push rejected.")
        return run(path, *args, **kwargs)

    monkeypatch.setattr(store, "run", reject_push)
    with pytest.raises(GitError, match="initial push"):
        store.seed(wiki)
    repo = store.repo(wiki["slug"])
    assert store.revision(repo)
    assert not store.run(remote, "rev-parse", "--verify", "main", check=False)
    monkeypatch.setattr(store, "run", run)
    store.seed(wiki)
    assert store.revision(repo) == store.run(remote, "rev-parse", "main").decode().strip()


def test_publish_advances_only_accepted_canonical_tree(setup_store):
    store, wiki, remote = setup_store
    repo, work, base = store.worktree(wiki, "source-one")
    (work / "wiki/source.md").write_text("# A source\n", encoding="utf-8")
    revision = store.publish(wiki, repo, work, base, "test-owner", "source-one")
    assert store.revision(repo) == revision
    assert store.run(remote, "rev-parse", "main").decode().strip() == revision
    assert store.read(repo, "wiki/source.md") == b"# A source\n"
    assert "source-one" in store.run(repo, "log", "-1", "--format=%B").decode()
    store.cleanup(repo, work)
    assert not work.exists()
    assert store.run(repo, "status", "--porcelain") == b""


def test_publish_merges_concurrent_laptop_edits_and_accepted_root_instructions(setup_store):
    store, wiki, remote = setup_store
    repo, work, base = store.worktree(wiki, "source-two")
    (work / "wiki/source.md").write_text("A new source.\n", encoding="utf-8")
    remote_edit(store, remote, "AGENTS.md", "# Updated owner instructions\n")
    revision = store.publish(wiki, repo, work, base, "test-owner", "source-two")
    assert store.read(repo, "wiki/source.md") == b"A new source.\n"
    assert store.run(repo, "show", "HEAD:AGENTS.md") == b"# Updated owner instructions\n"
    assert len(store.run(repo, "rev-list", "--parents", "-1", revision).split()) == 3


@pytest.mark.parametrize("timing", ["before_undo", "before_push"])
def test_undo_ingest_preserves_concurrent_edits_without_merging(setup_store, monkeypatch, timing):
    store, wiki, remote = setup_store
    repo, work, base = store.worktree(wiki, "original")
    (work / "wiki/source.md").write_text("The original ingest.\n")
    revision = store.publish(wiki, repo, work, base, "contributor", "original")
    store.cleanup(repo, work)
    newer = []

    def edit():
        newer.append(remote_edit(store, remote, "wiki/newer.md", "Keep newer accepted work.\n"))

    if timing == "before_undo":
        edit()
    else:
        push = store._push_commit

        def change_before_push(*args, **kwargs):
            edit()
            return push(*args, **kwargs)

        monkeypatch.setattr(store, "_push_commit", change_before_push)
    with pytest.raises(ContentError, match="wiki changed"):
        store.undo_ingest(wiki, revision, "contributor", None, "undo-job")
    assert store.run(remote, "rev-parse", "main").decode().strip() == newer[0]
    repo = store.sync(wiki)
    assert store.read(repo, "wiki/newer.md") == b"Keep newer accepted work.\n"
    assert store.read(repo, "wiki/source.md") == b"The original ingest.\n"
    assert store.run(repo, "merge-base", "--is-ancestor", revision, newer[0]) == b""


@pytest.mark.parametrize("unsafe", ["merged", "root_instructions"])
def test_undo_ingest_refuses_merged_or_root_changing_commits(setup_store, unsafe):
    store, wiki, remote = setup_store
    repo, work, base = store.worktree(wiki, "unsafe")
    (work / "wiki/source.md").write_text("An accepted source.\n")
    if unsafe == "merged":
        remote_edit(store, remote, "wiki/laptop.md", "A separate accepted edit.\n")
        revision = store.publish(wiki, repo, work, base, "contributor", "unsafe")
    else:
        (work / "AGENTS.md").write_text("# Owner instructions\n")
        store.run(work, "add", "--", "wiki/source.md", "AGENTS.md")
        store.run(work, "commit", "-m", "Owner changes source and root instructions")
        revision = store.revision(work)
        store.run(work, "push", "origin", "HEAD:main")
    store.cleanup(repo, work)
    message = "merged work" if unsafe == "merged" else "root instructions"
    with pytest.raises(ContentError, match=message):
        store.undo_ingest(wiki, revision, "contributor", None, "undo-job")
    assert store.run(remote, "rev-parse", "main").decode().strip() == revision
    repo = store.sync(wiki)
    assert store.read(repo, "wiki/source.md") == b"An accepted source.\n"
    assert not [path for path in store.settings.workspace_dir.iterdir() if path.name.startswith("undo-")]


def test_publish_conflict_preserves_job_and_never_overwrites_remote(setup_store):
    store, wiki, remote = setup_store
    repo, work, base = store.worktree(wiki, "conflicting")
    (work / "wiki/index.md").write_text("# Agent version\n", encoding="utf-8")
    accepted = remote_edit(store, remote, "wiki/index.md", "# Laptop version\n")
    with pytest.raises(GitError, match="Git merge failed"):
        store.publish(wiki, repo, work, base, "test-owner", "conflicting")
    assert store.run(remote, "rev-parse", "main").decode().strip() == accepted
    assert store.revision(repo) == base
    assert work.exists()
    assert store.run(work, "ls-files", "-u")
    assert "<<<<<<<" in (work / "wiki/index.md").read_text()


def test_failed_push_leaves_unpublished_commit_out_of_canonical_state(setup_store, monkeypatch):
    store, wiki, remote = setup_store
    repo, work, base = store.worktree(wiki, "failed-push")
    (work / "wiki/private-draft.md").write_text("Unaccepted\n", encoding="utf-8")
    run = store.run

    def reject_push(path, *args, **kwargs):
        if args[0] == "push":
            raise GitError("Test remote rejected push.")
        return run(path, *args, **kwargs)

    monkeypatch.setattr(store, "run", reject_push)
    with pytest.raises(GitError, match="rejected"):
        store.publish(wiki, repo, work, base, "test-owner", "failed-push")
    assert store.revision(repo) == base
    assert store.run(remote, "rev-parse", "main").decode().strip() == base
    assert "wiki/private-draft.md" not in store.list_files(repo)
    assert store.revision(work) != base
    assert (work / "wiki/private-draft.md").read_text() == "Unaccepted\n"


def test_accepted_push_returns_revision_when_canonical_refresh_fails(setup_store, monkeypatch):
    store, wiki, remote = setup_store
    repo, work, base = store.worktree(wiki, "accepted-refresh-failed")
    (work / "wiki/accepted.md").write_text("Accepted remotely\n", encoding="utf-8")
    run = store.run

    def reject_canonical_fetch(path, *args, **kwargs):
        if path == repo and args[0] == "fetch":
            raise GitError("Test refresh temporarily unavailable.")
        return run(path, *args, **kwargs)

    monkeypatch.setattr(store, "run", reject_canonical_fetch)
    revision = store.publish(wiki, repo, work, base, "test-owner", "accepted-refresh-failed")
    assert revision != base
    assert store.revision(repo) == base
    assert store.run(remote, "rev-parse", "main").decode().strip() == revision
    monkeypatch.setattr(store, "run", run)
    assert store.revision(store.sync(wiki)) == revision
    assert store.read(repo, "wiki/accepted.md") == b"Accepted remotely\n"


def test_rollback_creates_new_commit_and_keeps_history(setup_store):
    store, wiki, remote = setup_store
    repo, work, initial = store.worktree(wiki, "published-before-rollback")
    (work / "wiki/index.md").write_text("# Revised\n", encoding="utf-8")
    updated = store.publish(wiki, repo, work, initial, "test-owner", "published-before-rollback")
    store.cleanup(repo, work)
    result = store.rollback(wiki, initial, "test-owner")
    assert result["restored"] == initial
    assert result["revision"] not in {initial, updated}
    assert store.run(repo, "rev-parse", "HEAD^").decode().strip() == updated
    assert store.run(repo, "rev-parse", "HEAD^{tree}") == store.run(repo, "rev-parse", initial + "^{tree}")
    assert not list(store.settings.workspace_dir.iterdir())


def test_failed_rollback_push_preserves_canonical_and_recovery_worktree(setup_store, monkeypatch):
    store, wiki, remote = setup_store
    repo, work, initial = store.worktree(wiki, "before-failed-rollback")
    (work / "wiki/index.md").write_text("# Accepted\n", encoding="utf-8")
    updated = store.publish(wiki, repo, work, initial, "test-owner", "before-failed-rollback")
    store.cleanup(repo, work)
    run = store.run

    def reject_push(path, *args, **kwargs):
        if args[0] == "push":
            raise GitError("Test remote rejected rollback.")
        return run(path, *args, **kwargs)

    monkeypatch.setattr(store, "run", reject_push)
    with pytest.raises(GitError, match="rejected rollback"):
        store.rollback(wiki, initial, "test-owner")
    assert store.revision(repo) == updated
    assert store.read(repo, "wiki/index.md") == b"# Accepted\n"
    assert store.run(remote, "rev-parse", "main").decode().strip() == updated
    retained = list(store.settings.workspace_dir.iterdir())
    assert len(retained) == 1
    assert retained[0].name.startswith("rollback-")


def test_accepted_rollback_returns_revision_even_when_cleanup_needs_retry(setup_store, monkeypatch):
    store, wiki, remote = setup_store
    initial = store.revision(store.repo(wiki["slug"]))

    def failed_cleanup(*args):
        raise GitError("Test cleanup unavailable.")

    monkeypatch.setattr(store, "cleanup", failed_cleanup)
    result = store.rollback(wiki, initial, "test-owner")
    assert result["revision"] != initial
    assert store.run(remote, "rev-parse", "main").decode().strip() == result["revision"]
    assert list(store.settings.workspace_dir.iterdir())


def test_lfs_source_roundtrip_fetches_verified_bytes_without_dirtying_canonical(setup_store):
    store, wiki, remote = setup_store
    repo, work, base = store.worktree(wiki, "document")
    original = b"%PDF-1.7\n\x00\xffpreserved original document\n"
    (work / "raw/source.pdf").write_bytes(original)
    (work / "wiki/source.md").write_text("Source: raw/source.pdf\n", encoding="utf-8")
    store.publish(wiki, repo, work, base, "test-owner", "document")
    pointer = store.read(repo, "raw/source.pdf")
    digest = hashlib.sha256(original).hexdigest()
    assert pointer.startswith(b"version https://git-lfs.github.com/spec/v1\n")
    assert digest.encode() in pointer
    store.cleanup(repo, work)
    # Remove only this fixture's cache to prove that download uses remote LFS storage.
    shutil.rmtree(repo / ".git/lfs/objects")
    downloaded = store.original(wiki, "raw/source.pdf")
    assert downloaded.read_bytes() == original
    assert downloaded.parent != repo / "raw"
    assert store.run(repo, "status", "--porcelain") == b""


@pytest.mark.parametrize("invalid", ["root-staged", "symlink", "large", "encoding", "deleted-root"])
def test_validation_rejects_unsafe_changed_content(setup_store, invalid, tmp_path):
    store, wiki, remote = setup_store
    repo, work, base = store.worktree(wiki, "invalid")
    if invalid == "root-staged":
        (work / "AGENTS.md").write_text("Replaced instructions\n", encoding="utf-8")
        store.run(work, "add", "AGENTS.md")
    elif invalid == "symlink":
        (work / "wiki/link.md").symlink_to(tmp_path / "outside")
    elif invalid == "large":
        (work / "wiki/large.md").write_bytes(b"x" * (store.settings.upload_limit + 1))
    elif invalid == "encoding":
        (work / "wiki/encoding.md").write_bytes(b"\xff\xfe")
    else:
        (work / "AGENTS.md").unlink()
    with pytest.raises(ContentError):
        store.publish(wiki, repo, work, base, "test-owner", "invalid")
    assert store.revision(repo) == base
    assert work.exists()


def test_cleanup_cannot_remove_a_directory_outside_application_workspaces(setup_store, tmp_path):
    store, wiki, remote = setup_store
    unrelated = tmp_path / "unrelated"
    unrelated.mkdir()
    with pytest.raises(ContentError, match="application worktrees"):
        store.cleanup(store.repo(wiki["slug"]), unrelated)
    assert unrelated.exists()


def test_git_askpass_never_sends_credentials_to_a_repository_supplied_host(setup_store):
    store, wiki, remote = setup_store
    environment = {**os.environ, "WIKI_GIT_USER": "fixture-user", "WIKI_GIT_PASSWORD": "synthetic-secret",
                   "WIKI_GIT_USERNAME": "fixture-user", "WIKI_GIT_TOKEN": "synthetic-secret",
                   "WIKI_GIT_ALLOWED_URLS": json.dumps(["https://git.example.test"])}
    denied = subprocess.run([str(store.askpass), "Password for 'https://untrusted.example.test/data': "],
                            env=environment, capture_output=True, text=True)
    assert denied.returncode != 0
    assert "synthetic-secret" not in denied.stdout + denied.stderr
    allowed = subprocess.run([str(store.askpass), "Password for 'https://fixture-user@git.example.test/repo': "],
                             env=environment, capture_output=True, text=True)
    assert allowed.returncode == 0 and allowed.stdout.strip() == "synthetic-secret"


def test_git_askpass_is_posix_sh_and_enforces_origin_and_port_normalization(setup_store):
    store, _, _ = setup_store
    script = store.askpass.read_text(encoding="utf-8")
    assert script.startswith("#!/bin/sh\n")
    assert "python" not in script.lower()
    env = {
        **os.environ,
        "WIKI_GIT_USERNAME": "fixture-user",
        "WIKI_GIT_TOKEN": "synthetic-secret",
        "WIKI_GIT_ALLOWED_URLS": json.dumps(["https://Git.Example.Test:443/prefix", "http://local.example.test:80"]),
    }
    for prompt, expected in (
        ("Username for 'https://git.example.test/a/repo.git': ", "fixture-user"),
        ("Password for 'https://user@GIT.EXAMPLE.TEST:443/a/repo.git': ", "synthetic-secret"),
        ("Username for 'http://local.example.test/a/repo.git': ", "fixture-user"),
        ("Password for 'http://local.example.test:80/a/repo.git': ", "synthetic-secret"),
    ):
        result = subprocess.run([str(store.askpass), prompt], env=env, capture_output=True, text=True)
        assert result.returncode == 0, (prompt, result.stderr)
        assert result.stdout == expected + "\n"
    for bad_prompt in (
        "Password for 'https://untrusted.example.test/repo': ",
        "Password for 'http://git.example.test/repo': ",
        "Password for 'https://git.example.test:444/repo': ",
        "Password for 'https://git.example.test.untrusted.example/repo': ",
        "Password for 'https://git.example.test@untrusted.example/repo': ",
        "Password for 'file:///local/path': ",
        "Enter your password",
        "Password for 'https://git.example.test/repo'\n: ",
    ):
        denied = subprocess.run([str(store.askpass), bad_prompt], env=env, capture_output=True, text=True)
        assert denied.returncode != 0, bad_prompt
        assert "synthetic-secret" not in denied.stdout + denied.stderr
        assert "fixture-user" not in denied.stdout + denied.stderr
    empty_env = {**env, "WIKI_GIT_ALLOWED_URLS": json.dumps([])}
    denied = subprocess.run(
        [str(store.askpass), "Password for 'https://git.example.test/repo': "],
        env=empty_env,
        capture_output=True,
        text=True,
    )
    assert denied.returncode != 0
    assert "synthetic-secret" not in denied.stdout + denied.stderr


def test_nested_git_repository_cannot_publish_a_gitlink_as_wiki_content(setup_store):
    store, wiki, remote = setup_store
    repo, work, base = store.worktree(wiki, "nested-repository")
    nested = work / "wiki/embedded"
    store.run(work, "init", str(nested))
    store.run(nested, "config", "user.name", "Fixture")
    store.run(nested, "config", "user.email", "fixture@example.invalid")
    (nested / "note.md").write_text("A nested repository is not a wiki page.\n")
    store.run(nested, "add", "note.md")
    store.run(nested, "commit", "-m", "Synthetic nested repository")
    with pytest.raises(ContentError, match="regular files"):
        store.publish(wiki, repo, work, base, "test-owner", "nested-repository")
    assert store.run(remote, "rev-parse", "main").decode().strip() == base


def test_repository_lfs_override_cannot_redirect_privileged_downloads_or_uploads(setup_store):
    store, wiki, remote = setup_store
    repo = store.repo(wiki["slug"])
    (repo / ".lfsconfig").write_text(
        "[lfs]\nurl = https://untrusted.example.test/objects\n"
        "pushurl = https://untrusted.example.test/upload\n"
        "[remote \"origin\"]\nlfsurl = https://untrusted.example.test/remote\n"
    )
    store.forgejo.repository_url = lambda owner, slug: f"https://git.example.test/{owner}/{slug}.git"
    output = store.lfs(repo, wiki, "env").decode()
    assert "Endpoint=https://git.example.test/owner/pilot.git/info/lfs" in output
    assert "untrusted.example.test" not in output


def test_large_existing_original_download_uses_bounded_application_memory(setup_store):
    import tracemalloc

    store, wiki, remote = setup_store
    writer = remote.parent / "bulk-writer"
    store.run(remote.parent, "clone", remote.as_uri(), str(writer))
    store.run(writer, "config", "user.name", "Bulk source fixture")
    store.run(writer, "config", "user.email", "fixture@example.invalid")
    store.run(writer, "lfs", "install", "--local", "--skip-smudge", "--skip-repo")
    (writer / "raw").mkdir(exist_ok=True)
    block = bytes(range(256)) * 4096
    original = writer / "raw/large.bin"
    expected = hashlib.sha256()
    with original.open("wb") as stream:
        for _ in range(33):
            stream.write(block)
            expected.update(block)
    store.run(writer, "add", "raw/large.bin")
    store.run(writer, "commit", "-m", "Bulk original exceeding source submission limit")
    store.lfs(writer, wiki, "push", "origin", "HEAD")
    store.run(writer, "push", "origin", "HEAD:main")
    repo = store.repo(wiki["slug"])
    tracemalloc.start()
    try:
        downloaded = store.original(wiki, "raw/large.bin")
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 8 * 1024 * 1024
    assert downloaded.stat().st_size == 33 * len(block)
    with downloaded.open("rb") as stream:
        assert hashlib.file_digest(stream, "sha256").hexdigest() == expected.hexdigest()
    assert store.run(repo, "status", "--porcelain") == b""


@pytest.mark.parametrize("failure", ["mismatch", "backend"])
def test_failed_original_transfer_keeps_verified_file_and_removes_temporary_bytes(setup_store, monkeypatch, failure):
    store, wiki, _remote = setup_store
    repo, work, base = store.worktree(wiki, "verified-original")
    original = b"Exact original evidence\x00\xff\n"
    (work / "raw/source.bin").write_bytes(original)
    (work / "wiki/source.md").write_text("[Original](../raw/source.bin)\n")
    store.publish(wiki, repo, work, base, "test-owner", "verified-original")
    store.cleanup(repo, work)
    verified = store.original(wiki, "raw/source.bin")

    def failed(*_args, output_file, **_kwargs):
        output_file.write(b"partial or corrupt source")
        if failure == "backend":
            raise GitError("Synthetic failed source transfer")
        return b""

    monkeypatch.setattr(store, "lfs", failed)
    with pytest.raises((GitError, ContentError)):
        store.original(wiki, "raw/source.bin")
    assert verified.read_bytes() == original
    assert list(verified.parent.iterdir()) == [verified]


def test_git_commands_bound_packing_memory(empty_store):
    store, _wiki, remote = empty_store
    assert store.run(remote, "config", "--get", "pack.threads").strip() == b"2"
    assert store.run(remote, "config", "--get", "core.bigFileThreshold").strip() == b"16m"


def test_seed_keeps_title_and_purpose_literal_without_changing_existing_history(empty_store):
    store, wiki, _ = empty_store
    wiki["title"] = "<script>Title</script> [link](https://git.example.test)"
    store.seed(wiki, "# Purpose\n[link](https://git.example.test)")
    repo = store.repo(wiki["slug"])
    content = store.read(repo, "wiki/index.md").decode()
    assert "\\<script\\>" in content and "\\[link\\]" in content
    assert "Purpose: \\# Purpose" in content
    revision = store.revision(repo)
    store.seed(wiki, "Do not replace the existing purpose")
    assert store.revision(repo) == revision
    assert set(store.list_files(repo)) == {"AGENTS.md", ".gitattributes", "wiki/index.md"}


def accepted_file(store, wiki, path, data):
    """Emulate an owner push, which is outside ingest admission."""
    repo = store.sync(wiki)
    target = repo / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    store.run(repo, "add", "--", path)
    store.run(repo, "commit", "-m", "Synthetic owner content")
    store.lfs(repo, wiki, "push", "origin", "HEAD")
    store.run(repo, "push", "origin", "HEAD:main")
    return store.revision(repo)


def track_transfers(store, monkeypatch):
    events = []
    run, lfs = store.run, store.lfs

    def record_run(path, *args, **kwargs):
        if args[0] == "push":
            events.append("ref")
        return run(path, *args, **kwargs)

    def record_lfs(path, wiki, *args, **kwargs):
        if args[0] == "push":
            events.append("lfs")
        return lfs(path, wiki, *args, **kwargs)

    monkeypatch.setattr(store, "run", record_run)
    monkeypatch.setattr(store, "lfs", record_lfs)
    return events


@pytest.mark.parametrize("kind", ["ordinary", "pointer", "hydrated", "text", "non-utf8"])
def test_small_ingest_preserves_unchanged_accepted_content(setup_store, kind):
    store, wiki, remote = setup_store
    path = "raw/large.bin" if kind in {"pointer", "hydrated"} else "output/large.pdf"
    if kind in {"text", "non-utf8"}:
        path = "reference/old.txt"
    payload = b"\xff" if kind == "non-utf8" else b"x" * (store.settings.upload_limit + 1)
    accepted_file(store, wiki, path, payload)
    repo, work, base = store.worktree(wiki, "small")
    if kind == "hydrated":
        (work / path).write_bytes(payload)
    (work / "wiki/new.md").write_text("Small unrelated content.\n")
    revision = store.publish(wiki, repo, work, base, "owner", "small")
    assert store.run(remote, "rev-parse", "main").decode().strip() == revision
    assert store.run(work, "rev-parse", "HEAD:" + path) == store.run(work, "rev-parse", base + ":" + path)


@pytest.mark.parametrize("lfs", [False, True])
@pytest.mark.parametrize("action", ["new", "modify", "rename", "copy", "mode"])
def test_oversized_job_file_refuses_before_transfer(setup_store, monkeypatch, lfs, action):
    store, wiki, remote = setup_store
    directory = "raw" if lfs else "output"
    path = directory + "/large.bin"
    payload = b"x" * (store.settings.upload_limit + 2)
    if action != "new":
        accepted_file(store, wiki, path, payload)
    repo, work, base = store.worktree(wiki, "incoming")
    target = work / path
    if action in {"rename", "copy"}:
        path = directory + "/new.bin"
        (work / path).write_bytes(target.read_bytes())
        if action == "rename":
            target.unlink()
    elif action == "mode":
        target.chmod(0o755)
    else:
        target.write_bytes(payload if action == "new" else payload[:-1])
    events, prepared = track_transfers(store, monkeypatch), []
    with pytest.raises(ContentError, match=rf"{path}: \d+ bytes exceeds the 4096-byte limit"):
        store.publish(wiki, repo, work, base, "owner", "incoming", prepared.append)
    assert events == prepared == []
    assert store.run(remote, "rev-parse", "main").decode().strip() == base


@pytest.mark.parametrize("lfs", [False, True])
@pytest.mark.parametrize("extra", [0, 1])
def test_committed_payload_size_boundary(setup_store, monkeypatch, lfs, extra):
    store, wiki, remote = setup_store
    repo, work, base = store.worktree(wiki, "boundary")
    path = ("raw" if lfs else "output") + "/payload.bin"
    size = store.settings.upload_limit + extra
    if lfs:
        data = ("version https://git-lfs.github.com/spec/v1\noid sha256:" + "a" * 64 + f"\nsize {size}\n").encode()
    else:
        data = b"x" * size
    oid = store.run(work, "hash-object", "-w", "--stdin", input_data=data).decode().strip()
    store.run(work, "update-index", "--add", "--cacheinfo", f"100644,{oid},{path}")
    store.run(work, "commit", "-m", "Synthetic committed payload")
    events = track_transfers(store, monkeypatch)
    # A bounded pointer can proceed to the normal LFS transfer; this test does
    # not need an object download or fabricated local LFS cache.
    monkeypatch.setattr(store, "lfs", lambda *_args, **_kwargs: events.append("lfs"))
    if extra:
        with pytest.raises(ContentError, match=rf"{path}: {size} bytes exceeds the 4096-byte limit"):
            store._push_commit(wiki, repo, work, base)
        assert events == []
        assert store.run(remote, "rev-parse", "main").decode().strip() == base
    else:
        store._push_commit(wiki, repo, work, base)
        assert events == ["lfs", "ref"]


@pytest.mark.parametrize("kind", ["large", "non-utf8"])
def test_concurrent_owner_content_is_not_ingest_admission(setup_store, kind):
    store, wiki, remote = setup_store
    repo, work, base = store.worktree(wiki, "concurrent")
    (work / "wiki/new.md").write_text("Small edit\n")
    path, data = ("output/remote.bin", b"x" * 4097) if kind == "large" else ("reference/remote.txt", b"\xff")
    accepted_file(store, wiki, path, data)
    revision = store.publish(wiki, repo, work, base, "owner", "concurrent")
    assert store.run(remote, "rev-parse", "main").decode().strip() == revision
    assert len(store.run(work, "rev-list", "--parents", "-1", "HEAD").split()) == 3
    assert store.read(repo, path) == data


@pytest.mark.parametrize("problem", ["symlink", "gitlink", "hidden", "root-file"])
def test_concurrent_tree_safety_refuses_before_transfer(setup_store, monkeypatch, problem):
    store, wiki, remote = setup_store
    repo, work, base = store.worktree(wiki, "unsafe")
    (work / "wiki/new.md").write_text("Small edit\n")
    path, mode, data = {
        "symlink": ("output/link", "120000", b"/outside"),
        "gitlink": ("output/nested", "160000", None),
        "hidden": ("output/.hidden", "100644", b"data"),
        "root-file": ("output", "100644", b"not a folder"),
    }[problem]
    oid = (base if data is None else
           store.run(repo, "hash-object", "-w", "--stdin", input_data=data).decode().strip())
    store.run(repo, "update-index", "--add", "--cacheinfo", f"{mode},{oid},{path}")
    store.run(repo, "commit", "-m", "Synthetic unsafe owner push")
    store.run(repo, "push", "origin", "HEAD:main")
    latest = store.revision(repo)
    events, prepared = track_transfers(store, monkeypatch), []
    with pytest.raises(ContentError):
        store.publish(wiki, repo, work, base, "owner", "unsafe", prepared.append)
    assert events == prepared == []
    assert store.run(remote, "rev-parse", "main").decode().strip() == latest


def test_post_merge_citation_checks_precede_transfer(setup_store, monkeypatch):
    store, wiki, remote = setup_store
    accepted_file(store, wiki, "reference/old.txt", b"Original evidence\n")
    repo, work, base = store.worktree(wiki, "citation")
    (work / "wiki/new.md").write_text("Source: reference/old.txt\n")
    (repo / "reference/old.txt").unlink()
    store.run(repo, "add", "-u")
    store.run(repo, "commit", "-m", "Synthetic owner evidence deletion")
    store.run(repo, "push", "origin", "HEAD:main")
    latest = store.revision(repo)
    events = track_transfers(store, monkeypatch)
    with pytest.raises(ContentError, match="citation does not resolve"):
        store.publish(wiki, repo, work, base, "owner", "citation")
    assert events == []
    assert store.run(remote, "rev-parse", "main").decode().strip() == latest


def test_publication_uses_validated_revision_even_if_prepared_moves_head(setup_store):
    store, wiki, remote = setup_store
    repo, work, base = store.worktree(wiki, "exact")
    (work / "wiki/new.md").write_text("Validated content\n")

    def prepared(revision):
        (work / "wiki/later.md").write_text("Unvalidated later work\n")
        store.run(work, "add", "wiki/later.md")
        store.run(work, "commit", "-m", "Later work")

    revision = store.publish(wiki, repo, work, base, "owner", "exact", prepared)
    assert store.run(remote, "rev-parse", "main").decode().strip() == revision
    assert "wiki/later.md" not in store.list_files(repo)


def test_empty_filter_attribute_and_unusual_path_remain_supported(setup_store):
    store, wiki, _ = setup_store
    accepted_file(store, wiki, ".gitattributes", b"raw/** filter=lfs diff=lfs merge=lfs -text\noutput/** filter=\n")
    repo, work, base = store.worktree(wiki, "attributes")
    path = "output/space\tand\nline.bin"
    (work / path).write_bytes(b"Ordinary content")
    store.publish(wiki, repo, work, base, "owner", "attributes")
    assert store.read(repo, path) == b"Ordinary content"


@pytest.mark.parametrize("extra", [0, 1])
def test_file_replaced_by_directory_admits_only_new_descendants(setup_store, monkeypatch, extra):
    store, wiki, remote = setup_store
    accepted_file(store, wiki, "output/topic", b"Old artifact")
    repo, work, base = store.worktree(wiki, "replacement")
    (work / "output/topic").unlink()
    (work / "output/topic").mkdir()
    path = "output/topic/new.txt"
    (work / path).write_bytes(b"x" * (store.settings.upload_limit + extra))
    # Exercise committed admission independently of the working-input check.
    store.run(work, "add", "--all", "--", "output")
    store.run(work, "commit", "-m", "Synthetic file-to-directory replacement")
    events = track_transfers(store, monkeypatch)
    if extra:
        with pytest.raises(ContentError, match="output/topic/new.txt: 4097 bytes exceeds the 4096-byte limit"):
            store._push_commit(wiki, repo, work, base)
        assert events == []
        assert store.run(remote, "rev-parse", "main").decode().strip() == base
    else:
        revision = store._push_commit(wiki, repo, work, base)
        assert store.run(remote, "rev-parse", "main").decode().strip() == revision
        assert store.read(repo, path) == b"x" * store.settings.upload_limit


def test_rollback_refuses_concurrent_head_change_without_merging(setup_store, monkeypatch):
    store, wiki, remote = setup_store
    v1 = accepted_file(store, wiki, "wiki/page.md", b"v1\n")
    accepted_file(store, wiki, "wiki/page.md", b"v2\n")

    original_worktree = store.worktree
    concurrent_head = []

    def worktree_with_concurrent_push(slug, name):
        result = original_worktree(slug, name)
        concurrent_head.append(accepted_file(store, wiki, "wiki/other.md", b"concurrent\n"))
        return result

    monkeypatch.setattr(store, "worktree", worktree_with_concurrent_push)
    with pytest.raises(ContentError, match="changed during publication"):
        store.rollback(wiki, v1, "owner", job_id="rb1")
    assert len(concurrent_head) == 1
    assert store.run(remote, "rev-parse", "main").decode().strip() == concurrent_head[0]
