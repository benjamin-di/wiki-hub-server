"""Page-level failures must not discard independent native or scanned evidence."""

import json
import re
import subprocess

import pytest
from PIL import Image, ImageDraw, ImageFont
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject, NullObject, RectangleObject
from test_pdf_extraction import pdf_tools as pdf_tools
from test_pdf_extraction import synthetic_pdf
from test_pdf_scan_regions import synthetic_pdf as scan_regions_pdf

from wiki_hub import extraction
from wiki_hub.extraction_bundle import IngestExtraction, PreviewExtraction, extract_bundle, initial_accounting
from wiki_hub.extractor import collect
from wiki_hub.pdf_raster import render


def records(text):
    return [json.loads(line) for line in text.split("Extraction manifest (JSON Lines):\n")[1].splitlines()]


def test_page_ocr_never_replaces_exact_native_numbers(tmp_path, monkeypatch):
    source = tmp_path / "invoice.pdf"
    source.write_bytes(synthetic_pdf([(612, 792)]))
    monkeypatch.setattr(extraction, "pdf_pages", lambda source: ["Invoice 4826: total 123.45"])
    monkeypatch.setattr(extraction, "pdf_image_pages", lambda source: {1: 300})
    monkeypatch.setattr(extraction, "pdf_page_plan", lambda *args: (set(), False))
    monkeypatch.setattr(extraction, "pdf_ocr", lambda *args: "Invoice 4826: total I23.4S\nSCANNED DUE DATE 2026-06-18")

    text = extraction.extract_text(source)
    assert "Invoice 4826: total 123.45\n\n[Page OCR]\nInvoice 4826: total I23.4S" in text
    assert "SCANNED DUE DATE 2026-06-18" in text


def test_ocr_table_layout_survives_when_native_legend_has_the_same_words(tmp_path, monkeypatch):
    source = tmp_path / 'table.pdf'
    source.write_bytes(synthetic_pdf([(612, 792)]))
    native = 'ITEM VALUE UNIT Alpha Beta Gamma Total units units units units 123.45 67.89 191.34'
    ocr = ('ITEM    VALUE    UNIT\nAlpha   123.45   units\nBeta             units\n'
           'Gamma   67.89    units\nTotal   191.34   units')
    monkeypatch.setattr(extraction, 'pdf_pages', lambda source: [native])
    monkeypatch.setattr(extraction, 'pdf_image_pages', lambda source: {1: 300})
    monkeypatch.setattr(extraction, 'pdf_page_plan', lambda *args: (set(), False))
    monkeypatch.setattr(extraction, 'pdf_ocr', lambda *args: ocr)
    result = extraction.extract_text(source)
    assert native + '\n\n[Page OCR]\n' + ocr in result


@pytest.mark.parametrize("failed_page", [1, 2])
def test_failed_page_ocr_keeps_other_pages_and_safe_failure_detail(tmp_path, monkeypatch, failed_page):
    source = tmp_path / "document.pdf"
    original = synthetic_pdf([(612, 792)] * 2)
    source.write_bytes(original)
    monkeypatch.setattr(extraction, "pdf_pages", lambda source: ["Native 123.45", ""])
    monkeypatch.setattr(extraction, "pdf_page_plan", lambda *args: (set(), False))

    def ocr(source, page):
        if page == failed_page:
            raise extraction.ToolFailed("tesseract", 7)
        return f"SCANNED PAGE {page} CANARY 4826"

    monkeypatch.setattr(extraction, "pdf_ocr", ocr)
    text = extraction.extract_text(source)
    assert "Native 123.45" in text
    assert f"SCANNED PAGE {3 - failed_page} CANARY 4826" in text
    assert "[Page OCR]" in text and "OCR-derived" in text
    assert f"[Page {failed_page} OCR failure] Source extraction with tesseract failed (exit 7)." in text
    images = [r for r in records(text) if r["kind"] == "pdf-image"]
    assert {r["page"]: r["status"] for r in images} == {
        failed_page: "unsupported", 3 - failed_page: "extracted" if failed_page == 1 else "unsupported"}
    assert source.read_bytes() == original
    assert list(tmp_path.iterdir()) == [source]


