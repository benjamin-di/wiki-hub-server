"""Check catalog compatibility and the forward-only Drive release contract."""

import hashlib
import importlib
import io
import json
import subprocess
import sys
import tarfile
import tempfile
import types
from pathlib import Path

from wiki_hub.config import Settings
from wiki_hub.drive import Drive
from wiki_hub.state import State, UploadGrant

ROOT = Path(__file__).resolve().parents[1]
PREVIOUS = "5.4.0"
PRE_ONBOARDING = "5.1.0"
FILING_COLUMNS = ("placement", "filed_path", "filing_note", "bundle_name")
DRIVE_JOB_DEFAULTS = [None, None, 0, None]


def git(*args):
    return subprocess.check_output(["git", "-C", str(ROOT), *args])


def rows(state):
    with state.connect() as db:
        tables = sorted(row[0] for row in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"))
        return {table: sorted((list(row) for row in db.execute(f'SELECT * FROM "{table}"')),
                              key=json.dumps) for table in tables}


def released_state(root, version):
    revision = git("rev-parse", f"v{version}^{{commit}}").decode().strip()
    with tarfile.open(fileobj=io.BytesIO(git("archive", revision, "src"))) as archive:
        archive.extractall(root / "previous", filter="data")
    package = types.ModuleType("rollback_" + version.replace(".", "_"))
    package.__path__ = [str(root / "previous/src/wiki_hub")]
    sys.modules[package.__name__] = package
    return revision, importlib.import_module(package.__name__ + ".state")


def check_starter_rollback():
    with tempfile.TemporaryDirectory(prefix="wiki-rollback-") as directory:
        root = Path(directory)
        previous, released = released_state(root, PRE_ONBOARDING)
        PreviousState = released.State
        assert not hasattr(PreviousState, "claim_starter_wiki"), "Expected the pre-onboarding release"
        prior = PreviousState(root / "catalog")
        prior.add_wiki("starter", "Synthetic starter", "owner", "synthetic", 1)
        prior.ready("starter")
        prior.change_short_name("starter", "owner", "renamed", "starter", 0)
        prior.set_grant("starter", "reader", "read")
        prior.projected("starter", "reader")
        prior.begin_share("starter", "owner", "reader", "none", "revoke")
        prior.set_copy_setting("wiki", "starter", False)
        source = root / "original.txt"
        source.write_bytes(b"Synthetic retained source\n")
        for identifier in ("accepted", "uncertain"):
            prior.add_job(identifier, "starter", "owner", source.name, str(source), "",
                          submission_id=identifier, fingerprint="synthetic-input")
        prior.update_job("accepted", "completed", revision="a" * 40)
        prior.update_job("uncertain", "uncertain", candidate_revision="b" * 40)
        prior.add_wiki("removed", "Synthetic trash", "owner", "synthetic", 2)
        prior.ready("removed")
        prior.begin_trash("removed")
        prior.add_wiki("transferred", "Synthetic transfer", "former-person", "synthetic", 4)
        prior.ready("transferred")
        prior.begin_ownership("prior-transfer", "transferred", "former-person", "recipient",
                              "former-person", 0, "target-storage")
        prior.complete_ownership("prior-transfer")
        for slug, owner, identifier in (("current-at-upgrade", "owner-at-upgrade", 5),
                                        ("rollback-from-current", "owner-before-rollback", 6)):
            prior.add_wiki(slug, "Synthetic known owner", owner, "synthetic", identifier)
            prior.ready(slug)
        before = rows(prior)
        original_hash = hashlib.sha256(source.read_bytes()).hexdigest()

        upgraded = State(root / "catalog")
        after = rows(upgraded)
        assert set(after) - set(before) == {"starter_wikis", "upload_link_folders", "drive_drops", "drive_ingest_usage"}
        assert after.pop("upload_link_folders") == []
        assert after["jobs"] == [row + [None] * len(FILING_COLUMNS) + DRIVE_JOB_DEFAULTS for row in before["jobs"]]
        after["jobs"] = before["jobs"]
        assert {table: after[table] for table in before} == before
        assert upgraded.starter_wiki("former-person") == {"wiki": None}
        assert upgraded.starter_wiki("owner-before-rollback") == {"wiki": None}
        upgraded.begin_ownership("runtime-transfer", "current-at-upgrade", "owner-at-upgrade", "owner-in-52",
                                  "owner-at-upgrade", 0, "runtime-storage")
        upgraded.complete_ownership("runtime-transfer")
        assert upgraded.starter_wiki("owner-in-52") == {"wiki": None}
        manual = upgraded.claim_creation("manual-in-52", "operator", "created-in-52", "Synthetic manual", "")
        manual = upgraded.creation_backend(manual["wiki"], "synthetic", "observed", 7)
        upgraded.add_wiki(manual["wiki"], "Synthetic manual", "created-in-52", "synthetic", 7, claim=manual)
        upgraded.ready(manual["wiki"])
        assert upgraded.claim_starter_wiki("owner", "General", "Synthetic purpose") == ({"wiki": None}, None)
        starter, claim = upgraded.claim_starter_wiki("new-person", "General", "Synthetic purpose")
        claim = upgraded.creation_backend(starter["wiki"], "synthetic", "observed", 3)
        upgraded.add_wiki(starter["wiki"], "General", "new-person", "synthetic", 3, claim=claim)
        upgraded.ready(starter["wiki"])
        uncertain, _ = upgraded.claim_starter_wiki("uncertain-person", "General", "Synthetic purpose")
        upgraded.creation_backend(uncertain["wiki"], "synthetic-pending", "repository_pending")
        retired, _ = upgraded.claim_starter_wiki("retired-person", "General", "Synthetic purpose")
        upgraded.retire_creation(retired["wiki"])
        grant = UploadGrant("owner", "starter", "original.txt", "", "upload", None, 2000.0)
        upgraded.add_upload_link("synthetic-token", grant, 1000.0)
        before_downgrade = rows(upgraded)

        old = PreviousState(root / "catalog")
        assert rows(old) == before_downgrade
        assert old.resolve_name("starter") == old.resolve_name("renamed") == "starter"
        assert old.role("reader", "starter") is None
        assert old.copy_setting("wiki", "starter")["local_copies"] is False
        assert old.wiki("removed")["status"] == "trashing"
        assert old.submission("owner", "starter", "accepted")["revision"] == "a" * 40
        assert old.job("uncertain")["candidate_revision"] == "b" * 40
        assert old.wiki(starter["wiki"])["owner"] == "new-person"
        assert old.grants(starter["wiki"]) == []
        assert old.creation_claim(uncertain["wiki"])["backend_outcome"] == "repository_pending"
        old.complete_share("starter", "reader", "revoke")
        old.add_job("old-write", "starter", "owner", source.name, str(source), "",
                    submission_id="old-write", fingerprint="old-write-input")
        old.update_job("old-write", "completed", revision="c" * 40)
        old.set_grant("starter", "new-reader", "read")
        old.projected("starter", "new-reader")
        old.begin_trash(starter["wiki"])
        # Genuine released writer, synthetic confirmed backend cleanup only.
        # No first onboarding request occurred for the former owner.
        for slug, owner in (("transferred", None), ("current-at-upgrade", "owner-in-52"),
                            ("rollback-from-current", "owner-before-rollback"), ("manual-in-52", "created-in-52")):
            if owner is not None:
                old.begin_ownership("rollback-" + slug, slug, owner, "rollback-recipient", owner,
                                    old.access_version(slug), "rollback-storage")
                old.complete_ownership("rollback-" + slug)
            old.begin_trash(slug)
            old.lifecycle_status(slug, "trashed")
            old.begin_purge_cleanup(slug, {})
            old.confirm_purge_cleanup(slug, {})
            old.finish_purge(slug)
        assert old.ownership_operation("prior-transfer") is None
        after_old_write = rows(old)

        reopened = State(root / "catalog")
        expected_reopened = {
            table: (
                [row for row in table_rows if not (row[2] == "none" and row[3] == 0)]
                if table == "grants"
                else table_rows
            )
            for table, table_rows in after_old_write.items()
        }
        assert rows(reopened) == expected_reopened
        assert reopened.role("new-reader", "starter") == "read"
        assert reopened.role("reader", "starter") is None
        assert reopened.access_operation("revoke")["status"] == "completed"
        assert reopened.submission("owner", "starter", "old-write")["revision"] == "c" * 40
        assert reopened.upload_link("synthetic-token") == grant
        assert reopened.job("uncertain")["status"] == "uncertain"
        assert reopened.job("uncertain")["candidate_revision"] == "b" * 40
        for person, retained in (("owner", {"wiki": None}), ("former-person", {"wiki": None}), ("new-person", starter),
                                 ("uncertain-person", uncertain), ("retired-person", retired)):
            assert reopened.claim_starter_wiki(person, "General", "Synthetic purpose") == (retained, None)
        assert reopened.wiki(starter["wiki"])["status"] == "trashing"
        assert reopened.creation_claim(uncertain["wiki"])["backend_outcome"] == "repository_pending"
        assert reopened.creation_claim(retired["wiki"])["retired_at"]
        for subject in ("owner-at-upgrade", "owner-in-52", "owner-before-rollback", "created-in-52"):
            assert reopened.claim_starter_wiki(subject, "General", "Synthetic purpose") == ({"wiki": None}, None)
        assert hashlib.sha256(source.read_bytes()).hexdigest() == original_hash
        with reopened.connect() as db:
            assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        return {"previous_source": previous, "before": before, "after_old_write": after_old_write,
                "original_sha256": original_hash}


def check_catalog():
    with tempfile.TemporaryDirectory(prefix="wiki-filing-rollback-") as directory:
        root = Path(directory)
        previous, released = released_state(root, PREVIOUS)
        catalog = root / "catalog"
        prior = released.State(catalog)
        prior.add_wiki("starter", "Synthetic starter", "owner", "synthetic", 1)
        prior.ready("starter")
        prior.add_job("legacy", "starter", "owner", "notes.txt", "synthetic/notes.txt", "")
        prior.update_job("legacy", "completed", revision="a" * 40)
        prior.add_upload_link("legacy-link", released.UploadGrant(
            "owner", "starter", "notes.txt", "", "legacy-upload", None, 2000.0), 1000.0)
        before = rows(prior)

        current = State(catalog)
        after = rows(current)
        assert after.pop("drive_drops") == []
        assert after.pop("drive_ingest_usage") == []
        assert after.pop("jobs") == [row + [None] + DRIVE_JOB_DEFAULTS for row in before["jobs"]]
        assert after == {table: data for table, data in before.items() if table != "jobs"}
        assert current.upload_link("legacy-link").folder is None
        placement = {"mode": "auto"}
        filed_path = "raw/unfiled/Field notes"
        note = "Filed in raw/unfiled/. The worker does not advertise filing-v1."
        current.add_job("filed", "starter", "owner", "notes.txt", "synthetic/notes.txt", "", placement=placement,
                        bundle_name="Field notes")
        current.record_filing("filed", filed_path, note)
        current.update_job("filed", "completed", revision="b" * 40)
        current.add_job("drive-drop", "starter", "owner", "notes.txt", "synthetic/drop/notes.txt", "",
                        drive_origin=True)
        current.update_job("drive-drop", "completed", revision="d" * 40, changed_pages=["wiki/index.md"])
        current.save_drive_drop("owner", "wp1", "starter", "raw/notes.txt",
                                {"occurrence": "synthetic", "updated": 1000, "job": "drive-drop"})
        grant = UploadGrant("owner", "starter", "notes.txt", "", "exact-upload", None, 3000.0, "raw/notes")
        current.add_upload_link("exact-link", grant, 1000.0)
        before_rollback = rows(current)

        old = released.State(catalog)
        assert rows(old) == before_rollback
        assert old.public_job("filed")["revision"] == "b" * 40
        assert old.public_job("filed")["filed_path"] == filed_path
        assert old.upload_link("exact-link").folder == "raw/notes"
        old.add_job("rollback-write", "starter", "owner", "notes.txt", "synthetic/notes.txt", "")
        old.update_job("rollback-write", "completed", revision="c" * 40)
        old.add_upload_link("rollback-link", released.UploadGrant(
            "owner", "starter", "notes.txt", "", "rollback-upload", None, 4000.0), 2100.0)
        after_old_write = rows(old)

        reopened = State(catalog)
        assert rows(reopened) == after_old_write
        filed = reopened.public_job("filed")
        assert (filed["placement"], filed["filed_path"], filed["filing_note"]) == (placement, filed_path, note)
        assert reopened.job("filed")["bundle_name"] == "Field notes"
        assert reopened.job("rollback-write")["bundle_name"] is None
        assert reopened.public_job("rollback-write")["revision"] == "c" * 40
        assert reopened.drive_ingest_count("owner") == 1
        assert reopened.drive_drops("owner")[0][-1]["job"] == "drive-drop"
        assert reopened.upload_link("legacy-link") is None
        assert reopened.upload_link("exact-link") == grant
        assert reopened.upload_link("rollback-link").folder is None
        with reopened.connect() as db:
            assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        return {"previous_source": previous, "before": before, "after_old_write": after_old_write,
                "starter_rollback": check_starter_rollback(),
                "drive_compatibility": check_drive_compatibility(root, released)}


def check_drive_compatibility(root, released):
    settings = Settings(state_dir=root / "catalog", workspace_dir=root / "workspaces",
                        drive_dir=root / "drive", drive_control_dir=root / "control",
                        drive_server="files.example.test")
    drive = Drive(settings, None)
    drive.prepare()
    wiki = {"slug": "starter", "title": "Synthetic starter"}
    snapshot = {"revision": "a" * 40, "entries": {}}
    drive.install(wiki["slug"], drive.build(wiki, snapshot))
    projected = {"revision": snapshot["revision"]}
    assert drive.projected(wiki["slug"]) == projected

    released_drive = importlib.import_module(released.__package__ + ".drive")
    assert released_drive.Drive(settings, None).projected(wiki["slug"]) is None
    return {"current_projection": "readable", "previous_projection": "rejected"}


def main():
    output = ROOT / ".artifacts"
    output.mkdir(exist_ok=True)
    # Clear any older proof for a compatible image rollback.
    (output / "rollback-check.json").unlink(missing_ok=True)
    artifact = output / "rollback-evidence.json"
    artifact.unlink(missing_ok=True)

    release = json.loads((ROOT / "release/compatibility.json").read_text())
    assert release["schema"] == 1
    state_change = release["state"]["change"]
    assert state_change in ("incompatible", "none")
    assert not release["state"].get("rollback_versions")
    assert not release["configuration"].get("rollback_versions")
    assert "rollback_check" not in release
    if state_change == "incompatible":
        assert release["backup"]["required"] is True
        assert release["backup"]["consistency"] == "quiesced"
    else:
        assert release["state"]["from"] == release["state"]["to"]
        assert release["configuration"]["change"] == "none"
        assert release["configuration"]["from"] == release["configuration"]["to"]

    evidence = check_catalog()
    evidence["release_compatibility"] = release
    evidence["scenarios"] = {name: "passed" for name in (
        "upgrade", "previous-read", "previous-write", "controls-preserved", "delivery-journal-preserved",
        "former-owner-decision-survives-previous-purge", "known-ownership-survives-previous-purge",
        "previous-drive-projection-rejected")}
    artifact.write_text(json.dumps(evidence, indent=2) + "\n")
    print(f"The {PREVIOUS} catalog reader and writer preserved upgraded catalog state.")
    print(f"The {PREVIOUS} Drive reader rejected the current projection. The release requires a recovery point.")


if __name__ == "__main__":
    main()
