"""Refile keeps accepted originals, extraction coverage and citation targets together."""

import asyncio
import base64
import hashlib
import json
import re
from threading import Event
from time import monotonic

import httpx
import pytest
from fastmcp import Client
from test_http_mcp import FixtureVerifier
from test_reference_backfill import accept

from wiki_hub import citations, cli
from wiki_hub.citations import document
from wiki_hub.gitstore import ContentError
from wiki_hub.mcp import create_mcp
from wiki_hub.references import backfill_reference, reference_inventory
from wiki_hub.refile import CitationRewrite, rewrite_references, rewrite_text
from wiki_hub.server import create_app
from wiki_hub.service import Denied


def encoded(data):
    return base64.b64encode(data).decode()


@pytest.mark.parametrize(("text", "expected"), [
    (r"[[raw/a.txt\|Source]]", r"[[raw/field notes.txt\|Source]]"),
    ("[R](../../raw/%61.txt)", "[R](../../raw/field%20notes.txt)"),
    ("[R](..%2f..%2fraw%2fa.txt#page=1)", "[R](..%2f..%2fraw%2ffield%20notes.txt#page=1)"),
    ("[R](%72%61%77%2f%61%2e%74%78%74)",
     "[R](%72%61%77%2f%66%69%65%6c%64%20%6e%6f%74%65%73%2e%74%78%74)"),
    ("[R](<../../raw/a.txt> 'title')", "[R](<../../raw/field notes.txt> 'title')"),
    ("[R][s]\n\n[s]: ../../raw/a.txt", "[R][s]\n\n[s]: ../../raw/field%20notes.txt"),
    ("<img src='../../raw/a.txt'>", "<img src='../../raw/field notes.txt'>"),
    ("<code>raw/a.txt</code>", "<code>raw/field notes.txt</code>"),
    ("&#96;raw/a.txt&#96;", "&#96;raw/field notes.txt&#96;"),
    ("raw/a.txt[link](https://example.com/)", "`raw/field notes.txt`[link](https://example.com/)"),
    ("参见raw/a.txt。", "参见`raw/field notes.txt`。"),
    ("raw/a.txt中", "`raw/field notes.txt`中"),
    ("（raw/a.txt）", "（`raw/field notes.txt`）"),
    ("raw/a.txt、別", "`raw/field notes.txt`、別"),
    ("“raw/a.txt”", "“`raw/field notes.txt`”"),
    ("raw/a.txt’s", "`raw/field notes.txt`’s"),
    ("raw/a.txt—see", "`raw/field notes.txt`—see"),
    ("See raw/a.txt.", "See `raw/field notes.txt`."),
    ("(raw/a.txt)", "(`raw/field notes.txt`)"),
    ('"raw/a.txt"', '"`raw/field notes.txt`"'),
    ("'raw/a.txt'", "'`raw/field notes.txt`'"),
    ("`raw/a.txt`", "`raw/field notes.txt`"),
])
def test_refile_preserves_citation_context(text, expected):
    page, source, destination = "wiki/notes/page.md", "raw/a.txt", "raw/field notes.txt"
    assert document(text, page, {source})[0] == {source: 1}
    revised = rewrite_text(text, page, {source: destination}, {source})
    assert revised == expected
    assert document(revised, page, {destination})[0] == {destination: 1}


def test_refile_preserves_partial_encoding_and_markdown_label():
    source, destination = "raw/r (1).pdf", "raw/Filed notes/r (1).pdf"
    text = "[raw/r (1).pdf](../../raw/r%20(1).pdf)"
    assert rewrite_text(text, "wiki/nested/page.md", {source: destination}, {source}) == (
        "[raw/r (1).pdf](../../raw/Filed%20notes/r%20(1).pdf)"
    )


def test_refile_encodes_new_unbalanced_link_parentheses():
    source, destination = "raw/a.txt", "raw/report(1.txt"
    page = "wiki/page.md"
    revised = rewrite_text("[Scan](../raw/a.txt#page=1)", page, {source: destination}, {source})
    assert revised == "[Scan](../raw/report%281.txt#page=1)"
    assert document(revised, page, {destination})[0] == {destination: 1}


