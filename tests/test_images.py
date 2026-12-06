"""Synthetic image decode, preservation and actual multimodal transport regressions."""
import asyncio
import base64
import hashlib
import io
import json
import shutil
import subprocess
from dataclasses import replace
from email.message import EmailMessage

import httpx
import pytest
from PIL import Image, ImageDraw, ImageFont
from starlette.testclient import TestClient
from test_runner import worker as worker

from wiki_hub import extraction
from wiki_hub.gitstore import ContentError
from wiki_hub.runner import create_app
from wiki_hub.visuals import VisualSources, image_inputs


def image_bytes(mode="RGBA", size=(640, 160), text="", fmt="PNG", **kwargs):
    image = Image.new(mode, size, "white")
    if text:
        ImageDraw.Draw(image).text((20, 45), text, fill="black", font=ImageFont.load_default(size=36))
    output = io.BytesIO()
    image.save(output, format=fmt, **kwargs)
    return output.getvalue()


def test_rgba_uses_direct_tesseract_and_preserves_original(tmp_path, monkeypatch):
    if not shutil.which("tesseract"):
        pytest.skip("Local Tesseract is unavailable")
    path = tmp_path / "receipt.png"
    original = image_bytes(text="SYNTHETIC RECEIPT 12345")
    path.write_bytes(original)
    calls, command = [], extraction.command
    def run(args, **kwargs):
        calls.append(args)
        return command(args, **kwargs)
    monkeypatch.setattr(extraction, "command", run)
    text = extraction.extract_text(path)
    assert "SYNTHETIC RECEIPT 12345" in text and "OCR-derived" in text
    assert len(calls) == 1 and calls[0][0] == "tesseract" and calls[0][1] == str(path)
    assert path.read_bytes() == original


@pytest.mark.parametrize("suffix", [".jpg", ".jpeg"])
def test_mpo_extracts_only_primary_frame_and_accounts_for_unread_frames(tmp_path, monkeypatch, suffix):
    if not shutil.which("tesseract"):
        pytest.skip("Local Tesseract is unavailable")
    monkeypatch.setenv("WIKI_OCR_LANGUAGES", "eng")
    source = tmp_path / ("camera" + suffix)
    original = image_bytes(mode="RGB", text="SYNTHETIC PRIMARY 12345", fmt="MPO", save_all=True,
                           append_images=[Image.new("RGB", (640, 160), "black")])
    source.write_bytes(original)
    with Image.open(source) as image:
        assert image.format == "MPO" and image.n_frames == 2
    command = extraction.command

    def primary_ocr(args, **kwargs):
        with Image.open(args[1]) as rendered:
            assert rendered.format == "PNG" and getattr(rendered, "n_frames", 1) == 1
        return command(args, **kwargs)

    monkeypatch.setattr(extraction, "command", primary_ocr)
    text = extraction.extract_text(source)
    assert "SYNTHETIC PRIMARY 12345" in text
    manifest = [json.loads(line) for line in text.split("Extraction manifest (JSON Lines):\n")[1].splitlines()]
    assert any(part["kind"] == "image" and part["status"] == "extracted" for part in manifest)
    assert any(part["status"] == "unsupported" and "additional MPO frames were not read" in part["reason"]
               for part in manifest)
    assert source.read_bytes() == original
    assert list(tmp_path.iterdir()) == [source]


