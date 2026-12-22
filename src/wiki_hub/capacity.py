"""Bounded, offline qualification of Git-backed synthetic retrieval (no service)."""

import argparse
import hashlib
import json
import math
import os
import platform
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

from .gitstore import ContentError, GitError, GitStore
from .search import Query, SearchIndex, merge

# Safety ceilings, not supported operating sizes or owner-selected targets.
MAX_CORPUS_BYTES = 16 * 1024 * 1024
MAX_FALLBACK_BYTES = 64 * 1024 * 1024
LIMIT_METRICS = ("index_build_ms", "rebuild_ms", "indexed_p95_ms", "fallback_p95_ms", "state_file_bytes")


@dataclass(frozen=True)
class Profile:
    documents: int
    bytes_per_document: int
    queries: int
    fallback_queries: int
    result_limit: int

    def validate(self):
        for name, low, high in (("documents", 1, 2048), ("bytes_per_document", 256, 65536),
                                ("queries", 1, 1000), ("fallback_queries", 0, 100), ("result_limit", 1, 30)):
            value = getattr(self, name)
            if type(value) is not int or not low <= value <= high:
                raise ValueError(f"{name} must be an integer from {low} to {high}")
        if self.documents * self.bytes_per_document > MAX_CORPUS_BYTES:
            raise ValueError("corpus exceeds the 16 MiB safety ceiling")
        if (self.documents * self.fallback_queries > 10000
                or self.documents * self.bytes_per_document * self.fallback_queries > MAX_FALLBACK_BYTES):
            raise ValueError("fallback exceeds 10000 document reads or 64 MiB of cumulative source reads")


def validate_limits(profile, limits):
    profile.validate()
    for name, maximum in limits.items():
        if name not in LIMIT_METRICS or type(maximum) not in (int, float) or not math.isfinite(maximum) or maximum < 0:
            raise ValueError("limits must name supported metrics and contain finite nonnegative numbers")
        if name == "fallback_p95_ms" and not profile.fallback_queries:
            raise ValueError("fallback_p95_ms requires fallback_queries greater than zero")


@contextmanager
def offline_environment(root):
    """Isolate Git from inherited repositories, configuration, credentials and transports.

    This command is sequential; its temporary environment must not wrap other threads.
    """
    previous = dict(os.environ)
    safe = {name: previous[name] for name in ("PATH", "SYSTEMROOT", "SystemRoot", "WINDIR") if name in previous}
    home = root / "home"
    home.mkdir()
    safe.update(HOME=str(home), USERPROFILE=str(home), XDG_CONFIG_HOME=str(home),
                GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_SYSTEM=os.devnull, GIT_CONFIG_GLOBAL=os.devnull,
                GIT_ATTR_NOSYSTEM="1", GIT_ALLOW_PROTOCOL="", GIT_TERMINAL_PROMPT="0",
                GIT_AUTHOR_DATE="2000-01-01T00:00:00Z", GIT_COMMITTER_DATE="2000-01-01T00:00:00Z",
                TMPDIR=str(root), TMP=str(root), TEMP=str(root))
    try:
        os.environ.clear()
        os.environ.update(safe)
        yield
    finally:
        os.environ.clear()
        os.environ.update(previous)


def source_identity():
    # Git status/diff may execute source-local fsmonitor or clean-filter helpers.
    # Hash executing files passively; a checkout's HEAD is not their identity.
    package = Path(__file__).resolve().parent
    return {"sha256": {name: hashlib.sha256((package / name).read_bytes()).hexdigest()
                       for name in ("capacity.py", "gitstore.py", "search.py")},
            "commit": None, "tree": None, "dirty": None}


def usage():
    try:
        import resource
    except ImportError:
        return None
    own, children = resource.getrusage(resource.RUSAGE_SELF), resource.getrusage(resource.RUSAGE_CHILDREN)
    return {"self_cpu_s": own.ru_utime + own.ru_stime,
            "children_cpu_s": children.ru_utime + children.ru_stime,
            "self_peak_rss_bytes": own.ru_maxrss * (1 if sys.platform == "darwin" else 1024)
            if sys.platform in ("linux", "darwin") else None}


def file_bytes(root):
    return sum(path.stat().st_size for path in root.rglob("*") if path.is_file())


