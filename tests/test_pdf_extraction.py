"""Synthetic signed and large-format PDFs exercise real local converters."""

import io
import json
import shutil
import subprocess
import zlib
from datetime import UTC, datetime, timedelta

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import pkcs7
from cryptography.x509.oid import NameOID
from PIL import Image, ImageDraw, ImageFont

from wiki_hub import extraction
from wiki_hub.extraction_bundle import IngestExtraction, extract_bundle
from wiki_hub.pdf_raster import render
from wiki_hub.visuals import image_inputs


def synthetic_pdf(sizes, *, signed=False, text=True, image_width=500, userunit=1, text_pages=None, text_mode=0):
    image = Image.new("RGB", (700, 150), "white")
    ImageDraw.Draw(image).text((20, 40), "SYNTHETIC SCAN 12345", fill="black", font=ImageFont.load_default(size=36))
    pixels = zlib.compress(image.tobytes())
    objects = [b"", b"", b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
               b"<< /Type /XObject /Subtype /Image /Width 700 /Height 150 /ColorSpace /DeviceRGB "
               b"/BitsPerComponent 8 /Filter /FlateDecode /Length " + str(len(pixels)).encode()
               + b" >>\nstream\n" + pixels + b"\nendstream"]
    pages = []
    for width, height in sizes:
        page_id = len(objects) + 1
        pages.append(page_id)
        objects.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {width} {height}] "
                       f"/UserUnit {userunit} /Resources << /Font << /F1 3 0 R >> /XObject << /Im1 4 0 R >> >> "
                       f"/Contents {page_id + 1} 0 R >>".encode())
        content = (f"q {image_width} 0 0 100 20 200 cm /Im1 Do Q\n"
                   "20 20 m 400 20 l 400 180 l 20 180 l h S\n")
        if text and (text_pages is None or len(pages) in text_pages):
            content += f"BT {text_mode} Tr /F1 18 Tf 20 100 Td (Synthetic project - revision B - 1200 mm) Tj ET\n"
        content = content.encode()
        objects.append(f"<< /Length {len(content)} >>\nstream\n".encode() + content + b"endstream")
    objects[1] = f"<< /Type /Pages /Count {len(pages)} /Kids [{' '.join(f'{n} 0 R' for n in pages)}] >>".encode()
    acroform = ""
    if signed:
        signature_id = len(objects) + 2
        acroform = f" /AcroForm << /Fields [{signature_id - 1} 0 R] /SigFlags 3 >>"
        objects.append(f"<< /Type /Annot /Subtype /Widget /FT /Sig /T (SyntheticSignature) "
                       f"/Rect [0 0 0 0] /V {signature_id} 0 R >>".encode())
        objects.append(b"<< /Type /Sig /Filter /Adobe.PPKLite /SubFilter /adbe.pkcs7.detached "
                       b"/ByteRange [0 0000000000 0000000000 0000000000] /Contents <" + b"0" * 8192 + b"> >>")
    objects[0] = f"<< /Type /Catalog /Pages 2 0 R{acroform} >>".encode()
    result = bytearray(b"%PDF-1.7\n")
    offsets = [0]
    for n, obj in enumerate(objects, 1):
        offsets.append(len(result))
        result.extend(f"{n} 0 obj\n".encode() + obj + b"\nendobj\n")
    xref = len(result)
    result.extend(f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode())
    for offset in offsets[1:]:
        result.extend(f"{offset:010d} 00000 n \n".encode())
    result.extend(f"trailer << /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    if signed:
        start = result.index(b"/Contents <") + len(b"/Contents ")
        end = start + 8194
        result = result.replace(b"[0 0000000000 0000000000 0000000000]",
                                f"[0 {start:010d} {end:010d} {len(result) - end:010d}]".encode())
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Synthetic signing fixture")])
        now = datetime.now(UTC)
        cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
                .serial_number(1).not_valid_before(now - timedelta(days=1)).not_valid_after(now + timedelta(days=1))
                .sign(key, hashes.SHA256()))
        signature = (pkcs7.PKCS7SignatureBuilder().set_data(bytes(result[:start] + result[end:]))
                     .add_signer(cert, key, hashes.SHA256()).sign(serialization.Encoding.DER,
                         [pkcs7.PKCS7Options.DetachedSignature, pkcs7.PKCS7Options.Binary]))
        result[start + 1:end - 1] = signature.hex().encode().ljust(8192, b"0")
    return bytes(result)


