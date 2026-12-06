"""Bounded, local source extraction. Originals are never rewritten."""

import base64
import hashlib
import io
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import unicodedata
import warnings
import zipfile
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field
from email import policy
from email.parser import BytesParser
from html.parser import HTMLParser
from pathlib import Path
from time import monotonic

from PIL import Image, ImageOps, UnidentifiedImageError
from pillow_heif import register_heif_opener

from .dwfx import DwfxError, dwfx_text
from .gitstore import ContentError
from .spreadsheet import SpreadsheetError, spreadsheet_text

# Decode only the primary image, without auxiliary/depth images or thumbnails.
register_heif_opener(thumbnails=False, depth_images=False, aux_images=False, decode_threads=1)

MAX_TEXT = 2_000_000
MAX_PIXELS = 20_000_000
# Current iPhones save 24 MP (optionally 48 MP) HEIC photos. Decode those, then
# downscale to MAX_PIXELS before OCR and visual delivery.
MAX_HEIF_PIXELS = 50_000_000
MAX_IMAGE_BYTES = 20_000_000
# Page OCR and rendered evidence are bounded before allocating their pixels.
MAX_OCR_PIXELS = 16_000_000
PDF_VISUAL_EDGE = 2400


@dataclass(frozen=True)
class Format:
    kind: str
    suffixes: tuple[str, ...]
    mime_types: tuple[str, ...]
    magic: tuple[bytes, ...] = ()
    member: str = ""
    members: tuple[str, ...] = ()


# Magic wins over MIME, then a recognised MIME wins over the filename. Generic
# binary MIME needs recognised magic or an extension; never guess it is text.
FORMATS = (
    Format("pdf", (".pdf",), ("application/pdf",), (b"%PDF-",)),
    Format("image", (".png",), ("image/png",), (b"\x89PNG\r\n\x1a\n",)),
    Format("image", (".jpg", ".jpeg"), ("image/jpeg",), (b"\xff\xd8\xff",)),
    Format("image", (".heic", ".heif"),
           ("image/heic", "image/heif", "image/heic-sequence", "image/heif-sequence")),
    Format("image", (".webp",), ("image/webp",)),
    Format("image", (".tif", ".tiff"), ("image/tiff",), (b"II*\x00", b"MM\x00*")),
    Format("image", (".bmp",), ("image/bmp",)),
    Format("office", (".docx",), ("application/vnd.openxmlformats-officedocument.wordprocessingml.document",),
           member="word/document.xml"),
    Format("office", (".xlsx",), ("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",),
           member="xl/workbook.xml"),
    Format("office", (".pptx",), ("application/vnd.openxmlformats-officedocument.presentationml.presentation",),
           member="ppt/presentation.xml"),
    Format("dwfx", (".dwfx", ".xps", ".oxps"),
           ("model/vnd.dwfx+xps", "application/vnd.ms-xpsdocument", "application/oxps"),
           members=("FixedDocumentSequence.fdseq", "DWFDocumentSequence.dwfseq")),
    Format("email", (".eml",), ("message/rfc822", "message/global")),
    Format("html", (".html", ".htm"), ("text/html",)),
    Format("text", (".txt", ".md", ".csv", ".json", ".yaml", ".yml", ".xml", ".log", ".ics"),
           ("text/plain", "text/markdown", "text/csv", "text/calendar", "application/json", "application/xml",
            "text/xml", "application/yaml", "text/yaml")),
)
NON_PROSE_TEXT_SUFFIXES = frozenset({
    ".ifc", ".dxf", ".step", ".stp", ".iges", ".igs", ".obj", ".stl", ".ply", ".dae", ".gltf",
})
IMAGES = {suffix for fmt in FORMATS if fmt.kind == "image" for suffix in fmt.suffixes}
TEXT = {suffix for fmt in FORMATS if fmt.kind in {"text", "html"} for suffix in fmt.suffixes}
OFFICE = {fmt.suffixes[0]: fmt.member for fmt in FORMATS if fmt.kind == "office"}
IMAGE_SUFFIXES = {mime: fmt.suffixes[0] for fmt in FORMATS if fmt.kind == "image" for mime in fmt.mime_types}
ATTACHMENT_SUFFIXES = {mime: fmt.suffixes[0] for fmt in FORMATS for mime in fmt.mime_types}
MAX_EXTRACTION_SECONDS = 300
MAX_PARTS = 512
MAX_PDF_IMAGE_OBJECTS = 20_000
MAX_MIME_DEPTH = 30


# HEVC-coded HEIF brands. Generic brands such as mif1/msf1 are shared with
# AVIF and other codecs the bundled libheif cannot decode, so they alone do not count.
HEVC_BRANDS = {b"heic", b"heix", b"heim", b"heis", b"hevc", b"hevx", b"hevm", b"hevs"}


# Display P3 (D65, sRGB transfer) ICC, generated with LittleCMS. HEIF may describe
# its colour space only by NCLX primaries 12; tag such visuals instead of
# presenting P3 pixel values as sRGB.
DISPLAY_P3_ICC = base64.b64decode(
    "AAACSGxjbXMEQAAAbW50clJHQiBYWVogB+oACwAMAAYAIAAlYWNzcEFQUEwAAAAAAAAAAAAAAAAAAAAAAAAA"
    "AAAAAAAAAPbWAAEAAAAA0y1sY21zAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    "AAAAAAALZGVzYwAAAQgAAAA0Y3BydAAAATwAAABMd3RwdAAAAYgAAAAUY2hhZAAAAZwAAAAsclhZWgAAAcgA"
    "AAAUYlhZWgAAAdwAAAAUZ1hZWgAAAfAAAAAUclRSQwAAAgQAAAAgZ1RSQwAAAgQAAAAgYlRSQwAAAgQAAAAg"
    "Y2hybQAAAiQAAAAkbWx1YwAAAAAAAAABAAAADGVuVVMAAAAYAAAAHABSAEcAQgAgAGIAdQBpAGwAdAAtAGkA"
    "bm1sdWMAAAAAAAAAAQAAAAxlblVTAAAAMAAAABwATgBvACAAYwBvAHAAeQByAGkAZwBoAHQALAAgAHUAcwBl"
    "ACAAZgByAGUAZQBsAHlYWVogAAAAAAAA9tYAAQAAAADTLXNmMzIAAAAAAAEMQgAABd7///MlAAAHkwAA/ZD/"
    "//uh///9ogAAA9wAAMBuWFlaIAAAAAAAAIPfAAA9v////7tYWVogAAAAAAAAKDgAABELAADIuVhZWiAAAAAA"
    "AABKvwAAsTcAAAq5cGFyYQAAAAAAAwAAAAJmZgAA8qcAAA1ZAAAT0AAACltjaHJtAAAAAAADAAAAAK4UAABR"
    "7AAAQ9cAALCkAAAmZgAAD1w=")