@pytest.mark.parametrize("text", [
    "```sh\npdftotext raw/a.txt\n```\n",
    "<pre>pdftotext raw/a.txt</pre>\n",
])
def test_refile_names_page_if_rewrite_changes_literal_markdown(text):
    page = "wiki/notes/commands.md"
    source = "raw/a.txt"
    with pytest.raises(ContentError, match=r"wiki/notes/commands\.md"):
        rewrite_text(text, page, {source: "raw/Filed notes/a.txt"}, {source})
    assert rewrite_text(text, page, {source: "raw/filed/a.txt"}, {source}) == text.replace(source, "raw/filed/a.txt")


@pytest.mark.parametrize(("page", "text"), [
    ("output/data/sources.csv", '1,"{path}"\r\n'),
    ("output/data.json", r'{{"source":"{path}","escaped":"raw\/a.txt"}}' + "\n"),
    ("wiki/notes/graph.canvas", '{{"nodes":[{{"type":"file","file":"{path}"}}]}}\n'),
    ("output/run.sh", 'pdftotext "{path}"\n'),
])
@pytest.mark.parametrize("source", ["raw/a.txt", "raw/a b.txt"])
def test_refile_rewrites_non_markdown_verbatim(tmp_path, page, text, source):
    destination = f"raw/Filed notes/{source.removeprefix('raw/')}"
    target = tmp_path / page
    target.parent.mkdir(parents=True)
    target.write_bytes(text.format(path=source).encode())
    rewrite_references(tmp_path, {page, source}, {source: destination})
    assert target.read_bytes() == text.format(path=destination).encode()


def test_refile_non_markdown_respects_path_boundaries_and_longest_match(tmp_path):
    page = "output/paths.txt"
    target = tmp_path / page
    target.parent.mkdir()
    source, longer, unmoved = "raw/a.txt", "raw/a.txt extra.txt", "raw/a.txt—appendix.txt"
    moves = {source: "raw/Filed notes/a.txt", longer: "raw/Filed notes/extra.txt"}
    untouched = f"x{source}\n/{source}\n{source}.bak\n{unmoved}\n"
    target.write_text(f"\"{longer}\"\n参见{source}。\n{untouched}", encoding="utf-8")
    rewrite_references(tmp_path, {page, source, longer, unmoved}, moves)
    assert target.read_text(encoding="utf-8") == f"\"{moves[longer]}\"\n参见{moves[source]}。\n{untouched}"


def test_refile_non_markdown_rewrites_anchored_and_escaped_paths(tmp_path):
    page = "output/index.json"
    target = tmp_path / page
    target.parent.mkdir()
    source, destination = "raw/a.txt", "raw/filed/a.txt"
    text = '{{"file":"{p}#page=2","url":"view?src={p}&n=1","q":"{p}=x","lines":"{p}\\nnext"}}\n'
    target.write_text(text.format(p=source), encoding="utf-8")
    rewrite_references(tmp_path, {page, source}, {source: destination})
    assert target.read_text(encoding="utf-8") == text.format(p=destination)


def test_refile_non_markdown_keeps_encoded_longer_filenames(tmp_path):
    page = "output/index.json"
    target = tmp_path / page
    target.parent.mkdir()
    source, longer, other = "raw/a.txt", "raw/a.txt\u00e9.pdf", "raw/a.txt&b.pdf"
    text = '{"a":"raw/a.txt\\u00e9.pdf","b":"raw/a.txt&amp;b.pdf","c":"raw/a.txt\\u0026b.pdf"}\n'
    target.write_text(text, encoding="utf-8")
    rewrite_references(tmp_path, {page, source, longer, other}, {source: "raw/filed/a.txt"})
    assert target.read_text(encoding="utf-8") == text


def test_render_check_on_large_page_uses_bounded_memory():
    import tracemalloc

    markers = re.compile(r"MARK[0-9]+")
    body = "<p>" + "plain words " * 90_000 + "</p>\n"
    template = body + "<p>See MARK0 and MARK1.</p>\n" + body
    rendered = template.replace("MARK0", "raw/a.txt").replace("MARK1", "raw/b.txt")
    spellings = {"MARK0": {"raw/a.txt", "raw/a.txt?"}, "MARK1": {"raw/b.txt"}}
    tracemalloc.start()
    try:
        assert citations.render_matches(rendered, template, spellings, markers)
        assert not citations.render_matches(rendered + "x", template, spellings, markers)
        assert not citations.render_matches(rendered.replace("plain", "plane", 1), template, spellings, markers)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 8 * 1024 * 1024