@pytest.fixture
def pdf_tools():
    for tool in ("tesseract", "pdftotext", "pdfimages", "pdfinfo", "pdftoppm"):
        if not shutil.which(tool):
            pytest.skip(f"Real PDF regression requires {tool}")


def request(tmp_path, data):
    identifier = "b" * 32
    (tmp_path / "raw").mkdir()
    part = f"raw/{identifier}-drawing.pdf"
    (tmp_path / part).write_bytes(data)
    return IngestExtraction(tmp_path, identifier, (part,))


def visual_items(tmp_path, req):
    items = json.loads((tmp_path / f"reference/{req.identifier}-visuals.json").read_text())
    return image_inputs(tmp_path, req.identifier, items)


@pytest.mark.parametrize("exit_code", [7, 15])
@pytest.mark.parametrize("has_text", [False, True])
@pytest.mark.parametrize("with_visuals", [False, True])
def test_ocr_tool_failure_preserves_digital_text_and_accounts_for_unread_regions(
        tmp_path, monkeypatch, exit_code, has_text, with_visuals):
    for tool in ("pdftotext", "pdfimages", "pdfinfo", "pdftoppm"):
        if not shutil.which(tool):
            pytest.skip(f"PDF regression requires {tool}")
    original = synthetic_pdf([(2384, 1684)] * 2, text=has_text, text_pages={1})
    req = request(tmp_path, original)
    source = tmp_path / req.parts[0]
    run = extraction.subprocess.run

    def fail_ocr(args, **kwargs):
        if args[0] == "tesseract":
            return subprocess.CompletedProcess(args, exit_code, stdout=b"", stderr=b"PRIVATE DIAGNOSTIC")
        return run(args, **kwargs)

    monkeypatch.setattr(extraction.subprocess, "run", fail_ocr)
    if has_text or with_visuals:
        # Bounded page visuals remain usable input when OCR fails, as before OCR covered them.
        text = extract_bundle(req).texts[0] if with_visuals else extraction.extract_text(source)
        assert ("Synthetic project - revision B - 1200 mm" in text) == has_text
        assert "OCR tool failed" in text
        assert "OCR-derived" not in text
        assert "PRIVATE DIAGNOSTIC" not in text
        manifest = [json.loads(line) for line in text.split("Extraction manifest (JSON Lines):\n")[1].splitlines()]
        if has_text:
            page = next(part for part in manifest if part["locator"] == "1/page/1")
            assert page["status"] == "extracted"
        if with_visuals:
            assert len(visual_items(tmp_path, req)) == 2
            assert text.count("Visual input:") == 2
    else:
        with pytest.raises(extraction.ExtractionError, match="no readable text.*OCR tool failed") as error:
            extraction.extract_text(source)
        manifest = error.value.manifest
    images = [part for part in manifest if part["kind"] == "pdf-image"]
    assert len(images) == 2
    if with_visuals:
        assert all(part["status"] == "extracted" and "visual input" in part["reason"] for part in images)
        assert "Raster regions on those pages outside the visual input were not read." in text
    else:
        assert all(part["status"] == "unsupported" and "OCR tool failed" in part["reason"] for part in images)
    page = next(part for part in manifest if part["locator"] == "1/page/2")
    if with_visuals:
        assert page["status"] == "extracted" and "visual" in page["reason"]
    else:
        assert page["status"] == "unsupported" and "OCR tool failed" in page["reason"]
    assert source.read_bytes() == original
    assert list(source.parent.iterdir()) == [source]