def test_truncated_mpo_does_not_claim_its_primary_frame_was_extracted(tmp_path, monkeypatch):
    original = image_bytes(mode="RGB", text="SYNTHETIC PRIMARY 12345", fmt="MPO", save_all=True,
                           append_images=[Image.new("RGB", (640, 160), "black")])
    source = tmp_path / "camera.jpg"
    source.write_bytes(original[:len(original) // 3])
    monkeypatch.setattr(extraction, "command", lambda *a, **k: pytest.fail("Truncated image reached OCR"))
    with pytest.raises(extraction.ExtractionError, match="decoding failed") as error:
        extraction.extract_text(source)
    assert not any(part["kind"] == "image-frames" for part in error.value.manifest)


def test_unsupported_decoded_image_format_still_fails_before_ocr(tmp_path, monkeypatch):
    path = tmp_path / "actually-gif.jpg"
    path.write_bytes(image_bytes(mode="RGB", fmt="GIF"))
    monkeypatch.setattr(extraction, "command", lambda *a, **k: pytest.fail("Unsupported image reached OCR"))
    with pytest.raises(ContentError, match="Unsupported decoded image format"):
        extraction.extract_text(path)


@pytest.mark.parametrize("value", [b"not an image", image_bytes()[:60], image_bytes()[:-30]])
def test_invalid_or_truncated_image_fails_before_ocr(tmp_path, monkeypatch, value):
    path = tmp_path / "bad.png"
    path.write_bytes(value)
    monkeypatch.setattr(extraction, "command", lambda *a, **k: pytest.fail("Invalid image reached OCR"))
    with pytest.raises(ContentError, match="decoding failed"):
        extraction.extract_text(path)


@pytest.mark.parametrize("fmt", ["PNG", "MPO"])
def test_decoded_pixel_bound_is_checked_before_ocr(tmp_path, monkeypatch, fmt):
    path = tmp_path / "large.png"
    kwargs = {"save_all": True, "append_images": [Image.new("RGB", (20, 20), "black")]} if fmt == "MPO" else {}
    path.write_bytes(image_bytes(mode="RGB", size=(20, 20), fmt=fmt, **kwargs))
    monkeypatch.setattr(extraction, "MAX_PIXELS", 100)
    monkeypatch.setattr(extraction, "command", lambda *a, **k: pytest.fail("Oversized image reached OCR"))
    with pytest.raises(ContentError, match="20×20.*100 decoded pixels"):
        extraction.extract_text(path)


def test_orientation_and_format_derivative_are_temporary_and_original_stays_exact(tmp_path, monkeypatch):
    path = tmp_path / "rotated.jpg"
    exif = Image.Exif()
    exif[274] = 6
    original = image_bytes(mode="RGB", size=(80, 40), fmt="JPEG", exif=exif)
    path.write_bytes(original)
    temporary = []
    def run(args, **kwargs):
        derivative = extraction.Path(args[1])
        temporary.append(derivative)
        with Image.open(derivative) as image:
            assert image.size == (40, 80)
        return b""
    monkeypatch.setattr(extraction, "command", run)
    assert "valid image; OCR found no readable text" in extraction.extract_text(path)
    assert path.read_bytes() == original and all(not p.exists() for p in temporary)


@pytest.mark.parametrize("failure, expected", [
    (FileNotFoundError(), "requires the installed tesseract"),
    (subprocess.TimeoutExpired("tesseract", 300), "exceeded 300 seconds"),
    (subprocess.CompletedProcess([], 2, stdout=b"", stderr=b"SECRET SOURCE"), "failed \\(exit 2\\)"),
])
def test_tool_errors_are_specific_without_raw_stderr(monkeypatch, failure, expected):
    def run(*args, **kwargs):
        if isinstance(failure, Exception):
            raise failure
        return failure
    monkeypatch.setattr(extraction.subprocess, "run", run)
    with pytest.raises(extraction.ExtractionError, match=expected) as error:
        extraction.command(["tesseract", "image.png", "stdout"], timeout=300)
    assert "SECRET" not in str(error.value)


def test_nested_image_bytes_survive_email_temporary_lifetime(tmp_path, monkeypatch):
    for name in ("raw", "reference"):
        (tmp_path / name).mkdir()
    original = image_bytes()
    inner = EmailMessage()
    inner.set_content("Synthetic rendering attached.")
    inner.add_attachment(original, maintype="image", subtype="png", filename="drawing.png")
    outer = EmailMessage()
    outer.set_content("Forwarded drawing")
    outer.add_attachment(inner, filename="forward.eml")
    source = tmp_path / "raw" / ("a" * 32 + "-message.eml")
    source.write_bytes(outer.as_bytes())
    before = source.read_bytes()
    collector = VisualSources(tmp_path, "a" * 32)
    monkeypatch.setattr(extraction, "command", lambda *a, **k: b"")
    text = extraction.extract_text(source, visuals=collector, origin=str(source.relative_to(tmp_path)))
    collector.save()
    assert "Visual inspection is required" in text
    assert len(collector.items) == 1
    item = collector.items[0]
    assert "attachment 1 (forward.eml): attachment 1 (drawing.png)" in item["origin"]
    assert (tmp_path / item["source"]).read_bytes() == original
    assert image_inputs(tmp_path, "a" * 32, collector.items)[0][1] == original
    assert source.read_bytes() == before


def visual_request(work, identifier):
    path = f"raw/{identifier}-drawing.png"
    value = image_bytes()
    (work / path).write_bytes(value)
    item = {"path": path, "source": path, "mime_type": "image/png", "sha256": hashlib.sha256(value).hexdigest()}
    return {"run_id": identifier, "vault": identifier, "prompt": "Inspect the drawing.", "images": [item]}, value


def test_repeated_unconverted_images_keep_unique_visual_paths(tmp_path):
    source = tmp_path / "attached.png"
    original = image_bytes()
    source.write_bytes(original)
    collector = VisualSources(tmp_path, "a" * 32)
    collector.add(source, source, "Attachment 1")
    collector.add(source, source, "Attachment 2")
    assert [data for _, data in image_inputs(tmp_path, "a" * 32, collector.items)] == [original, original]


def test_standalone_delivers_actual_image_bytes_without_tools(worker):
    settings, work = worker
    settings = replace(settings, supports_images=True)
    request, original = visual_request(work, work.name)
    received = []
    def handle(req):
        payload = json.loads(req.content)
        received.append(payload)
        content = payload["messages"][1]["content"]
        assert content[1]["text"].endswith(request["images"][0]["path"])
        uri = content[2]["image_url"]["url"]
        assert uri.startswith("data:image/png;base64,")
        assert base64.b64decode(uri.split(",", 1)[1]) == original
        assert "tools" not in payload
        return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {
            "content": json.dumps({"edits": [{"path": "wiki/drawing.md", "content": "Synthetic drawing."}]})}}]})
    with TestClient(create_app(settings, httpx.MockTransport(handle))) as client:
        assert "image-input-v1" in client.get("/health").json()["capabilities"]
        assert client.post("/run", json=request).status_code == 200
    assert len(received) == 1
    assert (work / request["images"][0]["path"]).read_bytes() == original