def test_refile_rewrites_large_json_without_markdown(tmp_path, monkeypatch):
    def reject_markdown(*args):
        pytest.fail("Non-Markdown output was rendered as Markdown")

    monkeypatch.setattr(citations.MARKDOWN, "render", reject_markdown)
    page = "output/data.json"
    target = tmp_path / page
    target.parent.mkdir()
    source, destination = "raw/a.txt", "raw/Filed notes/a.txt"
    entry = b'{"sources":["raw/unmoved.txt","raw/a.txt"],"note":"' + b"x" * 608 + b'"},\n'
    original = b"[\n" + (entry * 10_000).removesuffix(b",\n") + b"\n]\n"
    target.write_bytes(original)
    start = monotonic()
    rewrite_references(tmp_path, {page, source, "raw/unmoved.txt"}, {source: destination})
    assert monotonic() - start < 1.0
    assert target.read_bytes() == original.replace(source.encode(), destination.encode())


@pytest.mark.parametrize("page", ["wiki/notes/page.md", "output/notes/page.md"])
def test_refile_applies_markdown_citation_rules_in_both_trees(tmp_path, page):
    source, destination = "raw/a.txt", "raw/Filed notes/a.txt"
    target = tmp_path / page
    target.parent.mkdir(parents=True)
    target.write_text(f"See {source}.\n", encoding="utf-8")
    rewrite_references(tmp_path, {page, source}, {source: destination})
    assert target.read_text(encoding="utf-8") == f"See `{destination}`.\n"


def test_refile_page_work_is_independent_of_unmoved_originals(monkeypatch):
    source, destination = "raw/a.txt", "raw/filed.txt"
    page = "wiki/page.md"
    counts = []
    original = citations.CitationInventory.longest_at

    def lookup(inventory, value, start, stop):
        counts[-1] += 1
        return original(inventory, value, start, stop)

    monkeypatch.setattr(citations.CitationInventory, "longest_at", lookup)
    for size in (0, 10_000):
        paths = {source, "raw/a.txt—appendix.txt", *(f"raw/archive/{index}.txt" for index in range(size))}
        rewriter = CitationRewrite({source: destination}, paths)
        counts.append(0)
        no_match = "See raw/archive/50.txt and [archive](../raw/archive/%35%30.txt)."
        assert rewriter.page(no_match, page) == no_match and counts[-1] == 0
        assert rewriter.page("raw/a.txt—appendix.txt; raw/a.txt.", page) == (
            "raw/a.txt—appendix.txt; raw/filed.txt."
        )
    assert counts[0] == counts[1] > 0


async def ingest(service, names):
    job = await service.ingest("owner", "starter", names[0], encoded(b"Synthetic body"), attachments=[
        {"filename": name, "content_base64": encoded(name.encode())} for name in names[1:]
    ])
    await asyncio.gather(*tuple(service.tasks))
    return await service.job("owner", job["id"])


async def test_ingest_manifest_accounts_for_a_filed_three_part_bundle(service):
    await service.create("owner", "starter", "Starter")
    names = ["part1.txt", "part2.txt", "part3.txt"]
    job = await ingest(service, names)
    assert job["status"] == "completed"
    git, row = service.git, service.state.wiki("starter")
    repo = git.sync(row)
    reference = f"reference/{job['id']}.txt"
    manifest = reference.removesuffix(".txt") + ".json"
    old_paths = [f"{job['filed_path']}/{name}" for name in names]
    filed = [f"raw/trips/sample/{name}" for name in names]
    data = json.loads(git.read(repo, manifest, job["revision"]))
    assert data == {"schema": "wiki-reference-sources/v1", "job": job["id"], "sources": [
        {"path": path, "sha256": hashlib.sha256(content).hexdigest(), "reference": reference}
        for path, content in zip(old_paths, (b"Synthetic body", b"part2.txt", b"part3.txt"), strict=True)
    ]}
    (repo / "raw/trips/sample").mkdir(parents=True)
    for entry, old, new in zip(data["sources"], old_paths, filed, strict=True):
        git.run(repo, "mv", "--", old, new)
        entry["path"] = new
    (repo / manifest).write_text(json.dumps(data))
    git.run(repo, "add", "--", manifest)
    git.run(repo, "commit", "-m", "File synthetic bundle")
    git.run(repo, "push", "origin", "HEAD:main")
    assert reference_inventory(git, repo, git.revision(repo)) == (filed, {path: [reference] for path in filed})


