"""Page images and clean copies of photographed documents; runs only inside the extraction sandbox.

The extractor's `pages` kind decides whether a file is a photographed document and, if so, returns each
page upright as a JPEG for the reader's model call. A photo (JPEG, PNG, WebP, single-frame HEIC/HEIF) is
one page. A PDF qualifies only when it has no text at all and every page is exactly one embedded image (as
photo batches shared from phones are), at most MAX_PAGES pages. All pages together may have at most
MAX_SOURCE_PIXELS pixels, checked from the headers before anything is decoded.

The `clean` kind rebuilds a clean PDF from the original and a reading's page corners: every page upright and,
where its corners are valid, cropped and straightened.
"""

import io
import math
import re
import warnings
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from PIL import Image, ImageOps

from .extraction import ExtractionError

MAX_PAGES = 8
MAX_SOURCE_PIXELS = 60_000_000  # all pages of one file together, checked before decoding (~180 MB decoded)
MAX_MODEL_SIDE = 2000  # long edge of a page JPEG for the model; `scale` maps it back to page pixels
MAX_CLEAN_SIDE = 3000  # long edge of a clean-copy page
CLEAN_DPI = 150
PHOTO_FORMATS = frozenset({"JPEG", "PNG", "WEBP", "HEIF"})
REASONS = frozenset({"not_photo", "over_budget", "undecodable", "too_many_pages"})
NO_CLEAN_COPY = "no_clean_copy"
_SWAPPED_ORIENTATIONS = {5, 6, 7, 8}  # EXIF orientations that turn the stored image a quarter


class NoCleanCopyError(ExtractionError):
    """The file does not match the reading (page count or sizes), or is no longer a photographed document."""

    def __init__(self, message=NO_CLEAN_COPY):
        super().__init__(message)


class NotEligible(Exception):
    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class PhotoSource:
    sizes: tuple[tuple[int, int], ...]  # upright full-resolution page sizes, from the headers
    load: Callable[[int], Image.Image]  # decodes one page, upright RGB


# --------------------------------------------------------------------------- eligibility


def photo_source(data: bytes) -> PhotoSource:
    """The pages of a photographed document, decoded one at a time on request; raises NotEligible."""
    if b"%PDF-" in data[:1024]:
        return _pdf_source(data)
    return _image_source(data)


def _image_source(data: bytes) -> PhotoSource:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(data)) as probe:  # reads the header only
                fmt, (width, height) = probe.format, probe.size
                frames = getattr(probe, "n_frames", 1)
                orientation = probe.getexif().get(274, 1)
    except Image.DecompressionBombError:
        raise NotEligible("over_budget") from None
    except Exception:
        raise NotEligible("not_photo") from None
    if fmt not in PHOTO_FORMATS or frames != 1:
        raise NotEligible("not_photo")
    if width <= 0 or height <= 0:
        raise NotEligible("undecodable")
    if width * height > MAX_SOURCE_PIXELS:
        raise NotEligible("over_budget")
    size = (height, width) if orientation in _SWAPPED_ORIENTATIONS else (width, height)

    def load(_index: int) -> Image.Image:
        with _decoding(), Image.open(io.BytesIO(data)) as image:
            if image.size != (width, height):
                raise ValueError("image size changed")
            upright = ImageOps.exif_transpose(image).convert("RGB")
        if upright.size != size:  # the reported size is the one the `clean` kind compares, before decoding
            raise NotEligible("undecodable")
        return upright

    return PhotoSource((size,), load)


def _pdf_text(reader) -> str:
    return "".join((page.extract_text() or "") for page in reader.pages)


