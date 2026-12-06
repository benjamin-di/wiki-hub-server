import asyncio
import base64
import json
from dataclasses import replace

import httpx
import pytest
from starlette.testclient import TestClient

from wiki_hub.runner import RunnerSettings, create_app

IDENTIFIER = "a" * 32


@pytest.fixture
def worker(tmp_path):
    settings = RunnerSettings(root=tmp_path, model_url="https://model.example.test/v1/chat/completions",
                              model_name="fixture-model", api_key="synthetic-model-key")
    work = tmp_path / IDENTIFIER
    for folder in ("wiki", "reference", "raw"):
        (work / folder).mkdir(parents=True)
    (work / "AGENTS.md").write_text("Keep source attribution.\n")
    (work / "wiki/index.md").write_text("# Existing index\n")
    (work / f"reference/{IDENTIFIER}.txt").write_text("Source: raw/source.txt\n\nThe workshop opens at 09:30.\n")
    (work / "raw/source.txt").write_text("Original source\n")
    return settings, work


def completion(value, **kwargs):
    return {"choices": [{"finish_reason": kwargs.get("finish_reason", "stop"),
                         "message": {"content": json.dumps(value), **kwargs.get("message", {})}}]}


def test_fixed_model_endpoint_produces_bounded_text_edits_without_tools(worker):
    settings, work = worker
    requests = []

    def handle(request):
        requests.append(request)
        assert str(request.url) == settings.model_url
        assert request.headers["Authorization"] == "Bearer synthetic-model-key"
        payload = json.loads(request.content)
        assert "tools" not in payload and "functions" not in payload
        assert payload["store"] is False and payload["max_completion_tokens"] == 8192
        assert payload["response_format"]["json_schema"]["strict"] is True
        supplied = json.loads(payload["messages"][1]["content"])
        assert set(supplied["files"]) == {"AGENTS.md", "wiki/index.md", f"reference/{IDENTIFIER}.txt"}
        return httpx.Response(200, json=completion({"edits": [{
            "path": "wiki/workshop.md", "content": "# Workshop\n\nOpens 09:30. Source: raw/source.txt\n"}]}))

    with TestClient(create_app(settings, httpx.MockTransport(handle))) as client:
        result = client.post("/run", json={"run_id": IDENTIFIER, "vault": IDENTIFIER, "prompt": "File the source."})
        assert result.json() == {"outcome": "success", "exit_code": 0}
        assert client.get("/health").json()["active_runs"] == 0
    assert len(requests) == 1
    assert (work / "wiki/workshop.md").read_text().startswith("# Workshop")
    assert (work / "raw/source.txt").read_text() == "Original source\n"


@pytest.mark.parametrize("path", [
    "AGENTS.md", "../other/wiki/index.md", "raw/source.txt", "raw/copy.txt",
    f"reference/{IDENTIFIER}.txt", "reference/copy.txt", "wiki/.hidden", "wiki/tool.sh",
])
def test_unsafe_model_batch_applies_no_edits(worker, path):
    settings, work = worker
    response = completion({"edits": [{"path": "wiki/new.md", "content": "Valid first edit"},
                                      {"path": path, "content": "Rejected second edit"}]})
    with TestClient(create_app(settings, httpx.MockTransport(lambda _: httpx.Response(200, json=response)))) as client:
        result = client.post("/run", json={"run_id": IDENTIFIER, "vault": IDENTIFIER, "prompt": "File source."})
        assert result.status_code == 400
    assert not (work / "wiki/new.md").exists()
    assert (work / "raw/source.txt").read_text() == "Original source\n"
    assert not (work / "raw/copy.txt").exists()
    assert (work / f"reference/{IDENTIFIER}.txt").read_text().startswith("Source: raw/source.txt\n")
    assert not (work / "reference/copy.txt").exists()


def test_job_cannot_select_another_directory_or_read_through_a_symlink(worker):
    settings, work = worker

    def unexpected(_):
        pytest.fail("Invalid filesystem selection reached the model")

    with TestClient(create_app(settings, httpx.MockTransport(unexpected))) as client:
        response = client.post("/run", json={"run_id": IDENTIFIER, "vault": "../other", "prompt": "Read."})
        assert response.status_code == 400
        (work / "wiki/index.md").unlink()
        (work / "wiki/index.md").symlink_to(work.parent / "private.md")
        response = client.post("/run", json={"run_id": IDENTIFIER, "vault": IDENTIFIER, "prompt": "Read."})
        assert response.status_code == 400