@pytest.mark.parametrize("mutation", ["change", "delete", "add"])
async def test_worker_cannot_modify_source_manifests(service, mutation):
    await service.create("owner", "starter", "Starter")
    baseline = service.git.revision(service.git.repo("starter"))

    async def runner(work, job, _raw, _reference):
        manifest = work / f"reference/{job['id']}.json"
        if mutation == "change":
            manifest.write_text("{}")
        elif mutation == "delete":
            manifest.unlink()
        else:
            (work / "reference/added.json").write_text("{}")

    service.runner = runner
    assert (await ingest(service, ["part.txt"]))["status"] == "failed"
    assert service.git.revision(service.git.repo("starter")) == baseline


async def test_ignored_names_and_wiki_rules_never_reach_extraction(service):
    await service.create("owner", "starter", "Starter")
    accept(service, {".gitignore": b"/raw/*.draft.txt\n!/raw/keep.draft.txt\n"})
    calls = []
    extract = service.extractor

    def observe(request):
        calls.append(request.parts)
        return extract(request)

    service.extractor = observe
    for name in ("Thumbs.db", "EHTHUMBS.DB", "desktop.ini", "~$draft.txt", "save.tmp", "8A3F2B10",
                 "download.crdownload", "partial.part", "ignore.draft.txt"):
        job = await ingest(service, ["valid.txt", name])
        assert job["status"] == "failed"
        assert "file intake rules" in job["error"]
    assert not calls
    assert (await ingest(service, ["keep.draft.txt"]))["status"] == "completed"
    assert len(calls) == 1


async def test_refile_bundle_updates_exact_citations_and_reference_metadata(service):
    await service.create("owner", "starter", "Starter")
    old = "raw/bundle/a b.txt"
    second = "raw/bundle/part2.txt"
    stay = "raw/bundle/a b.txt extra.txt"
    new = "raw/trips/filed/a b.txt"
    moved = "raw/trips/filed/part2.txt"
    job = "3" * 32
    reference = f"reference/{job}.txt"
    manifest = f"reference/{job}.json"
    digest = hashlib.sha256(b"Synthetic original").hexdigest()
    backfill = backfill_reference(second)
    baseline = accept(service, {
        old: b"Synthetic original", second: b"Second original", stay: b"Other original",
        "wiki/notes/page.md": (f"`{old}`\n\n[Source](../../raw/bundle/a%20b.txt#page=1)\n\n"
                               f"[[{old}|Label]]\n\n`{stay}`\n\n`{old}.bak`\n\n"
                               "[External](https://example.com/raw/bundle/part2.txt)\n").encode(),
        "output/notes.txt": (f"Source: {second}\r\nSame-prefix {second}.bak\r\n").encode(),
        reference: (f"Source: {old}\n\nSynthetic text\n\nSource: {second}\n\nSecond source\n").encode(),
        manifest: json.dumps({"schema": "wiki-reference-sources/v1", "job": job, "sources": [
            {"path": old, "sha256": digest, "reference": reference}
        ]}).encode(),
        backfill: f"Source: {second}\n\nBackfilled text\n".encode(),
        backfill.removesuffix(".txt") + ".json": json.dumps({"sources": [{"source": second}]}).encode(),
    })
    await service.share("owner", "starter", "writer", "write")
    result = await service.refile("writer", "starter", "raw/bundle", "raw/trips/filed")
    assert result["status"] == "queued"
    await asyncio.gather(*tuple(service.tasks))
    outcome = await service.job("writer", result["job_id"])
    assert outcome["status"] == "completed", outcome
    assert outcome["filename"] == "Refile raw/bundle → raw/trips/filed"
    git, row = service.git, service.state.wiki("starter")
    repo = git.sync(row)
    assert git.run(repo, "rev-parse", "HEAD^").decode().strip() == baseline
    message = git.run(repo, "log", "-1", "--format=%B").decode()
    assert message.startswith("Refile raw/bundle → raw/trips/filed\n\n")
    assert f"Principal: writer\nJob: {result['job_id']}" in message
    assert (await service.job("writer", result["job_id"]))["kind"] == "refile"
    assert git.original(row, new).read_bytes() == b"Synthetic original"
    assert old not in git.list_files(repo) and git.original(row, moved).read_bytes() == b"Second original"
    page = git.read(repo, "wiki/notes/page.md").decode()
    assert f"`{new}`" in page and "../../raw/trips/filed/a%20b.txt#page=1" in page and f"[[{new}|Label]]" in page
    assert "`raw/trips/filed/a b.txt extra.txt`" in page and f"`{old}.bak`" in page
    assert "https://example.com/raw/bundle/part2.txt" in page
    assert git.read(repo, "output/notes.txt").decode() == f"Source: {moved}\r\nSame-prefix {second}.bak\r\n"
    assert f"Source: {new}\n\nSynthetic text\n\nSource: {moved}\n" in git.read(repo, reference).decode()
    assert json.loads(git.read(repo, manifest))["sources"] == [{"path": new, "sha256": digest, "reference": reference}]
    assert json.loads(git.read(repo, backfill.removesuffix(".txt") + ".json"))["sources"] == [{"source": moved}]
    assert reference_inventory(git, repo, outcome["revision"])[1][moved] == [backfill]


