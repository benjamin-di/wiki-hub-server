"""Client for the shared document reader service during wiki ingestion.

When ``WIKI_READER_URL`` and ``WIKI_READER_TOKEN_FILE`` are configured, wiki ingest
first offers candidate images and photo-only PDFs to the shared reader (``POST /v1/read``).
If the reader returns a complete, validated model reading:

- Its verbatim Markdown becomes the source's extracted reference text instead of Tesseract OCR.
- ``POST /v1/clean`` renders a cropped, straightened clean PDF, which wiki ingest stores next
  to the untouched original raw file in the vault (``<stem>.clean.pdf``).

If the reader is unconfigured, returns ``none``, is busy (429), rejects the token (401),
fails, or returns an incomplete/malformed answer, wiki ingest falls back transparently to
the normal sandboxed extractor so no ingest is ever lost.
"""

from __future__ import annotations

import base64
import logging
import mimetypes
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from .extraction_bundle import MAX_SOURCE_NAME_BYTES
from .filing import safe_path, windows_key
from .gitstore import ContentError

log = logging.getLogger(__name__)

MAX_READER_BYTES = 32 * 1024 * 1024
MAX_CLEAN_PDF_BYTES = 20 * 1024 * 1024
MAX_READER_MARKDOWN_CHARS = 500_000
MAX_READER_PAGES = 8

_PAGE_HEADING_RE = re.compile(r"^##[ \t]+Page[ \t]+(\d+)[ \t]*$", re.M)
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_IMAGE_SUFFIXES = frozenset({".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif", ".gif", ".tif", ".tiff"})
_HEIF_BRANDS = frozenset({b"heic", b"heix", b"hevc", b"hevx", b"mif1", b"msf1"})
_READ_TIMEOUT = httpx.Timeout(connect=10.0, read=315.0, write=60.0, pool=10.0)
_CLEAN_TIMEOUT = httpx.Timeout(connect=10.0, read=120.0, write=60.0, pool=10.0)


@dataclass(frozen=True)
class ReaderOutcome:
    """Validated model reading and optional clean PDF bytes for one ingested file."""

    markdown: str
    reading: dict[str, Any]
    clean_pdf: bytes | None = None


def pdf_may_be_photo_only(data: bytes) -> bool:
    """Cheap byte scan with no PDF parsing: a PDF <= 32 MiB whose raw bytes name no /Font."""
    return len(data) <= MAX_READER_BYTES and b"/Font" not in data


