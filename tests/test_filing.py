import asyncio
import base64
import hashlib
import json
from dataclasses import replace
from urllib.parse import quote

import httpx
import pytest
from fastmcp import Client
from test_refile import accept

from wiki_hub.citations import document
from wiki_hub.filing import FilingTree
from wiki_hub.gitstore import ContentError
from wiki_hub.mcp import create_mcp

ORIGINAL = b"Synthetic instrument notes."
CONTENT = base64.b64encode(ORIGINAL).decode()


def response(folder, **values):
    return {"schema": "wiki-filing/v1", "folder": folder, "reason": "Matches the notes category.", **values}


def write_page(work, raw, reference):
    (work / "wiki/notes.md").write_text(
        f"# Notes\n\nInstrument notes: `{raw}` and [original](../{quote(raw)}#page-1).\n\nSource: `{reference}`.")


async def complete(service, **kwargs):
    receipt = await service.ingest("owner", "starter", "instrument.txt", CONTENT, **kwargs)
    await asyncio.gather(*service.tasks)
    return await service.job("owner", receipt["id"])


@pytest.mark.parametrize("extension", ["K" * 84, "K" * 84])
async def test_case_variant_declared_extension_goes_to_unfiled(service, extension):
    await service.create("owner", "starter", "Starter")
    filename = "a." + "k" * 84
    declared = "a." + extension
    accept(service, {f"raw/notes/{declared}": b"Earlier"})

    async def worker(work, _job, raw, reference):
        (work / ".wiki-job/filing.json").write_text(json.dumps(response("raw/notes", name=declared)))
        write_page(work, raw, reference)

    service.runner = worker
    receipt = await service.ingest("owner", "starter", filename, CONTENT)
    await asyncio.gather(*service.tasks)
    result = await service.job("owner", receipt["id"])
    assert result["status"] == "completed", result
    assert result["filed_path"] == f"raw/unfiled/{filename}"
    assert "original extension" in result["filing_note"]


async def test_long_stem_clash_preserves_original_extension(service):
    await service.create("owner", "starter", "Starter")
    stem = "📄" * 63
    accept(service, {f"raw/notes/{stem}.é": b"Earlier"})

    async def worker(work, _job, raw, reference):
        (work / ".wiki-job/filing.json").write_text(json.dumps(response("raw/notes", name=stem + ".e\u0301")))
        write_page(work, raw, reference)

    service.runner = worker
    receipt = await service.ingest("owner", "starter", "source.é", CONTENT)
    await asyncio.gather(*service.tasks)
    result = await service.job("owner", receipt["id"])
    assert result["status"] == "completed", result
    assert result["filed_path"] == f"raw/notes/{stem[:-1]} (2).é"
    assert "filing_note" not in result


def test_destination_cannot_skip_the_collision_limit():
    class AcceptedTree:
        def list_files(self, _repo, _revision):
            return ["raw/notes/file.txt", *(f"raw/notes/file ({number}).txt" for number in range(2, 1001))]

        def check_ignore(self, _repo, _revision, _paths):
            return set()

    with pytest.raises(ContentError, match="available filing name"):
        FilingTree(AcceptedTree(), None, "HEAD").destination("raw/notes", "file.txt")


@pytest.mark.parametrize("filename", [" .eml", "   .eml", "... .eml"])
def test_whitespace_or_dot_only_bundle_stem_falls_back_to_bundle(filename):
    class AcceptedTree:
        def list_files(self, _repo, _revision):
            return ["raw/notes/existing.txt"]

        def check_ignore(self, _repo, _revision, _paths):
            return set()

    destination = FilingTree(AcceptedTree(), None, "HEAD").destination(
        "raw/notes", filename, children=("body.txt", "part.png"),
    )
    assert destination == "raw/notes/Bundle"


async def test_large_filing_inventory_lists_shallow_folders_first(service):
    await service.create("owner", "starter", "Starter")
    top = [f"raw/category-{number:02}" for number in range(20)]
    second = [f"{folder}/section-{number:02}" for folder in top for number in range(5)]
    third = [f"{folder}/topic-{number:02}" for folder in second for number in range(5)][:480]
    accept(service, {f"{folder}/notes.txt": b"Synthetic" for folder in top + second + third})

    async def worker(work, _job, raw, reference):
        request = json.loads((work / ".wiki-job/filing-request.json").read_text())
        assert request["truncated"] is True
        assert [entry["path"] for entry in request["folders"]] == top + second[:80]
        (work / ".wiki-job/filing.json").write_text(json.dumps(response(top[-1])))
        write_page(work, raw, reference)

    service.runner = worker
    result = await complete(service)
    assert result["status"] == "completed", result
    assert result["filed_path"] == f"{top[-1]}/instrument.txt"