@pytest.mark.parametrize("failure", ["timeout", "budget", "text-limit"])
def test_pdf_ocr_limits_do_not_fall_back_to_digital_text(tmp_path, monkeypatch, failure):
    source = tmp_path / "source.pdf"
    source.write_bytes(synthetic_pdf([(612, 792)]))
    monkeypatch.setattr(extraction, "pdf_pages", lambda path: ["Digital heading"])
    monkeypatch.setattr(extraction, "pdf_image_pages", lambda path: {1: 400})
    monkeypatch.setattr(extraction, "pdf_page_plan", lambda *args: (set(), False))
    clock = [0.0]
    monkeypatch.setattr(extraction, "monotonic", lambda: clock[0])
    budget = extraction.ExtractionBudget(seconds=10)

    def fail_ocr(args, **kwargs):
        if failure == "timeout":
            raise subprocess.TimeoutExpired(args, kwargs["timeout"])
        if failure == "budget":
            clock[0] = 11
            return subprocess.CompletedProcess(args, 15, stdout=b"")
        return subprocess.CompletedProcess(args, 0, stdout=b"x" * (extraction.MAX_TEXT * 4 + 1))

    monkeypatch.setattr(extraction.subprocess, "run", fail_ocr)
    with pytest.raises(extraction.ExtractionError, match="text limit" if failure == "text-limit" else "time budget"):
        extraction.extract_text(source, budget=budget)


@pytest.mark.parametrize("with_visuals", [False, True])
def test_oversized_72_ppi_scan_produces_ocr_text(tmp_path, pdf_tools, with_visuals):
    output = io.BytesIO()
    with Image.new("RGB", (2150, 3130), "white") as image:
        ImageDraw.Draw(image).text((120, 150), "SYNTHETIC SCAN 12345", fill="black",
                                   font=ImageFont.load_default(size=64))
        image.save(output, "PDF", resolution=72)
    original = output.getvalue()
    req = request(tmp_path, original)
    if with_visuals:
        text = extract_bundle(req).texts[0]
        assert len(visual_items(tmp_path, req)) == 1
    else:
        text = extraction.extract_text(tmp_path / req.parts[0], visuals=None)
    assert "SYNTHETIC SCAN 12345" in text
    assert "OCR-derived" in text
    assert extraction.pdf_image_pages(tmp_path / req.parts[0]) == {1: 73}
    assert (tmp_path / req.parts[0]).read_bytes() == original


def test_unattempted_pdf_ocr_is_not_reported_as_empty_ocr(tmp_path, monkeypatch):
    req = request(tmp_path, synthetic_pdf([(612, 792)]))
    monkeypatch.setattr(extraction, "pdf_pages", lambda path: [])

    def command(args, **kwargs):
        assert args[0] == "pdfimages"
        return b"1 0 image\n"

    monkeypatch.setattr(extraction, "command", command)
    with pytest.raises(extraction.ExtractionError, match="OCR was not attempted") as error:
        extraction.extract_text(tmp_path / req.parts[0], visuals=None)
    image = next(part for part in error.value.manifest if part["kind"] == "pdf-image")
    assert image["status"] == "unsupported"
    assert image["reason"] == "OCR was not attempted for this raster region."


def test_signed_pdf_extracts_without_altering_original(tmp_path, pdf_tools):
    original = synthetic_pdf([(612, 792)], signed=True)
    req = request(tmp_path, original)
    result = extract_bundle(req)
    assert "SYNTHETIC SCAN" in result.texts[0]
    assert "signatures were not verified" in result.texts[0]
    assert (tmp_path / req.parts[0]).read_bytes() == original


@pytest.mark.parametrize("text", [True, False])
@pytest.mark.parametrize("with_visuals", [False, True])
def test_a1_drawing_delivers_bounded_visual_and_ocr_text(tmp_path, pdf_tools, monkeypatch, text, with_visuals):
    original = synthetic_pdf([(2384, 1684)], text=text)
    req = request(tmp_path, original)
    if with_visuals:
        result = extract_bundle(req)
        extracted = result.texts[0]
        items = visual_items(tmp_path, req)
        assert len(items) == 1
        item, data = items[0]
        with Image.open(io.BytesIO(data)) as image:
            assert max(image.size) == 2400
            assert image.width * image.height <= 2400 ** 2
        assert item["source"] == req.parts[0] and "[Page 1]" in item["origin"]
        assert "Visual input:" in extracted and "downsampled" in extracted
        assert "title block" in extracted
        assert all(part["status"] == "extracted" for part in result.accounting[0]["parts"])
    else:
        extracted = extraction.extract_text(tmp_path / req.parts[0], visuals=None)
    assert "SYNTHETIC SCAN" in extracted
    assert ("Synthetic project" in extracted) == text
    assert (tmp_path / req.parts[0]).read_bytes() == original