def _looks_like_image_bytes(data: bytes) -> bool:
    if data.startswith((b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n")):
        return True
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return True
    if len(data) >= 12 and data[4:8] == b"ftyp" and data[8:12] in _HEIF_BRANDS:
        return True
    return False


def is_reader_candidate(filename: str, data: bytes) -> bool:
    """True for images and photo-only PDF candidates within MAX_READER_BYTES."""
    if not data or len(data) > MAX_READER_BYTES:
        return False
    suffix = Path(filename or "").suffix.lower()
    if data.startswith(b"%PDF-") or suffix == ".pdf":
        return pdf_may_be_photo_only(data)
    return _looks_like_image_bytes(data) or suffix in _IMAGE_SUFFIXES


def _guess_mime(filename: str, data: bytes) -> str:
    if data.startswith(b"%PDF-"):
        return "application/pdf"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if len(data) >= 12 and data[4:8] == b"ftyp" and data[8:12] in _HEIF_BRANDS:
        return "image/heic"
    guessed, _ = mimetypes.guess_type(filename or "")
    return guessed or "application/octet-stream"


def _sanitize_text(text: str) -> str:
    return _CONTROL_RE.sub("", text)


def validate_reader_payload(payload: Any) -> tuple[str, dict[str, Any]] | None:
    """Validate a /v1/read JSON response per Amendment 1; return (markdown, reading) or None."""
    if not isinstance(payload, dict) or payload.get("reader") != "model":
        return None
    raw_md = payload.get("markdown")
    reading = payload.get("reading")
    if not isinstance(raw_md, str) or not isinstance(reading, dict):
        return None
    pages = reading.get("pages")
    if not isinstance(pages, list) or not 1 <= len(pages) <= MAX_READER_PAGES:
        return None
    if not all(isinstance(page, dict) for page in pages):
        return None
    markdown = _sanitize_text(raw_md).strip()
    if not markdown or len(markdown) > MAX_READER_MARKDOWN_CHARS:
        return None
    matches = list(_PAGE_HEADING_RE.finditer(markdown))
    expected_pages = list(range(1, len(pages) + 1))
    found_pages = [int(m.group(1)) for m in matches]
    if found_pages != expected_pages:
        return None
    for idx, match in enumerate(matches):
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(markdown)
        body = markdown[match.end():end].strip()
        if not body:
            return None
    return markdown, reading


def sibling_clean_pdf_path(raw_path: str, occupied_keys: set[str]) -> str:
    """Compute a collision-free sibling ``<stem>.clean.pdf`` path next to ``raw_path`` under ``raw/``."""
    raw_obj = Path(raw_path)
    parent = raw_obj.parent.as_posix()
    stem = raw_obj.stem or "document"

    def _fit(base_stem: str, tail: str) -> str:
        budget = min(120, MAX_SOURCE_NAME_BYTES) - len(tail.encode("utf-8"))
        trimmed = base_stem[:max(budget, 1)]
        while trimmed and len(trimmed.encode("utf-8")) > budget:
            trimmed = trimmed[:-1]
        trimmed = trimmed.rstrip(" .") or "document"
        return trimmed + tail

    def _pick(base_stem: str) -> str:
        tail = ".clean.pdf"
        candidate_name = _fit(base_stem, tail)
        candidate = f"{parent}/{candidate_name}" if parent and parent != "." else candidate_name
        counter = 2
        while windows_key(candidate) in occupied_keys:
            candidate_name = _fit(base_stem, f".clean ({counter}).pdf")
            candidate = f"{parent}/{candidate_name}" if parent and parent != "." else candidate_name
            counter += 1
        safe_path(candidate)
        return candidate

    try:
        candidate = _pick(stem)
    except ContentError:
        candidate = _pick("document")
    occupied_keys.add(windows_key(candidate))
    return candidate


class ReaderClient:
    """Thin async client for the shared ``wiki-reader`` HTTP service."""

    def __init__(
        self,
        url: str,
        token_file: Path | str | None = None,
        *,
        token: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.url = (url or "").strip().rstrip("/")
        self.token_file = Path(token_file) if token_file else None
        self._explicit_token = token.strip() if isinstance(token, str) else None
        self._transport = transport
        self._unauthorized_logged = False

    def _read_token(self) -> str:
        if self._explicit_token is not None:
            return self._explicit_token
        if self.token_file is None:
            return ""
        try:
            with self.token_file.open("r", encoding="utf-8") as handle:
                return handle.readline(4096).strip()
        except (OSError, UnicodeDecodeError):
            return ""

    async def read_document(
        self, data: bytes, filename: str, *, before_send: Callable[[], object] = lambda: None
    ) -> ReaderOutcome | None:
        """Offer one file to ``wiki-reader``; return ``ReaderOutcome`` on a valid model reading, else ``None``.

        ``before_send`` runs ahead of each request that carries the file and may raise to stop it.
        Log messages never contain the filename.
        """
        if not self.url or not is_reader_candidate(filename, data):
            return None
        token = self._read_token()
        if not token:
            return None
        mime_type = _guess_mime(filename, data)
        body = {
            "filename": Path(filename).name,
            "mime_type": mime_type,
            "content_base64": base64.b64encode(data).decode("ascii"),
        }
        headers = {"Authorization": f"Bearer {token}"}
        before_send()
        try:
            async with httpx.AsyncClient(
                transport=self._transport, timeout=_READ_TIMEOUT, trust_env=False, follow_redirects=False
            ) as client:
                resp = await client.post(f"{self.url}/v1/read", json=body, headers=headers)
        except httpx.HTTPError as exc:
            log.warning("Document reader /v1/read request failed (%s); falling back to OCR", type(exc).__name__)
            return None

        if resp.status_code == 401:
            if not self._unauthorized_logged:
                self._unauthorized_logged = True
                log.warning("Document reader refused wiki-hub caller token (401); check WIKI_READER_TOKEN_FILE")
            return None
        if resp.status_code != 200:
            log.info("Document reader /v1/read returned %d; falling back to OCR", resp.status_code)
            return None

        try:
            payload = resp.json()
        except ValueError:
            log.warning("Document reader /v1/read returned non-JSON; falling back to OCR")
            return None

        validated = validate_reader_payload(payload)
        if validated is None:
            return None
        markdown, reading = validated

        before_send()
        clean_pdf = await self._render_clean_pdf(body, reading, headers)
        return ReaderOutcome(markdown=markdown, reading=reading, clean_pdf=clean_pdf)

    async def _render_clean_pdf(
        self,
        file_body: dict[str, Any],
        reading: dict[str, Any],
        headers: dict[str, str],
    ) -> bytes | None:
        try:
            async with httpx.AsyncClient(
                transport=self._transport, timeout=_CLEAN_TIMEOUT, trust_env=False, follow_redirects=False
            ) as client:
                resp = await client.post(
                    f"{self.url}/v1/clean",
                    json={**file_body, "reading": reading},
                    headers=headers,
                )
        except httpx.HTTPError as exc:
            log.warning("Document reader /v1/clean failed (%s); keeping transcription without clean PDF",
                        type(exc).__name__)
            return None

        if resp.status_code != 200:
            log.info("Document reader /v1/clean returned %d; keeping transcription without clean PDF",
                     resp.status_code)
            return None

        pdf_bytes = resp.content
        if not pdf_bytes.startswith(b"%PDF-") or len(pdf_bytes) > MAX_CLEAN_PDF_BYTES:
            log.warning("Document reader /v1/clean returned invalid or oversized PDF; discarding")
            return None
        return pdf_bytes
