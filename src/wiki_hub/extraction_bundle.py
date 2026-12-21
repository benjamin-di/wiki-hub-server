"""One complete source bundle and its shared extraction budget."""

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import ClassVar

from . import document_pages, extraction
from .gitstore import ContentError
from .visuals import MAX_IMAGES, VisualSources

MAX_EXTRACTION_ACCOUNTING = 1_000_000
MAX_SOURCE_NAME_BYTES = 255 - 33
MAX_SOURCE_PARTS = 20


def source_name(filename):
    if (
        not isinstance(filename, str)
        or not 1 <= len(filename) <= 120
        or Path(filename).name != filename
        or any(c in filename for c in '\\/:<>|?*"\x00')
        or filename.startswith(".")
        or filename.endswith((".", " "))
        or any(ord(c) < 32 for c in filename)
    ):
        raise ContentError("Use a plain source filename without folders or platform-specific characters.")
    try:
        size = len(filename.encode("utf-8"))
    except UnicodeEncodeError:
        raise ContentError("Use a source filename containing valid Unicode characters.") from None
    if size > MAX_SOURCE_NAME_BYTES:
        raise ContentError(f"Source filenames must fit within {MAX_SOURCE_NAME_BYTES} UTF-8 bytes.")
    return filename


@dataclass(frozen=True)
class PreviewExtraction:
    work: Path
    filename: str
    kind: ClassVar[str] = "preview"
    identifier: ClassVar[None] = None

    @property
    def parts(self):
        return (self.filename,)


@dataclass(frozen=True)
class IngestExtraction:
    work: Path
    identifier: str
    parts: tuple[str, ...]
    allow_unsupported: bool = False
    kind: ClassVar[str] = "ingest"


@dataclass(frozen=True)
class PagesExtraction:
    """Is one file a photographed document, and its upright page JPEGs (see document_pages)."""

    work: Path
    filename: str
    kind: ClassVar[str] = "pages"
    identifier: ClassVar[None] = None

    @property
    def parts(self):
        return (self.filename,)


@dataclass(frozen=True, eq=False)
class CleanExtraction:
    """The clean PDF of one photographed document from its reading's page sizes and corners."""

    work: Path
    filename: str
    reading: dict
    kind: ClassVar[str] = "clean"
    identifier: ClassVar[None] = None

    @property
    def parts(self):
        return (self.filename,)


ExtractionRequest = PreviewExtraction | IngestExtraction | PagesExtraction | CleanExtraction
PAGE_KINDS = {"pages", "clean"}
MAX_READING_BYTES = 64 * 1024


@dataclass(frozen=True)
class Extraction:
    texts: tuple[str | None, ...]
    accounting: tuple[dict, ...]


def parse_request(work, header):
    if isinstance(header, dict) and header.get("kind") in PAGE_KINDS:
        return parse_page_request(work, header)
    if (not isinstance(header, dict) or not {"kind", "identifier", "parts"} <= set(header)
            or set(header) - {"kind", "identifier", "parts", "allow_unsupported"}):
        raise ContentError("Invalid extraction request.")
    allow_unsupported = header.get("allow_unsupported", False)
    if type(allow_unsupported) is not bool:
        raise ContentError("Invalid extraction request.")
    parts = header["parts"]
    if (not isinstance(parts, list) or not 1 <= len(parts) <= MAX_SOURCE_PARTS
            or any(not isinstance(part, str) for part in parts)
            or len({part.casefold() for part in parts}) != len(parts)):
        raise ContentError("Invalid extraction source parts.")
    if header["kind"] == "preview" and header["identifier"] is None and len(parts) == 1:
        if allow_unsupported:
            raise ContentError("Invalid extraction request.")
        return PreviewExtraction(work, source_name(parts[0]))
    identifier = header["identifier"]
    if header["kind"] != "ingest" or not isinstance(identifier, str) or not re.fullmatch(r"[a-f0-9]{32}", identifier):
        raise ContentError("Invalid extraction job identity.")
    for part in parts:
        prefix = f"raw/{identifier}-"
        if not part.startswith(prefix):
            raise ContentError("Invalid extraction source path.")
        source_name(part[len(prefix):])
    return IngestExtraction(work, identifier, tuple(parts), allow_unsupported=allow_unsupported)