async def test_refile_in_a_wiki_without_tracked_output_files(service, monkeypatch):
    await service.create("owner", "starter", "Starter")
    accept(service, {"raw/a.txt": b"Synthetic original", "wiki/page.md": b"See `raw/a.txt`.\n"})
    run = service.git.run

    def strict(path, *args, **kwargs):
        # Git 2.47 rejects an --update pathspec with no tracked match even when the folder exists.
        if args[:2] == ("add", "--update"):
            for name in args[args.index("--") + 1:]:
                assert run(path, "ls-files", "--", name), f"untracked pathspec {name}"
        return run(path, *args, **kwargs)

    monkeypatch.setattr(service.git, "run", strict)
    result = await service.refile("owner", "starter", "raw/a.txt", "raw/filed/a.txt")
    await asyncio.gather(*tuple(service.tasks))
    outcome = await service.job("owner", result["job_id"])
    assert outcome["status"] == "completed", outcome
    repo = service.git.repo("starter")
    assert service.git.read(repo, "wiki/page.md", outcome["revision"]) == b"See `raw/filed/a.txt`.\n"


async def test_refile_rejects_roles_and_unsafe_or_occupied_destinations(service):
    await service.create("owner", "starter", "Starter")
    baseline = accept(service, {"raw/one.txt": b"one", "raw/folder/other.txt": b"other",
                                ".gitignore": b"/raw/excluded/\n"})
    for role in ("read", "contribute"):
        await service.share("owner", "starter", "reader", role)
        with pytest.raises(Denied):
            await service.refile("reader", "starter", "raw/one.txt", "raw/new.txt")
    for destination in ("wiki/new.txt", "raw/../new.txt", "raw//new.txt", "raw/./new.txt", "raw/CON.txt",
                        "raw/LPT²/one.txt", "raw/bad./one.txt", "raw/bad /one.txt", "raw/bad?.txt"):
        with pytest.raises(ContentError):
            await service.refile("owner", "starter", "raw/one.txt", destination)
    for destination in ("raw/folder", "raw/Folder/new.txt", "raw/folder/other.txt", "raw/one.txt/new.txt",
                        "raw/new.txt.part", "raw/excluded/new.txt"):
        receipt = await service.refile("owner", "starter", "raw/one.txt", destination)
        await asyncio.gather(*tuple(service.tasks))
        job = await service.job("owner", receipt["job_id"])
        assert job["status"] == "failed", job
        if destination in {"raw/new.txt.part", "raw/excluded/new.txt"}:
            assert "excluded by the file intake rules" in job["error"]
    assert service.git.revision(service.git.repo("starter")) == baseline