def _pdf_source(data: bytes) -> PhotoSource:
    from pypdf import PdfReader

    try:
        reader = PdfReader(io.BytesIO(data))
        count = len(reader.pages)
    except Exception:
        raise NotEligible("not_photo") from None
    if count < 1:
        raise NotEligible("not_photo")
    if count > MAX_PAGES:
        raise NotEligible("too_many_pages")
    try:
        sizes, images, rotations = [], [], []
        for page in reader.pages:
            res = page.get("/Resources")
            res = res.get_object() if res is not None else {}
            xobjects = res.get("/XObject")
            xobjects = xobjects.get_object() if xobjects is not None else {}
            found = []
            for name in xobjects:
                obj = xobjects[name].get_object()
                if obj.get("/Subtype") != "/Image":
                    raise NotEligible("not_photo")
                found.append(obj)
            if len(found) != 1 or len(page.images) != 1:  # inline images count too
                raise NotEligible("not_photo")
            width, height = found[0].get("/Width"), found[0].get("/Height")
            if not (isinstance(width, int) and isinstance(height, int) and width > 0 and height > 0):
                raise NotEligible("not_photo")
            rotate = int(page.rotation) % 360  # inherited and indirect /Rotate resolved by pypdf
            if rotate % 90:
                raise NotEligible("not_photo")
            sizes.append((height, width) if rotate in (90, 270) else (width, height))
            images.append(found[0])
            rotations.append(rotate)
        # Any real text (a total printed beside a photo) is read from the text, not by the model.
        if re.sub(r"\s+", "", _pdf_text(reader)):
            raise NotEligible("not_photo")
    except NotEligible:
        raise
    except Exception:
        raise NotEligible("not_photo") from None
    if sum(w * h for w, h in sizes) > MAX_SOURCE_PIXELS:
        raise NotEligible("over_budget")

    def load(index: int) -> Image.Image:
        obj = images[index]
        expected = (int(obj["/Width"]), int(obj["/Height"]))
        filters = obj.get("/Filter")
        filters = [filters] if not isinstance(filters, list) else list(filters)
        with _decoding():
            if filters and filters[-1] in ("/DCTDecode", "/JPXDecode"):
                # The embedded JPEG carries its own size; compare it before pypdf decodes anything.
                with Image.open(io.BytesIO(obj.get_data())) as probe:
                    if probe.size != expected:
                        raise ValueError("embedded image size differs from its header")
            image = reader.pages[index].images[0].image
            if image is None or image.size != expected:
                raise ValueError("page image cannot be decoded")
            image = image.convert("RGB")
        turn = {90: Image.Transpose.ROTATE_270, 180: Image.Transpose.ROTATE_180, 270: Image.Transpose.ROTATE_90}
        return image.transpose(turn[rotations[index]]) if rotations[index] else image

    return PhotoSource(tuple(sizes), load)


class _decoding:
    """Decode under Pillow's bomb guard; any decoding failure is reported as an undecodable page."""

    def __enter__(self):
        self._warnings = warnings.catch_warnings()
        self._warnings.__enter__()
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        return self

    def __exit__(self, kind, exc, tb):
        self._warnings.__exit__(kind, exc, tb)
        if kind is not None and not issubclass(kind, NotEligible | NoCleanCopyError) and issubclass(kind, Exception):
            raise NotEligible("undecodable") from exc
        return False


# --------------------------------------------------------------------------- the `pages` kind


def page_jpegs(data: bytes) -> tuple[dict[str, Any], list[bytes]]:
    """The `pages` metadata and one upright JPEG per page (long edge at most MAX_MODEL_SIDE, quality 85).
    `scale` is the JPEG's size over the page's: a JPEG pixel (x, y) is page pixel (x / scale, y / scale)."""
    try:
        source = photo_source(data)
        pages, jpegs = [], []
        for index in range(len(source.sizes)):  # one decoded page at a time
            page = source.load(index)
            scale = min(1.0, MAX_MODEL_SIDE / max(page.width, page.height))
            shown = page if scale == 1.0 else page.resize(
                (max(1, round(page.width * scale)), max(1, round(page.height * scale))), Image.Resampling.LANCZOS)
            out = io.BytesIO()
            shown.save(out, "JPEG", quality=85)
            pages.append({"width": page.width, "height": page.height, "scale": scale})
            jpegs.append(out.getvalue())
            del page, shown
    except NotEligible as exc:
        return {"eligible": False, "reason": exc.reason, "pages": []}, []
    return {"eligible": True, "reason": None, "pages": pages}, jpegs


# --------------------------------------------------------------------------- page corners


def _polygon_area(pts: list[tuple[float, float]]) -> float:
    return 0.5 * sum(x1 * y2 - x2 * y1 for (x1, y1), (x2, y2) in zip(pts, pts[1:] + pts[:1], strict=True))


def valid_quad(raw: Any, width: int, height: int) -> list[list[int]] | None:
    """A page's corners (tl, tr, br, bl) in the page image's pixels, or None when they are unusable:
    not four points, far outside the image, not a convex clockwise quadrilateral, or under a fifth of it."""
    if not isinstance(raw, list) or len(raw) != 4:
        return None
    pts: list[tuple[float, float]] = []
    for p in raw:
        if not (isinstance(p, list | tuple) and len(p) == 2
                and all(isinstance(v, int | float) and not isinstance(v, bool) and math.isfinite(v) for v in p)):
            return None
        x, y = float(p[0]), float(p[1])
        if not (-0.02 * width <= x <= 1.02 * width and -0.02 * height <= y <= 1.02 * height):
            return None
        pts.append((min(max(x, 0.0), float(width)), min(max(y, 0.0), float(height))))
    crosses = []
    for i in range(4):
        (ax, ay), (bx, by), (cx, cy) = pts[i], pts[(i + 1) % 4], pts[(i + 2) % 4]
        crosses.append((bx - ax) * (cy - by) - (by - ay) * (cx - bx))
    if not (all(c > 0 for c in crosses)):  # clockwise in image coordinates (y down)
        return None
    if _polygon_area(pts) < 0.2 * width * height:
        return None
    return [[round(x), round(y)] for x, y in pts]


