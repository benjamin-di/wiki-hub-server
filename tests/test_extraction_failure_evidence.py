"""Failed jobs retain bounded accounting without publishing a partial source."""

import asyncio
import base64
import hashlib
import json
import os
import stat
from dataclasses import replace
from email.message import EmailMessage

import pytest

from wiki_hub import extraction
from wiki_hub.service import MAX_EXTRACTION_ACCOUNTING, Denied, Service


async def failed_bundle(service, monkeypatch):
    await service.create("owner", "starter", "Starter")
    baseline = (await service.history("owner", "starter"))[0]["revision"]
    message = EmailMessage()
    message.set_content("Good body")
    message.add_attachment(b"%PDF-1.4\nSYNTHETIC PRIVATE CANARY", maintype="application", subtype="pdf",
                           filename="broken.pdf")
    message.add_attachment(b"Later leaf", maintype="text", subtype="plain", filename="later.txt")
    originals = {"a.txt": b"First source", "b.eml": message.as_bytes(), "c.txt": b"Unattempted source"}

    def fail(*_args, **_kwargs):
        raise extraction.ExtractionError("PDF conversion failed safely.")

    async def unexpected(*_args):
        pytest.fail("An extraction failure must not invoke the model")

    monkeypatch.setattr(extraction, "document_text", fail)
    service.runner = unexpected
    job = await service.ingest("owner", "starter", "a.txt", base64.b64encode(originals["a.txt"]).decode(),
                               attachments=[{"filename": name, "content_base64": base64.b64encode(data).decode()}
                                            for name, data in originals.items() if name != "a.txt"])
    await asyncio.gather(*service.tasks)
    return job, originals, baseline


async def test_failed_job_accounting_survives_restart_with_all_originals(service, monkeypatch):
    job, originals, baseline = await failed_bundle(service, monkeypatch)
    result = await service.job("owner", job["id"])
    assert result["status"] == "failed"
    manifest = result["extraction_manifest"]
    assert manifest["job_id"] == job["id"]
    assert [item["status"] for item in manifest["sources"]] == ["extracted", "failed", "not-attempted"]
    for item, (name, original) in zip(manifest["sources"], originals.items(), strict=True):
        assert item["source"] == f"raw/{job['id']}-{name}"
        assert item["sha256"] == hashlib.sha256(original).hexdigest()
        assert item["bytes"] == len(original)
        assert (service.settings.state_dir / "sources" / job["id"] / name).read_bytes() == original
        assert (service.settings.workspace_dir / job["id"] / item["source"]).read_bytes() == original
    leaves = [item for item in manifest["sources"][1]["parts"] if item["kind"] == "mime-leaf"]
    assert len(leaves) == 3
    assert [item["status"] for item in leaves] == ["extracted", "failed", "failed"]
    assert "aborted" in leaves[-1]["reason"].lower()
    path = service.settings.state_dir / "sources" / job["id"] / ".extraction-failure.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert "PRIVATE CANARY" not in json.dumps(manifest)
    restarted = Service(service.settings, service.forgejo, runner=service.runner)
    assert (await restarted.job("owner", job["id"]))["extraction_manifest"] == manifest
    assert (await service.history("owner", "starter"))[0]["revision"] == baseline
    with pytest.raises(Denied):
        await service.job("stranger", job["id"])


async def test_failed_evidence_read_rechecks_current_grants(service, monkeypatch):
    job, _, _ = await failed_bundle(service, monkeypatch)
    service.state.set_grant("starter", "reader", "read")
    service.state.projected("starter", "reader")
    assert (await service.job("reader", job["id"]))["extraction_manifest"]
    reads = []
    original = service._extraction_accounting

    def revoke_during_read(number):
        result = original(number)
        reads.append(number)
        service.state.set_grant("starter", "reader", "none")
        return result

    monkeypatch.setattr(service, "_extraction_accounting", revoke_during_read)
    with pytest.raises(Denied):
        await service.job("reader", job["id"])
    assert reads == [job["id"]]


async def test_accounting_retention_failure_is_explicit_and_keeps_failed_job(service, monkeypatch):
    def fail(*_args):
        raise OSError("SYNTHETIC PRIVATE FILESYSTEM DETAIL")

    monkeypatch.setattr(service, "_retain_extraction_accounting", fail)
    job, originals, _ = await failed_bundle(service, monkeypatch)
    result = await service.job("owner", job["id"])
    assert result["status"] == "failed"
    assert "accounting could not be retained" in result["error"]
    assert "PRIVATE FILESYSTEM" not in result["error"]
    assert "extraction_manifest" not in result
    assert all((service.settings.state_dir / "sources" / job["id"] / name).read_bytes() == data
               for name, data in originals.items())


@pytest.mark.parametrize("unsafe", ["file-link", "directory-link", "workspace-link", "fifo", "oversize",
                                   "malformed", "wrong-job", "wrong-schema"])
def test_evidence_read_refuses_unsafe_or_invalid_files(service, tmp_path, unsafe):
    job_id = "synthetic-job"
    work = service.settings.state_dir / "sources"
    reference = work / job_id
    reference.mkdir(parents=True)
    target = reference / ".extraction-failure.json"
    document = {"schema": "wiki-extraction-failure/v1", "job_id": job_id, "sources": []}
    if unsafe == "fifo":
        os.mkfifo(target)
    elif unsafe.endswith("link"):
        secret = tmp_path / "private"
        secret.mkdir()
        (secret / target.name).write_text(json.dumps(document | {"private": "CANARY"}))
        if unsafe == "file-link":
            target.symlink_to(secret / target.name)
        elif unsafe == "directory-link":
            reference.rmdir()
            reference.symlink_to(secret, target_is_directory=True)
        else:
            reference.rmdir()
            work.rmdir()
            work.symlink_to(secret, target_is_directory=True)
    elif unsafe == "oversize":
        target.write_bytes(b" " * (MAX_EXTRACTION_ACCOUNTING + 1))
    elif unsafe == "malformed":
        target.write_bytes(b"not json")
    else:
        document["job_id" if unsafe == "wrong-job" else "schema"] = "wrong"
        target.write_text(json.dumps(document))
    result = service._extraction_accounting(job_id)
    assert result == {"schema": "wiki-extraction-failure/v1", "job_id": job_id, "unavailable": True}


