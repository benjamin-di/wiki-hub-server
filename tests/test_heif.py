"""Synthetic HEIF originals use bounded OCR and JPEG (or PNG with alpha) visual evidence."""

import asyncio
import base64
import io
import json
import shutil
from email.message import EmailMessage

import pillow_heif
import pytest
from fastmcp import Client
from PIL import Image, ImageDraw, ImageFont
from pillow_heif.as_plugin import HeifImageFile
from test_upload_links import client_for

from wiki_hub import extraction
from wiki_hub.gitstore import ContentError
from wiki_hub.mcp import create_mcp
from wiki_hub.visuals import VisualSources, image_inputs


def heif_bytes(size=(640, 160), text="SYNTHETIC RECEIPT 12345", **kwargs):
    image = Image.new("RGB", size, "white")
    if text:
        ImageDraw.Draw(image).text((20, 45), text, fill="black", font=ImageFont.load_default(size=36))
    output = io.BytesIO()
    pillow_heif.from_pillow(image).save(output, quality=95, **kwargs)
    return output.getvalue()


@pytest.mark.parametrize("suffix", [".heic", ".heif"])
def test_heif_original_is_ocrd_and_delivered_as_jpeg(tmp_path, suffix):
    if not shutil.which("tesseract"):
        pytest.skip("Local Tesseract is unavailable")
    source = tmp_path / ("receipt" + suffix)
    original = heif_bytes()
    source.write_bytes(original)
    collector = VisualSources(tmp_path, "a" * 32)
    text = extraction.extract_text(source, visuals=collector)
    assert "SYNTHETIC RECEIPT 12345" in text and "OCR-derived" in text
    item, delivered = image_inputs(tmp_path, "a" * 32, collector.items)[0]
    assert item["mime_type"] == "image/jpeg"
    with Image.open(io.BytesIO(delivered)) as visual:
        assert visual.format == "JPEG" and visual.size == (640, 160)
    assert (tmp_path / item["source"]).read_bytes() == source.read_bytes() == original


@pytest.mark.parametrize("name,mime", [
    ("PHOTO.HEIC", "application/octet-stream"), ("photo.heif", None),
    ("photo", "image/heic"), ("photo", "image/heif"),
])
def test_heif_extensions_and_mime_types_select_image_adapter(name, mime):
    assert extraction.source_format(b"", name, mime).kind == "image"


def test_heif_magic_overrides_mislabelled_text(tmp_path, monkeypatch):
    original = heif_bytes()
    source = tmp_path / "photo.txt"
    source.write_bytes(original)
    monkeypatch.setattr(extraction, "command", lambda *a, **kw: b"Recognized receipt")
    assert "Recognized receipt" in extraction.extract_text(source, mime_type="text/plain")
    assert source.read_bytes() == original


@pytest.mark.parametrize("truncated", [False, True])
def test_invalid_heif_fails_before_ocr(tmp_path, monkeypatch, truncated):
    source = tmp_path / "bad.heic"
    source.write_bytes(heif_bytes()[:100] if truncated else b"Not a photo")
    monkeypatch.setattr(extraction, "command", lambda *a, **kw: pytest.fail("Invalid HEIF reached OCR"))
    with pytest.raises(ContentError, match="decoding failed"):
        extraction.extract_text(source)


@pytest.mark.parametrize("limit", ["pixels", "bomb-warning", "bomb-error"])
def test_oversized_heif_refuses_before_full_decode(tmp_path, monkeypatch, limit):
    source = tmp_path / "large.heic"
    source.write_bytes(heif_bytes(size=(20, 20), text=""))
    if limit == "pixels":
        monkeypatch.setattr(extraction, "MAX_HEIF_PIXELS", 100)
        expected = "20×20.*100 decoded pixels"
    else:
        monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 300 if limit == "bomb-warning" else 100)
        expected = "safe decoded pixel limit"
    def unexpected(*args, **kwargs):
        pytest.fail("Oversized HEIF reached full decode or OCR")
    monkeypatch.setattr(HeifImageFile, "load", unexpected)
    monkeypatch.setattr(extraction, "command", unexpected)
    with pytest.raises(ContentError, match=expected):
        extraction.extract_text(source)