def test_tiny_high_dpi_image_also_uses_bounded_visual(tmp_path, pdf_tools, monkeypatch):
    req = request(tmp_path, synthetic_pdf([(612, 792)], image_width=1))
    extract_bundle(req)
    assert len(visual_items(tmp_path, req)) == 1


def test_mixed_page_sizes_keep_page_numbers_and_ocr_all_image_pages(tmp_path, pdf_tools, monkeypatch):
    req = request(tmp_path, synthetic_pdf([(2384, 1684), (612, 792)]))
    calls = []
    real_ocr = extraction.pdf_ocr

    def ocr(source, page):
        calls.append(page)
        return real_ocr(source, page)

    monkeypatch.setattr(extraction, "pdf_ocr", ocr)
    result = extract_bundle(req)
    assert calls == [1, 2]
    assert "[Page 1]" in result.texts[0] and "[Page 2]" in result.texts[0]
    assert "SYNTHETIC SCAN" in result.texts[0]
    assert len(visual_items(tmp_path, req)) == 1


@pytest.mark.parametrize("size,userunit", [((612, 792), 2), ((2384, 1684), 1)])
def test_raster_cap_applies_before_ocr_even_with_userunit(tmp_path, pdf_tools, size, userunit):
    source, output = tmp_path / "scaled.pdf", tmp_path / "page.png"
    source.write_bytes(synthetic_pdf([size], userunit=userunit))
    render(source, 1, output)
    with Image.open(output) as image:
        assert image.width * image.height < extraction.MAX_OCR_PIXELS
        assert max(image.size) <= 3900
        assert image.mode == "L"


def test_signed_page_keeps_native_text_beside_ocr_without_external_tools(tmp_path, monkeypatch):
    req = request(tmp_path, synthetic_pdf([(612, 792)], signed=True))
    monkeypatch.setattr(extraction, "pdf_pages", lambda path: ["Digital heading"])
    monkeypatch.setattr(extraction, "pdf_image_pages", lambda path: {1: 400})
    monkeypatch.setattr(extraction, "pdf_page_plan", lambda *args: (set(), True))
    calls = []

    def ocr(source, page):
        calls.append(page)
        return "Recognized scan words"

    monkeypatch.setattr(extraction, "pdf_ocr", ocr)
    result = extract_bundle(req)
    assert calls
    assert "Digital heading" in result.texts[0] and "Recognized scan words" in result.texts[0]
    assert "signatures were not verified" in result.texts[0]


@pytest.mark.parametrize("images,visuals,large", [({1: 73}, False, set()), ({1: 73}, True, {1}), ({}, False, {1})])
def test_page_estimate_separates_image_dpi_from_vector_visual_demand(tmp_path, monkeypatch, images, visuals, large):
    monkeypatch.setattr(extraction, "command", lambda *args, **kwargs: b"Page    1 size: 2150 x 3130 pts\n")
    assert extraction.pdf_page_plan(tmp_path / "scan.pdf", 1, images, visuals) == (large, False)


@pytest.mark.parametrize("info", [b"", b"Page    1 size: 0 x 792 pts\n",
                                  b"Page    2 size: 612 x 792 pts\n"])
def test_unreadable_page_geometry_fails_closed(tmp_path, monkeypatch, info):
    req = request(tmp_path, synthetic_pdf([(612, 792)]))
    monkeypatch.setattr(extraction, "pdf_pages", lambda path: ["Digital heading"])
    monkeypatch.setattr(extraction, "pdf_image_pages", lambda path: {})
    monkeypatch.setattr(extraction, "command", lambda *args, **kwargs: info)
    with pytest.raises(extraction.ExtractionError, match="page (sizes|dimensions)"):
        extract_bundle(req)