def test_missing_legacy_evidence_and_invalid_job_ids_are_not_read(service):
    assert service._extraction_accounting("missing") is None
    assert service._extraction_accounting("../escape") is None


@pytest.mark.parametrize("level", ["state", "sources", "job"])
def test_evidence_write_refuses_linked_directory(service, tmp_path, level):
    other = tmp_path / "other"
    other.mkdir()
    root = service.settings.state_dir
    if level == "state":
        # State is already initialized; use a separate linked configured root.
        root = tmp_path / "linked-state"
        root.symlink_to(other, target_is_directory=True)
        service.settings = replace(service.settings, state_dir=root)
    elif level == "sources":
        (root / "sources").symlink_to(other, target_is_directory=True)
    else:
        (root / "sources").mkdir()
        (root / "sources" / "job").symlink_to(other, target_is_directory=True)
    with pytest.raises(OSError):
        service._retain_extraction_accounting("job", [])
    assert list(other.iterdir()) == []


def test_evidence_size_limit_precedes_write(service):
    with pytest.raises(ValueError, match="retained limit"):
        service._retain_extraction_accounting("job", ["x" * MAX_EXTRACTION_ACCOUNTING])
    assert not (service.settings.state_dir / "sources").exists()


async def test_combined_reference_limit_retains_completed_source_accounting(service):
    service.settings = replace(service.settings, upload_limit=4_000_000)
    await service.create("owner", "starter", "Starter")
    baseline = (await service.history("owner", "starter"))[0]["revision"]
    original = b"x" * 1_000_000

    async def unexpected(*_args):
        pytest.fail("Combined-reference exhaustion must not invoke the model")

    service.runner = unexpected
    encoded = base64.b64encode(original).decode()
    job = await service.ingest("owner", "starter", "a.txt", encoded,
                               attachments=[{"filename": "b.txt", "content_base64": encoded}])
    await asyncio.gather(*service.tasks)
    result = await service.job("owner", job["id"])
    assert result["status"] == "failed" and "combined extracted references" in result["error"]
    records = result["extraction_manifest"]["sources"]
    assert len(records) == 2 and all(item["status"] == "extracted" for item in records)
    assert all(item["sha256"] == hashlib.sha256(original).hexdigest() for item in records)
    assert (await service.history("owner", "starter"))[0]["revision"] == baseline


async def test_failed_worker_cannot_publish_its_own_extraction_accounting(service):
    await service.create("owner", "starter", "Starter")
    original = b"Preserved source evidence\n"

    async def forge(work, job, _raw, _reference):
        forged = {"schema": "wiki-extraction-failure/v1", "job_id": job["id"],
                  "sources": [{"source": "forged.txt", "status": "extracted"}]}
        (work / "reference" / f"{job['id']}-extraction-failure.json").write_text(json.dumps(forged))

    service.runner = forge
    job = await service.ingest("owner", "starter", "source.txt", base64.b64encode(original).decode())
    await asyncio.gather(*service.tasks)
    result = await service.job("owner", job["id"])
    assert result["status"] == "failed" and "added files" in result["error"]
    assert "extraction_manifest" not in result
    assert (service.settings.state_dir / "sources" / job["id"] / "source.txt").read_bytes() == original


async def test_worker_workspace_cannot_replace_genuine_private_accounting(service, monkeypatch):
    job, originals, _ = await failed_bundle(service, monkeypatch)
    before = (await service.job("owner", job["id"]))["extraction_manifest"]
    forged = {"schema": "wiki-extraction-failure/v1", "job_id": job["id"], "sources": []}
    path = service.settings.workspace_dir / job["id"] / "reference" / f"{job['id']}-extraction-failure.json"
    path.write_text(json.dumps(forged))
    restarted = Service(service.settings, service.forgejo, runner=service.runner)
    assert (await restarted.job("owner", job["id"]))["extraction_manifest"] == before
    assert path.read_text() == json.dumps(forged)
    assert all((service.settings.state_dir / "sources" / job["id"] / name).read_bytes() == data
               for name, data in originals.items())


def test_private_accounting_atomic_failure_preserves_prior_record_and_original(service, monkeypatch):
    directory = service.settings.state_dir / "sources" / "job"
    directory.mkdir(parents=True, mode=0o700)
    original = directory / "source.txt"
    original.write_bytes(b"Preserved original")
    service._retain_extraction_accounting("job", [])
    evidence = directory / ".extraction-failure.json"
    before = evidence.read_bytes()

    def fail(*_args, **_kwargs):
        raise OSError("Synthetic atomic install failure")

    monkeypatch.setattr(os, "replace", fail)
    with pytest.raises(OSError, match="atomic install"):
        service._retain_extraction_accounting("job", [{"status": "failed"}])
    assert evidence.read_bytes() == before
    assert original.read_bytes() == b"Preserved original"
    assert {path.name for path in directory.iterdir()} == {"source.txt", ".extraction-failure.json"}


@pytest.mark.parametrize("job_id", ["../escape", "", None])
def test_private_accounting_rejects_invalid_job_before_write(service, job_id):
    with pytest.raises(ValueError, match="job ID"):
        service._retain_extraction_accounting(job_id, [])
    assert not (service.settings.state_dir / "sources").exists()