async def test_auto_request_and_receipt_match_the_accepted_revision(service):
    await service.create("owner", "starter", "Starter")
    accept(service, {"raw/notes/a.txt": b"A", "raw/notes/2026/deep/hidden/d.txt": b"D",
                     "raw/notes/filed.txt": b"Earlier", "raw/archive/b.txt": b"B"})

    async def worker(work, _job, raw, reference):
        request = json.loads((work / ".wiki-job/filing-request.json").read_text())
        assert request == {"schema": "wiki-filing-request/v1", "placement": "auto", "sources": [raw], "folders": [
            {"path": "raw/archive", "files": 1}, {"path": "raw/notes", "files": 3},
            {"path": "raw/notes/2026", "files": 1}, {"path": "raw/notes/2026/deep", "files": 1},
        ]}
        (work / ".wiki-job/filing.json").write_text(json.dumps(response("raw/notes", name="filed.txt")))
        write_page(work, raw, reference)

    service.runner = worker
    result = await complete(service)
    final = "raw/notes/filed (2).txt"
    assert result["status"] == "completed", result
    assert result["filed_path"] == final and result["placement"] == {"mode": "auto"}
    assert "filing_note" not in result
    git, wiki = service.git, service.state.wiki("starter")
    repo, revision = git.repo("starter"), result["revision"]
    assert git.original(wiki, final, revision).read_bytes() == ORIGINAL
    paths = git.list_files(repo, revision)
    assert not any(path.startswith(".wiki-job/") or path.startswith(f"raw/{result['id']}") for path in paths)
    reference = f"reference/{result['id']}.txt"
    assert git.read(repo, reference, revision).startswith(f"Source: {final}\n\n".encode())
    manifest = json.loads(git.read(repo, reference.replace(".txt", ".json"), revision))
    assert manifest == {"schema": "wiki-reference-sources/v1", "job": result["id"], "sources": [
        {"path": final, "sha256": hashlib.sha256(ORIGINAL).hexdigest(), "reference": reference},
    ]}
    page = git.read(repo, "wiki/notes.md", revision).decode()
    assert f"`{final}`" in page and "#page-1" in page
    assert document(page, "wiki/notes.md", paths)[0] == {final: 2, reference: 1}
    assert result["id"] + "-instrument.txt" not in page


@pytest.mark.parametrize("declaration", ["missing", "malformed", "oversize", "symlink", "control-link",
                                         "wrong-extension", "ignored", "missing-parent", "unsafe-folder"])
async def test_invalid_or_missing_filing_reports_unfiled(service, declaration):
    await service.create("owner", "starter", "Starter")
    accept(service, {".gitignore": b"/raw/ignored/\n"})

    async def worker(work, _job, raw, reference):
        control = work / ".wiki-job"
        target = control / "filing.json"
        if declaration == "malformed":
            target.write_text("not json")
        elif declaration == "oversize":
            target.write_text(json.dumps(response("raw/notes", reason="a" * 16_384)))
        elif declaration == "symlink":
            target.symlink_to("../AGENTS.md")
        elif declaration == "control-link":
            (control / "filing-request.json").unlink()
            control.rmdir()
            control.symlink_to("raw", target_is_directory=True)
        elif declaration == "wrong-extension":
            target.write_text(json.dumps(response("raw/notes", name="filed.pdf")))
        elif declaration == "ignored":
            target.write_text(json.dumps(response("raw/ignored")))
        elif declaration == "missing-parent":
            target.write_text(json.dumps(response("raw/unknown/nested")))
        elif declaration == "unsafe-folder":
            target.write_text(json.dumps(response("raw/AUX.txt")))
        write_page(work, raw, reference)

    service.runner = worker
    result = await complete(service)
    assert result["status"] == "completed", result
    assert result["filed_path"] == "raw/unfiled/instrument.txt"
    assert result["filing_note"].startswith("Filed in raw/unfiled/. ")
    async with Client(create_mcp(service, subject_provider=lambda: "owner")) as client:
        status = (await client.call_tool("wiki_ingest_status", {"job_id": result["id"]})).data
        assert status["filing_note"] == result["filing_note"]