@pytest.mark.parametrize("case", ["unsupported", "digest", "traversal", "symlink", "count", "bytes"])
def test_standalone_visual_refusal_precedes_model_request(worker, monkeypatch, case):
    from wiki_hub import visuals
    settings, work = worker
    settings = replace(settings, supports_images=case != "unsupported")
    request, _ = visual_request(work, work.name)
    if case == "digest":
        request["images"][0]["sha256"] = "0" * 64
    elif case == "traversal":
        request["images"][0]["path"] = f"raw/{work.name}-../../private.png"
    elif case == "symlink":
        path = work / request["images"][0]["path"]
        path.unlink()
        path.symlink_to(work / "raw/source.txt")
    elif case == "count":
        request["images"] *= 9
    elif case == "bytes":
        monkeypatch.setattr(visuals, "MAX_VISUAL_BYTES", 1)
    def unexpected(_):
        pytest.fail("Rejected input reached the model")
    with TestClient(create_app(settings, httpx.MockTransport(unexpected))) as client:
        assert client.post("/run", json=request).status_code == 400


async def test_app_requires_capability_before_posting_images(service, monkeypatch):
    from wiki_hub import service as service_module
    identifier = "a" * 32
    service.settings = replace(service.settings, ingest_url="http://worker.example.test")
    work = service.settings.workspace_dir / identifier
    for name in ("raw", "reference"):
        (work / name).mkdir(parents=True)
    request, _ = visual_request(work, identifier)
    (work / f"reference/{identifier}-visuals.json").write_text(json.dumps(request["images"]))
    calls = []
    def handle(req):
        calls.append(req.method)
        assert req.url.path == "/health"
        return httpx.Response(200, json={"status": "healthy"})
    client = httpx.AsyncClient
    monkeypatch.setattr(service_module.httpx, "AsyncClient",
                        lambda **kw: client(**kw, transport=httpx.MockTransport(handle)))
    with pytest.raises(ContentError, match="no model run started"):
        await service.run_model(work, {"id": identifier, "kind": "ingest", "instructions": ""},
                                "raw/source.png", "reference/a.txt")
    assert calls == ["GET"]