@pytest.mark.parametrize("text", [True, False])
def test_large_page_reuses_visual_delivery_without_external_tools(tmp_path, monkeypatch, text):
    req = request(tmp_path, synthetic_pdf([(2384, 1684)]))

    def command(args, **kwargs):
        if args[0] == "pdftotext":
            if args[-2].endswith("searchable.pdf"):
                return b"Synthetic OCR text\f"
            return b"Synthetic revision B\f" if text else b"\f"
        if args[0] == "pdfimages":
            return b""
        if args[0] == "pdfinfo":
            return b"Page    1 size: 2384 x 1684 pts\n"
        if args[0] == "tesseract":
            assert not text
            return b"Synthetic OCR text"
        if "wiki_hub.pdf_raster" in args:
            assert not text and args[-2] == "1"
            return b""
        assert args[0] == "pdftoppm"
        assert args[args.index("-scale-to") + 1] == "2400"
        Image.new("RGB", (240, 170), "white").save(extraction.Path(args[-1]).with_suffix(".png"))
        return b""

    monkeypatch.setattr(extraction, "command", command)
    result = extract_bundle(req)
    items = visual_items(tmp_path, req)
    assert len(items) == 1 and items[0][0]["source"] == req.parts[0]
    expected = "Synthetic revision B" if text else "Synthetic OCR text"
    assert expected in result.texts[0] and "Visual input:" in result.texts[0]


@pytest.mark.parametrize("mode", ["visual-limit", "render-failure"])
def test_oversized_text_only_pdf_keeps_text_when_visual_limit_or_render_fails(tmp_path, monkeypatch, mode):
    page_count = 10 if mode == "visual-limit" else 2
    req = request(tmp_path, synthetic_pdf([(2384, 1684)] * page_count))

    def command(args, **kwargs):
        if args[0] == "pdftotext":
            return "".join(f"Oversized page {n} text\f" for n in range(1, page_count + 1)).encode()
        if args[0] == "pdfimages":
            return b""
        if args[0] == "pdfinfo":
            return "".join(f"Page {n:4d} size: 2384 x 1684 pts\n" for n in range(1, page_count + 1)).encode()
        assert args[0] == "pdftoppm"
        if mode == "render-failure":
            raise extraction.ToolFailed("pdftoppm failed (exit 1).", 1)
        Image.new("RGB", (240, 170), "white").save(extraction.Path(args[-1]).with_suffix(".png"))
        return b""

    monkeypatch.setattr(extraction, "command", command)
    result = extract_bundle(req)
    text = result.texts[0]
    for n in range(1, page_count + 1):
        assert f"Oversized page {n} text" in text
    items = visual_items(tmp_path, req) if (tmp_path / f"reference/{req.identifier}-visuals.json").exists() else []
    assert len(items) == (8 if mode == "visual-limit" else 0)
    assert all(part["status"] == "extracted" for part in result.accounting[0]["parts"])


def test_pdf_page_plan_ignores_unanchored_metadata_page_sizes(tmp_path, monkeypatch):
    source = tmp_path / "meta.pdf"
    spoofed_only = b"Title:          Page    1 size: 612 x 792 pts\nPages:          1\n"
    monkeypatch.setattr(extraction, "command", lambda *args, **kwargs: spoofed_only)
    with pytest.raises(extraction.ExtractionError, match="page sizes"):
        extraction.pdf_page_plan(source, 1, {}, False)

    spoofed_extra = (
        b"Title:          Page    2 size: 612 x 792 pts\n"
        b"Pages:          1\n"
        b"Page    1 size: 612 x 792 pts\n"
    )
    monkeypatch.setattr(extraction, "command", lambda *args, **kwargs: spoofed_extra)
    assert extraction.pdf_page_plan(source, 1, {}, False) == (set(), False)


