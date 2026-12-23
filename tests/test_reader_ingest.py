"""Tests for wiki-hub ingestion via the shared document reader."""

import asyncio
import base64
import json

import httpx
import pytest

from wiki_hub.reader_client import (
    MAX_READER_BYTES,
    ReaderClient,
    is_reader_candidate,
    sibling_clean_pdf_path,
    validate_reader_payload,
)

JPEG_BYTES = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"
TEXT_PDF_BYTES = b"%PDF-1.4\n1 0 obj << /Type /Page /Resources << /Font << /F1 2 0 R >> >> >> endobj\n%%EOF\n"
PHOTO_PDF_BYTES = b"%PDF-1.4\n1 0 obj << /Type /Page /Resources << /XObject << /Im0 2 0 R >> >> >> endobj\n%%EOF\n"
CLEAN_PDF_BYTES = b"%PDF-1.4\n%clean-copy-test\n%%EOF\n"

VALID_READING = {
    "doc_kind": "receipt",
    "title": "Coffee Shop Receipt",
    "doc_date": "2026-12-10",
    "pages": [{"quad": [[0, 0], [100, 0], [100, 100], [0, 100]], "width": 100, "height": 100}],
}
VALID_MARKDOWN = "## Page 1\n\nCoffee Shop\nTotal HKD 45.00\n"


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


async def _complete(service, job):
    await asyncio.gather(*service.tasks)
    return await service.job("owner", job["id"])


def test_is_reader_candidate_filters_by_magic_and_font_marker():
    assert is_reader_candidate("receipt.jpg", JPEG_BYTES) is True
    assert is_reader_candidate("photo.heic", b"\x00\x00\x00\x18ftypheic\x00\x00\x00\x00") is True
    assert is_reader_candidate("scan.pdf", PHOTO_PDF_BYTES) is True
    assert is_reader_candidate("statement.pdf", TEXT_PDF_BYTES) is False
    assert is_reader_candidate("notes.txt", b"Plain text note") is False
    assert is_reader_candidate("empty.jpg", b"") is False
    assert is_reader_candidate("huge.jpg", b"\xff\xd8\xff" + b"0" * MAX_READER_BYTES) is False


def test_validate_reader_payload_enforces_amendment_1_completeness_and_sanitization():
    assert validate_reader_payload({"reader": "none"}) is None
    assert validate_reader_payload({"reader": "model", "markdown": "", "reading": VALID_READING}) is None
    # Missing page 2 when reading declares 2 pages
    two_pages = {**VALID_READING, "pages": [VALID_READING["pages"][0], VALID_READING["pages"][0]]}
    assert validate_reader_payload({"reader": "model", "markdown": VALID_MARKDOWN, "reading": two_pages}) is None
    # Out-of-order pages
    out_of_order = "## Page 2\n\nSecond\n\n## Page 1\n\nFirst\n"
    assert validate_reader_payload({"reader": "model", "markdown": out_of_order, "reading": two_pages}) is None
    # Heading split across lines
    split_heading = "## Page\n1\n\nCoffee\n"
    assert validate_reader_payload({"reader": "model", "markdown": split_heading, "reading": VALID_READING}) is None
    # Empty page body
    empty_page = "## Page 1\n   \n"
    assert validate_reader_payload({"reader": "model", "markdown": empty_page, "reading": VALID_READING}) is None
    # Valid payload strips control chars
    dirty = "## Page 1\n\nCoffee\x07 Shop\x00 Total 45.00\n"
    validated = validate_reader_payload({"reader": "model", "markdown": dirty, "reading": VALID_READING})
    assert validated is not None
    md, reading = validated
    assert "\x07" not in md and "\x00" not in md
    assert "Coffee Shop Total 45.00" in md
    assert reading == VALID_READING


def test_sibling_clean_pdf_path_avoids_collisions():
    occupied = {"raw/receipts/coffee.jpg", "raw/receipts/coffee.clean.pdf"}
    first = sibling_clean_pdf_path("raw/receipts/coffee.jpg", occupied)
    assert first == "raw/receipts/coffee.clean (2).pdf"
    second = sibling_clean_pdf_path("raw/receipts/coffee.jpg", occupied)
    assert second == "raw/receipts/coffee.clean (3).pdf"


def test_sibling_clean_pdf_path_falls_back_from_reserved_trimmed_stem():
    # Valid raw filename whose trimmed stem becomes Windows-reserved "con".
    raw_name = "con" + " " * 108 + "a.jpg"
    occupied = {f"raw/receipts/{raw_name}".casefold()}
    clean = sibling_clean_pdf_path(f"raw/receipts/{raw_name}", occupied)
    assert clean == "raw/receipts/document.clean.pdf"