@pytest.mark.parametrize("folder", ["raw/", "reference/notes", "raw/../notes", "raw/./notes", "raw//notes",
                                    "raw/notes.", "raw/notes ", "raw/COM¹.txt", "raw/notes\x7f", "raw/notes.tmp",
                                    "raw/" + "a" * 121, "raw/no/parent", "raw/ignored", "raw/collision.txt",
                                    "raw/CASE", "raw/notes/skip"])
async def test_invalid_exact_folder_is_not_admitted(service, folder):
    await service.create("owner", "starter", "Starter")
    accept(service, {".gitignore": b"/raw/ignored/\n/raw/notes/skip/*.txt\n",
                     "raw/collision.txt": b"File", "raw/Case/one.txt": b"Case", "raw/notes/one.txt": b"Notes"})

    async def worker(*_args):
        pytest.fail("An invalid exact submission reached the model")

    service.runner = worker
    with pytest.raises(ContentError):
        await service.ingest("owner", "starter", "instrument.txt", CONTENT,
                             placement={"mode": "exact", "folder": folder})
    assert not service.state.jobs("starter") and not service.tasks


async def test_exact_folder_pushed_from_another_clone_is_admitted(service):
    await service.create("owner", "starter", "Starter")
    accept(service, {"raw/pushed/one.txt": b"Pushed"})
    repo = service.git.repo("starter")
    service.git.run(repo, "reset", "--quiet", "--hard", "HEAD~1")

    async def worker(work, _job, raw, reference):
        write_page(work, raw, reference)

    service.runner = worker
    result = await complete(service, placement={"mode": "exact", "folder": "raw/pushed/new"})
    assert result["status"] == "completed", result
    assert result["filed_path"] == "raw/pushed/new/instrument.txt"


async def test_waiting_exact_placement_does_not_block_other_wiki_admission(service):
    await service.create("owner", "starter", "Starter")
    await service.create("owner", "other", "Other")
    started = asyncio.Event()

    async def exact_ingest():
        started.set()
        return await service.ingest("owner", "starter", "instrument.txt", CONTENT, folder="raw/notes")

    async with service.lock("starter"):
        exact = asyncio.create_task(exact_ingest())
        await started.wait()
        other = asyncio.create_task(service.ingest("owner", "other", "instrument.txt", CONTENT))
        completed, _ = await asyncio.wait({other}, timeout=3)
    await asyncio.gather(exact, other)
    await asyncio.gather(*service.tasks)
    assert completed == {other}


async def test_bundle_keeps_all_parts_together_and_uses_a_collision_suffix(service):
    await service.create("owner", "starter", "Starter")
    accept(service, {"raw/notes/Instrument/legacy.txt": b"Earlier"})

    async def worker(work, _job, raw, reference):
        assert not (work / ".wiki-job").exists()
        write_page(work, raw, reference)

    service.runner = worker
    result = await complete(service, placement={"mode": "exact", "folder": "raw/notes/"}, attachments=[
        {"filename": "companion.txt", "content_base64": CONTENT},
    ])
    assert result["status"] == "completed", result
    final = "raw/notes/instrument (2)"
    assert result["filed_path"] == final
    repo = service.git.repo("starter")
    manifest = json.loads(service.git.read(repo, f"reference/{result['id']}.json", result["revision"]))
    assert [source["path"] for source in manifest["sources"]] == [f"{final}/companion.txt", f"{final}/instrument.txt"]


@pytest.mark.parametrize("name,folder", [("Field notes", None), ("20261119", None), ("20261119", "raw/notes")])
async def test_named_single_file_bundle_is_filed_as_a_folder(service, name, folder):
    await service.create("owner", "starter", "Starter")

    async def worker(work, _job, raw, reference):
        if folder is None:
            (work / ".wiki-job/filing.json").write_text(json.dumps(response("raw/notes")))
        write_page(work, raw, reference)

    service.runner = worker
    result = await complete(service, bundle_name=name, folder=folder, submission_id="single-file-bundle")
    assert result["status"] == "completed", result
    assert result["filed_path"] == f"raw/notes/{name}"
    repo = service.git.repo("starter")
    manifest = json.loads(service.git.read(repo, f"reference/{result['id']}.json", result["revision"]))
    assert [source["path"] for source in manifest["sources"]] == [f"raw/notes/{name}/instrument.txt"]
    with pytest.raises(ContentError, match="different input"):
        await complete(service, bundle_name="Different notes", folder=folder, submission_id="single-file-bundle")