# The same primaries with the BT.709/BT.601 transfer curve (NCLX transfer 1 or 6).
DISPLAY_P3_BT709_ICC = base64.b64decode(
    "AAACSGxjbXMEQAAAbW50clJHQiBYWVogB+oACwAMAAcAFQApYWNzcEFQUEwAAAAAAAAAAAAAAAAAAAAAAAAA"
    "AAAAAAAAAPbWAAEAAAAA0y1sY21zAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    "AAAAAAALZGVzYwAAAQgAAAA0Y3BydAAAATwAAABMd3RwdAAAAYgAAAAUY2hhZAAAAZwAAAAsclhZWgAAAcgA"
    "AAAUYlhZWgAAAdwAAAAUZ1hZWgAAAfAAAAAUclRSQwAAAgQAAAAgZ1RSQwAAAgQAAAAgYlRSQwAAAgQAAAAg"
    "Y2hybQAAAiQAAAAkbWx1YwAAAAAAAAABAAAADGVuVVMAAAAYAAAAHABSAEcAQgAgAGIAdQBpAGwAdAAtAGkA"
    "bm1sdWMAAAAAAAAAAQAAAAxlblVTAAAAMAAAABwATgBvACAAYwBvAHAAeQByAGkAZwBoAHQALAAgAHUAcwBl"
    "ACAAZgByAGUAZQBsAHlYWVogAAAAAAAA9tYAAQAAAADTLXNmMzIAAAAAAAEMQgAABd7///MlAAAHkwAA/ZD/"
    "//uh///9ogAAA9wAAMBuWFlaIAAAAAAAAIPfAAA9v////7tYWVogAAAAAAAAKDgAABELAADIuVhZWiAAAAAA"
    "AABKvwAAsTcAAAq5cGFyYQAAAAAAAwAAAAI45AAA6PAAABcQAAA45AAAFLxjaHJtAAAAAAADAAAAAK4UAABR"
    "7AAAQ9cAALCkAAAmZgAAD1w=")
NCLX_P3_ICC = {13: DISPLAY_P3_ICC, 1: DISPLAY_P3_BT709_ICC, 6: DISPLAY_P3_BT709_ICC}


def heif_icc(info):
    nclx = info.get("nclx_profile") or {}
    if info.get("icc_profile"):
        return info["icc_profile"]
    if nclx.get("color_primaries") == 12:
        return NCLX_P3_ICC.get(nclx.get("transfer_characteristics"))
    return None


def heic_brand(data):
    if data[4:8] != b"ftyp" or len(data) < 12:
        return False
    size = min(int.from_bytes(data[:4], "big"), len(data), 4096)
    brands = [data[8:12]] + [data[i:i + 4] for i in range(16, size - 3, 4)]
    return any(brand in HEVC_BRANDS for brand in brands)


def source_format(data, name="", mime_type=None):
    """The same registry and precedence for files and every MIME payload."""
    if heic_brand(data):
        return next(fmt for fmt in FORMATS if ".heic" in fmt.suffixes)
    # BM alone is ordinary prose too. Require a supported DIB header and a
    # plausible pixel offset before overriding a declared text format.
    if data.startswith(b"BM") and len(data) >= 26:
        dib_size = int.from_bytes(data[14:18], "little")
        pixel_offset = int.from_bytes(data[10:14], "little")
        if (dib_size in {12, 40, 64, 108, 124} and data[6:10] == b"\x00" * 4
                and 14 + dib_size <= pixel_offset < len(data)):
            return next(fmt for fmt in FORMATS if ".bmp" in fmt.suffixes)
    for fmt in FORMATS:
        if fmt.magic and data.startswith(fmt.magic):
            return fmt
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return next(fmt for fmt in FORMATS if ".webp" in fmt.suffixes)
    if data.startswith(b"PK"):
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as package:
                members = set(package.namelist())
            for fmt in FORMATS:
                if (fmt.member and fmt.member in members) or (fmt.members and any(m in members for m in fmt.members)):
                    return fmt
        except (zipfile.BadZipFile, OSError):
            pass  # The selected package adapter will report a corrupt package.
    # A declared HEIF type or name is not enough for ISO-BMFF payloads: AVIF and
    # other non-HEVC codecs keep their previous (unsupported) handling.
    declared = [fmt for fmt in FORMATS if data[4:8] != b"ftyp" or ".heic" not in fmt.suffixes]
    for fmt in declared:
        if mime_type in fmt.mime_types:
            return fmt
    suffix = Path(name).suffix.lower()
    for fmt in declared:
        if suffix in fmt.suffixes:
            return fmt
    if mime_type is not None:
        return None
    if suffix:
        if (b"\x00" in data or data.startswith(b"PK") or data[4:8] == b"ftyp"
                or suffix in NON_PROSE_TEXT_SUFFIXES or data.lstrip().startswith(b"ISO-10303-21;")):
            return None
        try:
            data.decode("utf-8-sig")
        except UnicodeError:
            return None
    # Header-like prose is not binary magic: honour an explicit text format
    # before considering unnamed/unknown messages. Otherwise custom text fields
    # could be consumed as unrendered email headers.
    header = data[:8192].split(b"\r\n\r\n", 1)[0].split(b"\n\n", 1)[0].lower()
    if b"\x00" not in header and any(
        header.startswith(key) or b"\n" + key in header
        for key in (b"mime-version:", b"content-type:", b"from:", b"subject:")
    ):
        return next(fmt for fmt in FORMATS if fmt.kind == "email")
    if not suffix:
        if b"\x00" in data:
            return None
        try:
            data.decode("utf-8-sig")
        except UnicodeError:
            return None
    return next(fmt for fmt in FORMATS if fmt.kind == "text")


