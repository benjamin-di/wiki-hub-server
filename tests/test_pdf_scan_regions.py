"""Small real-engine regression for a digital heading above a scanned body."""

import json
import shutil
import zlib

import pytest
from PIL import Image, ImageDraw, ImageFont

from wiki_hub import extraction


def synthetic_pdf(*, heading=True, scan=True, canary=True):
    # Minimal PDF authored independently of the extractor; no new PDF library.
    image = Image.new("RGB", (1400, 500), "white")
    if canary:
        ImageDraw.Draw(image).text((70, 140), "SCANNED BODY CANARY 4826",
                                  font=ImageFont.load_default(size=60), fill="black")
    image_data = zlib.compress(image.tobytes())
    content = b"BT /F1 12 Tf 72 740 Td (Digital heading) Tj ET\n" if heading else b""
    if scan:
        content += b"q 520 0 0 190 40 470 cm /Im0 Do Q\n"
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        (b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] "
         b"/Resources << /Font << /F1 6 0 R >> /XObject << /Im0 5 0 R >> >> /Contents 4 0 R >>"),
        b"<< /Length %d >>\nstream\n" % len(content) + content + b"endstream",
        (b"<< /Type /XObject /Subtype /Image /Width 1400 /Height 500 /ColorSpace /DeviceRGB "
         b"/BitsPerComponent 8 /Filter /FlateDecode /Length %d >>\nstream\n" % len(image_data)
         + image_data + b"\nendstream"),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    output = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, obj in enumerate(objects, 1):
        offsets.append(len(output))
        output.extend(f"{number} 0 obj\n".encode() + obj + b"\nendobj\n")
    xref = len(output)
    output.extend(b"xref\n0 7\n0000000000 65535 f \n")
    output.extend(b"".join(f"{offset:010d} 00000 n \n".encode() for offset in offsets))
    output.extend(f"trailer\n<< /Size 7 /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    return bytes(output)


@pytest.mark.skipif(any(not shutil.which(tool) for tool in
                        ("pdfimages", "pdftotext", "tesseract")), reason="requires local PDF/OCR tools")
@pytest.mark.parametrize("heading,scan", [(True, True), (False, True), (True, False)])
def test_pdf_raster_text_is_not_skipped_when_a_heading_exists(tmp_path, monkeypatch, heading, scan):
    monkeypatch.setenv("WIKI_OCR_LANGUAGES", "eng")
    source = tmp_path / "source.pdf"
    original = synthetic_pdf(heading=heading, scan=scan)
    source.write_bytes(original)
    text = extraction.extract_text(source)
    assert "[Page 1]" in text
    if heading:
        assert "Digital heading" in text
    if scan:
        assert "SCANNED BODY CANARY 4826" in text
        assert "OCR-derived" in text
    else:
        assert "OCR-derived" not in text
    assert source.read_bytes() == original
    assert list(tmp_path.iterdir()) == [source]


@pytest.mark.skipif(any(not shutil.which(tool) for tool in
                        ("pdfimages", "pdftotext", "tesseract")), reason="requires local PDF/OCR tools")
def test_unreadable_raster_beside_a_heading_is_reported_unverified(tmp_path, monkeypatch):
    monkeypatch.setenv("WIKI_OCR_LANGUAGES", "eng")
    source = tmp_path / "source.pdf"
    source.write_bytes(synthetic_pdf(canary=False))
    text = extraction.extract_text(source)
    assert "Digital heading" in text
    images = [json.loads(line) for line in text.splitlines() if '"pdf-image"' in line]
    assert [record["status"] for record in images] == ["unsupported"]