def test_pdf_pages_uses_authoritative_pdfinfo_page_count(tmp_path, monkeypatch):
    source = tmp_path / "doc.pdf"
    source.write_bytes(b"%PDF-1.4\nsynthetic")

    def embedded_ff(args, **kwargs):
        if args[0] == "pdfinfo":
            return b"Pages:          1\nPage    1 size: 612 x 792 pts\n"
        if args[0] == "pdfimages":
            return b""
        assert args[0] == "pdftotext"
        return b"Part A\fPart B\f"

    monkeypatch.setattr(extraction, "command", embedded_ff)
    text = extraction.extract_text(source, visuals=None)
    assert "Part A\fPart B" in text
    assert "[Page 2]" not in text

    pdftotext_calls = []

    def excessive_pages(args, **kwargs):
        pdftotext_calls.append(args)
        return b""

    monkeypatch.setattr(extraction, "command", excessive_pages)
    with pytest.raises(extraction.ExtractionError, match="limit"):
        extraction.pdf_pages(source, count=extraction.MAX_PARTS + 1)
    assert pdftotext_calls == []


def test_suffix_mismatched_top_level_large_pdf_reuses_original_without_duplicating(tmp_path, monkeypatch):
    data = synthetic_pdf([(2384, 1684)])
    (tmp_path / "raw").mkdir()
    (tmp_path / "raw/drawing.bin").write_bytes(data)
    req = IngestExtraction(tmp_path, "b" * 32, ("raw/drawing.bin",))

    def command(args, **kwargs):
        if args[0] == "pdftotext":
            return b"Oversized plan text\f"
        if args[0] == "pdfimages":
            return b""
        if args[0] == "pdfinfo":
            return b"Pages:          1\nPage    1 size: 2384 x 1684 pts\n"
        assert args[0] == "pdftoppm"
        Image.new("RGB", (240, 170), "white").save(extraction.Path(args[-1]).with_suffix(".png"))
        return b""

    monkeypatch.setattr(extraction, "command", command)
    result = extract_bundle(req)
    assert "Oversized plan text" in result.texts[0]
    items = json.loads((tmp_path / f"reference/{req.identifier}-visuals.json").read_text())
    assert len(items) == 1
    assert items[0]["source"] == "raw/drawing.bin"
    assert not (tmp_path / f"raw/{req.identifier}").exists()


@pytest.mark.parametrize("mode", ["visual-limit", "render-failure"])
def test_oversized_image_pdf_keeps_ocr_and_text_when_visual_limit_or_render_fails(tmp_path, monkeypatch, mode):
    page_count = 10 if mode == "visual-limit" else 2
    req = request(tmp_path, synthetic_pdf([(595, 842)] * page_count))

    def command(args, **kwargs):
        if args[0] == "pdftotext":
            if args[-2].endswith("searchable.pdf"):
                return b"Synthetic OCR text\f"
            return "".join(f"Catalogue page {n} text\f" for n in range(1, page_count + 1)).encode()
        if args[0] == "pdfimages":
            header = (
                "page   num  type   width height color comp bpc  enc interp  object ID x-ppi y-ppi size ratio\n"
                + ("-" * 90)
                + "\n"
            )
            rows = "".join(
                f"{n:4d}     0 image     100   100  rgb     3   8  image  no       {10 + n:3d}  0  3872  3872 10K 10%\n"
                for n in range(1, page_count + 1)
            )
            return (header + rows).encode()
        if args[0] == "pdfinfo":
            return "".join(f"Page {n:4d} size: 595 x 842 pts\n" for n in range(1, page_count + 1)).encode()
        if args[0] == "tesseract":
            return b"%PDF-1.4\n"
        if "wiki_hub.pdf_raster" in args:
            return b""
        assert args[0] == "pdftoppm"
        if mode == "render-failure":
            raise extraction.ToolFailed("pdftoppm failed (exit 1).", 1)
        Image.new("RGB", (240, 340), "white").save(extraction.Path(args[-1]).with_suffix(".png"))
        return b""

    monkeypatch.setattr(extraction, "command", command)
    result = extract_bundle(req)
    text = result.texts[0]
    for n in range(1, page_count + 1):
        assert f"Catalogue page {n} text" in text
    items = visual_items(tmp_path, req) if (tmp_path / f"reference/{req.identifier}-visuals.json").exists() else []
    assert len(items) == (8 if mode == "visual-limit" else 0)
    page_parts = [part for part in result.accounting[0]["parts"] if part["kind"] == "pdf-page"]
    assert len(page_parts) == page_count
    assert all(part["status"] == "extracted" for part in page_parts)
