"""Synthetic tests for 3-way format classification and explicit on_unsupported='archive'."""

import asyncio
import base64
import hashlib
import sqlite3
import zipfile

import httpx
import pytest
from fastmcp import Client
from test_http_mcp import FixtureVerifier

from wiki_hub import extraction
from wiki_hub.extraction import ExtractionError, UnsupportedFormatError
from wiki_hub.extraction_bundle import MAX_SOURCE_NAME_BYTES
from wiki_hub.gitstore import ContentError
from wiki_hub.mcp import create_mcp
from wiki_hub.references import INGESTED, manifest_sources, reference_inventory
from wiki_hub.server import create_app
from wiki_hub.state import State


def b64(data: bytes | str) -> str:
    raw = data.encode("utf-8") if isinstance(data, str) else data
    return base64.b64encode(raw).decode("ascii")


def make_plain_zip() -> bytes:
    import io

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(zipfile.ZipInfo("notes.txt", date_time=(2026, 1, 1, 0, 0, 0)), "Synthetic archive member")
    return buf.getvalue()


@pytest.mark.parametrize("name,data", [
    ("corrupt.pdf", b"%PDF-1.4\nnot-a-valid-pdf-body"),
    ("encrypted.xlsx", bytes.fromhex("d0cf11e0a1b11ae1") + b"synthetic encrypted OLE"),
    ("truncated.png", b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDRtruncated"),
    ("latin1.txt", "Café receipt".encode("iso-8859-1")),
    ("latin1.csv", "col1,col2\ncafé,123\n".encode("iso-8859-1")),
])
def test_recognized_formats_fail_loud_never_unsupported(tmp_path, name, data):
    path = tmp_path / name
    path.write_bytes(data)
    with pytest.raises(ExtractionError) as exc_info:
        extraction.extract_text(path)
    assert not isinstance(exc_info.value, UnsupportedFormatError)


@pytest.mark.parametrize("name,data", [
    ("drawing.dwg", b"AC1032\x00\x00\x01\x02synthetic dwg payload"),
    ("blob.bin", b"\x00\x01\x02\x03"),
    ("model.ifc", b"ISO-10303-21;\nHEADER;\nFILE_DESCRIPTION(('ViewDefinition'),'2;1');\nENDSEC;\nEND-ISO-10303-21;\n"),
    ("plan.dxf", b"0\nSECTION\n2\nHEADER\n0\nENDSEC\n0\nEOF\n"),
    ("part.step", b"ISO-10303-21;\nHEADER;\nENDSEC;\nEND-ISO-10303-21;\n"),
    ("part.stp", b"ISO-10303-21;\nHEADER;\nENDSEC;\nEND-ISO-10303-21;\n"),
    ("unknown.cad", b"  ISO-10303-21;\nHEADER;\nENDSEC;\n"),
    ("archive.zip", make_plain_zip()),
    ("photo.avif", b"\x00\x00\x00\x1cftypavif\x00\x00\x00\x00mif1avif"),
    ("clip.mp4", b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isommp41"),
    ("extensionless", b"\x00\xff\xfe\x01binary without extension"),
])
def test_unrecognized_binary_zip_isobmff_and_cad_raise_unsupported(tmp_path, name, data):
    path = tmp_path / name
    path.write_bytes(data)
    budget = extraction.ExtractionBudget()
    with pytest.raises(UnsupportedFormatError, match="No registered MIME, magic or filename format"):
        extraction.extract_text(path, budget=budget)
    assert budget.accounting[0]["status"] == "unsupported"


@pytest.mark.parametrize("name,text", [
    ("README", "Synthetic project overview.\n"),
    ("config.toml", "[section]\nkey = 'value'\n"),
    ("source.é", "Valid UTF-8 prose with accented suffix.\n"),
])
def test_unrecognized_valid_utf8_prose_stays_text(tmp_path, name, text):
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    assert extraction.source_format(path.read_bytes(), name).kind == "text"
    assert text.strip() in extraction.extract_text(path)


async def test_archive_solo_unsupported_raw_only_and_undo(service):
    await service.create("owner", "starter", "Starter")
    dwg = b"AC1032\x00\x00\x01\x02synthetic floorplan dwg"

    async def no_model(*args):
        pytest.fail("Solo raw_only archive must skip the model runner")

    service.runner = no_model
    job = await service.ingest("owner", "starter", "floorplan.dwg", b64(dwg),
                               submission_id="dwg-solo-1", on_unsupported="archive")
    await asyncio.gather(*service.tasks)
    result = await service.job("owner", job["id"])
    assert result["status"] == "completed", result
    assert result["extraction_status"] == "raw_only"
    filed = result["filed_path"]
    assert filed == f"raw/unfiled/{job['id'][:8]}-floorplan.dwg"
    assert INGESTED.fullmatch(filed) is None
    assert result.get("filing_note")
    assert result["unextracted_sources"] == [{
        "path": filed,
        "filename": "floorplan.dwg",
        "reason": "unsupported_format",
        "sha256": hashlib.sha256(dwg).hexdigest(),
        "bytes": len(dwg),
    }]

    wiki = service.state.wiki("starter")
    repo = service.git.repo("starter")
    revision = result["revision"]
    files = set(service.git.list_files(repo, revision))
    assert filed in files
    assert f"reference/{job['id']}.txt" not in files
    assert f"reference/{job['id']}.json" not in files
    stored = await asyncio.to_thread(service.git.original, wiki, filed)
    assert stored.read_bytes() == dwg

    originals, references = await asyncio.to_thread(reference_inventory, service.git, repo, revision)
    assert filed in originals
    assert filed not in references

    # Replay with same on_unsupported succeeds; different on_unsupported conflicts.
    replay = await service.ingest("owner", "starter", "floorplan.dwg", b64(dwg),
                                  submission_id="dwg-solo-1", on_unsupported="archive")
    assert replay["id"] == job["id"]
    with pytest.raises(ContentError, match="different input"):
        await service.ingest("owner", "starter", "floorplan.dwg", b64(dwg),
                             submission_id="dwg-solo-1", on_unsupported="fail")

    # Undo works cleanly.
    undone = await service.undo_ingest("owner", job["id"])
    assert undone["undone"] == revision


async def test_archive_solo_long_filename_truncation_and_exact_placement(service):
    await service.create("owner", "starter", "Starter")
    dwg = b"AC1032\x00\x00synthetic long name"
    long_name = "a" * 116 + ".dwg"  # 120 chars total; prefix adds 9 chars -> must truncate stem

    async def no_model(*args):
        pytest.fail("Solo raw_only archive must skip the model runner")

    service.runner = no_model
    job = await service.ingest("owner", "starter", long_name, b64(dwg),
                               submission_id="dwg-long", on_unsupported="archive")
    await asyncio.gather(*service.tasks)
    result = await service.job("owner", job["id"])
    assert result["status"] == "completed", result
    filed_name = result["filed_path"].removeprefix("raw/unfiled/")
    assert filed_name.startswith(f"{job['id'][:8]}-")
    assert filed_name.endswith(".dwg")
    assert len(filed_name) <= 120
    assert len(filed_name.encode("utf-8")) <= MAX_SOURCE_NAME_BYTES
    assert INGESTED.fullmatch(result["filed_path"]) is None

    # Exact placement files directly in that folder.
    exact = await service.ingest("owner", "starter", "site.dwg", b64(dwg),
                                 submission_id="dwg-exact", folder="raw/cad", on_unsupported="archive")
    await asyncio.gather(*service.tasks)
    exact_result = await service.job("owner", exact["id"])
    assert exact_result["status"] == "completed", exact_result
    assert exact_result["filed_path"] == "raw/cad/site.dwg"
    assert exact_result["extraction_status"] == "raw_only"


async def test_archive_mixed_bundle_partial_and_corrupt_supported_still_fails(service):
    await service.create("owner", "starter", "Starter")
    note = b"Synthetic specification note: floor area is 42 sqm."
    dwg = b"AC1032\x00\x00\x01\x02synthetic companion dwg"

    job = await service.ingest(
        "owner", "starter", "spec.txt", b64(note),
        attachments=[{"filename": "plan.dwg", "content_base64": b64(dwg)}],
        submission_id="mixed-1", on_unsupported="archive",
    )
    await asyncio.gather(*service.tasks)
    result = await service.job("owner", job["id"])
    assert result["status"] == "completed", result
    assert result["extraction_status"] == "partial"
    bundle_dir = result["filed_path"]
    spec_path = f"{bundle_dir}/spec.txt"
    dwg_path = f"{bundle_dir}/plan.dwg"
    assert result["unextracted_sources"] == [{
        "path": dwg_path,
        "filename": "plan.dwg",
        "reason": "unsupported_format",
        "sha256": hashlib.sha256(dwg).hexdigest(),
        "bytes": len(dwg),
    }]

    repo = service.git.repo("starter")
    revision = result["revision"]
    ref_text = service.git.read(repo, f"reference/{job['id']}.txt", revision).decode("utf-8")
    first_line = ref_text.splitlines()[0]
    assert first_line == f"Source: {spec_path}"
    assert dwg_path in ref_text
    manifest_raw = service.git.read(repo, f"reference/{job['id']}.json", revision).decode("utf-8")
    manifest_paths = [entry["path"] for entry in manifest_sources(f"reference/{job['id']}.json", manifest_raw)]
    assert manifest_paths == [spec_path]

    originals, references = await asyncio.to_thread(reference_inventory, service.git, repo, revision)
    assert spec_path in references
    assert dwg_path in originals and dwg_path not in references

    # Corrupt supported PDF alongside unsupported DWG must still abort atomically.
    bad = await service.ingest(
        "owner", "starter", "broken.pdf", b64(b"%PDF-1.4\ncorrupt"),
        attachments=[{"filename": "plan.dwg", "content_base64": b64(dwg)}],
        submission_id="mixed-corrupt", on_unsupported="archive",
    )
    await asyncio.gather(*service.tasks)
    bad_result = await service.job("owner", bad["id"])
    assert bad_result["status"] == "failed"


async def test_default_fail_preserved_and_http_mcp_interfaces_and_backfill_counts(service):
    await service.create("owner", "starter", "Starter")
    dwg = b"AC1032\x00\x00\x01\x02synthetic dwg"

    # Invalid on_unsupported rejected.
    with pytest.raises(ContentError, match="on_unsupported"):
        await service.ingest("owner", "starter", "a.dwg", b64(dwg), on_unsupported="ignore")

    # Default direct call fails.
    default_job = await service.ingest("owner", "starter", "a.dwg", b64(dwg), submission_id="default-fail")
    await asyncio.gather(*service.tasks)
    assert (await service.job("owner", default_job["id"]))["status"] == "failed"

    # MCP wiki_ingest with on_unsupported='archive' succeeds as raw_only.
    async with Client(create_mcp(service, subject_provider=lambda: "owner")) as client:
        mcp_job = (await client.call_tool("wiki_ingest", {
            "wiki": "starter", "filename": "mcp.dwg", "content_base64": b64(dwg),
            "submission_id": "mcp-archive", "on_unsupported": "archive",
        })).data
    await asyncio.gather(*service.tasks)
    mcp_result = await service.job("owner", mcp_job["id"])
    assert mcp_result["status"] == "completed" and mcp_result["extraction_status"] == "raw_only"

    # HTTP /api/wikis/{wiki}/submissions with on_unsupported='archive' succeeds.
    app = create_app(service.settings, service, FixtureVerifier())
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="https://wiki.example.test") as client:
        resp = await client.post(
            "/api/wikis/starter/submissions",
            headers={"Authorization": "Bearer owner-token"},
            json={"filename": "http.dwg", "content_base64": b64(dwg),
                  "submission_id": "http-archive", "on_unsupported": "archive"},
        )
    assert resp.status_code == 202, resp.json()
    await asyncio.gather(*service.tasks)
    http_result = await service.job("owner", resp.json()["id"])
    assert http_result["status"] == "completed" and http_result["extraction_status"] == "raw_only"

    # Backfill counts the 2 archived .dwg files as 'unsupported', not 'failed'.
    bf = await service.maintain("owner", "starter", "Backfill.", "bf-unsupported", backfill_references=True)
    await asyncio.gather(*service.tasks)
    bf_result = await service.job("owner", bf["id"])
    assert bf_result["status"] == "completed"
    assert bf_result["error"] is None
    assert bf_result["backfill"] == {"total": 2, "unsupported": 2}


def test_state_migration_adds_extraction_columns_on_pre_migration_db(tmp_path):
    db_path = tmp_path / "wiki-hub.db"
    # Create a pre-migration jobs table without on_unsupported, extraction_status, unextracted_sources.
    state = State(tmp_path)
    state.add_wiki("starter", "Starter", "owner", "owner", 1)
    state.ready("starter")
    job_id = "a" * 32
    state.add_job(job_id, "starter", "owner", "note.txt", "/tmp/note.txt", "")
    state.update_job(job_id, "completed", revision="b" * 40)

    # Simulate a pre-migration DB by dropping the 3 new columns while preserving PRIMARY KEY / FKs.
    with sqlite3.connect(db_path) as db:
        for col in ("on_unsupported", "extraction_status", "unextracted_sources"):
            db.execute(f"ALTER TABLE jobs DROP COLUMN {col}")
        db.commit()

    # Re-opening State migrates the DB cleanly.
    migrated = State(tmp_path)
    with sqlite3.connect(db_path) as db:
        new_cols = {row[1] for row in db.execute("PRAGMA table_info(jobs)")}
    assert {"on_unsupported", "extraction_status", "unextracted_sources"} <= new_cols
    public = migrated.public_job(job_id)
    assert public["extraction_status"] == "extracted"
    assert "unextracted_sources" not in public


def test_raw_only_name_truncation_and_extracted_reference_and_bundle_unit(tmp_path):
    from wiki_hub.extraction_bundle import (
        IngestExtraction,
        PreviewExtraction,
        extract_bundle,
        parse_request,
        request_header,
    )
    from wiki_hub.service import _raw_only_name, extracted_reference

    job_id = "abcdef01" + "0" * 24
    # Normal name
    normal = _raw_only_name(job_id, "floorplan.dwg")
    assert normal == "abcdef01-floorplan.dwg"
    assert INGESTED.fullmatch(f"raw/unfiled/{normal}") is None

    # Long ASCII name (>120 chars with prefix)
    long_name = _raw_only_name(job_id, "a" * 116 + ".dwg")
    assert long_name.startswith("abcdef01-") and long_name.endswith(".dwg")
    assert len(long_name) <= 120 and len(long_name.encode("utf-8")) <= MAX_SOURCE_NAME_BYTES

    # Multibyte UTF-8 name near MAX_SOURCE_NAME_BYTES
    utf8_name = _raw_only_name(job_id, "図" * 70 + ".dwg")
    assert utf8_name.startswith("abcdef01-") and utf8_name.endswith(".dwg")
    assert len(utf8_name.encode("utf-8")) <= MAX_SOURCE_NAME_BYTES

    # extracted_reference keeps extracted part on line 1 and lists unextracted in trailing note
    ref = extracted_reference(["raw/docs/spec.txt"], ["Hello"], ["raw/docs/plan.dwg"])
    assert ref.splitlines()[0] == "Source: raw/docs/spec.txt"
    assert "raw/docs/plan.dwg" in ref

    # request_header omits allow_unsupported when False, includes when True
    work = tmp_path / "work"
    (work / "raw").mkdir(parents=True)
    p1 = f"raw/{job_id}-note.txt"
    p2 = f"raw/{job_id}-plan.dwg"
    (work / p1).write_bytes(b"Synthetic note")
    (work / p2).write_bytes(b"AC1032\x00\x00\x01\x02synthetic dwg")
    req_default = IngestExtraction(work, job_id, (p1,))
    assert "allow_unsupported" not in request_header(req_default)
    assert parse_request(work, request_header(req_default)) == req_default

    req_allow = IngestExtraction(work, job_id, (p1, p2), allow_unsupported=True)
    hdr = request_header(req_allow)
    assert hdr["allow_unsupported"] is True
    assert parse_request(work, hdr) == req_allow

    preview_hdr = request_header(PreviewExtraction(work, "note.txt"))
    with pytest.raises(ContentError):
        parse_request(work, {**preview_hdr, "allow_unsupported": True})

    # extract_bundle with allow_unsupported=True returns text + None
    res = extract_bundle(req_allow)
    assert res.texts == ("Synthetic note", None)
    assert [a["status"] for a in res.accounting] == ["extracted", "unsupported"]

    # State backfill_summary and public_job unit check
    state = State(tmp_path / "state")
    state.add_wiki("starter", "Starter", "owner", "owner", 1)
    state.ready("starter")
    state.add_job(job_id, "starter", "owner", "plan.dwg", "/tmp/plan.dwg", "", on_unsupported="archive")
    assert "changed_pages" not in state.public_job(job_id)
    state.record_filing(job_id, f"raw/unfiled/{normal}", "Filed in raw/unfiled/. Archived.")
    state.record_extraction_outcome(job_id, "raw_only", [{"path": f"raw/unfiled/{normal}", "filename": "plan.dwg",
                                                          "reason": "unsupported_format", "sha256": "0" * 64,
                                                          "bytes": 12}])
    state.update_job(job_id, "completed", revision="1" * 40)
    pub = state.public_job(job_id)
    assert pub["extraction_status"] == "raw_only"
    assert pub["changed_pages"] == []
    assert len(pub["unextracted_sources"]) == 1
    state.update_job(job_id, "completed", revision="1" * 40, changed_pages=["wiki/open-topics.md", "wiki/timeline.md"])
    assert state.public_job(job_id)["changed_pages"] == ["wiki/open-topics.md", "wiki/timeline.md"]

    # Backfill summary separates unsupported from failed
    parent_id = "b" * 32
    for idx, (status, ext_status) in enumerate([("completed", None), ("failed", "unsupported"), ("failed", None)]):
        cid = f"{idx:032x}"
        state.add_job(cid, "starter", "owner", f"raw/f{idx}", "", "",
                      submission_id=f"backfill:{parent_id}:{idx}", kind="reference-extract")
        if ext_status:
            state.record_extraction_outcome(cid, ext_status, None)
        state.update_job(cid, status)
    assert state.backfill_summary(parent_id) == {"total": 3, "completed": 1, "unsupported": 1, "failed": 1}