def document(number, size):
    prefix = f"# Synthetic record{number:08d}\n\ncapacity marker record{number:08d}.\n"
    filler = "synthetic bounded filler text.\n"
    return (prefix + (filler * (size // len(filler) + 1))[:size - len(prefix)]).encode("ascii")


def query_case(number, profile):
    target = (number // 4) % profile.documents
    path = f"{'wiki' if target % 2 == 0 else 'reference'}/record{target:08d}.md"
    return ((f"record{target:08d}", 1, path, "identifier"),
            ("synthetic", min(profile.documents, profile.result_limit), None, "common"),
            ('"capacity marker" -absenttoken', min(profile.documents, profile.result_limit), None, "phrase_exclusion"),
            ("missingtoken", 0, None, "miss"))[number % 4]


def timed(operation):
    start = time.perf_counter()
    result = operation()
    return result, (time.perf_counter() - start) * 1000


def queries(index, git, repo, revision, profile, count, fallback=False):
    samples, cases, modes, returned = [], {}, {}, 0
    for number in range(count):
        text, expected, path, case = query_case(number, profile)

        def execute(text=text):
            query = Query(text)
            if fallback:
                outcome, mode = index.fallback(git, repo, revision, query, profile.result_limit)
            else:
                outcome, mode = index.search(git, repo, revision, query, profile.result_limit), "disk"
            match, hits = merge({"synthetic": outcome}, query, profile.result_limit)
            if match != "all":
                raise ContentError("Synthetic query unexpectedly used partial matching")
            return hits, mode

        (hits, mode), elapsed = timed(execute)
        if (len(hits) != expected or any(hit["revision"] != revision for hit in hits)
                or (path is not None and [hit["path"] for hit in hits] != [path])):
            raise ContentError("Synthetic query returned unexpected accepted-content results")
        samples.append(elapsed)
        cases[case] = cases.get(case, 0) + 1
        modes[mode] = modes.get(mode, 0) + 1
        returned += len(hits)
    return {"count": count, "cases": cases, "modes": modes, "returned_hits": returned,
            "elapsed_ms": sum(samples), "min_ms": min(samples) if samples else None,
            "mean_ms": statistics.mean(samples) if samples else None,
            "p50_ms": statistics.median(samples) if samples else None,
            "p95_ms": sorted(samples)[math.ceil(0.95 * count) - 1] if samples else None,
            "max_ms": max(samples) if samples else None}


def measure(root, profile):
    settings = SimpleNamespace(state_dir=root / "state", workspace_dir=root / "work",
                               forgejo_username="", forgejo_password="")
    git = GitStore(settings, None)  # No Forgejo, remote, service state, LFS or account.
    repo = git.repo("synthetic")
    repo.mkdir()
    template = root / "empty-template"
    template.mkdir()

    def prepare():
        git.run(repo, "init", "--initial-branch=main", f"--template={template}")
        git.run(repo, "config", "user.name", "Synthetic capacity fixture")
        git.run(repo, "config", "user.email", "fixture@example.invalid")
        for number in range(profile.documents):
            directory = repo / ("wiki" if number % 2 == 0 else "reference")
            directory.mkdir(exist_ok=True)
            (directory / f"record{number:08d}.md").write_bytes(document(number, profile.bytes_per_document))
        git.run(repo, "add", "--", ".")
        git.run(repo, "commit", "-m", "Synthetic retrieval corpus")

    _, preparation_ms = timed(prepare)
    revision = git.revision(repo)
    paths = git.list_files(repo, revision)
    sizes, digest = [], hashlib.sha256()
    for path, text in git.texts(repo, paths, revision):
        if text is None:
            raise ContentError("Synthetic accepted corpus was not readable")
        data = text.encode("utf-8")
        sizes.append(len(data))
        digest.update(path.encode() + b"\0" + data + b"\0")
    if len(sizes) != profile.documents or any(size != profile.bytes_per_document for size in sizes):
        raise ContentError("Synthetic accepted corpus did not match the supplied profile")
    index = SearchIndex(settings, "synthetic")

    def build():
        db = index.connect(git, repo, revision)
        try:
            return db.execute("SELECT count(*) FROM pages").fetchone()[0]
        finally:
            db.close()

    count, build_ms = timed(build)
    if count != len(sizes):
        raise ContentError("Index omitted synthetic accepted documents")
    indexed = queries(index, git, repo, revision, profile, profile.queries)
    index.discard()
    fallback = queries(index, git, repo, revision, profile, profile.fallback_queries, fallback=True)
    count, rebuild_ms = timed(build)
    if count != len(sizes):
        raise ContentError("Rebuilt index omitted synthetic accepted documents")
    return {"corpus": {"documents": len(sizes), "utf8_bytes": sum(sizes), "min_document_bytes": min(sizes),
                       "max_document_bytes": max(sizes), "revision": revision,
                       "tree": git.run(repo, "rev-parse", "HEAD^{tree}").decode().strip(),
                       "sha256_path_nul_content_nul": digest.hexdigest(),
                       "wiki_documents": (len(sizes) + 1) // 2, "reference_documents": len(sizes) // 2},
            "preparation_ms": preparation_ms, "index_build_ms": build_ms, "rebuild_ms": rebuild_ms,
            "indexed": indexed, "fallback": fallback,
            "git_version": git.run(repo, "--version").decode().strip(),
            "disk": {"repo_file_bytes": file_bytes(repo), "index_file_bytes": index.path.stat().st_size,
                     "state_file_bytes": file_bytes(root)}}


def qualify(profile, limits=None):
    limits = {} if limits is None else limits
    validate_limits(profile, limits)  # Refuse before allocating state or spawning Git.
    started_at = datetime.now(UTC).isoformat()
    start, before = time.perf_counter(), usage()
    with tempfile.TemporaryDirectory(prefix="wiki-capacity-") as temporary:
        root = Path(temporary).resolve()
        with offline_environment(root):
            identity = source_identity()
            measurements = measure(root, profile)
    after = usage()
    observed = {"index_build_ms": measurements["index_build_ms"], "rebuild_ms": measurements["rebuild_ms"],
                "indexed_p95_ms": measurements["indexed"]["p95_ms"],
                "fallback_p95_ms": measurements["fallback"]["p95_ms"],
                "state_file_bytes": measurements["disk"]["state_file_bytes"]}
    checks = {name: {"maximum": maximum, "observed": observed[name],
                     "pass": observed[name] <= maximum} for name, maximum in limits.items()}
    return {"schema": 1, "status": "measured", "started_at": started_at, "source": identity,
            "runtime": {"python": platform.python_version(), "system": platform.system(),
                        "machine": platform.machine(), "sqlite": sqlite3.sqlite_version},
            "profile": asdict(profile), "concurrency": 1, "measurements": measurements,
            "elapsed_ms": (time.perf_counter() - start) * 1000,
            "resources": {"self_cpu_s": after["self_cpu_s"] - before["self_cpu_s"] if before and after else None,
                          "children_cpu_s": after["children_cpu_s"] - before["children_cpu_s"]
                          if before and after else None,
                          "self_process_lifetime_peak_rss_bytes": after["self_peak_rss_bytes"] if after else None,
                          "children_peak_rss_bytes": None, "disk_peak_bytes": None},
            "scope": "One synthetic committed local Git corpus; SearchIndex APIs; no control-plane acceptance",
            "unqualified": ["ingestion", "extraction", "model/context/provider budgets", "LFS/originals",
                            "live service/API/auth/grants", "concurrent users", "growth/backlog",
                            "host resource budgets", "crash recovery", "corrupt-index recovery"],
            "cleanup": "disposable state removed", "checks": checks,
            "verdict": ("pass" if all(check["pass"] for check in checks.values()) else "fail")
            if checks else "not_evaluated"}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("documents", "bytes-per-document", "queries", "fallback-queries", "result-limit"):
        parser.add_argument("--" + name, type=int, required=True)
    for metric in LIMIT_METRICS:
        parser.add_argument("--max-" + metric.replace("_", "-"), type=float)
    args = vars(parser.parse_args(argv))
    limits = {metric: args.pop("max_" + metric) for metric in LIMIT_METRICS}
    limits = {metric: value for metric, value in limits.items() if value is not None}
    try:
        report = qualify(Profile(**args), limits)
    except (GitError, ContentError, OSError, sqlite3.Error, subprocess.SubprocessError):
        print(json.dumps({"schema": 1, "status": "error", "verdict": "not_evaluated",
                          "error": "Offline Git/search measurement failed; no capacity claim or automatic retry."}))
        return 2
    except ValueError as exc:
        parser.error(str(exc))
    print(json.dumps(report, indent=2, sort_keys=True))
    return 1 if report["verdict"] == "fail" else 0


if __name__ == "__main__":
    sys.exit(main())