class ExtractionError(ContentError):
    """Safe operational detail; never includes stderr, source text or host paths."""

    manifest = ()
    accounting: tuple[dict, ...] = ()


class UnsupportedFormatError(ExtractionError):
    """Unrecognized binary, container, or non-prose format with no registered extractor."""


class ToolFailed(ExtractionError):
    def __init__(self, tool, returncode):
        super().__init__(f"Source extraction with {tool} failed (exit {returncode}).")


@dataclass
class ExtractionBudget:
    """Share one instance across all sources in a job, including worker threads."""

    seconds: float = MAX_EXTRACTION_SECONDS
    deadline: float = field(init=False)
    characters: int = 0
    parts: int = 0
    accounting: list = field(default_factory=list)

    def __post_init__(self):
        if not 0 < self.seconds <= MAX_EXTRACTION_SECONDS:
            raise ValueError("Extraction budget must be positive and at most 300 seconds.")
        self.deadline = monotonic() + self.seconds

    def remaining(self):
        remaining = self.deadline - monotonic()
        if remaining <= 0:
            raise ExtractionError("The shared source extraction time budget was exceeded.")
        return remaining

    def consume(self, text):
        self.remaining()
        self.characters += len(text)
        if self.characters > MAX_TEXT:
            raise ExtractionError("The extracted source is too large; split it into parts.")
        return text


@dataclass
class ExtractionContext:
    budget: ExtractionBudget
    manifest: list = field(default_factory=list)

    def record(self, locator, kind, **metadata):
        self.budget.remaining()
        self.budget.parts += 1
        if self.budget.parts > MAX_PARTS:
            raise ExtractionError(f"Source extraction exceeds the {MAX_PARTS} part/page/image limit.")
        record = {"locator": locator, "kind": kind, "status": "failed",
                  "reason": "Not attempted because extraction did not complete.", **metadata}
        self.manifest.append(record)
        return record


_ACTIVE = ContextVar("extraction_context", default=None)
_LOCATION = ContextVar("extraction_location", default=("1", "Source"))
_TEMP_ROOT = ContextVar("extraction_temp_root", default=None)


def safe_label(value, limit=160):
    # MIME names are display-only, never paths, markup or operational errors.
    return "".join("_" if unicodedata.category(char).startswith("C") or char in "[]\\"
                   or char in "\u2028\u2029" else char for char in str(value))[:limit]


def completed(record, status="extracted", reason="Content extracted."):
    record.update(status=status, reason=reason)


@contextmanager
def location(locator, label):
    token = _LOCATION.set((locator, label))
    try:
        _ACTIVE.get().budget.remaining()
        yield
    except UnsupportedFormatError as exc:
        if getattr(exc, "contextual", False):
            raise
        error = UnsupportedFormatError(f"{label} (part {locator}): {exc}")
        error.contextual = True
        raise error from None
    except ContentError as exc:
        if getattr(exc, "contextual", False):
            raise
        error = ExtractionError(f"{label} (part {locator}): {exc}")
        error.contextual = True
        raise error from None
    except (OSError, UnicodeError, ValueError, RecursionError):
        error = ExtractionError(f"{label} (part {locator}): Source extraction could not read the input; "
                                "inspect the preserved original.")
        error.contextual = True
        raise error from None
    finally:
        _LOCATION.reset(token)


class HTMLText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style"}:
            self.hidden += 1
        elif tag in {"p", "br", "div", "li", "tr", "h1", "h2", "h3"} and not self.hidden:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in {"script", "style"}:
            self.hidden = max(0, self.hidden - 1)

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def html_text(text):
    parser = HTMLText()
    parser.feed(text)
    return "".join(parser.parts)


def command(args, timeout=120, extra_env=None):
    tool = Path(args[0]).name
    context = _ACTIVE.get()
    if context:
        timeout = min(timeout, context.budget.remaining())
    try:
        root = _TEMP_ROOT.get()
        with (tempfile.TemporaryDirectory(prefix="wiki-tool-", dir=root) if root else nullcontext()) as scratch:
            env = {**os.environ, **dict.fromkeys(("TMPDIR", "TEMP", "TMP"), str(scratch))} if root else None
            if extra_env:
                env = {**(env if env is not None else os.environ), **extra_env}
            result = subprocess.run(args, capture_output=True, timeout=timeout, env=env)
    except FileNotFoundError:
        raise ExtractionError(f"Source extraction requires the installed {tool} tool.") from None
    except subprocess.TimeoutExpired:
        raise ExtractionError(f"Source extraction with {tool} exceeded {timeout:g} seconds (time budget).") from None
    except OSError:
        raise ExtractionError(f"Source extraction could not start {tool}.") from None
    if context:
        context.budget.remaining()
    if result.returncode:
        raise ToolFailed(tool, result.returncode)
    if len(result.stdout) > MAX_TEXT * 4:
        raise ExtractionError(f"Source extraction with {tool} exceeded the text limit.")
    return result.stdout


