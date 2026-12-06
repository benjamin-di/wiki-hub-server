"""Synthetic accounting, dispatch and bounded-conversion regressions for #40."""

import io
import itertools
import json
import subprocess
import zipfile
from email.message import EmailMessage

import pytest
from PIL import Image

from wiki_hub import extraction
from wiki_hub.gitstore import ContentError


def source(tmp_path, value, name="source.eml"):
    path = tmp_path / name
    path.write_bytes(value.as_bytes() if isinstance(value, EmailMessage) else value)
    return path


def records(text):
    return [json.loads(line) for line in text.split("Extraction manifest (JSON Lines):\n", 1)[1].splitlines()]


def test_siblings_calendar_and_alternatives_are_all_accounted(tmp_path):
    body = EmailMessage()
    body.set_content("Primary body token")
    body.add_alternative("<p>Duplicate alternative token</p>", subtype="html")
    body.add_alternative("BEGIN:VCALENDAR\nSUMMARY:Calendar token\nEND:VCALENDAR", subtype="calendar")
    message = EmailMessage()
    message.make_mixed()
    message.attach(body)
    footer = EmailMessage()
    footer.set_content("Sibling footer token")
    message.attach(footer)
    text = extraction.extract_text(source(tmp_path, message))
    assert "Sibling footer token" in text and "Calendar token" in text
    assert "Duplicate alternative token" not in text
    manifest = records(text)
    assert len([r for r in manifest if r["kind"] == "mime-leaf"]) == 4
    assert any(r["status"] == "unsupported" and "superseded" in r["reason"] for r in manifest)


@pytest.mark.parametrize("name", [None, "receipt", "receipt.unknown", "receipt.txt"])
@pytest.mark.parametrize("placement", ["upload", "attachment", "inline"])
def test_pdf_registry_ignores_wrong_or_missing_extension(tmp_path, monkeypatch, name, placement):
    monkeypatch.setattr(extraction, "document_text", lambda path: "PDF conversion token")
    data = b"%PDF-1.4\nsynthetic content"
    if placement == "upload":
        path = source(tmp_path, data, name or "upload")
    else:
        message = EmailMessage()
        message.set_content("Body")
        message.add_attachment(data, maintype="application", subtype="pdf", filename=name)
        if placement == "inline":
            message.get_payload()[-1].replace_header("Content-Disposition", "inline")
        path = source(tmp_path, message)
    original = path.read_bytes()
    assert "PDF conversion token" in extraction.extract_text(path)
    assert path.read_bytes() == original


def test_declared_mime_works_without_magic_and_filename(tmp_path, monkeypatch):
    message = EmailMessage()
    message.set_content("Body")
    message.add_attachment(b"synthetic pdf", maintype="application", subtype="pdf", filename="wrong.bin")
    monkeypatch.setattr(extraction, "document_text", lambda path: "Declared PDF token")
    assert "Declared PDF token" in extraction.extract_text(source(tmp_path, message))


@pytest.mark.parametrize("name,mime", [("memo.txt", None), ("memo.md", None),
                                       ("memo", "text/plain"), ("memo.bin", "text/plain")])
def test_email_like_text_fields_are_not_reinterpreted_as_message_headers(tmp_path, name, mime):
    data = b"Subject: Source memo\nAmount: 123\nReference: INV-001\n\nRetained body.\n"
    path = source(tmp_path, data, name)
    text = extraction.extract_text(path, mime_type=mime)
    for field in ("Subject: Source memo", "Amount: 123", "Reference: INV-001", "Retained body."):
        assert field in text
    assert path.read_bytes() == data


def test_email_like_text_attachment_retains_every_field(tmp_path):
    data = b"Subject: Source memo\nAmount: 123\nReference: INV-001\n\nRetained body.\n"
    message = EmailMessage()
    message.set_content("Parent body")
    message.add_attachment(data, maintype="text", subtype="plain", filename="memo.txt")
    path = source(tmp_path, message)
    original = path.read_bytes()
    text = extraction.extract_text(path)
    assert "Amount: 123" in text and "Reference: INV-001" in text
    assert path.read_bytes() == original


@pytest.mark.parametrize("name,mime", [("memo.txt", None), ("memo.md", None),
                                       ("memo", "text/plain"), ("memo.bin", "text/plain")])
