import json
import os
import shlex
import shutil
import socket
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from wiki_hub import capacity
from wiki_hub.gitstore import GitError, GitStore

SMALL = capacity.Profile(documents=4, bytes_per_document=256, queries=8, fallback_queries=4, result_limit=2)


@pytest.mark.parametrize("changes", [
    {"documents": 0}, {"documents": 2049}, {"documents": True},
    {"bytes_per_document": 255}, {"bytes_per_document": 65537},
    {"queries": 0}, {"queries": 1001}, {"fallback_queries": -1}, {"fallback_queries": 101},
    {"result_limit": 0}, {"result_limit": 31},
    {"documents": 2048, "bytes_per_document": 65536},
    {"documents": 2048, "fallback_queries": 5},
    {"documents": 256, "bytes_per_document": 65536, "fallback_queries": 5},
])
def test_profile_refused_before_state_or_git(changes, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Invalid profile allocated disposable state")

    monkeypatch.setattr(capacity.tempfile, "TemporaryDirectory", forbidden)
    with pytest.raises(ValueError):
        capacity.qualify(replace(SMALL, **changes))


@pytest.mark.parametrize("limits", [{"unknown": 1}, {"indexed_p95_ms": float("inf")},
                                    {"index_build_ms": float("nan")}, {"rebuild_ms": -1},
                                    {"state_file_bytes": True}, {"state_file_bytes": "10"}])
def test_invalid_limits_refused(limits):
    with pytest.raises(ValueError):
        capacity.validate_limits(SMALL, limits)


def test_fallback_limit_requires_measuring_fallback():
    with pytest.raises(ValueError, match="requires fallback_queries"):
        capacity.validate_limits(replace(SMALL, fallback_queries=0), {"fallback_p95_ms": 20})


def test_real_offline_corpus_queries_rebuild_and_supplied_limits(tmp_path, monkeypatch):
    # Poison the caller's Git context. It must never touch this existing repository/path.
    outside = tmp_path / "unrelated"
    outside.mkdir()
    marker = outside / "keep.txt"
    marker.write_text("Do not touch")
    monkeypatch.setenv("GIT_DIR", str(outside))
    monkeypatch.setenv("GIT_WORK_TREE", str(outside))
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "core.worktree")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", str(outside))
    monkeypatch.setenv("WIKI_GIT_TOKEN", "unused-synthetic-secret")

    def forbidden_network(*args, **kwargs):
        pytest.fail("Offline qualification attempted a network connection")

    monkeypatch.setattr(socket, "create_connection", forbidden_network)
    original_run, original_measure = GitStore.run, capacity.measure
    roots, commands = [], []

    def guarded_run(self, path, *args, **kwargs):
        assert os.environ["GIT_ALLOW_PROTOCOL"] == ""
        assert "GIT_DIR" not in os.environ and "WIKI_GIT_TOKEN" not in os.environ
        assert self.settings.forgejo_username == self.settings.forgejo_password == ""
        assert args[0] in {"init", "config", "add", "commit", "rev-parse", "ls-tree", "cat-file",
                           "merge-base", "show", "--version"}
        assert self.settings.state_dir.parent in path.parents
        commands.append(args[0])
        return original_run(self, path, *args, **kwargs)

    def record_root(root, profile):
        roots.append(root)
        return original_measure(root, profile)

    monkeypatch.setattr(GitStore, "run", guarded_run)
    monkeypatch.setattr(capacity, "measure", record_root)
    report = capacity.qualify(SMALL, {"state_file_bytes": 0, "indexed_p95_ms": 1e9})
    assert report["status"] == "measured" and report["verdict"] == "fail"
    assert report["checks"]["state_file_bytes"]["pass"] is False
    assert report["checks"]["indexed_p95_ms"]["pass"] is True
    assert set(report["checks"]) == {"state_file_bytes", "indexed_p95_ms"}
    assert report["profile"]["documents"] == 4 and report["concurrency"] == 1
    measured = report["measurements"]
    assert measured["corpus"]["documents"] == 4
    assert measured["corpus"]["utf8_bytes"] == 1024
    assert measured["corpus"]["min_document_bytes"] == measured["corpus"]["max_document_bytes"] == 256
    assert measured["corpus"]["wiki_documents"] == measured["corpus"]["reference_documents"] == 2
    assert len(measured["corpus"]["revision"]) == len(measured["corpus"]["tree"]) == 40
    assert len(measured["corpus"]["sha256_path_nul_content_nul"]) == 64
    for name, count, hits in (("indexed", 8, 10), ("fallback", 4, 5)):
        queries = measured[name]
        assert queries["count"] == count and queries["returned_hits"] == hits
        assert set(queries["cases"]) == {"identifier", "common", "phrase_exclusion", "miss"}
        assert 0 <= queries["min_ms"] <= queries["p50_ms"] <= queries["p95_ms"] <= queries["max_ms"]
        assert queries["elapsed_ms"] >= queries["max_ms"]
    assert measured["indexed"]["modes"] == {"disk": 8}
    assert measured["fallback"]["modes"] == {"memory": 4}
    assert measured["index_build_ms"] > 0 and measured["rebuild_ms"] > 0
    assert measured["disk"]["state_file_bytes"] >= measured["disk"]["repo_file_bytes"] > 1024
    assert report["resources"]["children_peak_rss_bytes"] is None
    assert report["resources"]["disk_peak_bytes"] is None
    unqualified = {"ingestion", "extraction", "model/context/provider budgets", "concurrent users"}
    assert unqualified <= set(report["unqualified"])
    assert set(report["source"]["sha256"]) == {"capacity.py", "gitstore.py", "search.py"}
    assert roots and all(not root.exists() for root in roots)
    assert "cat-file" in commands and "show" in commands
    assert list(outside.iterdir()) == [marker] and marker.read_text() == "Do not touch"
    assert os.environ["GIT_DIR"] == str(outside)


