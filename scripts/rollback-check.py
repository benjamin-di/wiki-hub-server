"""Prove that the previous release can read and write state this release has upgraded, and back again."""

import hashlib
import importlib
import io
import json
import subprocess
import sys
import tarfile
import tempfile
import types
from datetime import UTC, datetime
from pathlib import Path

from wiki_hub.search import SearchIndex
from wiki_hub.state import State

ROOT = Path(__file__).resolve().parents[1]
PREVIOUS = "7.0.0"
DESCRIPTION = "What the synthetic wiki covers."


def git(*args):
    return subprocess.check_output(["git", "-C", str(ROOT), *args])


def rows(state):
    with state.connect() as db:
        tables = sorted(row[0] for row in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"))
        return {table: sorted((list(row) for row in db.execute(f'SELECT * FROM "{table}"')),
                              key=json.dumps) for table in tables}


def released_package(root, version):
    revision = git("rev-parse", f"v{version}^{{commit}}").decode().strip()
    with tarfile.open(fileobj=io.BytesIO(git("archive", revision, "src"))) as archive:
        archive.extractall(root / "previous", filter="data")
    package = types.ModuleType("rollback_" + version.replace(".", "_"))
    package.__path__ = [str(root / "previous/src/wiki_hub")]
    sys.modules[package.__name__] = package
    return revision, *(importlib.import_module(f"{package.__name__}.{name}") for name in ("state", "search"))


class Pages:
    """The Git reads an index needs, over one synthetic page."""

    text = "# Passport\n\nThe synthetic passport expires in 2031.\n"

    def list_files(self, repo, revision):
        return ["wiki/passport.md"]

    def blob_ids(self, repo, revision):
        return [("wiki/passport.md", "a" * 40)]

    def texts(self, repo, paths, revision):
        return ((path, self.text) for path in paths)


def check_search(root, released):
    """Each version discards the other's derived index and answers from its own."""
    settings = types.SimpleNamespace(state_dir=root)

    def finds(module):
        found = module.SearchIndex(settings, "starter").search(
            Pages(), None, "b" * 40, module.Query("passport"), 10)
        hits = found[0] if isinstance(found, tuple) else found
        return [hit["path"] for hit in hits] == ["wiki/passport.md"]

    current = sys.modules[SearchIndex.__module__]
    for module in (released, current, released, current):
        assert finds(module)


def check():
    with tempfile.TemporaryDirectory(prefix="wiki-rollback-") as directory:
        root = Path(directory)
        previous, released, released_search = released_package(root, PREVIOUS)
        catalog = root / "catalog"
        prior = released.State(catalog)
        for number, slug in enumerate(("starter", "other", "removed"), 1):
            prior.add_wiki(slug, "Synthetic " + slug, "owner", "synthetic", number)
            prior.ready(slug)
        prior.set_grant("starter", "reader", "read")
        prior.projected("starter", "reader")
        prior.begin_share("starter", "owner", "reader", "none", "revoke")
        prior.set_copy_setting("wiki", "starter", False)
        prior.begin_trash("removed")
        for identifier in ("accepted", "uncertain"):
            prior.add_job(identifier, "starter", "owner", "notes.txt", "synthetic/notes.txt", "",
                          submission_id=identifier, fingerprint="synthetic-input")
        prior.update_job("accepted", "completed", revision="a" * 40)
        prior.update_job("uncertain", "uncertain", candidate_revision="b" * 40)
        before = rows(prior)

        upgraded = State(catalog)
        after = rows(upgraded)
        assert after == {**before, "wikis": [[*row, ""] for row in before["wikis"]]}
        upgraded.set_description("starter", DESCRIPTION)
        # A maintenance run that changed nothing completes without a revision, which is new.
        upgraded.add_job("unchanged", "starter", "owner", "", "", "Check.", kind="maintenance")
        upgraded.update_job("unchanged", "completed")
        before_rollback = rows(upgraded)

        old = released.State(catalog)
        assert rows(old) == before_rollback
        assert old.role("reader", "starter") is None
        assert old.copy_setting("wiki", "starter")["local_copies"] is False
        assert old.wiki("removed")["status"] == "trashing"
        assert old.submission("owner", "starter", "accepted")["revision"] == "a" * 40
        assert old.job("uncertain")["candidate_revision"] == "b" * 40
        assert old.public_job("unchanged")["status"] == "completed"
        old.complete_share("starter", "reader", "revoke")
        old.add_wiki("written-by-previous", "Synthetic", "owner", "synthetic", 9)
        old.ready("written-by-previous")
        old.rename("other", "owner", "Renamed", "Synthetic other")
        old.add_job("old-write", "starter", "owner", "notes.txt", "synthetic/notes.txt", "",
                    submission_id="old-write", fingerprint="old-write-input")
        old.update_job("old-write", "completed", revision="c" * 40)
        after_old_write = rows(old)

        reopened = State(catalog)
        # Opening prunes fully revoked grants, as the previous release also does.
        expected = {**after_old_write, "grants": [row for row in after_old_write["grants"]
                                                  if not (row[2] == "none" and row[3] == 0)]}
        assert rows(reopened) == expected
        assert reopened.wiki("starter")["description"] == DESCRIPTION
        assert reopened.wiki("other")["title"] == "Renamed"
        assert reopened.wiki("written-by-previous")["description"] == ""
        assert reopened.access_operation("revoke")["status"] == "completed"
        assert reopened.job("uncertain")["status"] == "uncertain"
        assert reopened.submission("owner", "starter", "old-write")["revision"] == "c" * 40
        with reopened.connect() as db:
            assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        check_search(root, released_search)
        return {"previous_source": previous, "before": before, "after_old_write": after_old_write}


def main():
    output = ROOT / ".artifacts"
    output.mkdir(exist_ok=True)
    receipt, artifact = output / "rollback-check.json", output / "rollback-evidence.json"
    for stale in (receipt, artifact):
        stale.unlink(missing_ok=True)
    release = json.loads((ROOT / "release/compatibility.json").read_text())
    assert release["state"].get("rollback_versions", [PREVIOUS]) == [PREVIOUS], "Declare and check the same previous release"
    artifact.write_text(json.dumps(check(), indent=2) + "\n")
    receipt.write_text(json.dumps({
        "schema": 1, "source_sha": git("rev-parse", "HEAD").decode().strip(), "previous_version": PREVIOUS,
        "status": "passed", "finished_at": datetime.now(UTC).isoformat(),
        "scenarios": {name: "passed" for name in ("upgrade", "previous-read", "previous-write",
                                                  "controls-preserved", "delivery-journal-preserved")},
        "artifacts": [{"path": ".artifacts/rollback-evidence.json",
                       "sha256": hashlib.sha256(artifact.read_bytes()).hexdigest()}]}, indent=2) + "\n")
    print(f"{PREVIOUS} read and wrote upgraded state, and this release kept both versions' changes.")


if __name__ == "__main__":
    main()