def test_heif_uses_oriented_primary_image_only(tmp_path, monkeypatch):
    source = tmp_path / "primary.heic"
    primary = Image.new("RGB", (80, 40), "white")
    ImageDraw.Draw(primary).rectangle((0, 0, 19, 9), fill="black")
    exif = Image.Exif()
    exif[274] = 6
    original = heif_bytes(size=(16, 16), text="", append_images=[pillow_heif.from_pillow(primary)[0]],
                          primary_index=1, exif=exif.tobytes(), chroma=444)
    source.write_bytes(original)
    collector = VisualSources(tmp_path, "a" * 32)
    seen = []
    def verify_pixels(image):
        assert image.size == (40, 80)
        assert image.convert("RGB").getpixel((35, 5))[0] < 20
        assert image.convert("RGB").getpixel((5, 35))[0] > 235
    def ocr(args, **kwargs):
        with Image.open(args[1]) as derivative:
            verify_pixels(derivative)
        seen.append(args[1])
        return b""
    monkeypatch.setattr(extraction, "command", ocr)
    assert "valid image; OCR found no readable text" in extraction.extract_text(source, visuals=collector)
    assert len(seen) == 1
    _, delivered = image_inputs(tmp_path, "a" * 32, collector.items)[0]
    with Image.open(io.BytesIO(delivered)) as visual:
        verify_pixels(visual)
    assert source.read_bytes() == original


@pytest.mark.parametrize("mime", ["heic", "heif"])
def test_unnamed_heif_email_attachment_reaches_ocr_and_visuals(tmp_path, monkeypatch, mime):
    original = heif_bytes()
    message = EmailMessage()
    message.set_content("Synthetic photo attached.")
    message.add_attachment(original, maintype="image", subtype=mime)
    source = tmp_path / "message.eml"
    source.write_bytes(message.as_bytes())
    monkeypatch.setattr(extraction, "command", lambda *a, **kw: b"Recognized receipt")
    collector = VisualSources(tmp_path, "a" * 32)
    assert "Recognized receipt" in extraction.extract_text(source, visuals=collector)
    item, delivered = image_inputs(tmp_path, "a" * 32, collector.items)[0]
    assert item["mime_type"] == "image/jpeg" and delivered.startswith(b"\xff\xd8\xff")
    assert (tmp_path / item["source"]).read_bytes() == original


@pytest.mark.parametrize("route", ["mcp", "upload", "web"])
async def test_heif_ingest_preserves_original_reference_and_visual(service, monkeypatch, route):
    await service.create("owner", "starter", "Starter")
    original = heif_bytes()
    encoded = base64.b64encode(original).decode()
    monkeypatch.setattr(extraction, "command", lambda *a, **kw: b"SYNTHETIC RECEIPT 12345")
    observed = []
    async def runner(work, job, raw, reference):
        images = json.loads((work / f"reference/{job['id']}-visuals.json").read_text())
        assert "SYNTHETIC RECEIPT 12345" in (work / reference).read_text()
        item, data = image_inputs(work, job["id"], images)[0]
        assert item["mime_type"] == "image/jpeg" and data.startswith(b"\xff\xd8\xff")
        assert (work / item["source"]).read_bytes() == original
        observed.append(raw)
        (work / "wiki/receipt.md").write_text(f"# Receipt\n\nSynthetic receipt. Source: `{raw}`\n")
    service.runner = runner
    if route == "mcp":
        async with Client(create_mcp(service, subject_provider=lambda: "owner")) as mcp:
            job = (await mcp.call_tool("wiki_ingest", {
                "wiki": "starter", "filename": "receipt.heic", "content_base64": encoded,
            })).data
    else:
        async with client_for(service) as client:
            if route == "upload":
                issued = await service.upload_link("owner", "starter", "receipt.heic")
                response = await client.put(issued["put_url"], content=original,
                                            headers={"Content-Type": "image/heic"})
            else:
                response = await client.post("/api/wikis/starter/ingest", json={
                    "filename": "receipt.heif", "content_base64": encoded,
                }, headers={"Authorization": "Bearer owner-token"})
            assert response.status_code == 202, response.text
            job = response.json()
    await asyncio.gather(*tuple(service.tasks))
    result = await service.job("owner", job["id"])
    assert result["status"] == "completed", result
    assert len(observed) == 1
    assert observed[0] != result["filed_path"]
    stored = service.git.original(service.state.wiki("starter"), result["filed_path"])
    assert stored.read_bytes() == original