@pytest.mark.parametrize("flags,code,verdict", [([], 0, "not_evaluated"),
                                               (["--max-state-file-bytes", "0"], 1, "fail"),
                                               (["--max-state-file-bytes", "1000000000"], 0, "pass")])
def test_cli_exit_and_verdict_for_only_supplied_limits(capsys, flags, code, verdict):
    assert capacity.main(["--documents", "1", "--bytes-per-document", "256", "--queries", "1",
                          "--fallback-queries", "0", "--result-limit", "1", *flags]) == code
    report = json.loads(capsys.readouterr().out)
    assert report["verdict"] == verdict
    assert set(report["checks"]) == ({"state_file_bytes"} if flags else set())
    assert report["measurements"]["fallback"]["p95_ms"] is None
    assert report["measurements"]["fallback"]["modes"] == {}


def test_cli_rejects_paths_and_missing_workload(capsys, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Unsupported path allocated state")

    monkeypatch.setattr(capacity.tempfile, "TemporaryDirectory", forbidden)
    workload = ["--documents", "1", "--bytes-per-document", "256", "--queries", "1",
                "--fallback-queries", "0", "--result-limit", "1"]
    for args in ([], workload + ["--state-dir", "/unrelated"], workload + ["--profile", "../../private.json"],
                 workload + ["--output", "/unrelated"]):
        with pytest.raises(SystemExit) as result:
            capacity.main(args)
        assert result.value.code == 2
    capsys.readouterr()


@pytest.mark.parametrize("error", [GitError, capacity.ContentError, OSError])
def test_failure_cleans_state_restores_environment_and_does_not_retry(monkeypatch, capsys, error):
    previous, roots = dict(os.environ), []

    def fail(root, profile):
        roots.append(root)
        (root / "partial-state").write_text("synthetic partial state")
        raise error("Synthetic failure with a path that must not enter the report")

    monkeypatch.setattr(capacity, "measure", fail)
    assert capacity.main(["--documents", "1", "--bytes-per-document", "256", "--queries", "1",
                          "--fallback-queries", "0", "--result-limit", "1"]) == 2
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "error" and report["verdict"] == "not_evaluated"
    assert "Synthetic failure" not in json.dumps(report)
    assert len(roots) == 1 and not roots[0].exists()
    assert dict(os.environ) == previous


def test_bad_actual_search_results_cannot_produce_capacity_verdict(monkeypatch):
    monkeypatch.setattr(capacity.SearchIndex, "search", lambda *args, **kwargs: ([], {"sections": 0, "counts": [0]}))
    with pytest.raises(capacity.ContentError, match="unexpected accepted-content"):
        capacity.qualify(SMALL)


def test_query_stats_use_nearest_rank_p95_and_record_actual_fallback_mode(monkeypatch):
    # A recorded mode comes from production fallback(), not a presumed memory/scan label.
    profile = replace(SMALL, documents=1, result_limit=1)
    index = type("Index", (), {"fallback": lambda *args: (([], {"sections": 0, "counts": [0]}), "scan")})()
    monkeypatch.setattr(capacity, "query_case", lambda *args: ("missingtoken", 0, None, "miss"))
    counter = iter(range(20))

    def clock(operation):
        return operation(), next(counter)

    monkeypatch.setattr(capacity, "timed", clock)
    stats = capacity.queries(index, None, None, "a" * 40, profile, 20, fallback=True)
    assert stats["modes"] == {"scan": 20}
    assert stats["p95_ms"] == 18 and stats["p50_ms"] == 9.5 and stats["elapsed_ms"] == 190


@pytest.mark.skipif(os.name == "nt", reason="POSIX fsmonitor executable reproduction")
def test_source_identity_never_executes_checkout_helpers(tmp_path, monkeypatch):
    source = tmp_path / "source"
    package = source / "src/wiki_hub"
    package.mkdir(parents=True)
    for name in ("capacity.py", "gitstore.py", "search.py"):
        shutil.copyfile(Path(capacity.__file__).with_name(name), package / name)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    template = tmp_path / "empty-template"
    template.mkdir()
    subprocess.run(["git", "init", "--initial-branch=main", f"--template={template}", str(source)],
                   check=True, capture_output=True)
    subprocess.run(["git", "-C", str(source), "add", "src"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(source), "-c", "user.name=Synthetic fixture",
                    "-c", "user.email=fixture@example.invalid", "commit", "-m", "Synthetic source"],
                   check=True, capture_output=True)
    marker = tmp_path / "helper-ran"
    hook = tmp_path / "fsmonitor"
    hook.write_text("#!/bin/sh\nprintf ran > " + shlex.quote(str(marker)) + "\nprintf 'synthetic-token\\000'\n")
    hook.chmod(0o700)
    subprocess.run(["git", "-C", str(source), "config", "core.fsmonitor", str(hook)],
                   check=True, capture_output=True)
    monkeypatch.setattr(capacity, "__file__", str(package / "capacity.py"))
    identity = capacity.source_identity()
    assert not marker.exists()
    assert identity["commit"] is identity["tree"] is identity["dirty"] is None
    expected_hash = capacity.hashlib.sha256((package / "capacity.py").read_bytes()).hexdigest()
    assert identity["sha256"]["capacity.py"] == expected_hash


def test_source_identity_is_passive_even_with_repository_metadata(tmp_path, monkeypatch):
    package = tmp_path / "src/wiki_hub"
    package.mkdir(parents=True)
    for name in ("capacity.py", "gitstore.py", "search.py"):
        (package / name).write_text("Synthetic source bytes\n")
    (tmp_path / ".git").mkdir()
    monkeypatch.setattr(capacity, "__file__", str(package / "capacity.py"))

    def forbidden(*args, **kwargs):
        pytest.fail("Source identity executed a repository-configured command")

    monkeypatch.setattr(capacity.subprocess, "run", forbidden)
    identity = capacity.source_identity()
    assert identity["commit"] is identity["tree"] is identity["dirty"] is None
    assert set(identity["sha256"]) == {"capacity.py", "gitstore.py", "search.py"}