async def test_reader_client_disables_env_proxy_and_redirects(tmp_path, monkeypatch):
    tok = tmp_path / "token"
    tok.write_text("synthetic-reader-aaaaaaaaaaaaaaaaaaaaaaaa\n", encoding="utf-8")
    seen_kwargs = []
    real_client = httpx.AsyncClient

    class RecordingClient(real_client):
        def __init__(self, *args, **kwargs):
            seen_kwargs.append({
                "trust_env": kwargs.get("trust_env"),
                "follow_redirects": kwargs.get("follow_redirects"),
            })
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", RecordingClient)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/read":
            return httpx.Response(200, json={"reader": "model", "markdown": VALID_MARKDOWN, "reading": VALID_READING})
        return httpx.Response(200, content=CLEAN_PDF_BYTES, headers={"Content-Type": "application/pdf"})

    client = ReaderClient("http://reader.example.test", token_file=tok, transport=httpx.MockTransport(handler))
    outcome = await client.read_document(JPEG_BYTES, "receipt.jpg")
    assert outcome is not None and outcome.clean_pdf == CLEAN_PDF_BYTES
    assert seen_kwargs == [
        {"trust_env": False, "follow_redirects": False},
        {"trust_env": False, "follow_redirects": False},
    ]


async def test_wiki_ingest_avoids_existing_directory_named_like_clean_pdf(service, tmp_path):
    await service.create("owner", "starter", "Starter")
    # Create raw/receipts/ first, then raw/receipts/receipt.clean.pdf/ (FilingTree creates one level at a time).
    seed0 = await service.ingest("owner", "starter", "init.txt", _b64(b"Init folder"), folder="raw/receipts")
    assert (await _complete(service, seed0))["status"] == "completed"
    seed1 = await service.ingest(
        "owner", "starter", "note.txt", _b64(b"Existing file inside folder"), folder="raw/receipts/receipt.clean.pdf"
    )
    assert (await _complete(service, seed1))["status"] == "completed"

    tok = tmp_path / "token"
    tok.write_text("synthetic-reader-aaaaaaaaaaaaaaaaaaaaaaaa\n", encoding="utf-8")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/read":
            return httpx.Response(200, json={"reader": "model", "markdown": VALID_MARKDOWN, "reading": VALID_READING})
        return httpx.Response(200, content=CLEAN_PDF_BYTES, headers={"Content-Type": "application/pdf"})

    service.reader_client = ReaderClient(
        "http://reader.example.test", token_file=tok, transport=httpx.MockTransport(handler)
    )
    job = await service.ingest("owner", "starter", "receipt.jpg", _b64(JPEG_BYTES), folder="raw/receipts")
    finished = await _complete(service, job)
    assert finished["status"] == "completed", finished
    async with service._indexed_read("owner", "starter") as (repo, rev):
        files = set(service.git.list_files(repo, rev))
        assert "raw/receipts/receipt.jpg" in files
        assert "raw/receipts/receipt.clean (2).pdf" in files


async def test_reader_client_missing_token_skips_network(tmp_path):
    called = []

    def handler(request: httpx.Request) -> httpx.Response:
        called.append(request.url.path)
        return httpx.Response(200, json={"reader": "model", "markdown": VALID_MARKDOWN, "reading": VALID_READING})

    client = ReaderClient(
        "http://reader.example.test",
        token_file=tmp_path / "missing-token",
        transport=httpx.MockTransport(handler),
    )
    assert await client.read_document(JPEG_BYTES, "receipt.jpg") is None
    assert called == []


async def test_reader_client_keeps_transcription_when_clean_fails(tmp_path):
    tok = tmp_path / "token"
    tok.write_text("synthetic-reader-bbbbbbbbbbbbbbbbbbbbbbbb\n", encoding="utf-8")

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("Authorization") == "Bearer synthetic-reader-bbbbbbbbbbbbbbbbbbbbbbbb"
        if request.url.path == "/v1/read":
            return httpx.Response(200, json={"reader": "model", "markdown": VALID_MARKDOWN, "reading": VALID_READING})
        if request.url.path == "/v1/clean":
            return httpx.Response(503, json={"error": "reader_busy"})
        raise AssertionError(f"unexpected path {request.url.path}")

    client = ReaderClient("http://reader.example.test", token_file=tok, transport=httpx.MockTransport(handler))
    outcome = await client.read_document(JPEG_BYTES, "receipt.jpg")
    assert outcome is not None
    assert "Coffee Shop" in outcome.markdown
    assert outcome.clean_pdf is None