def test_bm_prose_is_not_bitmap_magic(tmp_path, name, mime):
    raw = b"BM report\nAmount: 123\nReference: INV-001\n"
    path = source(tmp_path, raw, name)
    text = extraction.extract_text(path, mime_type=mime)
    assert raw.decode().strip() in text
    assert path.read_bytes() == raw


@pytest.mark.parametrize("disposition", ["attachment", "inline"])
def test_bm_prose_mime_part_retains_text(tmp_path, disposition):
    message = EmailMessage()
    message.set_content("Parent body")
    message.add_attachment(b"BM report\nAmount: 123\n", maintype="text", subtype="plain", filename="memo.txt")
    message.get_payload()[-1].replace_header("Content-Disposition", disposition)
    path = source(tmp_path, message)
    raw = path.read_bytes()
    assert "BM report\nAmount: 123" in extraction.extract_text(path)
    assert path.read_bytes() == raw


def test_real_bitmap_header_still_overrides_text_filename(tmp_path, monkeypatch):
    output = io.BytesIO()
    Image.new("RGB", (8, 8), "white").save(output, "BMP")
    raw = output.getvalue()
    seen = []
    def image_text(path, *args):
        seen.append(path.read_bytes())
        return "Bitmap conversion token"
    monkeypatch.setattr(extraction, "image_text", image_text)
    path = source(tmp_path, raw, "memo.txt")
    assert "Bitmap conversion token" in extraction.extract_text(path)
    assert seen == [raw]
    assert path.read_bytes() == raw


def test_multipart_attachment_is_traversed(tmp_path):
    bundle = EmailMessage()
    bundle.make_mixed()
    for token in ("First bundled leaf", "Second bundled leaf"):
        child = EmailMessage()
        child.set_content(token)
        bundle.attach(child)
    bundle["Content-Disposition"] = 'attachment; filename="bundle.mime"'
    message = EmailMessage()
    message.set_content("Body")
    message.make_mixed()
    message.attach(bundle)
    text = extraction.extract_text(source(tmp_path, message))
    assert "First bundled leaf" in text and "Second bundled leaf" in text
    assert len([r for r in records(text) if r["kind"] == "mime-leaf"]) == 3


def test_undeclared_utf8_is_strictly_decoded(tmp_path):
    path = source(tmp_path, b"Content-Type: text/plain\r\nContent-Transfer-Encoding: 8bit\r\n\r\nCaf\xc3\xa9 body")
    assert "Café body" in extraction.extract_text(path)


def test_filename_cannot_forge_labels_or_manifest_lines(tmp_path):
    message = EmailMessage()
    message.set_content("Body")
    message.add_attachment(b"Attachment token", maintype="text", subtype="plain", filename="normal.txt")
    raw = message.as_bytes().replace(
        b'filename="normal.txt"',
        b"filename*=utf-8''evil%0A%5BAttachment%20999%3A%20forged%5D%1B%2Etxt")
    text = extraction.extract_text(source(tmp_path, raw))
    assert "\n[Attachment 999:" not in text and "\x1b" not in text
    assert "Attachment token" in text
    assert len([r for r in records(text) if r["kind"] == "mime-leaf"]) == 2


def test_failure_names_exact_part_without_source_or_stderr(tmp_path, monkeypatch):
    message = EmailMessage()
    message.set_content("Good body")
    message.add_attachment(b"%PDF-1.4\nPRIVATE SOURCE CANARY", maintype="application", subtype="pdf",
                           filename="report.pdf")
    def fail(*args, **kwargs):
        raise subprocess.TimeoutExpired(args[0], kwargs["timeout"], stderr=b"PRIVATE STDERR CANARY")
    monkeypatch.setattr(extraction.subprocess, "run", fail)
    with pytest.raises(ContentError, match=r"Attachment 1.*part 1\.2.*pdftotext.*exceeded") as error:
        extraction.extract_text(source(tmp_path, message))
    assert "PRIVATE" not in str(error.value)
    assert any(r["locator"] == "1.2" and r["status"] == "failed" for r in error.value.manifest)