def test_generic_heif_brands_without_hevc_keep_their_previous_format(tmp_path):
    # AVIF (and other non-HEVC HEIF codecs) may use the generic mif1 major brand.
    output = io.BytesIO()
    Image.new("RGB", (64, 64), "white").save(output, format="AVIF")
    data = bytearray(output.getvalue())
    data[8:12] = b"mif1"
    assert b"heic" not in data[:32]
    assert getattr(extraction.source_format(bytes(data), "photo.avif"), "kind", None) != "image"
    message = EmailMessage()
    message["Subject"] = "Synthetic photo"
    message.set_content("Synthetic body text 12345")
    message.add_attachment(bytes(data), maintype="image", subtype="avif", filename="photo.avif")
    source = tmp_path / "message.eml"
    source.write_bytes(message.as_bytes())
    text = extraction.extract_text(source)
    assert "Synthetic body text 12345" in text and "Unsupported attachment" in text


def test_libheif_decode_errors_report_image_decoding_failure(tmp_path, monkeypatch):
    data = bytearray(heif_bytes(size=(3000, 3000), text=""))
    box = data.find(b"ispe")
    data[box + 8:box + 16] = (100).to_bytes(4, "big") * 2  # declared size disagrees with the coded image
    source = tmp_path / "photo.heic"
    source.write_bytes(bytes(data))
    monkeypatch.setattr(extraction, "command", lambda *a, **k: pytest.fail("Malformed image reached OCR"))
    with pytest.raises(ContentError, match="Image decoding failed"):
        extraction.extract_text(source)


def test_heif_above_the_ocr_pixel_limit_is_downscaled_not_refused(tmp_path, monkeypatch):
    # Stands in for 24/48 MP iPhone photos: decode within MAX_HEIF_PIXELS, deliver at most MAX_PIXELS.
    monkeypatch.setattr(extraction, "MAX_PIXELS", 100_000)
    source = tmp_path / "photo.heic"
    source.write_bytes(heif_bytes(size=(640, 320)))
    seen = []

    def ocr(args, **kwargs):
        with Image.open(args[1]) as rendered:
            seen.append(rendered.size)
        return b"SYNTHETIC RECEIPT 12345"

    monkeypatch.setattr(extraction, "command", ocr)
    collector = VisualSources(tmp_path, "a" * 32)
    assert "SYNTHETIC RECEIPT 12345" in extraction.extract_text(source, visuals=collector)
    assert seen == [(447, 223)]  # Largest size within MAX_PIXELS, not an integer reduction.
    item, delivered = image_inputs(tmp_path, "a" * 32, collector.items)[0]
    with Image.open(io.BytesIO(delivered)) as visual:
        assert visual.size == (447, 223)
    monkeypatch.setattr(extraction, "MAX_HEIF_PIXELS", 100_000)
    with pytest.raises(ContentError, match="640×320 exceed 100000 decoded pixels"):
        extraction.extract_text(source)


@pytest.mark.parametrize("filename,subtype", [("photo.heif", "heif"), ("photo.avif", "heif"), ("photo.heic", "heic")])
def test_avif_declared_as_heif_keeps_its_previous_unsupported_handling(tmp_path, filename, subtype):
    output = io.BytesIO()
    Image.new("RGB", (64, 64), "white").save(output, format="AVIF")
    message = EmailMessage()
    message["Subject"] = "Synthetic photo"
    message.set_content("Synthetic body text 12345")
    message.add_attachment(output.getvalue(), maintype="image", subtype=subtype, filename=filename)
    source = tmp_path / "message.eml"
    source.write_bytes(message.as_bytes())
    text = extraction.extract_text(source)
    assert "Synthetic body text 12345" in text and "Unsupported attachment" in text


def test_heif_with_alpha_is_delivered_as_png(tmp_path, monkeypatch):
    image = Image.new("RGBA", (64, 32), (255, 255, 255, 0))
    output = io.BytesIO()
    pillow_heif.from_pillow(image).save(output, quality=95)
    source = tmp_path / "overlay.heic"
    source.write_bytes(output.getvalue())
    monkeypatch.setattr(extraction, "command", lambda *a, **kw: b"")
    collector = VisualSources(tmp_path, "a" * 32)
    extraction.extract_text(source, visuals=collector)
    item, delivered = image_inputs(tmp_path, "a" * 32, collector.items)[0]
    assert item["mime_type"] == "image/png" and delivered.startswith(b"\x89PNG")