async def test_wiki_ingest_photo_uses_reader_text_and_stores_clean_pdf_beside_raw(service, tmp_path):
    await service.create("owner", "starter", "Starter")
    tok = tmp_path / "token"
    tok.write_text("synthetic-reader-aaaaaaaaaaaaaaaaaaaaaaaa\n", encoding="utf-8")
    reader_calls = []
    extractor_calls = []

    def reader_handler(request: httpx.Request) -> httpx.Response:
        reader_calls.append(request.url.path)
        assert request.headers.get("Authorization") == "Bearer synthetic-reader-aaaaaaaaaaaaaaaaaaaaaaaa"
        if request.url.path == "/v1/read":
            return httpx.Response(200, json={"reader": "model", "markdown": VALID_MARKDOWN, "reading": VALID_READING})
        if request.url.path == "/v1/clean":
            body = json.loads(request.content)
            assert body["reading"] == VALID_READING
            return httpx.Response(200, content=CLEAN_PDF_BYTES, headers={"Content-Type": "application/pdf"})
        raise AssertionError(request.url.path)

    original_extractor = service.extractor

    def tracking_extractor(req):
        extractor_calls.append(req.parts)
        return original_extractor(req)

    service.reader_client = ReaderClient(
        "http://reader.example.test", token_file=tok, transport=httpx.MockTransport(reader_handler)
    )
    service.extractor = tracking_extractor

    job = await service.ingest(
        "owner", "starter", "receipt.jpg", _b64(JPEG_BYTES), folder="raw/receipts"
    )
    finished = await _complete(service, job)
    assert finished["status"] == "completed", finished
    assert reader_calls == ["/v1/read", "/v1/clean"]
    assert extractor_calls == []

    # Verify vault contents in git: original raw photo untouched, clean PDF beside it, reference uses reader markdown.
    import hashlib

    async with service._indexed_read("owner", "starter") as (repo, rev):
        assert rev == finished["revision"]
        files = set(service.git.list_files(repo, rev))
        assert "raw/receipts/receipt.jpg" in files
        assert "raw/receipts/receipt.clean.pdf" in files
        raw_ptr = service.git.run(repo, "show", f"{rev}:raw/receipts/receipt.jpg").decode("utf-8")
        clean_ptr = service.git.run(repo, "show", f"{rev}:raw/receipts/receipt.clean.pdf").decode("utf-8")
        assert f"oid sha256:{hashlib.sha256(JPEG_BYTES).hexdigest()}" in raw_ptr
        assert f"size {len(JPEG_BYTES)}" in raw_ptr
        assert f"oid sha256:{hashlib.sha256(CLEAN_PDF_BYTES).hexdigest()}" in clean_ptr
        assert f"size {len(CLEAN_PDF_BYTES)}" in clean_ptr
        ref_text = service.git.run(repo, "show", f"{rev}:reference/{job['id']}.txt").decode("utf-8")
        assert "Coffee Shop" in ref_text and "HKD 45.00" in ref_text


async def test_wiki_ingest_falls_back_to_extractor_when_reader_busy(service, tmp_path):
    await service.create("owner", "starter", "Starter")
    tok = tmp_path / "token"
    tok.write_text("synthetic-reader-aaaaaaaaaaaaaaaaaaaaaaaa\n", encoding="utf-8")
    reader_calls = []

    def busy_handler(request: httpx.Request) -> httpx.Response:
        reader_calls.append(request.url.path)
        return httpx.Response(429, json={"error": "reader_busy"})

    service.reader_client = ReaderClient(
        "http://reader.example.test", token_file=tok, transport=httpx.MockTransport(busy_handler)
    )
    # Use a text PDF without /Font? Better: a small photo whose fallback extractor handles it cleanly.
    from wiki_hub.extraction_bundle import Extraction

    def fake_ocr(req):
        return Extraction(
            texts=("OCR fallback text from sandboxed extractor",),
            accounting=({"source": req.parts[0], "sha256": "0" * 64, "bytes": len(JPEG_BYTES)},),
        )

    service.extractor = fake_ocr
    job = await service.ingest(
        "owner", "starter", "busy-receipt.jpg", _b64(JPEG_BYTES), folder="raw/receipts"
    )
    finished = await _complete(service, job)
    assert finished["status"] == "completed", finished
    assert reader_calls == ["/v1/read"]
    async with service._indexed_read("owner", "starter") as (repo, rev):
        assert rev == finished["revision"]
        files = set(service.git.list_files(repo, rev))
        assert "raw/receipts/busy-receipt.jpg" in files
        assert "raw/receipts/busy-receipt.clean.pdf" not in files
        ref_text = service.git.run(repo, "show", f"{rev}:reference/{job['id']}.txt").decode("utf-8")
        assert "OCR fallback text from sandboxed extractor" in ref_text


