"""The extractor's `pages` and `clean` kinds: photographed documents, decoded only in the sandbox.

All fixtures are synthetic and generated with Pillow (or the shared synthetic PDF helper).
"""

import io
import json
import subprocess
import sys
import zlib
from typing import Any

import pytest
from PIL import Image, ImageDraw, ImageFile, ImageFilter
from pypdf import PdfReader
from test_extractor import extractor_server as extractor_server
from test_pdf_extraction import synthetic_pdf

from wiki_hub import document_pages
from wiki_hub.document_pages import NoCleanCopyError, straighten, valid_quad
from wiki_hub.extraction_bundle import CleanExtraction, PagesExtraction, extract_bundle, parse_request
from wiki_hub.extractor import ExtractionClient

QUAD = [[150, 210], [960, 260], [1010, 1560], [90, 1610]]  # tl tr br bl of the page in the photo


def angled_photo(size=(1080, 1920), quad=QUAD, *, fmt="JPEG", blur=0, exif_orientation=None) -> bytes:
    """A light page with dark lines, photographed at an angle on a dark background."""
    img = Image.new("RGB", size, (60, 45, 35))
    draw = ImageDraw.Draw(img)
    draw.polygon([tuple(p) for p in quad], fill=(245, 243, 236))
    for i in range(10):
        y = quad[0][1] + 80 + i * 90
        draw.line((quad[0][0] + 60, y, quad[1][0] - 60, y + 4), fill=(20, 20, 20), width=6)
    if blur:
        img = img.filter(ImageFilter.GaussianBlur(blur))
    out = io.BytesIO()
    options: dict[str, Any] = {"quality": 80} if fmt == "JPEG" else {}
    if exif_orientation:
        exif = Image.Exif()
        exif[274] = exif_orientation
        options["exif"] = exif
    img.save(out, fmt, **options)
    return out.getvalue()


def photo_pdf(pages: int, size: tuple[int, int]) -> bytes:
    """A photo-only PDF: one embedded JPEG per page, no text (as WhatsApp photo batches are)."""
    imgs = [Image.new("RGB", size, (200, 200 - 40 * n, 200)) for n in range(pages)]
    out = io.BytesIO()
    imgs[0].save(out, "PDF", save_all=True, append_images=imgs[1:])
    return out.getvalue()


def heic_photo(size=(1200, 900)) -> bytes:
    import pillow_heif

    img = Image.open(io.BytesIO(angled_photo(size, [[60, 40], [1140, 60], [1120, 860], [80, 840]])))
    out = io.BytesIO()
    pillow_heif.from_pillow(img).save(out, quality=60)
    return out.getvalue()


def run_kind(tmp_path, data: bytes, reading: dict | None = None, *, name="work"):
    """Run one request kind through the same bundle code the sandboxed child runs."""
    work = tmp_path / name
    work.mkdir()
    (work / "source").write_bytes(data)
    request = CleanExtraction(work, "source", reading) if reading is not None else PagesExtraction(work, "source")
    result = extract_bundle(request)
    meta = json.loads(result.texts[0])
    assert [entry["status"] for entry in result.accounting] == ["extracted"]
    return work, meta


def page_files(work) -> list[bytes]:
    return [p.read_bytes() for p in sorted((work / "pages").glob("*.jpg"), key=lambda p: int(p.stem))]


# --------------------------------------------------------------------------- pages


def test_angled_photo_is_one_upright_page_sent_at_most_2000px(tmp_path):
    big = angled_photo((4000, 3000), [[200, 200], [3800, 240], [3760, 2800], [240, 2760]])
    work, meta = run_kind(tmp_path, big)
    assert meta["eligible"] is True and meta["reason"] is None
    assert meta["pages"] == [{"width": 4000, "height": 3000, "scale": 0.5}]
    (jpeg,) = page_files(work)
    shown = Image.open(io.BytesIO(jpeg))
    assert shown.format == "JPEG" and shown.size == (2000, 1500)


