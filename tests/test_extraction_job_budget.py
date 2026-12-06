"""Synthetic grouped-extraction integration acceptance for #40."""

import asyncio
import base64
import io
from email.message import EmailMessage

import pytest
from PIL import Image

from wiki_hub import extraction
from wiki_hub.visuals import image_inputs


async def test_job_shares_one_deadline_across_all_retained_sources(service, monkeypatch):
    await service.create("owner", "starter", "Starter")
    baseline = (await service.history("owner", "starter"))[0]["revision"]
    message = EmailMessage()
    message.set_content("Body")
    message.add_attachment(b"%PDF-1.4\nsynthetic", maintype="application", subtype="pdf", filename="part.pdf")
    original = message.as_bytes()
    encoded = base64.b64encode(original).decode()
    clock, timeouts = [0.0], []
    monkeypatch.setattr(extraction, "monotonic", lambda: clock[0])
    subprocess_run = extraction.subprocess.run

    def run(args, **kwargs):
        if args[0] not in {"pdftotext", "pdfimages", "pdfinfo"}:
            return subprocess_run(args, **kwargs)
        timeouts.append(kwargs["timeout"])
        clock[0] += 80
        output = {"pdftotext": b"Page\f", "pdfinfo": b"Page    1 size: 612 x 792 pts\n"}.get(args[0], b"")
        return extraction.subprocess.CompletedProcess(args, 0, stdout=output)

    monkeypatch.setattr(extraction.subprocess, "run", run)
    job = await service.ingest("owner", "starter", "a.eml", encoded,
                               attachments=[{"filename": "b.eml", "content_base64": encoded}])
    await asyncio.gather(*service.tasks)
    result = await service.job("owner", job["id"])
    assert result["status"] == "failed" and "budget" in result["error"]
    assert timeouts == [120, 120, 120, 60]
    assert (await service.history("owner", "starter"))[0]["revision"] == baseline
    for name in ("a.eml", "b.eml"):
        assert (service.settings.state_dir / "sources" / job["id"] / name).read_bytes() == original


@pytest.mark.parametrize("filename", ["drawing", "drawing.txt"])
async def test_magic_detected_image_reaches_visual_worker_without_image_extension(service, monkeypatch, filename):
    await service.create("owner", "starter", "Starter")
    output = io.BytesIO()
    Image.new("RGB", (8, 8), "white").save(output, "PNG")
    original = output.getvalue()
    monkeypatch.setattr(extraction, "command", lambda *a, **kw: b"")
    runner = service.runner
    observed = []

    async def inspect(work, job, raw, reference):
        import json

        manifest = work / f"reference/{job['id']}-visuals.json"
        assert manifest.exists(), "Magic-detected images must retain and deliver visual evidence"
        items = json.loads(manifest.read_text())
        observed.extend(image_inputs(work, job["id"], items))
        assert (work / items[0]["source"]).read_bytes() == original
        await runner(work, job, raw, reference)

    service.runner = inspect
    job = await service.ingest("owner", "starter", filename, base64.b64encode(original).decode())
    await asyncio.gather(*service.tasks)
    result = await service.job("owner", job["id"])
    assert result["status"] == "completed", result
    assert len(observed) == 1 and observed[0][1].startswith(b"\x89PNG")


@pytest.mark.parametrize("folder", ["raw", "wiki", "reference"])
def test_binary_original_text_suffix_keeps_derived_text_utf8_rules(service, tmp_path, folder):
    from wiki_hub.gitstore import ContentError

    (tmp_path / folder).mkdir(exist_ok=True)
    path = f"{folder}/source.txt"
    (tmp_path / path).write_bytes(b"\xff\x00")
    if folder == "raw":
        service.git._validate_files(tmp_path, [path.encode()])
    else:
        with pytest.raises(ContentError, match="UTF-8"):
            service.git._validate_files(tmp_path, [path.encode()])