@pytest.mark.parametrize("path", [".wiki-job/other.json", "raw/added.txt", "reference/added.txt", "raw/empty/"])
async def test_worker_cannot_write_outside_its_contract(service, path):
    await service.create("owner", "starter", "Starter")
    previous = service.git.revision(service.git.repo("starter"))

    async def worker(work, _job, raw, reference):
        (work / ".wiki-job/filing.json").write_text(json.dumps(response("raw/notes")))
        if path.endswith("/"):
            (work / path).mkdir()
        else:
            (work / path).write_text("Unexpected synthetic edit")
        write_page(work, raw, reference)

    service.runner = worker
    result = await complete(service)
    assert result["status"] == "failed", result
    assert service.git.revision(service.git.repo("starter")) == previous
    assert not (service.settings.workspace_dir / result["id"] / ".wiki-job").exists()


@pytest.mark.parametrize("supports_filing", [False, True])
async def test_external_worker_only_receives_request_if_it_advertises_filing(service, monkeypatch, supports_filing):
    await service.create("owner", "starter", "Starter")
    service.settings = replace(service.settings, ingest_url="https://worker.example.test")
    service.runner = service.run_model
    calls = []

    def receive(request):
        calls.append(request.url.path)
        if request.url.path == "/health":
            return httpx.Response(200, json={"capabilities": ["filing-v1"] if supports_filing else []})
        body = json.loads(request.content)
        work = service.settings.workspace_dir / body["vault"]
        reference = f"reference/{body['run_id']}.txt"
        raw = (work / reference).read_text().splitlines()[0].removeprefix("Source: ")
        assert (".wiki-job/filing-request.json" in body["prompt"]) == supports_filing
        assert (work / ".wiki-job/filing-request.json").is_file() == supports_filing
        if supports_filing:
            (work / ".wiki-job/filing.json").write_text(json.dumps(response("raw/notes")))
        write_page(work, raw, reference)
        return httpx.Response(200, json={"outcome": "success", "exit_code": 0})

    native = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: native(transport=httpx.MockTransport(receive), **kwargs))
    result = await complete(service)
    assert result["status"] == "completed", result
    assert calls == ["/health", "/run"]
    folder = "notes" if supports_filing else "unfiled"
    assert result["filed_path"] == f"raw/{folder}/instrument.txt"
    if not supports_filing:
        assert "does not advertise filing-v1" in result["filing_note"]


@pytest.mark.parametrize("route", ["primary", "attachment", "upload"])
async def test_ingest_admission_refuses_lfs_pointers(service, route):
    await service.create("owner", "starter", "Starter")
    pointer = b"version https://git-lfs.github.com/spec/v1\noid sha256:" + b"a" * 64 + b"\nsize 123\n"
    encoded = base64.b64encode(pointer).decode()
    with pytest.raises(ContentError, match="Git LFS pointer"):
        if route == "primary":
            await service.ingest("owner", "starter", "source.txt", encoded)
        elif route == "attachment":
            await service.ingest("owner", "starter", "source.txt", CONTENT,
                                 attachments=[{"filename": "copy.txt", "content_base64": encoded}])
        else:
            link = await service.upload_link("owner", "starter", "source.txt")
            await service.ingest_upload(link["put_url"].rsplit("/", 1)[-1], pointer)
    assert not service.tasks


@pytest.mark.parametrize(("filename", "expected"), [
    ("con.zip", "raw/notes/Bundle con"),
    ("report.tmp.zip", "raw/notes/Bundle report.tmp files"),
    ("report.bak.zip", "raw/notes/Bundle report.bak files"),
    ("notes~.zip", "raw/notes/Bundle notes~ files"),
])
async def test_bundle_destination_handles_ignored_suffix_stems_and_preserves_valid_bundle_prefix(
    service, filename, expected
):
    await service.create("owner", "starter", "Starter")
    repo = service.git.repo("starter")
    tree = FilingTree(service.git, repo, service.git.revision(repo))
    assert tree.destination("raw/notes", filename, children=("a.txt",)) == expected