def image_text(source, visuals=None, origin=None):
    """Decode before OCR; zero OCR text is a valid visual source, not corruption."""
    if source.stat().st_size > MAX_IMAGE_BYTES:
        raise ExtractionError(f"Image input exceeds {MAX_IMAGE_BYTES} bytes.")
    original = source.read_bytes()
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            # Decode identical bytes without filename-backed memory mapping:
            # mapped TIFF decoding can distort oriented RGBA/grayscale pixels.
            with Image.open(io.BytesIO(original)) as image:
                if image.format not in {"PNG", "JPEG", "MPO", "HEIF", "WEBP", "TIFF", "BMP"}:
                    raise ExtractionError("Unsupported decoded image format; "
                                          "use PNG, JPEG, HEIC/HEIF, WebP, TIFF or BMP.")
                width, height = image.size
                limit = MAX_HEIF_PIXELS if image.format == "HEIF" else MAX_PIXELS
                if width * height > limit:
                    raise ExtractionError(f"Image dimensions {width}×{height} exceed {limit} decoded pixels.")
                frames = getattr(image, "n_frames", 1)
                if frames != 1 and image.format not in {"MPO", "HEIF"}:
                    raise ExtractionError("Multi-frame images require conversion to PDF or separate still images.")
                image.verify()
            with (Image.open(io.BytesIO(original)) as image,
                  tempfile.TemporaryDirectory(prefix="wiki-image-", dir=source.parent) as directory):
                image.load()
                fmt, mode, orientation = image.format, image.mode, image.getexif().get(274, 1)
                icc = heif_icc(image.info) if fmt == "HEIF" else None
                # exif_transpose copies even unrotated images; avoid a second full-size buffer.
                oriented = ImageOps.exif_transpose(image) if orientation != 1 else image
                scaled = width * height > MAX_PIXELS  # Only HEIF passes the decode limit above it.
                if scaled:
                    scale = math.sqrt(MAX_PIXELS / (width * height))
                    oriented = oriented.resize((max(1, int(oriented.width * scale)),
                                                max(1, int(oriented.height * scale))),
                                               Image.Resampling.LANCZOS, reducing_gap=3.0)
                    image.close()  # Release the full-resolution decode before encoding.
                # OCR cannot read WebP; model image inputs cannot read TIFF/BMP.
                # Flattening to RGB also handles palette/CMYK and applies orientation.
                matching = {"PNG": {".png"}, "JPEG": {".jpg", ".jpeg"}}
                converted = (scaled or source.suffix.lower() not in matching.get(fmt, set())
                             or orientation != 1 or mode not in {"RGB", "RGBA", "L"})
                rendered = visual_input = source
                if converted:
                    alpha = "A" in oriented.getbands() or "transparency" in oriented.info
                    # Lossless PNG of a phone photo is several times its HEIC size and
                    # exhausts the per-ingest visual budget; opaque photos use JPEG.
                    photo = fmt == "HEIF" and not alpha
                    rendered = Path(directory) / ("image.jpg" if photo else "image.png")
                    options = {"quality": 90} if photo else {}
                    if fmt == "HEIF":  # Keep e.g. Display P3 colours.
                        options["icc_profile"] = icc
                    target = "RGBA" if alpha else "RGB"
                    reuse = oriented.mode == target and oriented is not image  # A resized copy.
                    flattened = oriented if reuse else oriented.convert(target)
                    flattened.save(rendered, **options)
                    visual_input = rendered
                    # OCR reads up to MAX_PIXELS; the visual stays within the page-visual edge
                    # so emails with several photos fit the per-ingest visual budget.
                    if photo and visuals and max(flattened.size) > PDF_VISUAL_EDGE:
                        flattened.thumbnail((PDF_VISUAL_EDGE, PDF_VISUAL_EDGE), Image.Resampling.LANCZOS)
                        visual_input = Path(directory) / "visual.jpg"
                        flattened.save(visual_input, **options)
                    del flattened
                # Release decoded pixels before Tesseract runs alongside this process.
                del oriented
                image.close()
                text = command(["tesseract", str(rendered), "stdout", "-l",
                                os.environ.get("WIKI_OCR_LANGUAGES", "eng")], timeout=300).decode("utf-8").strip()
                visual = visuals.add(source, visual_input, origin or str(source)) if visuals else None
    except ContentError:
        raise
    except (Image.DecompressionBombError, Image.DecompressionBombWarning):
        raise ExtractionError(f"Image exceeds the safe decoded pixel limit ({MAX_PIXELS}).") from None
    # libheif reports corrupt, unsupported or over-limit input as RuntimeError.
    except (UnidentifiedImageError, OSError, ValueError, SyntaxError, RuntimeError):
        raise ExtractionError("Image decoding failed; the input is invalid, truncated or unsupported.") from None
    if frames != 1:
        # Record only after the primary frame decoded and was read.
        record = _ACTIVE.get().record(f"{_LOCATION.get()[0]}/frames/2-{frames}", "image-frames")
        kind = "MPO frame" if fmt == "MPO" else "HEIF image"
        completed(record, "unsupported", f"Only the primary {kind} was extracted; "
                  f"additional {kind}s were not read.")
    location = f"\nVisual input: {visual}" if visual else ""
    if text:
        return "Extraction: OCR-derived; verify against the preserved original." + location + "\n\n" + text
    return ("Extraction: valid image; OCR found no readable text. Visual inspection is required."
            + location + "\nDo not infer dimensions, materials or design intent from missing text.")


class _PageCountMismatch(ExtractionError):
    def __init__(self, count):
        super().__init__("PDF page sizes could not be read safely.")
        self.count = count


def pdf_actual_pages(info):
    match = re.search(r"^Pages:\s+(\d+)\s*$", info, re.MULTILINE)
    return int(match[1]) if match else None


def pdf_pages(source, count=None):
    if count is None:
        text = command(["pdftotext", "-layout", "-enc", "UTF-8", str(source), "-"]).decode("utf-8")
        pages = text.split("\f")
        if pages and not pages[-1].strip():
            pages.pop()
        return pages
    if count == 0:
        return []
    context = _ACTIVE.get()
    if count > MAX_PARTS or (context is not None and context.budget.parts + count > MAX_PARTS):
        raise ExtractionError(
            f"Extraction exceeded the {MAX_PARTS}-part limit for one ingest job."
        )
    extracted = []
    for number in range(1, count + 1):
        page = command(["pdftotext", "-layout", "-enc", "UTF-8",
                        "-f", str(number), "-l", str(number), str(source), "-"]).decode("utf-8")
        extracted.append(page[:-1] if page.endswith("\f") else page)
    return extracted


