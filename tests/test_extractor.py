"""The parser boundary accepts bounded bundles and drains uncertain transfers."""

import asyncio
import base64
import hashlib
import io
import json
import os
import random
import socket
import subprocess
import sys
import time
from email.message import EmailMessage
from pathlib import Path

import httpx
import pytest
from docx import Document
from test_pdf_extraction import pdf_tools as pdf_tools
from test_pdf_extraction import synthetic_pdf

from wiki_hub.extraction import ExtractionError
from wiki_hub.extraction_bundle import (
    IngestExtraction,
    PreviewExtraction,
    extract_bundle,
    file_info,
    initial_accounting,
)
from wiki_hub.extractor import (
    END,
    INVALID,
    MAX_ACCOUNTING_BYTES,
    MAX_DERIVED_BYTES,
    MEMORY,
    STOPPED,
    TIME,
    UNAVAILABLE,
    ExtractionClient,
    child_environment,
    frame,
)


def source_request(tmp_path, data=b"Synthetic source", filename="note.txt"):
    (tmp_path / "raw").mkdir(exist_ok=True)
    identifier = "a" * 32
    part = f"raw/{identifier}-{filename}"
    (tmp_path / part).write_bytes(data)
    return IngestExtraction(tmp_path, identifier, (part,))


def receipt(request, data=b"Synthetic extracted text"):
    header = {"outcome": "extracted", "texts": [{"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}],
              "files": [], "accounting": [{**entry, "status": "extracted"} for entry in initial_accounting(request)]}
    return header, data


async def test_remote_success_uses_one_upload_and_terminal_erasure(tmp_path):
    request = source_request(tmp_path)
    header, data = receipt(request)
    methods = []

    async def handle(incoming):
        methods.append(incoming.method)
        if incoming.method == "PUT":
            return httpx.Response(201, json={"reserved": True})
        assert incoming.method == "POST"
        assert (await incoming.aread()).endswith(b"Synthetic source")
        return httpx.Response(200, content=frame(header) + data + END)

    result = await ExtractionClient(
        "http://extractor.example.com", transport=httpx.MockTransport(handle)
    ).extract(request)
    assert result.texts == (data.decode(),)
    assert result.accounting[0]["sha256"] == hashlib.sha256(b"Synthetic source").hexdigest()
    assert methods == ["PUT", "POST"]
    assert not list(tmp_path.glob(".extract-result-*"))
    assert (tmp_path / request.parts[0]).read_bytes() == b"Synthetic source"


async def test_remote_retries_on_429_busy_then_succeeds(tmp_path):
    request = source_request(tmp_path)
    header, data = receipt(request)
    puts = 0

    async def handle(incoming):
        nonlocal puts
        if incoming.method == "PUT":
            puts += 1
            if puts < 3:
                return httpx.Response(429, json={"error": "Busy"})
            return httpx.Response(201, json={"reserved": True})
        assert incoming.method == "POST"
        return httpx.Response(200, content=frame(header) + data + END)

    client = ExtractionClient(
        "http://extractor.example.com",
        transport=httpx.MockTransport(handle),
        busy_wait_seconds=2.0,
        busy_retry_interval=0.01,
    )
    result = await client.extract(request)
    assert puts == 3
    assert result.texts == (data.decode(),)


async def test_remote_429_busy_exhaustion_fails_without_erasing_other_run(tmp_path):
    request = source_request(tmp_path)
    methods = []

    async def handle(incoming):
        methods.append(incoming.method)
        return httpx.Response(429, json={"error": "Busy"})

    client = ExtractionClient(
        "http://extractor.example.com",
        transport=httpx.MockTransport(handle),
        busy_wait_seconds=0.03,
        busy_retry_interval=0.01,
    )
    with pytest.raises(ExtractionError, match="unavailable"):
        await client.extract(request)
    assert len(methods) >= 2
    assert all(m == "PUT" for m in methods)


@pytest.mark.parametrize("fault", ["path", "duplicate", "bytes", "hash", "truncated", "tail",
                                 "accounting", "accounting_bytes"])
async def test_invalid_result_is_not_installed_and_is_erased(tmp_path, fault):
    request = source_request(tmp_path)
    header, data = receipt(request)
    item = {"path": f"reference/{request.identifier}/images/1.png", "bytes": 1,
            "sha256": hashlib.sha256(b"x").hexdigest()}
    if fault == "path":
        header["files"] = [{**item, "path": "../outside"}]
    elif fault == "duplicate":
        header["files"] = [item, item]
    elif fault == "bytes":
        header["files"] = [{**item, "bytes": MAX_DERIVED_BYTES + 1}]
    elif fault == "hash":
        header["texts"][0]["sha256"] = "f" * 64
    elif fault == "accounting":
        header["accounting"][0]["sha256"] = "f" * 64
    elif fault == "accounting_bytes":
        header["accounting"][0]["parts"] = [{"reason": "x" * MAX_ACCOUNTING_BYTES}]
    body = frame(header) + data + (b"" if fault == "truncated" else END) + (b"x" if fault == "tail" else b"")
    methods = []

    async def handle(incoming):
        methods.append(incoming.method)
        if incoming.method == "PUT":
            return httpx.Response(201, json={"reserved": True})
        if incoming.method == "DELETE":
            return httpx.Response(200, json={"erased": True})
        return httpx.Response(200, content=body)

    with pytest.raises(ExtractionError, match=INVALID):
        await ExtractionClient("http://extractor.example.com", transport=httpx.MockTransport(handle)).extract(request)
    assert methods == ["PUT", "POST", "DELETE"]
    assert not (tmp_path / "reference").exists()
    assert not list(tmp_path.glob(".extract-result-*"))
    assert (tmp_path / request.parts[0]).read_bytes() == b"Synthetic source"


@pytest.mark.parametrize("lost_reply", [False, True])
async def test_offline_and_uncertain_reservation_never_upload_source(tmp_path, lost_reply):
    request = source_request(tmp_path)
    methods = []

    async def handle(incoming):
        methods.append(incoming.method)
        if incoming.method == "DELETE" and lost_reply:
            return httpx.Response(200, json={"erased": True})
        error = httpx.ReadError if lost_reply else httpx.ConnectError
        raise error("synthetic unavailable", request=incoming)

    with pytest.raises(ExtractionError, match=UNAVAILABLE):
        await asyncio.wait_for(ExtractionClient("http://extractor.example.com", transport=httpx.MockTransport(handle))
                               .extract(request), 2)
    assert methods == ["PUT", "DELETE"]


async def test_failed_remote_extraction_preserves_job_identity_and_never_runs_model(service):
    await service.create("owner", "starter", "Starter")
    calls = []

    async def handle(incoming):
        calls.append(incoming.method)
        if incoming.method == "PUT":
            return httpx.Response(201, json={"reserved": True})
        assert incoming.method == "POST"
        return httpx.Response(200, content=frame({"outcome": "failed", "error": MEMORY, "accounting": []}) + END)

    async def no_model(*args):
        pytest.fail("Failed extraction must not start a model")

    service.extractor = ExtractionClient("http://extractor.example.com", transport=httpx.MockTransport(handle))
    service.runner = no_model
    job = await service.ingest("owner", "starter", "note.txt", base64.b64encode(b"Original").decode(),
                               submission_id="extractor-failure")
    await asyncio.gather(*service.tasks)
    retained = service.state.job(job["id"])
    assert retained["status"] == "failed" and retained["revision"] is None
    assert retained["error"] == MEMORY
    assert Path(retained["source_path"]).read_bytes() == b"Original"
    replay = await service.ingest("owner", "starter", "note.txt", base64.b64encode(b"Original").decode(),
                                  submission_id="extractor-failure")
    assert replay["id"] == retained["id"]
    assert calls == ["PUT", "POST"]
    evidence = service._extraction_accounting(job["id"])
    assert evidence["sources"][0]["status"] == "failed"
    assert evidence["sources"][0]["sha256"] == hashlib.sha256(b"Original").hexdigest()


async def test_uncertain_upload_holds_fences_through_repeated_cancellation(service):
    await service.create("owner", "starter", "Starter")
    cleaning = asyncio.Event()
    release = asyncio.Event()
    methods = []

    async def handle(incoming):
        methods.append(incoming.method)
        if incoming.method == "PUT":
            return httpx.Response(201, json={"reserved": True})
        if incoming.method == "POST":
            await incoming.aread()
            raise httpx.ReadError("lost uploaded reply", request=incoming)
        cleaning.set()
        if not release.is_set():
            raise httpx.ConnectError("cleanup unavailable", request=incoming)
        return httpx.Response(200, json={"erased": True})

    service.extractor = ExtractionClient("http://extractor.example.com", transport=httpx.MockTransport(handle))
    task = asyncio.create_task(service.extract_preview("owner", "starter", "note.txt", "bm90ZQ=="))
    try:
        await asyncio.wait_for(cleaning.wait(), 2)
        task.cancel()
        await asyncio.sleep(.02)
        task.cancel()
        await asyncio.sleep(.02)
        assert not task.done()
        assert service.write_lock("starter").locked()
        assert service.extraction_slot.locked()
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
    assert task.cancelled()
    assert not service.write_lock("starter").locked()
    assert not service.extraction_slot.locked()
    assert methods.count("POST") == 1
    assert methods.count("DELETE") >= 2


def test_child_environment_does_not_leak_api_credentials_or_python_libraries(tmp_path, monkeypatch):
    monkeypatch.setenv("FORGEJO_PASSWORD", "synthetic-secret")
    monkeypatch.setenv("PYTHONPATH", "/wrong/interpreter/stdlib")
    monkeypatch.setenv("PYTHONHOME", "/wrong/interpreter")
    environment = child_environment(tmp_path, "owner", "run")
    assert not {"FORGEJO_PASSWORD", "PYTHONPATH", "PYTHONHOME"} & environment.keys()
    assert environment["HOME"] == str(tmp_path)
    assert environment["TMPDIR"] == str(tmp_path / "tmp")


@pytest.fixture
def extractor_server(tmp_path):
    if sys.platform != "linux":
        pytest.skip("The isolated service runs on Linux")
    processes = []

    def start(*, tools=None, wall=20, defer_producer=False, input_limit=32 * 1024 * 1024):
        root = tmp_path / f"server-{len(processes)}"
        root.mkdir()
        scratch = root / "scratch"
        events = root / "memory.events"
        events.write_text("oom_kill 0\n")
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        delay = """
import asyncio
create_task = asyncio.create_task
async def deferred(coroutine):
    try:
        await asyncio.sleep(60)
        return await coroutine
    finally:
        coroutine.close()
def spawn(coroutine, **kwargs):
    if getattr(coroutine, 'cr_code', None) and coroutine.cr_code.co_name == 'produce':
        coroutine = deferred(coroutine)
    return create_task(coroutine, **kwargs)
asyncio.create_task = spawn
""" if defer_producer else ""
        code = delay + (
            "import sys; from pathlib import Path; import uvicorn; "
            "from wiki_hub.extractor import create_app, ExtractorSettings; "
            "uvicorn.run(create_app(ExtractorSettings(scratch=Path(sys.argv[1]), "
            "memory_events=Path(sys.argv[2]), require_tmpfs=False, require_memory_limit=False, "
            "wall_seconds=float(sys.argv[4]), reservation_seconds=.2, input_limit=int(sys.argv[5]))), "
            "host='127.0.0.1', "
            "port=int(sys.argv[3]), access_log=False)"
        )
        environment = {**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)}
        if tools:
            environment["PATH"] = str(tools) + os.pathsep + environment.get("PATH", os.defpath)
        log = (root / "server.log").open("wb")
        process = subprocess.Popen([sys.executable, "-c", code, str(scratch), str(events), str(port), str(wall),
                                    str(input_limit)],
                                   env=environment, stdout=log, stderr=log)
        processes.append((process, log))
        url = f"http://127.0.0.1:{port}"
        deadline = time.monotonic() + 15
        with httpx.Client(trust_env=False) as client:
            while time.monotonic() < deadline:
                try:
                    if client.get(url + "/health").status_code == 200:
                        return url, scratch, events
                except httpx.HTTPError:
                    pass
                if process.poll() is not None:
                    pytest.fail((root / "server.log").read_text())
                time.sleep(.02)
        pytest.fail("Extractor did not become ready")

    yield start
    for process, log in processes:
        process.terminate()
        try:
            process.wait(10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(5)
        log.close()


async def test_real_child_bundle_preserves_docx_email_and_visuals(tmp_path, extractor_server):
    tools = tmp_path / "tools"
    tools.mkdir()
    converter(tools, "tesseract", "print('Synthetic diagram text')\n")
    url, scratch, _ = extractor_server(tools=tools)
    work = tmp_path / "work"
    work.mkdir()
    request = source_request(work)
    identifier = request.identifier
    docx = work / "raw" / f"{identifier}-meeting.docx"
    document = Document()
    document.add_paragraph("Synthetic meeting opens at 09:30.")
    document.save(docx)
    email = EmailMessage()
    email.set_content("Synthetic email body")
    from io import BytesIO

    from PIL import Image
    image = BytesIO()
    Image.new("RGB", (8, 8), color="white").save(image, format="PNG")
    email.add_attachment(image.getvalue(), maintype="image", subtype="png", filename="diagram.png")
    eml = work / "raw" / f"{identifier}-letter.eml"
    eml.write_bytes(email.as_bytes())
    request = IngestExtraction(work, identifier,
                               (*request.parts, str(docx.relative_to(work)), str(eml.relative_to(work))))
    before = [file_info(work / part) for part in request.parts]
    result = await ExtractionClient(url).extract(request)
    assert "Synthetic source" in result.texts[0]
    assert "Synthetic meeting opens at 09:30." in result.texts[1]
    assert "Synthetic email body" in result.texts[2]
    assert "Synthetic diagram text" in result.texts[2]
    assert [file_info(work / part) for part in request.parts] == before
    manifest = json.loads((work / f"reference/{identifier}-visuals.json").read_text())
    assert manifest and (work / manifest[0]["path"]).read_bytes() == image.getvalue()
    assert all(item["status"] == "extracted" for item in result.accounting)
    assert list(scratch.iterdir()) == []
    async with httpx.AsyncClient(trust_env=False) as client:
        assert (await client.get(url + "/health")).json()["active_runs"] == 0


def converter(tools, name, code):
    path = tools / name
    path.write_text(f"#!{sys.executable}\n" + code)
    path.chmod(0o700)


async def test_converted_image_originals_do_not_consume_the_rendered_image_budget(tmp_path, extractor_server):
    from PIL import Image

    tools = tmp_path / "tools"
    tools.mkdir()
    converter(tools, "tesseract", "print('Synthetic scanned text')\n")
    url, scratch, _ = extractor_server(tools=tools, wall=60)
    image = Image.new("RGB", (2000, 1950), "white")
    noise = Image.frombytes("RGB", (2000, 1462), random.Random(0).randbytes(2000 * 1462 * 3))
    image.paste(noise, (0, 0))
    output = io.BytesIO()
    image.save(output, format="TIFF")
    original = output.getvalue()
    email = EmailMessage()
    email.set_content("Two synthetic scans")
    for number in (1, 2):
        email.add_attachment(original, maintype="image", subtype="tiff", filename=f"scan-{number}.tif")
    data = email.as_bytes()
    assert len(data) < 32 * 1024 * 1024
    work = tmp_path / "work"
    work.mkdir()
    request = source_request(work, data, "scans.eml")
    result = await ExtractionClient(url).extract(request)
    assert "Synthetic scanned text" in result.texts[0]
    manifest = json.loads((work / f"reference/{request.identifier}-visuals.json").read_text())
    assert len(manifest) == 2
    assert all((work / item["source"]).read_bytes() == original for item in manifest)
    assert sum((work / item["path"]).stat().st_size for item in manifest) < 20_000_000
    derived = {item[key] for item in manifest for key in ("source", "path")}
    assert sum((work / name).stat().st_size for name in derived) > 40_065_536
    assert (work / request.parts[0]).read_bytes() == data
    assert not list(scratch.iterdir())


async def test_heif_photo_email_visuals_cross_extractor_boundary_as_jpeg(tmp_path, extractor_server):
    import pillow_heif
    from PIL import Image

    tools = tmp_path / "tools"
    tools.mkdir()
    converter(tools, "tesseract", "print('Synthetic photo text')\n")
    url, scratch, _ = extractor_server(tools=tools, wall=60)
    # Noise keeps lossless PNG derivatives near 9 MB each: four would exceed the visual budget.
    noise = Image.frombytes("RGB", (2000, 1500), random.Random(0).randbytes(2000 * 1500 * 3))
    output = io.BytesIO()
    pillow_heif.from_pillow(noise).save(output, quality=50)
    original = output.getvalue()
    email = EmailMessage()
    email.set_content("Four synthetic photos")
    for number in range(1, 5):
        email.add_attachment(original, maintype="image", subtype="heic", filename=f"IMG_{number}.HEIC")
    work = tmp_path / "work"
    work.mkdir()
    request = source_request(work, email.as_bytes(), "photos.eml")
    result = await ExtractionClient(url).extract(request)
    assert "Four synthetic photos" in result.texts[0] and "Synthetic photo text" in result.texts[0]
    manifest = json.loads((work / f"reference/{request.identifier}-visuals.json").read_text())
    assert len(manifest) == 4
    assert all(item["mime_type"] == "image/jpeg" and item["path"].endswith(".jpg") for item in manifest)
    assert all((work / item["source"]).read_bytes() == original for item in manifest)
    assert sum((work / item["path"]).stat().st_size for item in manifest) < 20_000_000
    assert not list(scratch.iterdir())


async def test_success_accounting_can_exceed_the_failure_retention_limit(tmp_path, extractor_server):
    subtype = ("x-" + "\U0001F4C4" * 158).encode()
    lines = [b"MIME-Version: 1.0", b'Content-Type: multipart/mixed; boundary="b"', b"", b"--b",
             b"Content-Type: text/plain", b"", b"Synthetic body"]
    for number in range(505):
        lines.extend([b"--b", b"Content-Type: text/" + subtype, b"", f"Synthetic {number}".encode()])
    data = b"\r\n".join([*lines, b"--b--", b""])
    work = tmp_path / "work"
    work.mkdir()
    request = source_request(work, data, "parts.eml")
    expected = extract_bundle(request)
    assert len(json.dumps(expected.accounting, ensure_ascii=True).encode()) > 1_000_000
    assert sum(map(len, expected.texts)) < 2_000_000
    url, scratch, _ = extractor_server()
    result = await ExtractionClient(url).extract(request)
    assert result == expected
    assert not list(scratch.iterdir())


async def test_child_kill_and_memory_event_fail_once_then_accept_control(tmp_path, extractor_server):
    tools = tmp_path / "tools"
    tools.mkdir()
    converter(tools, "pdfimages", "print('')\n")
    converter(tools, "pdfinfo", "print('Page    1 size: 612 x 792 pts')\n")
    converter(tools, "pdftotext", "import os, signal\nos.kill(os.getppid(), signal.SIGKILL)\n")
    url, scratch, events = extractor_server(tools=tools)
    work = tmp_path / "preview"
    work.mkdir()
    (work / "note.pdf").write_bytes(b"%PDF-1.4\nSynthetic")
    with pytest.raises(ExtractionError, match=STOPPED):
        await ExtractionClient(url).extract(PreviewExtraction(work, "note.pdf"))
    assert not list(scratch.iterdir())
    converter(tools, "pdftotext", "print('\\f')\n")
    (work / "note.pdf").write_bytes(synthetic_pdf([(612, 792)], text=False))
    converter(tools, "tesseract",
              f"from pathlib import Path\nPath({str(events)!r}).write_text('oom_kill 1\\n')\nraise SystemExit(7)\n")
    with pytest.raises(ExtractionError, match=MEMORY):
        await ExtractionClient(url).extract(PreviewExtraction(work, "note.pdf"))
    assert not list(scratch.iterdir())
    (work / "control.txt").write_text("Control survives")
    result = await ExtractionClient(url).extract(PreviewExtraction(work, "control.txt"))
    assert result.texts == ("Control survives",)
    async with httpx.AsyncClient(trust_env=False) as client:
        health = (await client.get(url + "/health")).json()
    assert health["runs"] == 3 and health["active_runs"] == 0


@pytest.mark.parametrize("ending", ["cancel", "timeout", "success"])
async def test_completion_erases_env_clearing_setsid_descendant(tmp_path, extractor_server, ending):
    tools = tmp_path / "tools"
    tools.mkdir()
    pidfile = tmp_path / "descendant.pid"
    converter(tools, "pdfimages", "print('')\n")
    converter(tools, "pdfinfo", "print('Page    1 size: 612 x 792 pts')\n")
    converter(tools, "pdftotext", (
        "import subprocess, sys, time\nfrom pathlib import Path\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time;time.sleep(60)'], "
        "start_new_session=True, env={}, stdin=subprocess.DEVNULL, "
        "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        f"pid_path = Path({str(pidfile)!r})\n"
        "pending_path = pid_path.with_suffix('.pending')\n"
        "pending_path.write_text(str(child.pid))\n"
        "pending_path.replace(pid_path)\n"
        + ("print('Synthetic digital text\\f')\n" if ending == "success" else "time.sleep(60)\n")
    ))
    url, scratch, _ = extractor_server(tools=tools, wall=2 if ending == "timeout" else 20)
    work = tmp_path / "work"
    work.mkdir()
    (work / "source.pdf").write_bytes(synthetic_pdf([(612, 792)], text=False))
    task = asyncio.create_task(ExtractionClient(url).extract(PreviewExtraction(work, "source.pdf")))
    try:
        async with asyncio.timeout(10):
            while not pidfile.exists():
                await asyncio.sleep(.02)
        if ending == "cancel":
            task.cancel()
            await asyncio.sleep(.01)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        elif ending == "timeout":
            with pytest.raises(ExtractionError, match=TIME):
                await task
        else:
            assert "Synthetic digital text" in (await task).texts[0]
        assert not Path("/proc", pidfile.read_text()).exists()
        assert list(scratch.iterdir()) == []
        async with httpx.AsyncClient(trust_env=False) as client:
            assert (await client.get(url + "/health")).json()["active_runs"] == 0
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("existing", ["file", "symlink"])
async def test_result_cannot_overwrite_or_follow_existing_workspace_paths(tmp_path, existing):
    request = source_request(tmp_path)
    header, text = receipt(request)
    name = f"reference/{request.identifier}/images/1.png"
    target = tmp_path / name
    target.parent.mkdir(parents=True)
    original = tmp_path / "keep.png"
    original.write_bytes(b"Keep")
    if existing == "file":
        target.write_bytes(b"Keep")
    else:
        target.symlink_to(original)
    header["files"] = [{"path": name, "bytes": 1, "sha256": hashlib.sha256(b"x").hexdigest()}]
    methods = []

    async def handle(incoming):
        methods.append(incoming.method)
        if incoming.method == "PUT":
            return httpx.Response(201, json={"reserved": True})
        return httpx.Response(200, content=frame(header) + text + b"x" + END)

    with pytest.raises(ExtractionError, match=INVALID):
        await ExtractionClient("http://extractor.example.com", transport=httpx.MockTransport(handle)).extract(request)
    assert target.read_bytes() == original.read_bytes() == b"Keep"
    assert methods == ["PUT", "POST"]


async def test_oversized_originals_report_the_input_limit(tmp_path, extractor_server):
    url, scratch, _ = extractor_server(input_limit=8)
    request = source_request(tmp_path)
    with pytest.raises(ExtractionError, match="extraction input limit") as error:
        await ExtractionClient(url).extract(request)
    assert INVALID not in str(error.value)
    assert (tmp_path / request.parts[0]).read_bytes() == b"Synthetic source"
    assert list(scratch.iterdir()) == []


async def test_deleted_and_expired_reservations_reject_late_uploads(extractor_server):
    url, scratch, _ = extractor_server()
    async with httpx.AsyncClient(trust_env=False) as client:
        for identifier, expire in (("b" * 32, False), ("c" * 32, True)):
            assert (await client.put(url + "/v1/runs/" + identifier)).status_code == 201
            if expire:
                await asyncio.sleep(.3)
            else:
                assert (await client.delete(url + "/v1/runs/" + identifier)).json() == {"erased": True}
            assert (await client.post(url + "/v1/extract/" + identifier, content=b"Source")).status_code == 409
        assert (await client.get(url + "/health")).json()["active_runs"] == 0
    assert list(scratch.iterdir()) == []


async def test_delete_before_producer_starts_finishes_upload_and_erasure(extractor_server):
    url, scratch, _ = extractor_server(defer_producer=True)
    identifier = "d" * 32
    async with httpx.AsyncClient(trust_env=False) as client:
        assert (await client.put(url + "/v1/runs/" + identifier)).status_code == 201
        upload = asyncio.create_task(client.post(url + "/v1/extract/" + identifier, content=b"Synthetic source"))
        async with asyncio.timeout(2):
            while (await client.get(url + "/health")).json()["runs"] == 0:
                await asyncio.sleep(.01)
        response = await asyncio.wait_for(client.delete(url + "/v1/runs/" + identifier), 2)
        assert response.json() == {"erased": True}
        assert (await asyncio.wait_for(upload, 2)).content == b""
        assert (await client.get(url + "/health")).json()["active_runs"] == 0
    assert not list(scratch.iterdir())


@pytest.mark.parametrize("placement", ["upload", "email"])
async def test_large_pdf_visuals_cross_extractor_boundary(tmp_path, extractor_server, pdf_tools, placement):
    from wiki_hub.visuals import image_inputs

    original = synthetic_pdf([(2384, 1684), (1684, 2384)])
    data, name = original, "drawing.pdf"
    if placement == "email":
        message = EmailMessage()
        message.set_content("File the drawing overview.")
        message.add_attachment(original, maintype="application", subtype="pdf", filename="drawing.pdf")
        data, name = message.as_bytes(), "drawing.eml"
    work = tmp_path / "work"
    work.mkdir()
    request = source_request(work, data, name)
    # Two A1 pages are rendered and OCR'd; allow for loaded CI workers.
    url, scratch, _ = extractor_server(wall=60)
    result = await ExtractionClient(url).extract(request)
    items = json.loads((work / f"reference/{request.identifier}-visuals.json").read_text())
    assert len(image_inputs(work, request.identifier, items)) == 2
    assert len({item["source"] for item in items}) == 1
    assert (work / items[0]["source"]).read_bytes() == original
    assert all(f"[Page {n}]" in result.texts[0] for n in (1, 2))
    assert (work / request.parts[0]).read_bytes() == data
    assert not list(scratch.iterdir())


async def test_payload_chunk_equal_to_end_marker_does_not_truncate_stream(tmp_path, extractor_server):
    url, scratch, _ = extractor_server()
    work = tmp_path / "work"
    work.mkdir()
    request = source_request(work, data=END, filename="marker.txt")
    result = await ExtractionClient(url).extract(request)
    assert result.texts == (END.decode(),)
    assert not list(scratch.iterdir())


async def test_remote_extractor_accepts_zero_byte_source(tmp_path, extractor_server):
    url, scratch, _ = extractor_server()
    work = tmp_path / "work"
    work.mkdir()
    request = source_request(work, data=b"", filename="empty.txt")
    result = await ExtractionClient(url).extract(request)
    assert result.texts == ("",)
    assert result.accounting[0]["bytes"] == 0
    assert not list(scratch.iterdir())


async def test_remote_extractor_allow_unsupported_round_trip(tmp_path, extractor_server):
    url, scratch, _ = extractor_server()
    work = tmp_path / "work"
    (work / "raw").mkdir(parents=True)
    identifier = "e" * 32
    txt_part = f"raw/{identifier}-notes.txt"
    dwg_part = f"raw/{identifier}-plan.dwg"
    (work / txt_part).write_bytes(b"Synthetic supported note")
    (work / dwg_part).write_bytes(b"AC1032\x00\x00\x01\x02synthetic dwg")

    # Solo unsupported with allow_unsupported=True
    solo_req = IngestExtraction(work, identifier, (dwg_part,), allow_unsupported=True)
    solo = await ExtractionClient(url).extract(solo_req)
    assert solo.texts == (None,)
    assert solo.accounting[0]["status"] == "unsupported"
    assert not list(scratch.iterdir())

    # Mixed bundle with allow_unsupported=True
    mixed_req = IngestExtraction(work, identifier, (txt_part, dwg_part), allow_unsupported=True)
    mixed = await ExtractionClient(url).extract(mixed_req)
    assert mixed.texts == ("Synthetic supported note", None)
    assert [entry["status"] for entry in mixed.accounting] == ["extracted", "unsupported"]
    assert not list(scratch.iterdir())