async def test_citation_retry_on_visual_job_does_not_fail_sandbox_400(service, monkeypatch, tmp_path):
    from wiki_hub import service as service_module
    from wiki_hub.runner import RunnerSettings
    identifier = "b" * 32
    work = service.settings.workspace_dir / identifier
    for name in ("wiki", "raw", "reference"):
        (work / name).mkdir(parents=True)
    (work / "AGENTS.md").write_text("Rules.\n")
    (work / "wiki/index.md").write_text("# Index\n")
    (work / f"reference/{identifier}.txt").write_text("Extracted text.\n")
    request, _ = visual_request(work, identifier)
    (work / f"reference/{identifier}-visuals.json").write_text(json.dumps(request["images"]))
    settings = RunnerSettings(
        root=service.settings.workspace_dir,
        model_url="http://model.example.test",
        model_name="synthetic",
        supports_images=True,
    )
    service.settings = replace(service.settings, ingest_url="http://worker.example.test")
    seen_bodies = []

    def handle_model(req):
        seen_bodies.append(json.loads(req.content))
        drawing_path = request["images"][0]["path"]
        edit = {"path": "wiki/drawing.md", "content": f"# Drawing\n\nSee `{drawing_path}`.\n"}
        return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {
            "content": json.dumps({"edits": [edit]})}}]})

    app = create_app(settings, httpx.MockTransport(handle_model))
    transport = httpx.ASGITransport(app=app)
    client_cls = httpx.AsyncClient
    monkeypatch.setattr(service_module.httpx, "AsyncClient",
                        lambda **kw: client_cls(**{**kw, "transport": kw.get("transport", transport)}))

    job = {
        "id": identifier,
        "kind": "ingest",
        "instructions": "File this image.",
        "citation_feedback": "In wiki/drawing.md: A new evidence citation does not resolve: raw/emails/",
    }
    await service.run_model(work, job, request["images"][0]["path"], f"reference/{identifier}.txt")
    assert len(seen_bodies) == 1
    user_content = seen_bodies[0]["messages"][1]["content"]
    assert isinstance(user_content, str)  # Citation-correction retry omits redundant visual inputs.
    assert "evidence_paths" not in user_content
    assert "In wiki/drawing.md: A new evidence citation does not resolve: raw/emails/" in user_content


def test_standalone_accepts_visual_inputs_on_retry_run_id(worker):
    settings, work = worker
    settings = replace(settings, supports_images=True)
    request, _ = visual_request(work, work.name)
    request["run_id"] = f"{work.name}-retry"
    def handle(_):
        return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {
            "content": json.dumps({"edits": [{"path": "wiki/drawing.md", "content": "Synthetic drawing."}]})}}]})
    with TestClient(create_app(settings, httpx.MockTransport(handle))) as client:
        assert client.post("/run", json=request).status_code == 200


async def test_image_ingest_preserves_visual_sources_and_reference(service, monkeypatch):
    await service.create("owner", "starter", "Starter")
    original = image_bytes()
    monkeypatch.setattr(extraction, "command", lambda *a, **k: b"")
    async def runner(work, job, raw, reference):
        images = json.loads((work / f"reference/{job['id']}-visuals.json").read_text())
        assert image_inputs(work, job["id"], images)[0][1] == original
        assert "valid image; OCR found no readable text" in (work / reference).read_text()
        (work / "wiki/drawing.md").write_text(f"# Drawing\n\nA visual source. Source: `{raw}`\n")
    service.runner = runner
    job = await service.ingest("owner", "starter", "drawing.png", base64.b64encode(original).decode())
    await asyncio.gather(*service.tasks)
    result = await service.job("owner", job["id"])
    assert result["status"] == "completed", result
    wiki = service.state.wiki("starter")
    retained = await asyncio.to_thread(service.git.original, wiki, result["filed_path"])
    assert retained.read_bytes() == original


def test_mislabelled_image_uses_decoded_format_without_changing_original(tmp_path, monkeypatch):
    source = tmp_path / 'actually-png.jpg'
    original = image_bytes()
    source.write_bytes(original)
    monkeypatch.setattr(extraction, 'command', lambda *a, **kw: b'')
    for folder in ('raw', 'reference'):
        (tmp_path / folder).mkdir()
    collector = VisualSources(tmp_path, 'a' * 32)
    extraction.extract_text(source, visuals=collector)
    item, data = image_inputs(tmp_path, 'a' * 32, collector.items)[0]
    assert item['mime_type'] == 'image/png' and data.startswith(b'\x89PNG')
    assert (tmp_path / item['source']).read_bytes() == source.read_bytes() == original