@pytest.mark.parametrize('ocr,reason', [
    ('', 'PDF text layer; visibility unverified.'),
    ('SCANNED BODY CANARY 4826', 'PDF text layer and OCR-derived page text.'),
])
def test_page_accounting_describes_the_evidence_actually_retained(tmp_path, monkeypatch, ocr, reason):
    source = tmp_path / 'document.pdf'
    source.write_bytes(scan_regions_pdf())
    monkeypatch.setattr(extraction, 'pdf_ocr', lambda *args: ocr)
    result = extraction.extract_text(source)
    page = next(record for record in records(result) if record['kind'] == 'pdf-page')
    assert page['reason'] == reason
    assert '[PDF text layer]' in result and 'PDF text-layer visibility was not verified' in result
    assert ('[Page OCR]' in result) == bool(ocr)


def test_misread_native_words_never_credit_an_unread_raster(tmp_path, monkeypatch):
    source = tmp_path / "document.pdf"
    source.write_bytes(scan_regions_pdf(canary=False))
    monkeypatch.setattr(extraction, "pdf_pages", lambda source: ["Digital heading 123.45"])
    monkeypatch.setattr(extraction, "pdf_page_plan", lambda *args: (set(), False))
    monkeypatch.setattr(extraction, "pdf_ocr", lambda *args: "Digital head1ng I23.4S")
    text = extraction.extract_text(source)
    image = next(r for r in records(text) if r["kind"] == "pdf-image")
    assert image["status"] == "unsupported" and "not separately verified" in image["reason"]
    assert "Digital heading 123.45" in text


def test_a_later_page_deadline_failure_never_returns_partial_text(tmp_path, monkeypatch):
    source = tmp_path / "document.pdf"
    source.write_bytes(synthetic_pdf([(612, 792)] * 2))
    monkeypatch.setattr(extraction, "pdf_pages", lambda source: ["Native 123.45", ""])
    monkeypatch.setattr(extraction, "pdf_page_plan", lambda *args: (set(), False))

    def ocr(source, page):
        if page == 2:
            raise extraction.ExtractionError("The shared source extraction time budget was exceeded.")
        return "SCANNED CANARY 4826"

    monkeypatch.setattr(extraction, "pdf_ocr", ocr)
    with pytest.raises(extraction.ExtractionError, match="time budget"):
        extraction.extract_text(source)


def test_page_output_limit_stops_before_accumulating_later_pages(tmp_path, monkeypatch):
    source = tmp_path / "document.pdf"
    source.write_bytes(synthetic_pdf([(612, 792)] * 3))
    monkeypatch.setattr(extraction, "MAX_TEXT", 100)
    monkeypatch.setattr(extraction, "pdf_pages", lambda source: ["", "", ""])
    monkeypatch.setattr(extraction, "pdf_image_pages", lambda source: {1: 300, 2: 300, 3: 300})
    monkeypatch.setattr(extraction, "pdf_page_plan", lambda *args: (set(), False))
    calls = []
    monkeypatch.setattr(extraction, "pdf_ocr", lambda source, page: calls.append(page) or "word " * 10)
    with pytest.raises(extraction.ExtractionError, match="too large"):
        extraction.extract_text(source)
    assert calls == [1, 2]


def test_page_ocr_uses_shared_scratch_and_one_cpu_thread(tmp_path, monkeypatch):
    source = tmp_path / "source.pdf"
    source.write_bytes(synthetic_pdf([(612, 792)]))
    calls = []

    def run(args, **kwargs):
        calls.append((args, kwargs))
        return subprocess.CompletedProcess(args, 0, stdout=b"SCANNED CANARY 4826" if args[0] == "pdftotext" else b"")

    monkeypatch.setattr(extraction.subprocess, "run", run)
    assert extraction.pdf_ocr(source, 1) == "SCANNED CANARY 4826"
    assert next(kwargs for args, kwargs in calls if args[0] == "tesseract")["env"]["OMP_THREAD_LIMIT"] == "1"
    assert list(tmp_path.iterdir()) == [source]