def pdf_image_pages(source):
    """Raster regions can contain text even when a page already has a heading."""
    listing = command(["pdfimages", "-list", str(source)]).decode("utf-8")
    pages = {}
    counts = {}
    total_objects = 0
    for line in listing.splitlines():
        parts = line.split()
        if parts and parts[0].isdigit():
            total_objects += 1
            if total_objects > MAX_PDF_IMAGE_OBJECTS:
                raise ExtractionError(
                    f"PDF exceeds the {MAX_PDF_IMAGE_OBJECTS}-image object limit."
                )
            page = int(parts[0])
            # Inline images print "[inline]" for the two-column object ID, so read
            # x-ppi/y-ppi from the fixed trailing columns: x-ppi y-ppi size ratio.
            dpi = max(float(parts[-4]), float(parts[-3])) if len(parts) >= 15 else 400
            if not math.isfinite(dpi) or dpi < 0:
                raise ExtractionError("PDF image resolution could not be read safely.")
            pages[page] = max(pages.get(page, 0), dpi + 1)
            counts[page] = counts.get(page, 0) + 1
    if context := _ACTIVE.get():
        locator = _LOCATION.get()[0]
        for page in sorted(pages):
            context.record(f"{locator}/image/{page}", "pdf-image", page=page, count=counts[page])
    return pages


def pdf_page_plan(source, count, images, visuals=False):
    info = command(["pdfinfo", "-f", "1", "-l", str(count), str(source)]).decode("utf-8")
    actual = pdf_actual_pages(info)
    if actual is not None and actual != count:
        raise _PageCountMismatch(actual)
    sizes = re.findall(r"^Page\s+(\d+) size:\s+([\d.]+) x ([\d.]+) pts", info, re.MULTILINE)
    if len(sizes) != count or {int(n) for n, _, _ in sizes} != set(range(1, count + 1)):
        raise ExtractionError("PDF page sizes could not be read safely.")
    large = set()
    for number, width, height in sizes:
        n, width, height = int(number), float(width), float(height)
        dpi = images.get(n, 400)
        # Preserve drawing visuals even when their embedded images have low
        # DPI: mixed/vector content can still need 400 DPI in OCRmyPDF 16.
        if visuals:
            dpi = max(dpi, 400)
        if width <= 0 or height <= 0:
            raise ExtractionError("PDF page dimensions must be positive.")
        # Round upwards, including pdfinfo's printed-coordinate precision.
        if math.ceil((width + 1) * dpi / 72) * math.ceil((height + 1) * dpi / 72) > MAX_OCR_PIXELS:
            large.add(n)
    return large, bool(re.search(r"^Form:\s+AcroForm\s*$", info, re.MULTILINE))


def pdf_visual(source, page, visuals, origin):
    with tempfile.TemporaryDirectory(prefix="wiki-page-", dir=source.parent) as directory:
        output = Path(directory) / "page"
        command(["pdftoppm", "-f", str(page), "-l", str(page), "-singlefile", "-scale-to",
                 str(PDF_VISUAL_EDGE), "-png", str(source), str(output)], timeout=300)
        return visuals.add(source, output.with_suffix(".png"), f"{origin or source.name} [Page {page}]")


def pdf_ocr(source, page):
    # PDFium is not thread-safe. Keep its native state in a short-lived child,
    # with the same scratch ownership and shared deadline as every other tool.
    with tempfile.TemporaryDirectory(prefix="wiki-ocr-", dir=source.parent) as directory:
        output = Path(directory) / "page.png"
        command([sys.executable, "-m", "wiki_hub.pdf_raster", str(source), str(page), str(output)], timeout=300)
        # Keep word positions across Tesseract's separate column blocks. A
        # text-only PDF avoids embedding the raster a second time in scratch.
        searchable = Path(directory) / "searchable.pdf"
        searchable.write_bytes(command(["tesseract", str(output), "stdout", "-l",
                                        os.environ.get("WIKI_OCR_LANGUAGES", "eng"),
                                        "-c", "textonly_pdf=1", "pdf"], timeout=300,
                                       extra_env={"OMP_THREAD_LIMIT": "1"}))
        return command(["pdftotext", "-layout", "-enc", "UTF-8", str(searchable), "-"],
                       timeout=300).decode("utf-8").strip()


def office_text(source):
    # Refuse encrypted OLE containers and mislabeled ZIPs before converter fallbacks.
    try:
        with zipfile.ZipFile(source) as package:
            if OFFICE[source.suffix.lower()] not in package.namelist():
                raise ContentError("This Office package does not match its filename format.")
    except (zipfile.BadZipFile, OSError):
        raise ContentError(
            "This Office file is corrupt or encrypted; provide an unlocked DOCX, XLSX or PPTX copy."
        ) from None
    if source.suffix.lower() == ".xlsx":
        context = _ACTIVE.get()
        budget = context.budget if context else ExtractionBudget()
        try:
            return spreadsheet_text(source, max_text=MAX_TEXT - budget.characters, check_budget=budget.remaining)
        except SpreadsheetError as exc:
            raise ExtractionError(str(exc)) from None
    text = command(["markitdown", str(source)], timeout=120).decode("utf-8").strip()
    if not text:
        raise ContentError("This Office file has no readable text; inspect or convert the preserved original.")
    return ("Extraction: Office text conversion; layout and drawings may be incomplete. "
            "Verify against the preserved native original.\n\n" + text)