async def test_refile_refuses_a_stale_citation_before_publication(service, monkeypatch):
    await service.create("owner", "starter", "Starter")
    baseline = accept(service, {"raw/a.txt": b"one", "wiki/cited.md": b"[[raw/a.txt]]\n"})
    monkeypatch.setattr(citations, "link_edits", lambda *_args: ())
    receipt = await service.refile("owner", "starter", "raw/a.txt", "raw/field notes.txt")
    await asyncio.gather(*tuple(service.tasks))
    job = await service.job("owner", receipt["job_id"])
    assert job["status"] == "failed" and "could not safely rewrite" in job["error"]
    assert service.git.revision(service.git.repo("starter")) == baseline


async def test_refile_releases_read_and_access_locks_while_rewriting(service, monkeypatch):
    await service.create("owner", "starter", "Starter")
    baseline = accept(service, {"raw/one.txt": b"one"})
    await service.share("owner", "starter", "writer", "write")
    started, release = Event(), Event()
    prepare = service.git.prepare_refile

    def paused(*args):
        started.set()
        assert release.wait(10)
        return prepare(*args)

    monkeypatch.setattr(service.git, "prepare_refile", paused)
    try:
        receipt = await asyncio.wait_for(service.refile("writer", "starter", "raw/one.txt", "raw/new.txt"), 2)
        assert receipt["status"] == "queued" and await asyncio.to_thread(started.wait, 5)
        page = await asyncio.wait_for(service.read_page("owner", "starter", "wiki/index.md"), 2)
        assert page["revision"] == baseline
        await asyncio.wait_for(service.share("owner", "starter", "writer", "read"), 2)
    finally:
        release.set()
        await asyncio.gather(*tuple(service.tasks))
    job = await service.job("owner", receipt["job_id"])
    assert job["status"] == "failed"
    assert service.git.revision(service.git.repo("starter")) == baseline