def test_raster_renderer_checks_page_number(tmp_path):
    source = tmp_path / "source.pdf"
    source.write_bytes(synthetic_pdf([(612, 792)]))
    for page in (0, 2):
        with pytest.raises(ValueError, match="page number"):
            render(source, page, tmp_path / "page.png")
    assert list(tmp_path.iterdir()) == [source]


@pytest.mark.parametrize('indirect', [False, True])
def test_null_userunit_renders_and_extracts_like_the_default_unit(tmp_path, pdf_tools, indirect):
    source = tmp_path / 'source.pdf'
    source.write_bytes(scan_regions_pdf())
    writer = PdfWriter(clone_from=source)
    writer.pages[0][NameObject('/UserUnit')] = writer._add_object(NullObject()) if indirect else NullObject()
    writer.write(source)
    original = source.read_bytes()
    raster = tmp_path / 'page.png'
    render(source, 1, raster)
    with Image.open(raster) as image:
        assert max(image.size) <= 3900
    result = extraction.extract_text(source)
    assert 'Digital heading' in result and 'SCANNED BODY CANARY 4826' in result
    assert source.read_bytes() == original


@pytest.mark.parametrize('count', [1, 72, 512])
@pytest.mark.parametrize('ingest', [False, True])
def test_all_page_ocr_failures_keep_service_accepted_accounting(tmp_path, monkeypatch, count, ingest):
    writer = PdfWriter()
    for _ in range(count):
        writer.add_blank_page(width=72, height=72)
    if ingest:
        (tmp_path / 'raw').mkdir()
        part = 'raw/' + 'a' * 32 + '-source.pdf'
        request = IngestExtraction(tmp_path, 'a' * 32, (part,))
    else:
        part = 'source.pdf'
        request = PreviewExtraction(tmp_path, part)
    source = tmp_path / part
    writer.write(source)
    original = source.read_bytes()
    monkeypatch.setattr(extraction, 'pdf_pages', lambda source: [''] * count)
    monkeypatch.setattr(extraction, 'pdf_image_pages', lambda source: {})
    monkeypatch.setattr(extraction, 'pdf_page_plan', lambda *args: (set(), False))

    def fail(source, page):
        raise extraction.ToolFailed('tesseract', 7)

    monkeypatch.setattr(extraction, 'pdf_ocr', fail)
    with pytest.raises(extraction.ExtractionError, match='no readable text.*OCR tool failed') as error:
        extract_bundle(request)
    exc = error.value
    payload = json.loads(json.dumps({'outcome': 'failed', 'error': str(exc), 'accounting': exc.accounting}))
    result, paths = collect(tmp_path, request, payload, initial_accounting(request))
    assert result['outcome'] == 'failed' and not paths
    assert len(result['error']) <= 4000
    pages = result['accounting'][0]['parts']
    assert len(pages) == count
    assert {r['locator'] for r in pages} == {f'1/page/{n}' for n in range(1, count + 1)}
    assert all(r['status'] == 'unsupported' and 'tesseract failed (exit 7)' in r['reason'] for r in pages)
    assert source.read_bytes() == original


def test_bounded_page_render_keeps_small_scan_beside_native_heading(tmp_path, pdf_tools):
    source, raster = tmp_path / "source.pdf", tmp_path / "page.png"
    original = scan_regions_pdf()
    source.write_bytes(original)
    render(source, 1, raster)
    with Image.open(raster) as image:
        assert max(image.size) <= 3900
    text = extraction.extract_text(source)
    assert "Digital heading" in text and "SCANNED BODY CANARY 4826" in text
    assert source.read_bytes() == original


def test_scanned_numeric_table_keeps_row_values_and_column_spacing(tmp_path, pdf_tools):
    source = tmp_path / "table.pdf"
    with Image.new("RGB", (2550, 3300), "white") as image:
        draw = ImageDraw.Draw(image)
        font = ImageFont.load_default(size=40)
        for y, row in zip((200, 300, 400, 500, 600), (("ITEM", "VALUE", "UNIT"),
                                          ("Canary", "123.45", "units"), ("Blank", "", "units"),
                                          ("Control", "67.89", "units"), ("Total", "191.34", "units")), strict=True):
            for x, text in zip((100, 900, 1700), row, strict=True):
                draw.text((x, y), text, font=font, fill="black")
        image.save(source, "PDF", resolution=300)
    original = source.read_bytes()
    text = extraction.extract_text(source)
    assert re.search(r"Canary {2,}123\.45 {2,}units", text)
    assert re.search(r"Control {2,}67\.89 {2,}units", text)
    assert re.search(r"Blank {2,}units", text)
    assert re.search(r"Total {2,}191\.34 {2,}units", text)
    assert source.read_bytes() == original