def document_text(source, visuals=None, origin=None):
    context = _ACTIVE.get()
    locator = _LOCATION.get()[0]
    pages = pdf_pages(source)
    characters = sum(map(len, pages))
    text_limit = MAX_TEXT - context.budget.characters
    if characters > text_limit:
        raise ExtractionError("The extracted source is too large; split it into parts.")
    images = pdf_image_pages(source)
    if pages:
        try:
            large, _forms = pdf_page_plan(source, len(pages), images, bool(visuals))
        except _PageCountMismatch as mismatch:
            pages = pdf_pages(source, count=mismatch.count)
            if sum(map(len, pages)) > text_limit:
                raise ExtractionError("The extracted source is too large; split it into parts.") from None
            large, _forms = pdf_page_plan(source, len(pages), images, bool(visuals)) if pages else (set(), False)
    else:
        large, _forms = set(), False
    page_records = [context.record(f"{locator}/page/{n}", "pdf-page") for n in range(1, len(pages) + 1)]
    ocr_pages = [n for n, page in enumerate(pages, 1) if n in images or not page.strip()]
    ocr_page_set = set(ocr_pages)
    visual_pages = {}
    if visuals:
        for n in sorted(large & ocr_page_set):
            try:
                visual_pages[n] = pdf_visual(source, n, visuals, origin)
            except (ContentError, ToolFailed):
                context.budget.remaining()
        for n in sorted(large - ocr_page_set):
            try:
                visual_pages[n] = pdf_visual(source, n, visuals, origin)
            except (ContentError, ToolFailed):
                context.budget.remaining()
    digital = list(pages)
    ocr_readable = set()
    ocr_failed = {}
    for n in ocr_pages:
        try:
            after = pdf_ocr(source, n)
        except ToolFailed as exc:
            context.budget.remaining()
            ocr_failed[n] = str(exc)
        else:
            before = digital[n - 1]
            if after:
                ocr_readable.add(n)
            # Keep exact native characters (especially numbers) even when OCR
            # misreads them. Keep layout even when OCR and native tokens match:
            # a word multiset cannot establish row/value or blank-cell positions.
            if after:
                combined = f"{before}\n\n[Page OCR]\n{after}" if before.strip() else f"[Page OCR]\n{after}"
                characters += len(combined) - len(before)
                if characters > text_limit:
                    raise ExtractionError("The extracted source is too large; split it into parts.")
                pages[n - 1] = combined
    result = []
    for n, (page, record) in enumerate(zip(pages, page_records, strict=True), 1):
        content = f"[PDF text layer]\n{page.strip()}" if digital[n - 1].strip() else page.strip()
        if n in visual_pages:
            completed(record, reason="Bounded rendered page supplied for visual inspection; text layer retained.")
            result.append(f"[Page {n}]\nVisual input: {visual_pages[n]}\n{content}")
        elif page.strip():
            reason = ("PDF text layer and OCR-derived page text." if digital[n - 1].strip()
                      else "OCR-derived page text.") if n in ocr_readable else "PDF text layer; visibility unverified."
            completed(record, reason=reason)
            result.append(f"[Page {n}]\n{content}")
        else:
            reason = (f"Page has no readable text because the OCR tool failed: {ocr_failed[n]} "
                      "Inspect the preserved original."
                      if n in ocr_failed else "Page has no readable text after OCR; inspect the preserved original.")
            completed(record, "unsupported", reason)
            result.append(f"[Page {n}]\n[{reason}]")
    for record in context.manifest:
        if record["kind"] == "pdf-image" and record["locator"].startswith(f"{locator}/image/"):
            page = record["page"]
            if page in visual_pages:
                completed(record, reason="Raster region included in the bounded page visual input.")
            elif page in ocr_failed:
                completed(record, "unsupported", f"Raster region was not read because the OCR tool failed: "
                          f"{ocr_failed[page]}")
            elif page in ocr_pages and digital[page - 1].strip():
                # Full-page OCR can misread native words. New tokens cannot prove
                # which image supplied text, even when a scan's words are present.
                completed(record, "unsupported", "Full-page OCR was supplied; text from this raster region "
                          "was not separately verified against the native PDF text.")
            elif page in ocr_readable:
                completed(record, reason="Raster region included in page OCR; verify against the original.")
            elif page not in ocr_pages:
                completed(record, "unsupported", "OCR was not attempted for this raster region.")
            else:
                completed(record, "unsupported", "Raster region produced no readable page text after OCR.")
    if not any(page.strip() for page in pages) and not visual_pages:
        if ocr_failed:
            raise ExtractionError("This document has no readable text because the OCR tool failed. "
                                  f"OCR failed on {len(ocr_failed)} pages; see the per-page accounting. "
                                  "Inspect the preserved original.")
        if not ocr_pages:
            raise ExtractionError("This document has no readable text; OCR was not attempted. "
                                  "Inspect the preserved original.")
        raise ExtractionError("This document has no readable text after OCR. Check the image quality.")
    prefix = ""
    if ocr_failed:
        prefix = (f"Extraction: PDF text layer retained; the OCR tool failed on pages "
                  f"{', '.join(map(str, sorted(ocr_failed)))}. Raster regions on those pages "
                  + ("outside the visual input " if visual_pages else "") + "were not read.\n\n")
        prefix += "\n".join(f"[Page {n} OCR failure] {error}" for n, error in sorted(ocr_failed.items())) + "\n\n"
        if ocr_readable:
            prefix += "Successful page OCR is OCR-derived; verify against the preserved original.\n\n"
    elif ocr_pages:
        prefix = ("Extraction: OCR-derived sections follow the retained native PDF text. "
                  "Page OCR uses at most 300 DPI and 3900 pixels on the longest edge "
                  "and may be downsampled. Verify against the preserved original.\n\n")
    if any(page.strip() for page in digital):
        prefix += "PDF text-layer visibility was not verified; it may include invisible or stale prior OCR.\n\n"
    prefix += "Digital signatures were not verified. The preserved original is unchanged.\n\n"
    if large:
        prefix += (f"Pages {', '.join(map(str, sorted(large)))} may exceed the uncapped OCR raster budget. "
                   f"Page images are downsampled to at most {PDF_VISUAL_EDGE} pixels on the longest edge "
                   "when visual input is available; their text layers are retained. "
                   "Capture the drawing's big picture, title block, project/revision, main dimensions and labels, "
                   "and what it shows. Do not infer unreadable details or claim line-by-line transcription.\n\n")
    return prefix + "\n\n".join(result)