def _solve(a: list[list[float]], b: list[float]) -> list[float]:
    """Solve a small dense linear system (Gaussian elimination with partial pivoting)."""
    n = len(b)
    m = [row[:] + [b[i]] for i, row in enumerate(a)]
    for col in range(n):
        piv = max(range(col, n), key=lambda r: abs(m[r][col]))
        if abs(m[piv][col]) < 1e-12:
            raise ValueError("singular")
        m[col], m[piv] = m[piv], m[col]
        for r in range(n):
            if r != col:
                f = m[r][col] / m[col][col]
                for c in range(col, n + 1):
                    m[r][c] -= f * m[col][c]
    return [m[i][n] / m[i][i] for i in range(n)]


def straighten(
    page: Image.Image, quad: list[list[int]], *, margin: float = 0.01, max_side: int | None = None
) -> Image.Image:
    """The page inside `quad`, straightened to a rectangle at most `max_side` pixels on its long edge
    (MAX_CLEAN_SIDE by default; the size is capped before the transform allocates anything), with a small
    margin so no edge is lost."""
    cx = sum(p[0] for p in quad) / 4
    cy = sum(p[1] for p in quad) / 4
    q = [
        (min(max(cx + (x - cx) * (1 + margin), 0), page.width), min(max(cy + (y - cy) * (1 + margin), 0), page.height))
        for x, y in quad
    ]
    dist = lambda a, b: ((a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2) ** 0.5  # noqa: E731
    w = max(1, round(max(dist(q[0], q[1]), dist(q[3], q[2]))))
    h = max(1, round(max(dist(q[0], q[3]), dist(q[1], q[2]))))
    cap = MAX_CLEAN_SIDE if max_side is None else max_side
    if max(w, h) > cap:
        w, h = max(1, round(w * cap / max(w, h))), max(1, round(h * cap / max(w, h)))
    dst = [(0, 0), (w, 0), (w, h), (0, h)]
    rows: list[list[float]] = []
    rhs: list[float] = []
    for (x, y), (u, v) in zip(dst, q, strict=True):
        rows.append([x, y, 1, 0, 0, 0, -u * x, -u * y])
        rows.append([0, 0, 0, x, y, 1, -v * x, -v * y])
        rhs.extend([u, v])
    return page.transform((w, h), Image.Transform.PERSPECTIVE, _solve(rows, rhs), Image.Resampling.BICUBIC)


# --------------------------------------------------------------------------- the `clean` kind


def clean_pdf(data: bytes, reading: dict[str, Any]) -> bytes:
    """The clean copy as a PDF: every page upright and, where its corners are valid, cropped and straightened;
    each page at most MAX_CLEAN_SIDE pixels on its long edge, at CLEAN_DPI. Raises NoCleanCopyError when the
    file is not a photographed document or its page count or sizes differ from the reading's."""
    pages = reading["pages"]
    try:
        source = photo_source(data)
    except NotEligible:
        raise NoCleanCopyError() from None
    if [(p["width"], p["height"]) for p in pages] != list(source.sizes):
        raise NoCleanCopyError()
    out_pages: list[Image.Image] = []
    try:
        for index, info in enumerate(pages):  # one decoded source page at a time
            page = source.load(index)
            quad = valid_quad(info["quad"], page.width, page.height)
            clean = straighten(page, quad) if quad else page
            del page
            clean.thumbnail((MAX_CLEAN_SIDE, MAX_CLEAN_SIDE))
            out_pages.append(clean)
    except NotEligible:
        raise NoCleanCopyError() from None
    out = io.BytesIO()
    out_pages[0].save(out, "PDF", save_all=True, append_images=out_pages[1:], resolution=CLEAN_DPI)
    return out.getvalue()


def clean_reading(value: Any) -> dict[str, Any] | None:
    """The part of a READING the `clean` kind uses, or None when it is malformed."""
    if not isinstance(value, dict) or set(value) != {"pages"}:
        return None
    pages = value["pages"]
    if not isinstance(pages, list) or not 1 <= len(pages) <= MAX_PAGES:
        return None
    for page in pages:
        if (not isinstance(page, dict) or set(page) != {"width", "height", "quad"}
                or any(type(page[k]) is not int or not 0 < page[k] <= 1_000_000 for k in ("width", "height"))):
            return None
        if page["quad"] is not None and not quad_shape(page["quad"]):
            return None
    return value


def quad_shape(quad: Any) -> bool:
    """Four [x, y] pairs of finite numbers (whether they are usable corners is valid_quad's question)."""
    return (isinstance(quad, list) and len(quad) == 4
            and all(isinstance(p, list) and len(p) == 2
                    and all(type(v) in (int, float) and math.isfinite(v) for v in p) for p in quad))