def test_userunit_equivalent_pages_receive_equal_physical_resolution(tmp_path):
    sizes = []
    for name, canvas, unit in (("scaled", (216, 288), 3), ("normal", (648, 864), 1)):
        source = tmp_path / f"{name}.pdf"
        original = synthetic_pdf([canvas], userunit=unit)
        source.write_bytes(original)
        raster = tmp_path / f"{name}.png"
        render(source, 1, raster)
        with Image.open(raster) as image:
            sizes.append(image.size)
            assert max(image.size) <= 3900
        assert source.read_bytes() == original
    assert all(abs(a - b) <= 1 for a, b in zip(*sizes, strict=True))
    assert min(sizes[0]) >= 2700


@pytest.mark.parametrize("text_mode", [3, 7])
def test_prior_ocr_is_unverified_text_layer_separate_from_rendered_ocr(tmp_path, pdf_tools, text_mode):
    source = tmp_path / "stale-ocr.pdf"
    original = synthetic_pdf([(612, 792)], text_mode=text_mode)
    source.write_bytes(original)
    text = extraction.extract_text(source)
    assert "Synthetic project - revision B - 1200 mm" in text
    assert "[PDF text layer]" in text and "PDF text-layer visibility was not verified" in text
    assert "Synthetic project - revision B - 1200 mm" not in text.split("[Page OCR]", 1)[1].split("[Page 2]", 1)[0]
    assert "SYNTHETIC SCAN 12345" in " ".join(text.split())
    assert "[Page OCR]" in text
    assert source.read_bytes() == original
    assert list(tmp_path.iterdir()) == [source]


@pytest.mark.parametrize("depth", [1, 2, 8])
@pytest.mark.parametrize("text_mode", [3, 7])
def test_shared_nested_form_retains_text_layer_with_unverified_provenance(
        tmp_path, pdf_tools, depth, text_mode):
    source = tmp_path / "nested-ocr.pdf"
    source.write_bytes(synthetic_pdf([(612, 792)], text_mode=text_mode))
    writer = PdfWriter(clone_from=source)
    page = writer.pages[0]
    contents, resources = page.get_contents().get_data(), page["/Resources"]
    for _ in range(depth):
        form = DecodedStreamObject()
        form.set_data(contents)
        form.update({NameObject("/Type"): NameObject("/XObject"), NameObject("/Subtype"): NameObject("/Form"),
                     NameObject("/BBox"): RectangleObject([0, 0, 612, 792]), NameObject("/Resources"): resources})
        resources = DictionaryObject({NameObject("/XObject"): DictionaryObject({
            NameObject("/Fm"): writer._add_object(form)}), NameObject("/Font"): page["/Resources"]["/Font"]})
        contents = b"/Fm Do\n"
    for number in range(2):
        target = page if number == 0 else writer.add_blank_page(width=612, height=792)
        target[NameObject("/Resources")] = resources
        stream = DecodedStreamObject()
        stream.set_data(f"BT /F1 18 Tf 20 700 Td (Visible total {123 + number}.45) Tj ET\n".encode() + contents)
        target.replace_contents(stream)
    writer.write(source)
    original = source.read_bytes()
    text = extraction.extract_text(source)
    assert "Synthetic project - revision B - 1200 mm" in text
    assert "[PDF text layer]" in text and "PDF text-layer visibility was not verified" in text
    assert "Synthetic project - revision B - 1200 mm" not in text.split("[Page OCR]", 1)[1].split("[Page 2]", 1)[0]
    assert all(f"Visible total {n}.45" in text for n in (123, 124))
    assert all(f"[Page {n}]" in text for n in (1, 2))
    assert "SYNTHETIC SCAN 12345" in " ".join(text.split())
    assert source.read_bytes() == original
    assert list(tmp_path.iterdir()) == [source]