def test_heif_photo_visual_keeps_its_colour_profile(tmp_path, monkeypatch):
    from PIL import ImageCms

    profile = ImageCms.ImageCmsProfile(ImageCms.createProfile("LAB")).tobytes()
    image = Image.new("RGB", (64, 32), (67, 182, 88))
    image.info["icc_profile"] = profile
    output = io.BytesIO()
    pillow_heif.from_pillow(image).save(output, quality=95)
    source = tmp_path / "photo.heic"
    source.write_bytes(output.getvalue())
    with Image.open(source) as decoded:
        assert decoded.info.get("icc_profile") == profile
    monkeypatch.setattr(extraction, "command", lambda *a, **kw: b"")
    collector = VisualSources(tmp_path, "a" * 32)
    extraction.extract_text(source, visuals=collector)
    item, delivered = image_inputs(tmp_path, "a" * 32, collector.items)[0]
    with Image.open(io.BytesIO(delivered)) as visual:
        assert visual.format == "JPEG" and visual.info.get("icc_profile") == profile


@pytest.mark.parametrize("primaries,transfer,expected", [
    (12, 13, "DISPLAY_P3_ICC"), (12, 1, "DISPLAY_P3_BT709_ICC"), (12, 6, "DISPLAY_P3_BT709_ICC"),
    (1, 13, None), (12, 8, None)])
def test_nclx_only_display_p3_heif_visual_is_tagged(tmp_path, monkeypatch, primaries, transfer, expected):
    # Each embedded profile carries the transfer curve the NCLX box declares; others stay untagged.
    source = tmp_path / "photo.heic"
    pillow_heif.from_pillow(Image.new("RGB", (64, 32), (100, 180, 100))).save(
        source, quality=95, color_primaries=primaries, transfer_characteristics=transfer,
        matrix_coefficients=6, full_range_flag=1, save_nclx_profile=True)
    with Image.open(source) as decoded:
        assert not decoded.info.get("icc_profile")
        assert decoded.info["nclx_profile"]["color_primaries"] == primaries
    monkeypatch.setattr(extraction, "command", lambda *a, **kw: b"")
    collector = VisualSources(tmp_path, "a" * 32)
    extraction.extract_text(source, visuals=collector)
    item, delivered = image_inputs(tmp_path, "a" * 32, collector.items)[0]
    with Image.open(io.BytesIO(delivered)) as visual:
        assert visual.info.get("icc_profile") == (getattr(extraction, expected) if expected else None)


def test_heif_photo_ocr_keeps_resolution_while_the_visual_is_bounded(tmp_path, monkeypatch):
    monkeypatch.setattr(extraction, "PDF_VISUAL_EDGE", 200)
    source = tmp_path / "photo.heic"
    source.write_bytes(heif_bytes(size=(640, 320)))
    seen = []

    def ocr(args, **kwargs):
        with Image.open(args[1]) as rendered:
            seen.append(rendered.size)
        return b"SYNTHETIC RECEIPT 12345"

    monkeypatch.setattr(extraction, "command", ocr)
    collector = VisualSources(tmp_path, "a" * 32)
    extraction.extract_text(source, visuals=collector)
    assert seen == [(640, 320)]
    item, delivered = image_inputs(tmp_path, "a" * 32, collector.items)[0]
    with Image.open(io.BytesIO(delivered)) as visual:
        assert visual.format == "JPEG" and visual.size == (200, 100)


def test_multi_image_heif_reads_the_primary_and_accounts_for_the_rest(tmp_path, monkeypatch):
    source = tmp_path / "burst.heic"
    burst = pillow_heif.from_pillow(Image.new("RGB", (64, 32), "white"))
    burst.add_from_pillow(Image.new("RGB", (64, 32), "black"))
    burst.save(source, quality=95)
    with Image.open(source) as decoded:
        assert decoded.n_frames == 2
    monkeypatch.setattr(extraction, "command", lambda *a, **kw: b"SYNTHETIC PRIMARY")
    text = extraction.extract_text(source)
    manifest = [json.loads(line) for line in text.split("Extraction manifest (JSON Lines):\n")[1].splitlines()]
    assert any(part["kind"] == "image-frames" and part["status"] == "unsupported"
               and "additional HEIF images were not read" in part["reason"] for part in manifest)