def test_exif_rotated_photo_reports_the_upright_page(tmp_path):
    work, meta = run_kind(tmp_path, angled_photo((800, 600), [[40, 40], [760, 50], [750, 560], [50, 550]],
                                                 exif_orientation=6))
    assert meta["pages"] == [{"width": 600, "height": 800, "scale": 1.0}]
    assert Image.open(io.BytesIO(page_files(work)[0])).size == (600, 800)


@pytest.mark.parametrize("fmt", ["PNG", "WEBP"])
def test_png_and_webp_screenshots_are_photos(tmp_path, fmt):
    _work, meta = run_kind(tmp_path, angled_photo((640, 480), [[20, 20], [620, 20], [620, 460], [20, 460]], fmt=fmt))
    assert meta["eligible"] is True and meta["pages"][0]["width"] == 640


def test_heic_photo_is_read_through_the_heif_support(tmp_path):
    work, meta = run_kind(tmp_path, heic_photo())
    assert meta["eligible"] is True and meta["pages"] == [{"width": 1200, "height": 900, "scale": 1.0}]
    assert Image.open(io.BytesIO(page_files(work)[0])).format == "JPEG"


def test_two_page_photo_only_pdf_gives_two_pages(tmp_path):
    work, meta = run_kind(tmp_path, photo_pdf(2, (900, 1200)))
    assert meta["eligible"] is True
    assert meta["pages"] == [{"width": 900, "height": 1200, "scale": 1.0}] * 2
    assert len(page_files(work)) == 2


def test_a_pdf_with_any_text_is_not_a_photo(tmp_path):
    # Mutant: dropping the text check in document_pages._pdf_source makes this PDF eligible.
    # The same page without its text line is a photo-only page (one image XObject, a drawn frame).
    _work, meta = run_kind(tmp_path, synthetic_pdf([(612, 792)], text=False))
    assert meta["eligible"] is True
    work, meta = run_kind(tmp_path, synthetic_pdf([(612, 792)], text=True), name="t")
    assert meta == {"eligible": False, "reason": "not_photo", "pages": []}
    assert not (work / "pages").exists()


@pytest.mark.parametrize("data", [b"Plain synthetic note\n", b"%PDF-1.4\nbroken", b"GIF89a" + b"\x00" * 20])
def test_other_files_are_not_photos(tmp_path, data):
    _work, meta = run_kind(tmp_path, data)
    assert meta == {"eligible": False, "reason": "not_photo", "pages": []}


def test_more_than_eight_pages_is_too_many(tmp_path):
    _work, meta = run_kind(tmp_path, photo_pdf(9, (20, 20)))
    assert meta == {"eligible": False, "reason": "too_many_pages", "pages": []}