def test_provider_failure_is_not_retried_and_cannot_leak_body_or_key(worker, caplog):
    settings, work = worker
    requests = []

    def handle(request):
        requests.append(request)
        return httpx.Response(500, text="synthetic-provider-secret synthetic-model-key")

    with TestClient(create_app(settings, httpx.MockTransport(handle))) as client:
        result = client.post("/run", json={"run_id": IDENTIFIER, "vault": IDENTIFIER, "prompt": "File."})
    assert result.status_code == 400 and len(requests) == 1
    assert "synthetic-provider-secret" not in result.text + caplog.text
    assert "synthetic-model-key" not in result.text + caplog.text
    assert (work / "wiki/index.md").read_text() == "# Existing index\n"


def test_incomplete_model_response_cannot_publish_partial_edits(worker):
    settings, work = worker
    response = completion({"edits": [{"path": "wiki/new.md", "content": "Partial"}]}, finish_reason="length")
    with TestClient(create_app(settings, httpx.MockTransport(lambda _: httpx.Response(200, json=response)))) as client:
        response = client.post("/run", json={"run_id": IDENTIFIER, "vault": IDENTIFIER, "prompt": "File."})
        assert response.status_code == 400
    assert not (work / "wiki/new.md").exists()


async def test_application_ingest_uses_standalone_worker_and_preserves_originals(service, monkeypatch):
    settings = RunnerSettings(root=service.settings.workspace_dir,
                              model_url="https://model.example.test/v1/chat/completions", model_name="fixture")

    def model(request):
        body = json.loads(request.content)
        supplied = json.loads(body["messages"][1]["content"])
        reference = next(path for path in supplied["files"] if path.startswith("reference/"))
        raw = supplied["files"][reference].splitlines()[0].removeprefix("Source: ")
        assert supplied["filing_request"]["sources"] == [raw]
        assert "filing" in body["response_format"]["json_schema"]["schema"]["properties"]
        return httpx.Response(200, json=completion({"edits": [{
            "path": "wiki/workshop.md",
            "content": f"# Workshop\n\nOpens 09:30.\nSource: {raw}\nReference: {reference}\n"}],
            "filing": {"schema": "wiki-filing/v1", "folder": "raw/workshops", "name": None, "reason": "Workshop."}}))

    worker = create_app(settings, httpx.MockTransport(model))
    native = httpx.AsyncClient

    def clients(**kwargs):
        if kwargs.get("transport") is None:
            kwargs["transport"] = httpx.ASGITransport(app=worker)
        return native(**kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", clients)
    service.settings = replace(service.settings, ingest_url="http://worker.example.test")
    service.runner = service.run_model
    await service.create("owner", "starter", "Starter")
    original = b"The workshop opens at 09:30.\n"
    job = await service.ingest("owner", "starter", "source.txt", base64.b64encode(original).decode())
    await asyncio.gather(*service.tasks)
    outcome = await service.job("owner", job["id"])
    assert outcome["status"] == "completed", outcome
    page = await service.read_page("owner", "starter", "wiki/workshop.md")
    assert "09:30" in page["content"] and f"reference/{job['id']}.txt" in page["content"]
    path = "raw/workshops/source.txt"
    assert path == outcome["filed_path"] and path in page["content"]
    assert service.git.original(service.state.wiki("starter"), path).read_bytes() == original


def test_large_unrelated_page_is_omitted_and_complete_relevant_page_is_supplied(worker):
    settings, work = worker
    (work / "wiki/unrelated.md").write_text("Unrelated background\n" + "x" * 300_000)
    related = "# Workshop\n\nThe workshop closes at 17:00. Source: raw/source.txt\n"
    (work / "wiki/workshop.md").write_text(related)

    def model(request):
        supplied = json.loads(json.loads(request.content)["messages"][1]["content"])
        assert supplied["files"]["wiki/workshop.md"] == related
        assert "wiki/unrelated.md" in supplied["omitted_files"]
        assert "wiki/unrelated.md" not in supplied["files"]
        return httpx.Response(200, json=completion({"edits": [{
            "path": "wiki/workshop.md", "content": related + "It opens at 09:30.\n"}]}))

    with TestClient(create_app(settings, httpx.MockTransport(model))) as client:
        result = client.post("/run", json={"run_id": IDENTIFIER, "vault": IDENTIFIER, "prompt": "File source."})
    assert result.status_code == 200
    assert "closes at 17:00" in (work / "wiki/workshop.md").read_text()
    assert (work / "wiki/unrelated.md").stat().st_size > settings.context_limit


def test_model_cannot_replace_a_page_it_did_not_receive(worker):
    settings, work = worker
    original = "x" * 300_000
    (work / "wiki/large.md").write_text(original)
    response = completion({"edits": [{"path": "wiki/new.md", "content": "New page"},
                                      {"path": "wiki/large.md", "content": "Lost unrelated facts"}]})
    with TestClient(create_app(settings, httpx.MockTransport(lambda _: httpx.Response(200, json=response)))) as client:
        result = client.post("/run", json={"run_id": IDENTIFIER, "vault": IDENTIFIER, "prompt": "File source."})
    assert result.status_code == 400 and "complete content" in result.json()["error"]
    assert (work / "wiki/large.md").read_text() == original
    assert not (work / "wiki/new.md").exists()


def test_oversized_source_is_never_silently_truncated_or_sent_to_model(worker):
    settings, work = worker
    (work / f"reference/{IDENTIFIER}.txt").write_text("x" * 300_000)

    def unexpected(_):
        pytest.fail("Oversized source reached the model")

    with TestClient(create_app(settings, httpx.MockTransport(unexpected))) as client:
        result = client.post("/run", json={"run_id": IDENTIFIER, "vault": IDENTIFIER, "prompt": "File source."})
    assert result.status_code == 400 and "context limit" in result.json()["error"]


def test_markdown_named_directory_does_not_block_ingestion(worker):
    settings, work = worker
    folder = work / "wiki" / "guides.md"
    folder.mkdir()
    (folder / "intro.md").write_text("# Workshop guide\n\nOpens at 09:30.\n")

    def model(request):
        supplied = json.loads(json.loads(request.content)["messages"][1]["content"])
        assert "wiki/guides.md" not in supplied["files"]
        assert "wiki/guides.md/intro.md" in supplied["files"]
        return httpx.Response(200, json=completion({"edits": [{
            "path": "wiki/guides.md/intro.md", "content": "# Workshop guide\n\nCloses at 17:00.\n"}]}))

    with TestClient(create_app(settings, httpx.MockTransport(model))) as client:
        result = client.post("/run", json={"run_id": IDENTIFIER, "vault": IDENTIFIER, "prompt": "File source."})
    assert result.status_code == 200
    assert "Closes at 17:00" in (folder / "intro.md").read_text()


@pytest.mark.parametrize("replace_legacy", [False, True], ids=["unrelated-edit", "refused-replacement"])
def test_non_utf8_accepted_page_is_omitted_and_protected(worker, replace_legacy):
    settings, work = worker
    original = b"# Legacy note\nPrice: \xa310\n"
    (work / "wiki/legacy.md").write_bytes(original)
    calls = []

    def model(request):
        calls.append(request)
        supplied = json.loads(json.loads(request.content)["messages"][1]["content"])
        assert "wiki/legacy.md" in supplied["omitted_files"]
        assert "wiki/legacy.md" not in supplied["files"]
        changes = [{"path": "wiki/new.md", "content": "New source-backed page"}]
        if replace_legacy:
            changes.append({"path": "wiki/legacy.md", "content": "Lost legacy facts"})
        return httpx.Response(200, json=completion({"edits": changes}))

    with TestClient(create_app(settings, httpx.MockTransport(model))) as client:
        result = client.post("/run", json={"run_id": IDENTIFIER, "vault": IDENTIFIER, "prompt": "File source."})
    assert len(calls) == 1
    assert result.status_code == (400 if replace_legacy else 200), result.text
    assert (work / "wiki/legacy.md").read_bytes() == original
    assert (work / "wiki/new.md").exists() is not replace_legacy


@pytest.mark.parametrize("location,value", [
    ("reference", "é" * 600), ("reference", "😀" * 400),
    ("reference", '"' * 1600), ("reference", "\\" * 1600),
    ("reference", "\n" * 1600), ("reference", "\t" * 1600),
    ("reference", "\x01" * 1600), ("prompt", "é" * 600), ("instructions", "😀" * 400),
], ids=["bmp", "nonbmp", "quotes", "backslashes", "newlines", "tabs", "controls", "prompt", "instructions"])
def test_escaped_mandatory_context_refuses_before_provider_request(worker, location, value):
    settings, work = worker
    prompt = "File the source."
    if location == "prompt":
        prompt = value
    else:
        path = work / ("AGENTS.md" if location == "instructions" else f"reference/{IDENTIFIER}.txt")
        path.write_text(value, encoding="utf-8")
    calls = []

    def handle(request):
        calls.append(request)
        return httpx.Response(200, json=completion({"edits": [{"path": "wiki/new.md", "content": "New page"}]}))

    with TestClient(create_app(replace(settings, context_limit=2048), httpx.MockTransport(handle))) as client:
        response = client.post("/run", json={"run_id": IDENTIFIER, "vault": IDENTIFIER, "prompt": prompt})
    assert response.status_code == 400 and "context limit" in response.json()["error"]
    assert calls == [] and not (work / "wiki/new.md").exists()


@pytest.mark.parametrize("offset", [0, -1])
def test_serialized_mandatory_context_accepts_exact_fit_and_refuses_one_byte_over(worker, offset):
    settings, work = worker
    (work / "wiki/index.md").unlink()
    reference = f"reference/{IDENTIFIER}.txt"
    (work / reference).write_text('Résumé: "complete"\\\n' * 50, encoding="utf-8")
    prompt = "File the complete source."
    expected = {"request": prompt,
                "files": {"AGENTS.md": (work / "AGENTS.md").read_text(), reference: (work / reference).read_text()},
                "omitted_files": []}
    size = len(json.dumps(expected).encode("utf-8"))
    assert size >= 1024
    calls = []

    def handle(request):
        supplied = json.loads(request.content)["messages"][1]["content"]
        calls.append(supplied)
        assert len(supplied.encode("utf-8")) == size
        assert json.loads(supplied) == expected
        return httpx.Response(200, json=completion({"edits": [{"path": "wiki/new.md", "content": "New page"}]}))

    with TestClient(create_app(replace(settings, context_limit=size + offset), httpx.MockTransport(handle))) as client:
        response = client.post("/run", json={"run_id": IDENTIFIER, "vault": IDENTIFIER, "prompt": prompt})
    if offset:
        assert response.status_code == 400 and calls == []
        assert not (work / "wiki/new.md").exists()
    else:
        assert response.status_code == 200 and len(calls) == 1


def test_omitted_filename_metadata_alone_cannot_exceed_context_budget(worker):
    settings, work = worker
    for number in range(40):
        (work / "wiki" / (f"page-{number}-" + "x" * 80 + ".md")).write_text("x" * 2000)
    calls = []

    def handle(request):
        calls.append(request)
        return httpx.Response(200, json=completion({"edits": [{"path": "wiki/new.md", "content": "New page"}]}))

    with TestClient(create_app(replace(settings, context_limit=1024), httpx.MockTransport(handle))) as client:
        response = client.post("/run", json={"run_id": IDENTIFIER, "vault": IDENTIFIER, "prompt": "File source."})
    assert response.status_code == 400 and "context limit" in response.json()["error"]
    assert calls == [] and not (work / "wiki/new.md").exists()


@pytest.mark.parametrize("offset", [0, -1])
def test_optional_whole_page_obeys_the_exact_serialized_boundary(worker, offset):
    settings, work = worker
    page = "wiki/résumé.md"
    (work / "wiki/index.md").rename(work / page)
    reference = f"reference/{IDENTIFIER}.txt"
    (work / reference).write_text("Complete source statement.\n" * 50)
    prompt = "File the source."
    expected = {"request": prompt,
                "files": {name: (work / name).read_text() for name in ("AGENTS.md", reference, page)},
                "omitted_files": []}
    limit = len(json.dumps(expected).encode("utf-8")) + offset
    calls = []

    def handle(request):
        text = json.loads(request.content)["messages"][1]["content"]
        data = json.loads(text)
        calls.append(data)
        assert len(text.encode("utf-8")) <= limit
        if offset:
            assert page not in data["files"] and page in data["omitted_files"]
        else:
            assert data == expected and len(text.encode("utf-8")) == limit
        return httpx.Response(200, json=completion({"edits": [{"path": "wiki/new.md", "content": "New page"}]}))

    with TestClient(create_app(replace(settings, context_limit=limit), httpx.MockTransport(handle))) as client:
        response = client.post("/run", json={"run_id": IDENTIFIER, "vault": IDENTIFIER, "prompt": prompt})
    assert response.status_code == 200 and len(calls) == 1


def test_serialized_budget_preserves_complete_relevant_pages_and_omission_protection(worker):
    settings, work = worker
    for number in range(8):
        (work / "wiki" / (f"page-{number}-" + "x" * 64 + ".md")).write_text("x" * 3000)
    (work / "wiki/legacy.md").write_bytes(b"Legacy caf\xe9")
    relevant = "# Workshop\n" + "Workshop opens at 09:30.\n" * 15
    (work / "wiki/workshop.md").write_text(relevant)
    (work / "wiki/unrelated.md").write_text("x" * 1000)
    calls = []

    def handle(request):
        supplied = json.loads(request.content)["messages"][1]["content"]
        calls.append(supplied)
        assert len(supplied.encode("utf-8")) <= 2048
        data = json.loads(supplied)
        assert data["files"]["wiki/workshop.md"] == relevant
        assert {"wiki/legacy.md", "wiki/unrelated.md"} <= set(data["omitted_files"])
        # The entire batch must refuse an attempted replacement of omitted content.
        return httpx.Response(200, json=completion({"edits": [
            {"path": "wiki/new.md", "content": "New page"},
            {"path": "wiki/unrelated.md", "content": "Lost old content"}]}))

    with TestClient(create_app(replace(settings, context_limit=2048), httpx.MockTransport(handle))) as client:
        response = client.post("/run", json={"run_id": IDENTIFIER, "vault": IDENTIFIER, "prompt": "File source."})
    assert response.status_code == 400 and "complete content" in response.json()["error"]
    assert len(calls) == 1 and not (work / "wiki/new.md").exists()
    assert (work / "wiki/unrelated.md").read_text() == "x" * 1000


def test_maintenance_without_new_reference_can_rename_complete_supplied_pages(worker):
    settings, work = worker
    (work / f"reference/{IDENTIFIER}.txt").unlink()
    (work / "reference/accepted.txt").write_text("The workshop opens at 09:30.\n")
    original = "# Workshop\n\nOpens 09:30. Source: `reference/accepted.txt`\n"
    (work / "wiki/workshop.md").write_text(original)
    calls = []

    def model(request):
        payload = json.loads(request.content)
        supplied = json.loads(payload["messages"][1]["content"])
        calls.append(supplied)
        assert supplied["files"]["wiki/workshop.md"] == original
        assert supplied["files"]["reference/accepted.txt"].startswith("The workshop")
        assert supplied["evidence_paths"] == ["raw/source.txt", "reference/accepted.txt"]
        assert payload["response_format"]["json_schema"]["schema"]["properties"]["edits"]["items"][
            "properties"]["content"]["type"] == ["string", "null"]
        return httpx.Response(200, json=completion({"edits": [
            {"path": "wiki/venue.md", "content": original}, {"path": "wiki/workshop.md", "content": None}]}))

    with TestClient(create_app(settings, httpx.MockTransport(model))) as client:
        assert "maintenance-v1" in client.get("/health").json()["capabilities"]
        result = client.post("/run", json={"run_id": IDENTIFIER, "vault": IDENTIFIER,
                                           "job_kind": "maintenance", "prompt": "Rename workshop to venue."})
    assert result.status_code == 200 and len(calls) == 1
    assert (work / "wiki/venue.md").read_text() == original and not (work / "wiki/workshop.md").exists()
    assert (work / "reference/accepted.txt").read_text() == "The workshop opens at 09:30.\n"


@pytest.mark.parametrize("kind", [None, "unknown", [], {}, 1])
def test_unknown_worker_kind_refuses_before_model(worker, kind):
    settings, _ = worker

    def unexpected(_):
        pytest.fail("Unsupported job kind reached model")

    with TestClient(create_app(settings, httpx.MockTransport(unexpected))) as client:
        response = client.post("/run", json={"run_id": IDENTIFIER, "vault": IDENTIFIER,
                                             "job_kind": kind, "prompt": "Organize."})
    assert response.status_code == 400 and "kind" in response.json()["error"]


@pytest.mark.parametrize("kind", ["ingest", None])
def test_ingest_compatibility_still_requires_current_reference_and_forbids_deletion(worker, kind):
    settings, work = worker
    request = {"run_id": IDENTIFIER, "vault": IDENTIFIER, "prompt": "Organize."}
    if kind:
        request["job_kind"] = kind
    response = completion({"edits": [{"path": "wiki/index.md", "content": None}]})
    with TestClient(create_app(settings, httpx.MockTransport(lambda _: httpx.Response(200, json=response)))) as client:
        result = client.post("/run", json=request)
        assert result.status_code == 400 and "Only maintenance" in result.json()["error"]
        (work / f"reference/{IDENTIFIER}.txt").unlink()
        result = client.post("/run", json=request)
        assert result.status_code == 400 and "preserved source reference" in result.json()["error"]
    assert (work / "wiki/index.md").exists()


@pytest.mark.parametrize("target", ["wiki/omitted.md", "wiki/missing.md", "raw/source.txt",
                                  "reference/accepted.txt", "AGENTS.md", "wiki/symlink.md"])
def test_maintenance_cannot_delete_omitted_missing_or_protected_files(worker, target):
    settings, work = worker
    (work / "wiki/omitted.md").write_text("x" * (settings.context_limit + 1))
    (work / "reference/accepted.txt").write_text("Accepted evidence")
    (work / "wiki/symlink.md").symlink_to(work / "wiki/index.md")
    # Test the symlink separately, since context refuses any symlink before calling the model.
    if target != "wiki/symlink.md":
        (work / "wiki/symlink.md").unlink()
    response = completion({"edits": [{"path": "wiki/new.md", "content": "New page"},
                                      {"path": target, "content": None}]})
    with TestClient(create_app(settings, httpx.MockTransport(lambda _: httpx.Response(200, json=response)))) as client:
        result = client.post("/run", json={"run_id": IDENTIFIER, "vault": IDENTIFIER,
                                           "job_kind": "maintenance", "prompt": "Organize."})
    assert result.status_code == 400
    assert not (work / "wiki/new.md").exists()
    assert (work / "raw/source.txt").read_text() == "Original source\n"
    assert (work / "AGENTS.md").exists()


def test_maintenance_context_budget_charges_evidence_inventory_and_escaped_content(worker):
    from wiki_hub.runner import context

    settings, work = worker
    settings = replace(settings, context_limit=1800)
    (work / "wiki/index.md").write_text("# Map\n\n" + "\\quoted\"\n" * 300)
    for number in range(20):
        (work / f"reference/accepted-{number}.txt").write_text("Evidence\n" * 80)
    _, supplied = context(settings, {"run_id": IDENTIFIER, "vault": IDENTIFIER,
                                     "job_kind": "maintenance", "prompt": "Organize the map."})
    assert len(json.dumps(supplied).encode("utf-8")) <= settings.context_limit
    assert "wiki/index.md" in supplied["omitted_files"] and "wiki/index.md" not in supplied["files"]
    assert len(supplied["evidence_paths"]) == 22
    assert all((work / name).read_text() == content for name, content in supplied["files"].items())


def test_maintenance_skips_gitignore_under_raw_and_reference_but_refuses_other_hidden_files(worker):
    from wiki_hub.gitstore import ContentError
    from wiki_hub.runner import context

    settings, work = worker
    (work / "raw/.gitignore").write_text("*.tmp\n")
    (work / "raw/sub").mkdir(parents=True, exist_ok=True)
    (work / "raw/sub/.gitignore").write_text("*.bak\n")
    (work / "reference/.gitignore").write_text("*.log\n")

    _, supplied = context(settings, {"run_id": IDENTIFIER, "vault": IDENTIFIER,
                                     "job_kind": "maintenance", "prompt": "Organize."})
    assert "raw/source.txt" in supplied["evidence_paths"]
    assert all(not p.endswith("/.gitignore") for p in supplied["evidence_paths"])
    assert all(not p.endswith("/.gitignore") for p in supplied["files"])
    assert all(not p.endswith("/.gitignore") for p in supplied["omitted_files"])

    (work / "raw/.hidden").write_text("unexpected\n")
    with pytest.raises(ContentError):
        context(settings, {"run_id": IDENTIFIER, "vault": IDENTIFIER,
                           "job_kind": "maintenance", "prompt": "Organize."})