def email_text(source, depth, visuals=None, origin=None):
    try:
        message = BytesParser(policy=policy.default).parsebytes(source.read_bytes())
    except (ValueError, RecursionError):
        raise ExtractionError("This email's MIME structure could not be read.") from None
    return message_text(message, depth, visuals, origin)


def message_text(message, depth, visuals, origin, inventory=None):
    if depth > 3:
        raise ExtractionError("Nested email attachments exceed the extraction depth limit.")
    context = _ACTIVE.get()
    root = _LOCATION.get()[0]
    headers = "\n".join(f"{key}: {json.dumps(str(message.get(key, '')), ensure_ascii=False)[1:-1]}" for key in
                        ("From", "To", "Cc", "Date", "Subject", "Message-ID", "Authentication-Results"))
    parts = [context.budget.consume("Email headers (quoted/forwarded identity is unverified):\n" + headers)]
    attachment_number = 0
    prepare_inventory = inventory is None
    if prepare_inventory:
        inventory = {}

    def inventory_parts(part, locator, level=0):
        with location(locator, "Email MIME part"):
            if level > MAX_MIME_DEPTH:
                raise ExtractionError("Email MIME structure exceeds the nesting limit.")
            kind = "mime-container" if part.get_content_maintype() == "multipart" else "mime-leaf"
            fmt = source_format(b"", "", part.get_content_type())
            if fmt and fmt.kind == "email":
                kind = "attached-message"
            inventory[locator] = context.record(locator, kind, mime_type=safe_label(part.get_content_type()),
                                                 name=safe_label(part.get_filename() or ""))
            # Inventory the entire bounded tree before converting anything, so
            # aborted extractions also account for unvisited forwarded leaves.
            if kind in {"mime-container", "attached-message"} and isinstance(part.get_payload(), list):
                for n, child in enumerate(part.get_payload(), 1):
                    inventory_parts(child, f"{locator}.{n}", level + 1)

    if prepare_inventory:
        inventory_parts(message, root)

    def walk(part, locator, superseded=False, attached_label=None):
        nonlocal attachment_number
        record = inventory[locator]
        mime = part.get_content_type()
        attachment = (part.is_attachment() or part.get_filename() is not None
                      or (part.get_content_maintype() not in {"text", "multipart"} and locator != root))
        label = attached_label or "Email body"
        if attachment:
            attachment_number += 1
            label = f"Attachment {attachment_number}"
        with location(locator, label):
            try:
                # The permissive email parser records structural failures on
                # containers too (for example a missing closing boundary).
                # Inventory first, but never certify a recovered partial tree.
                if part.defects:
                    raise ExtractionError("This email's MIME structure could not be read completely.")
                # Unknown encodings can otherwise be traversed/returned as raw
                # content without the standard library recording a defect.
                transfer = part.get("Content-Transfer-Encoding")
                if transfer is not None and transfer.defects:
                    raise ExtractionError("This email's MIME transfer encoding could not be read.")
                encoding = transfer.cte.lower() if transfer is not None else "7bit"
                if encoding not in {"7bit", "8bit", "binary", "base64", "quoted-printable"}:
                    raise ExtractionError("This email's MIME transfer encoding is unsupported.")
                source_origin = origin or "email"
                if attachment:
                    if attachment_number > 20:
                        raise ExtractionError("An email may contain at most 20 attachments.")
                    name = safe_label(part.get_filename() or f"attachment-{attachment_number}")
                    parts.append(f"[{label}: {name}] (preserved in the original email)")
                    source_origin += f": {label.lower()} ({name})"
                fmt = source_format(b"", "", mime)
                if fmt and fmt.kind == "email":
                    # The parser exposes encoded message wrappers as an
                    # undecoded child message, not the original message tree.
                    if encoding not in {"7bit", "8bit", "binary"}:
                        raise ExtractionError("This attached email's MIME transfer encoding is unsupported; "
                                              "provide an unencoded message wrapper.")
                    messages = part.get_payload()
                    if not isinstance(messages, list) or not messages:
                        raise ExtractionError("This attached email could not be read.")
                    for n, nested in enumerate(messages, 1):
                        with location(f"{locator}.{n}", label):
                            parts.append(message_text(nested, depth + 1, visuals, source_origin, inventory))
                    completed(record, reason="Attached message headers and parts traversed.")
                elif part.get_content_maintype() == "multipart":
                    if not isinstance(part.get_payload(), list) or not part.get_payload():
                        raise ExtractionError("This email's multipart payload could not be read.")
                    preferred = None
                    if mime == "multipart/alternative":
                        candidates = [child.get_body(preferencelist=("plain", "html")) for child in part.iter_parts()]
                        preferred = next((candidate for content_type in ("text/plain", "text/html")
                                          for candidate in candidates
                                          if candidate is not None
                                          and candidate.get_content_type() == content_type), None)
                    for n, child in enumerate(part.iter_parts(), 1):
                        candidate = child.get_body(preferencelist=("plain", "html"))
                        skip = superseded or (preferred is not None and candidate is not None
                                              and candidate is not preferred)
                        walk(child, f"{locator}.{n}", skip, label if attachment else attached_label)
                    completed(record, reason="Multipart children traversed.")
                elif superseded and mime in {"text/plain", "text/html"} and not attachment:
                    completed(record, "unsupported",
                              "Intentionally superseded by the preferred plain/HTML body alternative.")
                else:
                    if transfer is not None:
                        # The decoder compares the raw header string rather
                        # than its parsed token, so legal comments/whitespace
                        # would otherwise leave encoded payload bytes intact.
                        part.replace_header("Content-Transfer-Encoding", encoding)
                    payload = part.get_payload(decode=True)
                    if payload is None or part.defects:
                        raise ExtractionError("This email's MIME payload or transfer encoding could not be read.")
                    fmt = source_format(payload, part.get_filename() or "", mime)
                    if fmt is None:
                        completed(record, "unsupported", "No registered MIME, magic or filename format.")
                        parts.append("Unsupported attachment; download it from the original email.")
                        return
                    if fmt.kind in {"text", "html"}:
                        try:
                            value = payload.decode(part.get_content_charset() or "utf-8-sig")
                        except (LookupError, UnicodeError):
                            role = "attachment" if attachment or attached_label else "body"
                            raise ExtractionError(f"This email's {role} encoding could not be read.") from None
                        parts.append(read_text(value, fmt))
                    else:
                        with tempfile.TemporaryDirectory(prefix="wiki-mail-", dir=_TEMP_ROOT.get()) as directory:
                            path = Path(directory) / ("attachment" + fmt.suffixes[0])
                            path.write_bytes(payload)
                            parts.append(dispatch(path, fmt, depth + 1, visuals, source_origin))
                    completed(record)
            except ContentError as exc:
                record.update(status="failed", reason=str(exc))
                raise

    walk(message, root)
    return "\n\n".join(parts)