def test_a_corrupt_photo_is_undecodable(tmp_path):
    data = angled_photo((800, 600), [[40, 40], [760, 50], [750, 560], [50, 550]])
    _work, meta = run_kind(tmp_path, data[: len(data) // 3])
    assert meta == {"eligible": False, "reason": "undecodable", "pages": []}


def test_pages_over_the_pixel_budget_are_refused_before_decoding(tmp_path, monkeypatch):
    # Mutant: removing the MAX_SOURCE_PIXELS check in document_pages decodes and reads both pages.
    loads: list[tuple[int, int]] = []
    real = ImageFile.ImageFile.load

    def spy(self):
        loads.append(self.size)
        return real(self)

    monkeypatch.setattr(ImageFile.ImageFile, "load", spy)
    pdf = photo_pdf(2, (30, 30))  # 900 px per page, 1800 together
    _work, meta = run_kind(tmp_path, pdf, name="a")
    assert meta["eligible"] is True and loads  # the spy sees real decoding
    loads.clear()
    monkeypatch.setattr(document_pages, "MAX_SOURCE_PIXELS", 1000)  # each page fits, both together do not
    work, meta = run_kind(tmp_path, pdf, name="b")
    assert meta == {"eligible": False, "reason": "over_budget", "pages": []}
    assert loads == [] and not (work / "pages").exists()
    photo = angled_photo((40, 30), [[2, 2], [38, 2], [38, 28], [2, 28]])
    _work, meta = run_kind(tmp_path, photo, name="c")
    assert meta["reason"] == "over_budget" and loads == []
    with pytest.raises(NoCleanCopyError):
        run_kind(tmp_path, pdf, {"pages": [{"width": 30, "height": 30, "quad": None}] * 2}, name="d")
    assert loads == []


def test_a_huge_photo_header_is_over_budget_without_decoding(tmp_path):
    out = io.BytesIO()
    Image.new("1", (8000, 8000)).save(out, "PNG")  # 64 M pixels, a few KB on disk
    _work, meta = run_kind(tmp_path, out.getvalue())
    assert meta == {"eligible": False, "reason": "over_budget", "pages": []}


# --------------------------------------------------------------------------- corners and clean copies


@pytest.mark.parametrize(
    "quad",
    [
        [[0, 0], [100, 0], [100, 100]],  # three points
        [[0, 0], [1080, 0], [0, 1920], [1080, 1920]],  # crossed (bowtie)
        [[500, 500], [600, 500], [600, 600], [500, 600]],  # a fifth of the photo is the minimum
        [[0, 0], [5000, 0], [5000, 5000], [0, 5000]],  # far outside the photo
        [[0, 1920], [1080, 1920], [1080, 0], [0, 0]],  # anticlockwise
        [[0, 0], [True, 0], [1080, 1920], [0, 1920]],  # not numbers
    ],
)
def test_unusable_corners_are_rejected(quad):
    assert valid_quad(quad, 1080, 1920) is None


def test_corners_slightly_outside_are_clamped():
    assert valid_quad([[-10, -10], [1090, 0], [1080, 1930], [0, 1920]], 1080, 1920) == [
        [0, 0], [1080, 0], [1080, 1920], [0, 1920]]


def clean_box(pdf: bytes, page: int = 0) -> tuple[float, float]:
    box = PdfReader(io.BytesIO(pdf)).pages[page].mediabox
    return float(box.width), float(box.height)


def test_clean_copy_is_the_straightened_page(tmp_path):
    work, meta = run_kind(tmp_path, angled_photo(), {"pages": [{"width": 1080, "height": 1920, "quad": QUAD}]})
    assert meta == {"pages": 1}
    width, height = clean_box((work / "clean.pdf").read_bytes())
    assert 1.45 < height / width < 1.75  # the page (about 860 x 1360), not the 1080 x 1920 photo


def test_clean_copy_without_corners_is_the_whole_upright_photo(tmp_path):
    reading = {"pages": [{"width": 600, "height": 800, "quad": None}] * 1}
    work, _meta = run_kind(tmp_path, angled_photo((800, 600), [[40, 40], [760, 50], [750, 560], [50, 550]],
                                                  exif_orientation=6), reading)
    width, height = clean_box((work / "clean.pdf").read_bytes())
    assert round(height / width, 2) == round(800 / 600, 2)
    assert round(width) == round(600 * 72 / 150)  # 150 dpi


def test_clean_copy_of_a_two_page_pdf(tmp_path):
    page = {"width": 900, "height": 1200, "quad": None}
    work, meta = run_kind(tmp_path, photo_pdf(2, (900, 1200)), {"pages": [page, page]})
    assert meta == {"pages": 2} and len(PdfReader(io.BytesIO((work / "clean.pdf").read_bytes())).pages) == 2


@pytest.mark.parametrize("pages", [
    [{"width": 1080, "height": 1920, "quad": None}] * 2,  # another file's page count
    [{"width": 1920, "height": 1080, "quad": None}],  # another file's page size
])
def test_a_reading_of_another_file_has_no_clean_copy(tmp_path, pages):
    # Mutant: skipping the page-count/size comparison in document_pages.clean_pdf renders a copy.
    with pytest.raises(NoCleanCopyError):
        run_kind(tmp_path, angled_photo(), {"pages": pages})
    assert not (tmp_path / "work" / "clean.pdf").exists()


def test_a_text_pdf_has_no_clean_copy(tmp_path):
    with pytest.raises(NoCleanCopyError):
        run_kind(tmp_path, synthetic_pdf([(612, 792)]), {"pages": [{"width": 700, "height": 150, "quad": None}]})


def test_straightening_never_allocates_more_than_the_side_cap(monkeypatch):
    # Mutant: applying the cap after the transform (thumbnail only) allocates the full 60 x 102 page.
    requested: list[tuple[int, int]] = []
    real = Image.Image.transform

    def spy(self, size, *args, **kwargs):
        requested.append(tuple(size))
        return real(self, size, *args, **kwargs)

    monkeypatch.setattr(Image.Image, "transform", spy)
    monkeypatch.setattr(document_pages, "MAX_CLEAN_SIDE", 32)
    page = Image.new("RGB", (160, 20), (240, 240, 240))
    out = straighten(page, [[0, 0], [60, 0], [160, 20], [100, 20]])  # long, skewed: 60 x 102 uncapped
    assert requested and max(requested[0]) <= 32 and max(out.size) <= 32


def test_clean_pages_are_capped_at_the_clean_side(tmp_path, monkeypatch):
    monkeypatch.setattr(document_pages, "MAX_CLEAN_SIDE", 500)
    work, _meta = run_kind(tmp_path, angled_photo(), {"pages": [{"width": 1080, "height": 1920, "quad": None}]})
    assert max(clean_box((work / "clean.pdf").read_bytes())) <= 500 * 72 / 150 + 1


# --------------------------------------------------------------------------- request boundary


@pytest.mark.parametrize("header", [
    {"kind": "pages", "identifier": None, "parts": ["source", "other"]},
    {"kind": "pages", "identifier": "a" * 32, "parts": ["source"]},
    {"kind": "pages", "identifier": None, "parts": ["../source"]},
    {"kind": "pages", "identifier": None, "parts": ["source"], "allow_unsupported": True},
    {"kind": "pages", "identifier": None, "parts": ["source"], "reading": {"pages": []}},
    {"kind": "clean", "identifier": None, "parts": ["source"]},
    {"kind": "clean", "identifier": None, "parts": ["source"], "reading": {"pages": []}},
    {"kind": "clean", "identifier": None, "parts": ["source"], "reading": {"pages": [{"width": 1}]}},
    {"kind": "clean", "identifier": None, "parts": ["source"],
     "reading": {"pages": [{"width": True, "height": 2, "quad": None}]}},
    {"kind": "clean", "identifier": None, "parts": ["source"],
     "reading": {"pages": [{"width": 1, "height": 2, "quad": None}] * 9}},
    {"kind": "clean", "identifier": None, "parts": ["source"],
     "reading": {"pages": [{"width": 1, "height": 2, "quad": "x" * 100}]}},
])
def test_malformed_page_requests_are_refused(tmp_path, header):
    from wiki_hub.gitstore import ContentError

    with pytest.raises(ContentError):
        parse_request(tmp_path, header)


# --------------------------------------------------------------------------- through the sandbox


async def test_pages_and_clean_cross_the_extractor_boundary(tmp_path, extractor_server):
    url, scratch, _ = extractor_server()
    client = ExtractionClient(url)
    work = tmp_path / "work"
    work.mkdir()
    (work / "source").write_bytes(photo_pdf(2, (900, 1200)))
    result = await client.extract(PagesExtraction(work, "source"))
    meta = json.loads(result.texts[0])
    assert meta["eligible"] is True and len(meta["pages"]) == 2
    assert [p.name for p in sorted((work / "pages").iterdir())] == ["1.jpg", "2.jpg"]
    assert list(scratch.iterdir()) == []

    clean_work = tmp_path / "clean"
    clean_work.mkdir()
    (clean_work / "source").write_bytes(angled_photo())
    reading = {"pages": [{"width": 1080, "height": 1920, "quad": QUAD}]}
    result = await client.extract(CleanExtraction(clean_work, "source", reading))
    assert json.loads(result.texts[0]) == {"pages": 1}
    assert (clean_work / "clean.pdf").read_bytes().startswith(b"%PDF")

    with pytest.raises(NoCleanCopyError):
        await client.extract(CleanExtraction(clean_work, "source", {"pages": [reading["pages"][0]] * 2}))
    assert list(scratch.iterdir()) == []


def test_a_rotated_pdf_page_is_returned_upright(tmp_path):
    from pypdf import PdfWriter

    writer = PdfWriter(clone_from=io.BytesIO(photo_pdf(1, (900, 1200))))
    writer.pages[0].rotate(90)
    out = io.BytesIO()
    writer.write(out)
    work, meta = run_kind(tmp_path, out.getvalue())
    assert meta["pages"] == [{"width": 1200, "height": 900, "scale": 1.0}]
    assert Image.open(io.BytesIO(page_files(work)[0])).size == (1200, 900)


# --------------------------------------------------------------------------- hostile character maps


def character_map_bomb(entries: int) -> bytes:
    """A one-photo PDF whose font carries one hugely oversized, highly compressible character-map range."""
    picture = io.BytesIO()
    Image.new("RGB", (40, 40), "white").save(picture, "JPEG")
    content = b"q 40 0 0 40 0 0 cm /I Do Q BT /F 9 Tf <01> Tj ET"
    cmap = zlib.compress(b"begincmap\n1 begincodespacerange\n<00> <ff>\nendcodespacerange\n1 beginbfrange\n<00> <01> ["
                         + b"<41> " * entries + b"]\nendbfrange\nendcmap\n", 9)

    def stream(head: bytes, body: bytes) -> bytes:
        return b"<<%s/Length %d>>stream\n%s\nendstream" % (head, len(body), body)

    objects = [
        b"<</Type/Catalog/Pages 2 0 R>>",
        b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
        b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 40 40]/Contents 4 0 R"
        b"/Resources<</XObject<</I 5 0 R>>/Font<</F 6 0 R>>>>>>",
        stream(b"", content),
        stream(b"/Type/XObject/Subtype/Image/Width 40/Height 40/ColorSpace/DeviceRGB/BitsPerComponent 8"
               b"/Filter/DCTDecode", picture.getvalue()),
        b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica/ToUnicode 7 0 R>>",
        stream(b"/Filter/FlateDecode", cmap),
    ]
    out, offsets = b"%PDF-1.4\n", []
    for number, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n%s\nendobj\n" % (number, body)
    table = b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    return out + (b"xref\n0 8\n0000000000 65535 f \n%strailer<</Size 8/Root 1 0 R>>\nstartxref\n%d\n%%%%EOF"
                  % (table, len(out)))


@pytest.mark.skipif(sys.platform != "linux", reason="peak memory is read as Linux reports it")
def test_oversized_character_map_stays_within_the_extractors_memory(tmp_path):
    """GHSA-vxwm-8m4v-3m2w: a 100 KB PDF took over 1 GB; the extractor is commonly given less."""
    bomb = character_map_bomb(8_000_000)
    assert len(bomb) < 100_000
    source = tmp_path / "bomb.pdf"
    source.write_bytes(bomb)
    child = ("import pathlib, resource, sys\n"
             "from wiki_hub.document_pages import NotEligible, photo_source\n"
             "try:\n    photo_source(pathlib.Path(sys.argv[1]).read_bytes())\n"
             "except NotEligible as exc:\n    print(exc.reason)\n"
             "print(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024)\n")
    done = subprocess.run([sys.executable, "-c", child, str(source)], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    reason, peak_mib = done.stdout.split()
    assert reason == "not_photo"
    assert int(peak_mib) < 500