@pytest.mark.parametrize('mode', ['bytes', 'frames'])
def test_image_input_bounds_and_multiple_frames_refuse_explicitly(tmp_path, monkeypatch, mode):
    source = tmp_path / 'source.png'
    if mode == 'bytes':
        source.write_bytes(image_bytes())
        monkeypatch.setattr(extraction, 'MAX_IMAGE_BYTES', 1)
        expected = 'Image input exceeds 1 bytes'
    else:
        image = Image.new('RGB', (20, 20), 'white')
        image.save(source, save_all=True, append_images=[Image.new('RGB', (20, 20), 'black')])
        expected = 'Multi-frame images require conversion'
    with pytest.raises(ContentError, match=expected):
        extraction.extract_text(source)


async def test_image_job_through_actual_bundled_worker_protocol(service, monkeypatch):
    from wiki_hub.runner import RunnerSettings
    original = image_bytes()
    calls = []
    def model(request):
        calls.append(request)
        parts = json.loads(request.content)['messages'][1]['content']
        assert base64.b64decode(parts[2]['image_url']['url'].split(',', 1)[1]) == original
        supplied = json.loads(parts[0]['text'])
        reference = next(name for name in supplied['files'] if name.startswith('reference/'))
        raw = supplied['files'][reference].splitlines()[0].removeprefix('Source: ')
        return httpx.Response(200, json={'choices': [{'finish_reason': 'stop', 'message': {'content': json.dumps({
            'edits': [{'path': 'wiki/drawing.md', 'content': f'# Drawing\n\nVisual evidence. Source: `{raw}`\n'}]})}}]})
    settings = RunnerSettings(root=service.settings.workspace_dir, model_url='https://model.example.test/run',
                              model_name='fixture-model', supports_images=True)
    app = create_app(settings, httpx.MockTransport(model))
    native = httpx.AsyncClient
    def clients(**kwargs):
        if kwargs.get('transport') is None:
            kwargs['transport'] = httpx.ASGITransport(app=app)
        return native(**kwargs)
    monkeypatch.setattr(httpx, 'AsyncClient', clients)
    monkeypatch.setattr(extraction, 'command', lambda *a, **kw: b'')
    service.settings = replace(service.settings, ingest_url='http://worker.example.test')
    service.runner = service.run_model
    await service.create('owner', 'starter', 'Starter')
    job = await service.ingest('owner', 'starter', 'drawing.png', base64.b64encode(original).decode())
    await asyncio.gather(*service.tasks)
    result = await service.job('owner', job['id'])
    assert result['status'] == 'completed', result
    assert len(calls) == 1


def test_palette_alpha_survives_into_delivered_visual_bytes(tmp_path, monkeypatch):
    source = tmp_path / 'palette.png'
    image = Image.new('P', (10, 10))
    image.putpalette([255, 0, 0, 0, 0, 255] + [0] * 762)
    image.putpixel((1, 1), 1)
    image.save(source, transparency=bytes([0, 128] + [255] * 254))
    original = source.read_bytes()
    for name in ('raw', 'reference'):
        (tmp_path / name).mkdir()
    collector = VisualSources(tmp_path, 'a' * 32)
    seen = []
    def ocr(args, **kwargs):
        with Image.open(args[1]) as derivative:
            seen.append([derivative.getpixel((0, 0))[3], derivative.getpixel((1, 1))[3]])
        return b''
    monkeypatch.setattr(extraction, 'command', ocr)
    extraction.extract_text(source, visuals=collector)
    _, delivered = image_inputs(tmp_path, 'a' * 32, collector.items)[0]
    with Image.open(io.BytesIO(delivered)) as visual:
        assert [visual.getpixel((0, 0))[3], visual.getpixel((1, 1))[3]] == [0, 128]
    assert seen == [[0, 128]]
    assert source.read_bytes() == (tmp_path / collector.items[0]['source']).read_bytes() == original


async def test_embedded_images_do_not_collide_with_a_submitted_filename(service, monkeypatch):
    await service.create('owner', 'starter', 'Starter')
    message = EmailMessage()
    message.set_content('Synthetic image attached.')
    message.add_attachment(image_bytes(), maintype='image', subtype='png', filename='drawing.png')
    monkeypatch.setattr(extraction, 'command', lambda *a, **kw: b'')
    async def runner(work, job, raw, reference):
        images = json.loads((work / f"reference/{job['id']}-visuals.json").read_text())
        assert image_inputs(work, job['id'], images)
        assert (work / f"raw/{job['id']}-images").read_bytes() == b'Companion note'
        (work / 'wiki/drawing.md').write_text(f'# Drawing\n\nVisual source. Source: `{raw}`\n')
    service.runner = runner
    job = await service.ingest('owner', 'starter', 'message.eml', base64.b64encode(message.as_bytes()).decode(),
                               attachments=[{'filename': 'images',
                                             'content_base64': base64.b64encode(b'Companion note').decode()}])
    await asyncio.gather(*service.tasks)
    result = await service.job('owner', job['id'])
    assert result['status'] == 'completed', result