def test_attachment_count_limit_names_offending_part(tmp_path):
    message = EmailMessage()
    message.set_content("Body")
    for n in range(21):
        message.add_attachment(b"Synthetic", maintype="text", subtype="plain", filename=f"part-{n}.txt")
    with pytest.raises(ContentError, match=r"Attachment 21.*part 1\.22.*at most 20 attachments"):
        extraction.extract_text(source(tmp_path, message))


def test_ocr_empty_pdf_pages_stay_visible(tmp_path, monkeypatch):
    monkeypatch.setattr(extraction, "pdf_page_plan", lambda *args: (set(), False))
    pages = iter([["First page token", ""], ["First page token", ""]])
    monkeypatch.setattr(extraction, "pdf_pages", lambda path: next(pages))
    monkeypatch.setattr(extraction, "pdf_image_pages", lambda path: {2: 400})
    monkeypatch.setattr(extraction, "command", lambda *a, **kw: b"")
    text = extraction.extract_text(source(tmp_path, b"%PDF-1.4\nsynthetic", "file.pdf"))
    assert "[Page 2]" in text and "no readable text after OCR" in text
    assert any(r["kind"] == "pdf-page" and r["locator"] == "1/page/2"
               and r["status"] == "unsupported" for r in records(text))


def test_image_manifest_retains_visual_only_success(tmp_path, monkeypatch):
    output = io.BytesIO()
    Image.new("RGB", (8, 8), "white").save(output, "PNG")
    monkeypatch.setattr(extraction, "command", lambda *a, **kw: b"")
    path = source(tmp_path, output.getvalue(), "wrong.bin")
    text = extraction.extract_text(path)
    assert "valid image; OCR found no readable text" in text
    assert any(r["kind"] == "image" and r["status"] == "extracted" for r in records(text))