def read_text(value, fmt):
    if "\x00" in value:
        raise ExtractionError("This source needs conversion to PDF or UTF-8 text before ingestion.")
    return _ACTIVE.get().budget.consume(html_text(value) if fmt.kind == "html" else value)


def dwfx_extract(source):
    context = _ACTIVE.get()
    budget = context.budget if context else ExtractionBudget()
    try:
        return dwfx_text(source, max_text=MAX_TEXT - budget.characters, check_budget=budget.remaining)
    except DwfxError as exc:
        raise ExtractionError(str(exc)) from None


def dispatch(source, fmt, depth, visuals, origin):
    context = _ACTIVE.get()
    context.budget.remaining()
    if depth > 3:
        raise ExtractionError("Nested email attachments exceed the extraction depth limit.")
    if fmt.kind == "image":
        record = context.record(_LOCATION.get()[0] + "/image", "image")
        text = image_text(source, visuals, origin)
        completed(record, reason="Decoded image; OCR may be empty and visual inspection is required.")
    elif fmt.kind == "pdf":
        text = document_text(source, visuals, origin) if visuals else document_text(source)
    elif fmt.kind == "office":
        text = office_text(source)
    elif fmt.kind == "dwfx":
        text = dwfx_extract(source)
    elif fmt.kind == "email":
        return email_text(source, depth, visuals, origin)
    else:
        try:
            return read_text(source.read_text(encoding="utf-8-sig"), fmt)
        except UnicodeError:
            raise ExtractionError("This source needs conversion to PDF or UTF-8 text before ingestion.") from None
    return context.budget.consume(text)


def extract_text(source, *, depth=0, visuals=None, origin=None, budget=None, mime_type=None):
    """Extract without modifying originals; failures return no partial reference.

    A caller extracting a bundle must pass the same ExtractionBudget to each
    call. Context variables propagate that budget through all nested converters.
    """
    source = Path(source)
    context = ExtractionContext(budget if budget is not None else ExtractionBudget())
    label = safe_label(origin or source.name, 1024)
    entry = next((item for item in context.budget.accounting
                  if item["source"] == label and item["status"] == "not-attempted"), None)
    if entry is None:
        if len(context.budget.accounting) >= MAX_PARTS:
            raise ExtractionError("Source extraction exceeds the source accounting limit.")
        entry = {"source": label}
        context.budget.accounting.append(entry)
    entry.update(status="failed", parts=context.manifest)
    entry.pop("reason", None)
    token = _ACTIVE.set(context)
    temporary = _TEMP_ROOT.set(source.absolute().parent)
    try:
        with location("1", "Source"):
            data = source.read_bytes()
            entry.update(sha256=hashlib.sha256(data).hexdigest(), bytes=len(data))
            fmt = source_format(data, source.name, mime_type)
            if fmt is None:
                entry["status"] = "unsupported"
                raise UnsupportedFormatError("No registered MIME, magic or filename format for this source.")
            if fmt.kind in {"pdf", "office"} and source.suffix.lower() not in fmt.suffixes:
                with tempfile.TemporaryDirectory(prefix="wiki-source-", dir=source.parent) as directory:
                    path = Path(directory) / ("source" + fmt.suffixes[0])
                    path.write_bytes(data)
                    if visuals is not None and source.parent == visuals.work / "raw":
                        visuals.originals[path] = str(source.relative_to(visuals.work))
                    text = dispatch(path, fmt, depth, visuals, origin)
            else:
                text = dispatch(source, fmt, depth, visuals, origin)
            if context.manifest:
                text += context.budget.consume("\n\nExtraction manifest (JSON Lines):\n" + "\n".join(
                    json.dumps(record, ensure_ascii=True, sort_keys=True) for record in context.manifest))
            context.budget.remaining()
            if len(text) > MAX_TEXT:
                raise ExtractionError("The extracted source is too large; split it into parts.")
            entry["status"] = "extracted"
            return text
    except ContentError as exc:
        entry["reason"] = str(exc)
        for record in context.manifest:
            if record["status"] == "failed" and record["reason"].startswith("Not attempted"):
                record["reason"] = f"Extraction aborted: {exc}"
        exc.manifest = tuple(context.manifest)
        raise
    except (OSError, UnicodeError, ValueError, RecursionError):
        error = ExtractionError("Source extraction could not read the input; inspect the preserved original.")
        entry["reason"] = str(error)
        error.manifest = tuple(context.manifest)
        raise error from None
    finally:
        _TEMP_ROOT.reset(temporary)
        _ACTIVE.reset(token)