async def test_wiki_ingest_text_pdf_never_calls_reader(service, tmp_path):
    await service.create("owner", "starter", "Starter")
    tok = tmp_path / "token"
    tok.write_text("synthetic-reader-aaaaaaaaaaaaaaaaaaaaaaaa\n", encoding="utf-8")
    reader_calls = []

    def fail_if_called(request: httpx.Request) -> httpx.Response:
        reader_calls.append(request.url.path)
        raise AssertionError("text PDF must never be sent to wiki-reader")

    from wiki_hub.extraction_bundle import Extraction

    def fake_pdf_extract(req):
        return Extraction(
            texts=("Statement text from pdftotext",),
            accounting=({"source": req.parts[0], "sha256": "0" * 64, "bytes": len(TEXT_PDF_BYTES)},),
        )

    service.reader_client = ReaderClient(
        "http://reader.example.test", token_file=tok, transport=httpx.MockTransport(fail_if_called)
    )
    service.extractor = fake_pdf_extract
    job = await service.ingest(
        "owner", "starter", "statement.pdf", _b64(TEXT_PDF_BYTES), folder="raw/statements"
    )
    finished = await _complete(service, job)
    assert finished["status"] == "completed", finished
    assert reader_calls == []
    async with service._indexed_read("owner", "starter") as (repo, rev):
        assert rev == finished["revision"]
        files = set(service.git.list_files(repo, rev))
        assert "raw/statements/statement.pdf" in files
        assert "raw/statements/statement.clean.pdf" not in files


@pytest.mark.parametrize("stop_at,sent", [("/v1/read", ["/v1/read"]), ("/v1/clean", ["/v1/read", "/v1/clean"])])
async def test_nothing_more_is_sent_to_the_reader_once_access_ends(service, stop_at, sent):
    await service.create("owner", "starter", "Starter")
    await service.share("owner", "starter", "writer", "contribute")
    before, calls = await service.history("owner", "starter"), []

    async def handler(request):
        calls.append(request.url.path)
        if request.url.path == stop_at:
            await service.share("owner", "starter", "writer", "none")
        if request.url.path == "/v1/read":
            return httpx.Response(200, json={"reader": "model", "markdown": VALID_MARKDOWN, "reading": VALID_READING})
        return httpx.Response(200, content=CLEAN_PDF_BYTES)

    service.reader_client = ReaderClient("http://reader.example.test", token="synthetic",
                                         transport=httpx.MockTransport(handler))
    await service.ingest("writer", "starter", "first.jpg", _b64(JPEG_BYTES), attachments=[
        {"filename": "second.jpg", "content_base64": _b64(JPEG_BYTES + b"2")}])
    await asyncio.gather(*service.tasks)
    assert calls == sent
    assert await service.history("owner", "starter") == before


async def test_reader_failures_are_logged_without_the_filename(caplog):
    def down(_request):
        raise httpx.ConnectError("no route for private-diagnosis.jpg")

    def clean(answer):
        return lambda request: (answer if request.url.path == "/v1/clean" else httpx.Response(
            200, json={"reader": "model", "markdown": VALID_MARKDOWN, "reading": VALID_READING}))

    handlers = [down, lambda _r: httpx.Response(502), lambda _r: httpx.Response(200, content=b"not json"),
                clean(httpx.Response(503)), clean(httpx.Response(200, content=b"not a pdf"))]
    with caplog.at_level("INFO", logger="wiki_hub.reader_client"):
        for handler in handlers:
            client = ReaderClient("http://reader.example.test", token="synthetic",
                                  transport=httpx.MockTransport(handler))
            await client.read_document(JPEG_BYTES, "private-diagnosis.jpg")
    messages = [record.getMessage() for record in caplog.records if record.name == "wiki_hub.reader_client"]
    assert len(messages) == len(handlers)
    assert "private-diagnosis" not in caplog.text