def test_budget_is_shared_across_nested_tools_and_separate_sources(tmp_path, monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(extraction, "monotonic", lambda: clock[0])
    budget = extraction.ExtractionBudget(seconds=10)
    seen = []
    def run(args, **kwargs):
        seen.append(kwargs["timeout"])
        clock[0] += 3
        output = {"pdftotext": b"page\f", "pdfinfo": b"Page    1 size: 612 x 792 pts\n"}.get(args[0], b"")
        return subprocess.CompletedProcess(args, 0, stdout=output)
    monkeypatch.setattr(extraction.subprocess, "run", run)
    for n in range(2):
        message = EmailMessage()
        message.set_content("Body")
        message.add_attachment(b"%PDF-1.4\nsynthetic", maintype="application", subtype="pdf", filename="a.pdf")
        path = source(tmp_path, message, f"message-{n}.eml")
        if n == 0:
            extraction.extract_text(path, budget=budget)
        else:
            with pytest.raises(ContentError, match="budget"):
                extraction.extract_text(path, budget=budget)
    assert seen == [10, 7, 4, 1]


def test_generated_mime_trees_have_one_record_per_leaf(tmp_path):
    # Exhaustive small trees, generated without adding a property-test dependency.
    for types in itertools.product(("plain", "html", "calendar", "binary"), repeat=3):
        root = EmailMessage()
        root.make_mixed()
        alternative = EmailMessage()
        alternative.make_alternative()
        root.attach(alternative)
        for n, subtype in enumerate(types):
            part = EmailMessage()
            if subtype == "binary":
                part.set_content(b"\x00\xff", maintype="application", subtype="octet-stream")
            else:
                part.set_content(f"Leaf token {n}", subtype=subtype)
            (root if n == 2 else alternative).attach(part)
        path = source(tmp_path, root)
        original = path.read_bytes()
        manifest = records(extraction.extract_text(path))
        leaves = [r for r in manifest if r["kind"] == "mime-leaf"]
        assert {r["locator"] for r in leaves} == {"1.1.1", "1.1.2", "1.2"}, types
        assert len(leaves) == 3 and all(r["status"] in {"extracted", "unsupported", "failed"} for r in leaves)
        assert path.read_bytes() == original


def test_office_magic_dispatch_keeps_existing_converter(tmp_path, monkeypatch):
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as package:
        package.writestr("word/document.xml", "<document/>")
    monkeypatch.setattr(extraction, "command", lambda *a, **kw: b"Office token")
    text = extraction.extract_text(source(tmp_path, output.getvalue(), "no-extension"))
    assert "Office token" in text and "Office text conversion" in text


def test_generated_nested_message_and_attachment_tree_accounting(tmp_path):
    import random

    randomizer = random.Random(40)

    def tree(depth):
        node = EmailMessage()
        if depth == 0 or randomizer.randrange(4) == 0:
            subtype = randomizer.choice(("plain", "html", "calendar", "binary"))
            if subtype == "binary":
                node.set_content(b"\x00\xff", maintype="application", subtype="octet-stream")
            else:
                node.set_content("Synthetic generated leaf", subtype=subtype)
            return node
        if randomizer.randrange(4) == 0:
            node.set_content("Synthetic forwarder")
            node.add_attachment(tree(depth - 1), filename="nested.eml")
            return node
        node.set_type(randomizer.choice(("multipart/mixed", "multipart/alternative", "multipart/related")))
        for _ in range(randomizer.randrange(1, 4)):
            node.attach(tree(depth - 1))
        if randomizer.randrange(3) == 0:
            node["Content-Disposition"] = 'attachment; filename="bundle.mime"'
        return node

    def leaves(node, locator="1"):
        payload = node.get_payload()
        if isinstance(payload, list):
            return set().union(*(leaves(child, f"{locator}.{n}") for n, child in enumerate(payload, 1)))
        return {locator}

    for _ in range(60):
        message = tree(3)
        path = source(tmp_path, message)
        manifest = records(extraction.extract_text(path))
        accounted = [r["locator"] for r in manifest if r["kind"] == "mime-leaf"]
        assert set(accounted) == leaves(message)
        assert len(accounted) == len(set(accounted))
        assert all(r["status"] in {"extracted", "unsupported"} for r in manifest)


def test_multipart_attachment_alternatives_are_explicitly_superseded(tmp_path):
    alternative = EmailMessage()
    alternative.set_content("Keep preferred attached alternative")
    alternative.add_alternative("<p>Supersede duplicate attachment alternative</p>", subtype="html")
    alternative["Content-Disposition"] = 'attachment; filename="alternatives.mime"'
    message = EmailMessage()
    message.make_mixed()
    message.attach(alternative)
    text = extraction.extract_text(source(tmp_path, message))
    assert "Keep preferred attached alternative" in text
    assert "Supersede duplicate attachment alternative" not in text
    assert any(r["status"] == "unsupported" and "superseded" in r["reason"] for r in records(text))


def test_raster_images_are_accounted_per_page_with_count(tmp_path, monkeypatch):
    monkeypatch.setattr(extraction, "pdf_page_plan", lambda *args: (set(), False))
    def run(args, **kwargs):
        if args[0] == "pdfimages":
            return b"page num type\n1 0 image\n1 1 image\n"
        if args[0] == "pdftotext":
            return b"Page text\f"
        if args[0] == "tesseract":
            return b"Page text scanned words"
        return b""
    monkeypatch.setattr(extraction, "command", run)
    text = extraction.extract_text(source(tmp_path, b"%PDF-1.4\nsynthetic", "file.pdf"))
    images = [r for r in records(text) if r["kind"] == "pdf-image"]
    assert len(images) == 1
    assert images[0]["locator"] == "1/image/1"
    assert images[0]["page"] == 1 and images[0]["count"] == 2
    assert images[0]["status"] == "unsupported"
    assert "not separately verified" in images[0]["reason"]


def test_pdf_with_over_512_inline_stencils_extracts_without_hitting_part_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(extraction, "pdf_page_plan", lambda *args: (set(), False))
    monkeypatch.setattr(extraction, "pdf_ocr", lambda _source, page: f"OCR page {page}")
    stencil_rows = ["page num type width height color comp bpc enc interp object ID x-ppi y-ppi size ratio"]
    for idx in range(600):
        page = 1 if idx < 300 else 2
        stencil_rows.append(f"{page} {idx} stencil 29 28 - 1 1 image no [inline] 300 300 0B 0.0%")
    listing = ("\n".join(stencil_rows) + "\n").encode("utf-8")

    def run(args, **kwargs):
        if args[0] == "pdfimages":
            return listing
        if args[0] == "pdftotext":
            return b"Page 1\fPage 2\f"
        return b""

    monkeypatch.setattr(extraction, "command", run)
    text = extraction.extract_text(source(tmp_path, b"%PDF-1.4\nsynthetic", "stencils.pdf"))
    images = [r for r in records(text) if r["kind"] == "pdf-image"]
    assert [(r["locator"], r["page"], r["count"]) for r in images] == [
        ("1/image/1", 1, 300),
        ("1/image/2", 2, 300),
    ]
    assert "OCR page 1" in text and "OCR page 2" in text


def test_pdf_exceeding_max_image_objects_fails_fast(tmp_path, monkeypatch):
    monkeypatch.setattr(extraction, "MAX_PDF_IMAGE_OBJECTS", 10)
    rows = ["page num type"] + [f"1 {i} stencil" for i in range(11)]
    listing = ("\n".join(rows) + "\n").encode("utf-8")
    monkeypatch.setattr(extraction, "command", lambda args, **kwargs: listing)
    with pytest.raises(extraction.ExtractionError, match="10-image object limit"):
        extraction.pdf_image_pages(tmp_path / "bomb.pdf")


def test_inline_image_resolution_is_read_from_trailing_columns(tmp_path, monkeypatch):
    listing = (b"page   num  type   width height color comp bpc  enc interp  object ID x-ppi y-ppi size ratio\n"
               b"------------------------------------------------------------------------------------\n"
               b"   1     0 image     373    92  cmyk    4   8  image  no         9  0   435   434 7367B 5.4%\n"
               b"   2     1 image       9     8  cmyk    4   8  image  no   [inline]     297   279    0B 0.0%\n")
    monkeypatch.setattr(extraction, "command", lambda args, **kwargs: listing)
    assert extraction.pdf_image_pages(tmp_path / "file.pdf") == {1: 436, 2: 298}


def test_raster_region_without_ocr_words_is_not_credited_by_a_digital_heading(tmp_path, monkeypatch):
    monkeypatch.setattr(extraction, "pdf_page_plan", lambda *args: (set(), False))
    def run(args, **kwargs):
        if args[0] == "pdfimages":
            return b"page num type\n1 0 image\n"
        if args[0] == "pdftotext":
            return b"Digital heading\f"
        if args[0] == "tesseract":
            # OCR re-lays out the unchanged heading but adds no raster words.
            return b"Digital   heading"
        return b""
    monkeypatch.setattr(extraction, "command", run)
    text = extraction.extract_text(source(tmp_path, b"%PDF-1.4\nsynthetic", "file.pdf"))
    manifest = records(text)
    assert [r["status"] for r in manifest if r["kind"] == "pdf-page"] == ["extracted"]
    image = next(r for r in manifest if r["kind"] == "pdf-image")
    assert image["status"] == "unsupported"
    assert "not separately verified" in image["reason"]


def test_failed_pdf_has_safe_page_accounting_and_no_partial_result(tmp_path, monkeypatch):
    monkeypatch.setattr(extraction, "pdf_page_plan", lambda *args: (set(), False))
    monkeypatch.setattr(extraction, "pdf_pages", lambda path: ["", ""])
    monkeypatch.setattr(extraction, "pdf_image_pages", lambda path: {})
    monkeypatch.setattr(extraction, "command", lambda *a, **kw: b"")
    path = source(tmp_path, b"%PDF-1.4\nsynthetic", "file.pdf")
    original = path.read_bytes()
    with pytest.raises(ContentError, match="no readable text after OCR") as error:
        extraction.extract_text(path)
    assert len([r for r in error.value.manifest if r["kind"] == "pdf-page"]) == 2
    assert path.read_bytes() == original


def test_bad_transfer_encoding_fails_with_part_accounting(tmp_path):
    path = source(tmp_path, b"Content-Type: text/plain\nContent-Transfer-Encoding: base64\n\n!!!!")
    with pytest.raises(ContentError, match="transfer encoding") as error:
        extraction.extract_text(path)
    assert error.value.manifest[0]["status"] == "failed"


@pytest.mark.parametrize("nested", [False, True])
def test_truncated_multipart_fails_with_complete_inventory(tmp_path, nested):
    raw = (b'Content-Type: multipart/mixed; boundary="inner"\r\n\r\n'
           b'--inner\r\nContent-Type: text/plain\r\n\r\nVisible source canary\r\n')
    if nested:
        raw = (b'Content-Type: multipart/mixed; boundary="outer"\r\n\r\n'
               b'--outer\r\n' + raw + b'\r\n--outer--\r\n')
    path = source(tmp_path, raw)
    budget = extraction.ExtractionBudget()
    with pytest.raises(ContentError, match="MIME structure") as error:
        extraction.extract_text(path, budget=budget)
    assert path.read_bytes() == raw
    assert "canary" not in str(error.value)
    assert budget.accounting[0]["status"] == "failed"
    assert len(error.value.manifest) == (3 if nested else 2)
    assert all(record["status"] == "failed" for record in error.value.manifest)


@pytest.mark.parametrize("attached", [False, True])
def test_unknown_transfer_encoding_is_not_reported_as_decoded(tmp_path, attached):
    raw = (b'Content-Type: text/plain\r\nContent-Transfer-Encoding: x-unknown\r\n'
           b'\r\nUndecoded source canary\r\n')
    if attached:
        raw = (b'Content-Type: multipart/mixed; boundary="outer"\r\n\r\n'
               b'--outer\r\nContent-Type: text/plain\r\n\r\nBody\r\n'
               b'--outer\r\nContent-Disposition: attachment; filename="note.txt"\r\n'
               + raw + b'\r\n--outer--\r\n')
    path = source(tmp_path, raw)
    with pytest.raises(ContentError, match="transfer encoding") as error:
        extraction.extract_text(path)
    assert path.read_bytes() == raw
    assert "canary" not in str(error.value)
    assert error.value.manifest[-1]["status"] == "failed"


@pytest.mark.parametrize("mime", ["multipart/mixed", "message/rfc822"])
def test_unknown_wrapper_transfer_encoding_fails(tmp_path, mime):
    body = (b'--outer\r\nContent-Type: text/plain\r\n\r\nBody\r\n--outer--\r\n'
            if mime.startswith("multipart/") else b'Content-Type: text/plain\r\n\r\nBody\r\n')
    raw = (b'Content-Type: ' + mime.encode() + b'; boundary="outer"\r\n'
           b'Content-Transfer-Encoding: x-unknown\r\n\r\n' + body)
    path = source(tmp_path, raw)
    with pytest.raises(ContentError, match=r"MIME (?:structure|transfer encoding)") as error:
        extraction.extract_text(path)
    assert path.read_bytes() == raw
    assert all(record["status"] == "failed" for record in error.value.manifest)


@pytest.mark.parametrize("encoding,payload,expected", [
    (None, b"Plain body", "Plain body"),
    ("7bit", b"Plain body", "Plain body"),
    ("8bit", "Café body".encode(), "Café body"),
    ("binary", b"Plain body", "Plain body"),
    ("BASE64", b"UGxhaW4gYm9keQ==", "Plain body"),
    ("base64 ", b"UGxhaW4gYm9keQ==", "Plain body"),
    ("base64 (comment)", b"UGxhaW4gYm9keQ==", "Plain body"),
    ("quoted-printable", b"Caf=C3=A9 body", "Café body"),
    ("quoted-printable (comment)", b"Caf=C3=A9 body", "Café body"),
])
def test_supported_transfer_encodings_still_decode(tmp_path, encoding, payload, expected):
    raw = b'Content-Type: text/plain; charset="utf-8"\r\n'
    if encoding:
        raw += b"Content-Transfer-Encoding: " + encoding.encode() + b"\r\n"
    raw += b"\r\n" + payload
    assert expected in extraction.extract_text(source(tmp_path, raw))


@pytest.mark.parametrize("encoding", ["base64", "quoted-printable"])
def test_encoded_attached_message_is_not_traversed_as_decoded_text(tmp_path, encoding):
    import base64

    # Leading whitespace is legal in the encoded body; the permissive parser
    # can expose it as a defect-free plain child containing the encoded bytes.
    payload = (base64.b64encode(b"From: source@example.com\r\n\r\nBody") if encoding == "base64"
               else b'=46rom: source@example.com=0D=0A=0D=0ABody')
    raw = (b'Content-Type: message/rfc822\r\nContent-Transfer-Encoding: '
           + encoding.encode() + b'\r\n\r\n\r\n' + payload)
    path = source(tmp_path, raw)
    with pytest.raises(ContentError, match="transfer encoding"):
        extraction.extract_text(path)
    assert path.read_bytes() == raw


def test_part_budget_and_shared_text_budget_do_not_reset(tmp_path, monkeypatch):
    monkeypatch.setattr(extraction, "MAX_TEXT", 5)
    budget = extraction.ExtractionBudget()
    path = source(tmp_path, b"abc", "file.txt")
    assert extraction.extract_text(path, budget=budget) == "abc"
    with pytest.raises(ContentError, match="too large"):
        extraction.extract_text(path, budget=budget)
    monkeypatch.setattr(extraction, "MAX_TEXT", 2_000_000)
    monkeypatch.setattr(extraction, "MAX_PARTS", 1)
    message = EmailMessage()
    message.set_content("Body")
    message.add_attachment(b"leaf", maintype="text", subtype="plain")
    with pytest.raises(ContentError, match="part/page/image limit"):
        extraction.extract_text(source(tmp_path, message))


async def test_attachment_timeout_retains_original_and_blocks_publication(service, monkeypatch):
    import asyncio
    import base64

    await service.create("owner", "starter", "Starter")
    baseline = (await service.history("owner", "starter"))[0]["revision"]
    message = EmailMessage()
    message.set_content("Readable body must not be published alone")
    message.add_attachment(b"%PDF-1.4\nPRIVATE PAYLOAD", maintype="application", subtype="pdf",
                           filename="report.pdf")
    original = message.as_bytes()
    subprocess_run = subprocess.run
    def run(args, **kwargs):
        if args[0] == "pdftotext":
            raise subprocess.TimeoutExpired("pdftotext", kwargs["timeout"], stderr=b"PRIVATE STDERR")
        return subprocess_run(args, **kwargs)
    monkeypatch.setattr(extraction.subprocess, "run", run)
    job = await service.ingest("owner", "starter", "source.eml", base64.b64encode(original).decode())
    await asyncio.gather(*service.tasks)
    result = await service.job("owner", job["id"])
    assert result["status"] == "failed"
    assert "Attachment 1 (part 1.2)" in result["error"]
    assert "PRIVATE" not in result["error"]
    assert (await service.history("owner", "starter"))[0]["revision"] == baseline
    assert (service.settings.state_dir / "sources" / job["id"] / "source.eml").read_bytes() == original


def test_aborted_extraction_accounts_for_unvisited_forwarded_leaves(tmp_path):
    message = EmailMessage()
    message.set_content(b"\xff PRIVATE CANARY", maintype="text", subtype="plain", params={"charset": "utf-8"})
    nested = EmailMessage()
    nested.set_content("Unvisited forwarded body")
    nested.add_attachment(b"Unvisited attachment", maintype="text", subtype="plain", filename="note.txt")
    message.add_attachment(nested, filename="forwarded.eml")
    with pytest.raises(ContentError, match="encoding") as error:
        extraction.extract_text(source(tmp_path, message))
    leaves = [r for r in error.value.manifest if r["kind"] == "mime-leaf"]
    assert {r["locator"] for r in leaves} == {"1.1", "1.2.1.1", "1.2.1.2"}
    assert all(r["status"] == "failed" for r in leaves)
    assert "PRIVATE CANARY" not in json.dumps(error.value.manifest)


@pytest.mark.parametrize("filename", [None, "data", "data.pdf"])
def test_xlsx_adapter_uses_native_cell_evidence_for_mime_attachments(tmp_path, monkeypatch, filename):
    from test_spreadsheet_extraction import workbook

    path = workbook(tmp_path, [("Cells", '<c r="A1" s="1"><v>123</v></c><c r="B1"><f>A1+1</f></c>')],
                    formats=["00000"])
    native = path.read_bytes()
    message = EmailMessage()
    message.set_content("Body")
    message.add_attachment(native, maintype="application", subtype="octet-stream", filename=filename)
    path = source(tmp_path, message)
    original = path.read_bytes()
    monkeypatch.setattr(extraction, "command", lambda *a, **kw: pytest.fail("XLSX reached MarkItDown"))
    text = extraction.extract_text(path)
    assert "XLSX cell evidence" in text and '"displayed":"00123"' in text
    assert '"formula":"=A1+1"' in text and '"cache":"missing"' in text
    assert "identifiers may be coerced" not in text and "Attachment 1" in text
    assert path.read_bytes() == original


def test_xlsx_adapter_translates_safe_error_and_keeps_zip_validation(tmp_path, monkeypatch):
    from test_spreadsheet_extraction import workbook

    from wiki_hub.spreadsheet import SpreadsheetError

    path = workbook(tmp_path, [("Cells", '<c r="A1"/>')])
    original = path.read_bytes()
    def fail(*args, **kwargs):
        raise SpreadsheetError("XLSX member exceeds the expanded size limit.")
    monkeypatch.setattr(extraction, "spreadsheet_text", fail)
    with pytest.raises(extraction.ExtractionError, match="XLSX member exceeds"):
        extraction.extract_text(path)
    assert path.read_bytes() == original
    with zipfile.ZipFile(path, "w") as package:
        package.writestr("wrong.xml", "<unneeded/>")
    with pytest.raises(ContentError, match="does not match its filename"):
        extraction.extract_text(path)


def test_xlsx_cell_traversal_checks_shared_extraction_budget(tmp_path, monkeypatch):
    from test_spreadsheet_extraction import workbook

    from wiki_hub import spreadsheet

    path = workbook(tmp_path, [("Cells", '<c r="A1"/><c r="B1"/>')])
    clock = [0.0]
    monkeypatch.setattr(extraction, "monotonic", lambda: clock[0])
    budget = extraction.ExtractionBudget(seconds=10)
    visited = []
    cell = spreadsheet._cell
    def advance(*args, **kwargs):
        visited.append(True)
        clock[0] = 11
        return cell(*args, **kwargs)
    monkeypatch.setattr(spreadsheet, "_cell", advance)
    monkeypatch.setattr(extraction, "command", lambda *a, **kw: pytest.fail("XLSX reached MarkItDown"))
    with pytest.raises(extraction.ExtractionError, match="budget"):
        extraction.extract_text(path, budget=budget)
    assert len(visited) == 1


async def test_bad_xlsx_adapter_input_prevents_publication_and_preserves_native(service, tmp_path):
    import asyncio
    import base64

    from test_spreadsheet_extraction import workbook

    await service.create("owner", "starter", "Starter")
    baseline = (await service.history("owner", "starter"))[0]["revision"]
    path = workbook(tmp_path, [("Private synthetic label", '<c r="A1" t="unknown"><v>PRIVATE CANARY</v></c>')])
    original = path.read_bytes()
    job = await service.ingest("owner", "starter", "source.xlsx", base64.b64encode(original).decode())
    await asyncio.gather(*service.tasks)
    result = await service.job("owner", job["id"])
    assert result["status"] == "failed" and "XLSX" in result["error"]
    assert "PRIVATE" not in result["error"] and "Private synthetic label" not in result["error"]
    assert (await service.history("owner", "starter"))[0]["revision"] == baseline
    assert (service.settings.state_dir / "sources" / job["id"] / "source.xlsx").read_bytes() == original


def test_extensionless_image_keeps_original_and_visual_when_collector_is_supplied(tmp_path, monkeypatch):
    from wiki_hub.visuals import VisualSources, image_inputs

    (tmp_path / "raw").mkdir()
    (tmp_path / "reference").mkdir()
    output = io.BytesIO()
    Image.new("RGB", (8, 8), "white").save(output, "PNG")
    identifier = "a" * 32
    raw = f"raw/{identifier}-extensionless"
    path = source(tmp_path, output.getvalue(), raw)
    original = path.read_bytes()
    collector = VisualSources(tmp_path, identifier)
    monkeypatch.setattr(extraction, "command", lambda *a, **kw: b"")
    text = extraction.extract_text(path, visuals=collector, origin=raw)
    assert "Visual input:" in text and len(collector.items) == 1
    assert image_inputs(tmp_path, identifier, collector.items)[0][1].startswith(b"\x89PNG")
    assert (tmp_path / collector.items[0]["source"]).read_bytes() == original
    assert path.read_bytes() == original