@pytest.mark.parametrize('mode', ['RGBA', 'L'])
def test_oriented_tiff_keeps_dimensions_and_pixel_placement_in_ocr_and_delivery(tmp_path, monkeypatch, mode):
    from PIL import ImageChops
    source = tmp_path / 'oriented.tiff'
    image = Image.new(mode, (80, 40), 'white')
    ImageDraw.Draw(image).rectangle((0, 0, 19, 9), fill='black')
    exif = Image.Exif()
    exif[274] = 6
    image.save(source, exif=exif)
    original = source.read_bytes()
    for name in ('raw', 'reference'):
        (tmp_path / name).mkdir()
    collector = VisualSources(tmp_path, 'a' * 32)
    def verify_pixels(image):
        assert image.size == (40, 80)
        assert ImageChops.invert(image.convert('L')).getbbox() == (30, 0, 40, 20)
    def ocr(args, **kwargs):
        with Image.open(args[1]) as derivative:
            verify_pixels(derivative)
        return b''
    monkeypatch.setattr(extraction, 'command', ocr)
    extraction.extract_text(source, visuals=collector)
    _, delivered = image_inputs(tmp_path, 'a' * 32, collector.items)[0]
    with Image.open(io.BytesIO(delivered)) as visual:
        verify_pixels(visual)
    assert (tmp_path / collector.items[0]['source']).read_bytes() == source.read_bytes() == original


@pytest.mark.parametrize("wrapped", [False, True], ids=["alternative", "mixed"])
@pytest.mark.parametrize("named", [False, True], ids=["content-id-only", "filename"])
def test_inline_images_in_alternative_body_reach_visual_delivery(tmp_path, monkeypatch, wrapped, named):
    for folder in ("raw", "reference"):
        (tmp_path / folder).mkdir()
    original = image_bytes(text="SYNTHETIC DRAWING")
    message = EmailMessage()
    message.set_content("Plain body with the drawing in its HTML alternative.")
    message.add_alternative('<p>Drawing</p><img src="cid:drawing">', subtype="html")
    message.get_payload()[1].add_related(
        original, maintype="image", subtype="png", cid="<drawing>",
        **({"filename": "drawing.png"} if named else {}))
    if wrapped:
        message.add_attachment(b"Separate text attachment.", maintype="text", subtype="plain", filename="note.txt")
    source = tmp_path / "raw" / ("a" * 32 + "-message.eml")
    before = message.as_bytes()
    source.write_bytes(before)
    collector = VisualSources(tmp_path, "a" * 32)
    monkeypatch.setattr(extraction, "command", lambda *a, **k: b"")
    text = extraction.extract_text(source, visuals=collector)
    assert "Plain body" in text
    assert "Visual inspection is required" in text
    assert len(collector.items) == 1
    item = collector.items[0]
    assert (tmp_path / item["source"]).read_bytes() == original
    assert image_inputs(tmp_path, "a" * 32, collector.items)[0][1] == original
    assert source.read_bytes() == before
    if wrapped:
        assert "Separate text attachment." in text


def test_inline_body_images_obey_the_existing_visual_limit(tmp_path, monkeypatch):
    for folder in ("raw", "reference"):
        (tmp_path / folder).mkdir()
    message = EmailMessage()
    message.set_content("Drawings in the alternative body.")
    message.add_alternative("<p>Drawings</p>", subtype="html")
    for number in range(9):
        message.get_payload()[1].add_related(
            image_bytes(size=(10, 10)), maintype="image", subtype="png", cid=f"<drawing-{number}>")
    source = tmp_path / "raw" / ("a" * 32 + "-message.eml")
    source.write_bytes(message.as_bytes())
    monkeypatch.setattr(extraction, "command", lambda *a, **k: b"")
    with pytest.raises(ContentError, match="at most 8 visual images"):
        extraction.extract_text(source, visuals=VisualSources(tmp_path, "a" * 32))