async def test_refile_http_mcp_and_cli(service, monkeypatch, capsys):
    await service.create("owner", "starter", "Starter")
    accept(service, {"raw/one.txt": b"one"})
    app = create_app(service.settings, service, FixtureVerifier())
    endpoint = "/api/wikis/starter/refile"
    headers = {"Authorization": "Bearer owner-token"}
    async with (app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=service.settings.public_url,
    ) as client):
        response = await client.post(endpoint, headers=headers,
                                     json={"source": "raw/one.txt", "destination": "raw/two.txt"})
        assert response.status_code == 202
        receipt = response.json()
        assert receipt["status"] == "queued"
        assert (await service.job("owner", receipt["job_id"]))["client_id"] == "test-cli"
        await asyncio.gather(*tuple(service.tasks))
        async with Client(create_mcp(service, subject_provider=lambda: "owner")) as mcp_client:
            result = await mcp_client.call_tool("wiki_refile", {
                "wiki": "starter", "source": "raw/two.txt", "destination": "raw/three.txt",
            })
            assert result.data["destination"] == "raw/three.txt"
            await asyncio.gather(*tuple(service.tasks))

    class Store:
        def agent(self):
            return None

        def server(self):
            return "https://wiki.example.test"

    class Adapter:
        def __init__(self, *_args):
            pass

        def request(self, method, path, *, json):
            assert (method, path) == ("POST", endpoint)
            assert json == {"source": "raw/one.txt", "destination": "raw/two.txt"}
            return receipt

    monkeypatch.setattr(cli, "CredentialStore", Store)
    monkeypatch.setattr(cli, "APIClient", Adapter)
    assert cli.main(["refile", "starter", "raw/one.txt", "raw/two.txt", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == receipt


def test_refile_rewrites_visual_input_lines_and_visuals_manifest_origins(tmp_path):
    job = "4" * 32
    ref_txt = f"reference/{job}.txt"
    bom_txt = f"reference/{'5' * 32}.txt"
    visuals_json = f"reference/{job}-visuals.json"
    (tmp_path / "reference").mkdir()
    (tmp_path / ref_txt).write_text(
        "Source: raw/bundle/drawing.pdf\n\n"
        "[Page 1]\n"
        "Visual input: raw/bundle/scan.png\n"
        "Visual input: raw/other/stay.png\n",
        encoding="utf-8",
    )
    (tmp_path / bom_txt).write_text(
        "\ufeffVisual input: raw/bundle/bom.png\n",
        encoding="utf-8",
    )
    (tmp_path / visuals_json).write_text(
        json.dumps([
            {"path": f"reference/{job}/1.png", "source": "raw/bundle/drawing.pdf",
             "origin": "raw/bundle/drawing.pdf [Page 1]"},
            {"path": f"reference/{job}/2.png", "source": "raw/bundle/mail.eml",
             "origin": "raw/bundle/mail.eml: attachment 1 (photo.jpg)"},
            {"path": f"reference/{job}/3.png", "source": "raw/bundle/scan.png",
             "origin": "raw/bundle/scan.png"},
            {"path": f"reference/{job}/4.png", "source": "raw/bundle/drawing.pdf.bak",
             "origin": "raw/bundle/drawing.pdf.bak [Page 1]"},
            {"path": f"reference/{job}/5.png", "source": "raw/bundle/drawing.pdf copy.png",
             "origin": "raw/bundle/drawing.pdf copy.png"},
        ]),
        encoding="utf-8",
    )
    moves = {
        "raw/bundle/drawing.pdf": "raw/filed/drawing.pdf",
        "raw/bundle/mail.eml": "raw/filed/mail.eml",
        "raw/bundle/scan.png": "raw/filed/scan.png",
        "raw/bundle/bom.png": "raw/filed/bom.png",
    }
    paths = {ref_txt, bom_txt, visuals_json, *moves, "raw/other/stay.png",
             "raw/bundle/drawing.pdf.bak", "raw/bundle/drawing.pdf copy.png"}
    rewrite_references(tmp_path, paths, moves)

    assert (tmp_path / ref_txt).read_text(encoding="utf-8") == (
        "Source: raw/filed/drawing.pdf\n\n"
        "[Page 1]\n"
        "Visual input: raw/filed/scan.png\n"
        "Visual input: raw/other/stay.png\n"
    )
    assert (tmp_path / bom_txt).read_text(encoding="utf-8") == "\ufeffVisual input: raw/filed/bom.png\n"
    assert json.loads((tmp_path / visuals_json).read_text(encoding="utf-8")) == [
        {"path": f"reference/{job}/1.png", "source": "raw/filed/drawing.pdf",
         "origin": "raw/filed/drawing.pdf [Page 1]"},
        {"path": f"reference/{job}/2.png", "source": "raw/filed/mail.eml",
         "origin": "raw/filed/mail.eml: attachment 1 (photo.jpg)"},
        {"path": f"reference/{job}/3.png", "source": "raw/filed/scan.png",
         "origin": "raw/filed/scan.png"},
        {"path": f"reference/{job}/4.png", "source": "raw/bundle/drawing.pdf.bak",
         "origin": "raw/bundle/drawing.pdf.bak [Page 1]"},
        {"path": f"reference/{job}/5.png", "source": "raw/bundle/drawing.pdf copy.png",
         "origin": "raw/bundle/drawing.pdf copy.png"},
    ]


def test_legacy_manifests_rejects_non_utf8_existing_manifest_with_content_error(tmp_path):
    from wiki_hub.refile import legacy_manifests

    job = "4" * 32
    raw_path = f"raw/{job}-notes.txt"
    ref_txt = f"reference/{job}.txt"
    ref_json = f"reference/{job}.json"
    (tmp_path / "raw").mkdir()
    (tmp_path / "reference").mkdir()
    (tmp_path / raw_path).write_bytes(b"Synthetic original")
    (tmp_path / ref_txt).write_text("Synthetic text\n", encoding="utf-8")
    (tmp_path / ref_json).write_bytes(b"\xff\xfe\x00invalid utf-8")

    with pytest.raises(ContentError, match="cannot be read"):
        legacy_manifests(tmp_path, {raw_path, ref_txt, ref_json}, {raw_path: "raw/filed/notes.txt"})