def parse_page_request(work, header):
    keys = {"kind", "identifier", "parts"} | ({"reading"} if header["kind"] == "clean" else set())
    parts = header.get("parts")
    if set(header) != keys or header["identifier"] is not None or not isinstance(parts, list) or len(parts) != 1:
        raise ContentError("Invalid extraction request.")
    filename = source_name(parts[0])
    if header["kind"] == "pages":
        return PagesExtraction(work, filename)
    reading = document_pages.clean_reading(header["reading"])
    if reading is None or len(json.dumps(reading, ensure_ascii=True)) > MAX_READING_BYTES:
        raise ContentError("Invalid extraction request.")
    return CleanExtraction(work, filename, reading)


def request_header(request):
    header = {"kind": request.kind, "identifier": request.identifier, "parts": list(request.parts)}
    if getattr(request, "allow_unsupported", False):
        header["allow_unsupported"] = True
    if request.kind == "clean":
        header["reading"] = request.reading
    return header


def file_info(path):
    if any(parent.is_symlink() for parent in (path, *path.parents)) or not path.is_file():
        raise ContentError("Invalid extraction file.")
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as stream:
        while chunk := stream.read(64 * 1024):
            digest.update(chunk)
            size += len(chunk)
    return {"bytes": size, "sha256": digest.hexdigest()}


def initial_accounting(request):
    return [{"source": extraction.safe_label(part, 1024), **file_info(request.work / part),
             "status": "not-attempted", "parts": [],
             "reason": "Not attempted because an earlier source did not complete."} for part in request.parts]


def failed_accounting(entries, reason):
    return tuple({**entry, "status": "failed", "reason": reason} for entry in entries)


def derived_file(identifier, name):
    if identifier is None or not isinstance(name, str):
        return False
    if name == f"reference/{identifier}-visuals.json":
        return True
    suffixes = "|".join(re.escape(suffix.lstrip(".")) for suffix in sorted(extraction.IMAGES | {".pdf"}))
    match = re.fullmatch(
        rf"(?:raw/{identifier}/images/([1-9][0-9]*)\.(?:{suffixes})"
        rf"|reference/{identifier}/images/([1-9][0-9]*)\.(?:png|jpg))", name)
    return bool(match and int(match.group(1) or match.group(2)) <= MAX_IMAGES)


def request_output(request, name):
    """Whether a derived file may be returned for this request."""
    if not isinstance(name, str):
        return False
    if request.kind == "pages":
        match = re.fullmatch(r"pages/([1-9][0-9]*)\.jpg", name)
        return bool(match and int(match.group(1)) <= document_pages.MAX_PAGES)
    if request.kind == "clean":
        return name == "clean.pdf"
    return derived_file(request.identifier, name)


def page_bundle(request):
    """The `pages` and `clean` kinds: decoding happens here, inside the sandboxed child."""
    accounting = [{**entry, "status": "extracted", "reason": "Content extracted."}
                  for entry in initial_accounting(request)]
    data = (request.work / request.filename).read_bytes()
    try:
        if request.kind == "pages":
            meta, jpegs = document_pages.page_jpegs(data)
            if jpegs:
                (request.work / "pages").mkdir()
            for number, jpeg in enumerate(jpegs, 1):
                (request.work / "pages" / f"{number}.jpg").write_bytes(jpeg)
        else:
            (request.work / "clean.pdf").write_bytes(document_pages.clean_pdf(data, request.reading))
            meta = {"pages": len(request.reading["pages"])}
    except ContentError as exc:
        exc.accounting = failed_accounting(accounting, str(exc))
        raise
    return Extraction((json.dumps(meta, ensure_ascii=True),), tuple(accounting))


def extract_bundle(request):
    if request.kind in PAGE_KINDS:
        return page_bundle(request)
    budget = extraction.ExtractionBudget()
    if request.kind == "ingest":
        (request.work / "reference").mkdir(exist_ok=True)
        budget.accounting.extend(initial_accounting(request))
    visuals = VisualSources(request.work, request.identifier) if request.kind == "ingest" else None
    allow_unsupported = request.kind == "ingest" and request.allow_unsupported
    try:
        texts = []
        for part in request.parts:
            try:
                texts.append(extraction.extract_text(request.work / part, visuals=visuals,
                                                     origin=part if visuals else None, budget=budget))
            except extraction.UnsupportedFormatError:
                if not allow_unsupported:
                    raise
                texts.append(None)
        if visuals:
            visuals.save()
        return Extraction(tuple(texts), tuple(budget.accounting))
    except ContentError as exc:
        exc.accounting = tuple(budget.accounting)
        raise
