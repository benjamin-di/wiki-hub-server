"""Real synthetic Office packages through the bounded converter and ingest path."""

import asyncio
import base64
from email.message import EmailMessage
from pathlib import Path
from zipfile import ZipFile

import pytest
from docx import Document
from openpyxl import Workbook
from pptx import Presentation
from pptx.util import Inches

from wiki_hub.extraction import ExtractionError, extract_text
from wiki_hub.gitstore import ContentError


@pytest.fixture(params=["docx", "xlsx", "pptx"])
def office_source(request, tmp_path):
    path = tmp_path / ("source." + request.param)
    if request.param == "docx":
        doc = Document()
        doc.add_paragraph("Synthetic document canary 4826.")
        doc.save(path)
    elif request.param == "xlsx":
        book = Workbook()
        book.active.append(["Identifier", "Amount", "Formula"])
        book.active.append(["00123", 4826, "=B2+1"])
        book.save(path)
    else:
        deck = Presentation()
        slide = deck.slides.add_slide(deck.slide_layouts[6])
        slide.shapes.add_textbox(Inches(1), Inches(1), Inches(5), Inches(1)).text = "Synthetic slide canary 4826."
        slide.notes_slide.notes_text_frame.text = "Synthetic speaker note."
        deck.save(path)
    return path


def test_native_office_read_retains_original_and_discloses_limits(office_source):
    original = office_source.read_bytes()
    text = extract_text(office_source)
    assert "4826" in text
    assert "preserved native original" in text and "incomplete" in text
    if office_source.suffix == ".pptx":
        assert "Synthetic speaker note" in text
    if office_source.suffix == ".xlsx":
        # Pandas may infer identifiers as numbers. The native cell is authoritative.
        assert "Identifier" in text and "Formula" in text
    assert office_source.read_bytes() == original


@pytest.mark.parametrize("named", [True, False])
def test_office_email_attachment_has_attribution_and_preserved_mime(office_source, tmp_path, named):
    message = EmailMessage()
    message.set_content("Please file this synthetic source.")
    subtype = {".docx": "vnd.openxmlformats-officedocument.wordprocessingml.document",
               ".xlsx": "vnd.openxmlformats-officedocument.spreadsheetml.sheet",
               ".pptx": "vnd.openxmlformats-officedocument.presentationml.presentation"}[office_source.suffix]
    message.add_attachment(office_source.read_bytes(), maintype="application",
                           subtype="octet-stream" if named else subtype,
                           **({"filename": office_source.name} if named else {}))
    path = tmp_path / "source.eml"
    original = message.as_bytes()
    path.write_bytes(original)
    text = extract_text(path)
    assert "Attachment 1:" in text and "4826" in text
    if named:
        assert office_source.name in text
    assert path.read_bytes() == original


@pytest.mark.parametrize("suffix", [".docx", ".xlsx", ".pptx"])
def test_corrupt_or_encrypted_office_fails_clearly(suffix, tmp_path):
    source = tmp_path / ("source" + suffix)
    source.write_bytes(bytes.fromhex("d0cf11e0a1b11ae1") + b"synthetic encrypted container")
    with pytest.raises(ContentError, match="corrupt or encrypted"):
        extract_text(source)
    with ZipFile(source, "w") as package:
        package.writestr("unrelated.xml", "<nothing/>")
    with pytest.raises(ContentError, match="does not match"):
        extract_text(source)


@pytest.mark.parametrize("office_source", ["docx", "pptx"], indirect=True)
def test_converter_failure_and_output_limit_are_not_partial_success(office_source, monkeypatch):
    def failed(*_args, **_kwargs):
        raise ExtractionError("Source extraction with markitdown exceeded the text limit.")
    monkeypatch.setattr("wiki_hub.extraction.command", failed)
    with pytest.raises(ExtractionError, match="text limit"):
        extract_text(office_source)


async def test_office_ingest_preserves_native_source_and_reference(service, office_source):
    await service.create("owner", "starter", "Starter")
    original = office_source.read_bytes()
    job = await service.ingest("owner", "starter", office_source.name, base64.b64encode(original).decode())
    await asyncio.gather(*service.tasks)
    result = await service.job("owner", job["id"])
    assert result["status"] == "completed", result
    wiki = service.state.wiki("starter")
    source = await asyncio.to_thread(service.git.original, wiki, result["filed_path"])
    reference = await asyncio.to_thread(service.git.read, service.git.repo("starter"), f"reference/{job['id']}.txt")
    assert Path(source).read_bytes() == original
    assert b"4826" in reference
