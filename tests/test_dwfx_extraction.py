"""Synthetic DWFx / XPS bounded extraction tests (stdlib-only fixtures)."""

import asyncio
import struct
import zipfile
from email.message import EmailMessage

import pytest

from wiki_hub import dwfx, extraction
from wiki_hub.dwfx import DwfxError, dwfx_text
from wiki_hub.extraction import ExtractionError, UnsupportedFormatError
from wiki_hub.references import backfill_reference


def build_dwfx(tmp_path, name="drawing.dwfx", *, sheets=None, core_xml=None, dsd=None,
               pages=None, signed=False, extra=None, compression=zipfile.ZIP_DEFLATED):
    path = tmp_path / name
    members = {
        "FixedDocumentSequence.fdseq": (
            '<FixedDocumentSequence xmlns="http://schemas.microsoft.com/xps/2005/06">'
            '<DocumentReference Source="/dwf/documents/doc1/FixedDocument.fdoc"/>'
            '</FixedDocumentSequence>'
        ),
        "DWFDocumentSequence.dwfseq": (
            '<DocumentSequence xmlns="http://schemas.autodesk.com/dwf/2006/10"/>'
        ),
    }
    if core_xml is not None:
        members["docProps/core.xml"] = core_xml
    if dsd is not None:
        members["dwf/documents/doc1/publish.dsd"] = dsd
    for idx, sheet in enumerate(sheets or (), 1):
        members[f"dwf/documents/doc1/sections/sec{idx}/descriptor.xml"] = sheet
    for idx, page in enumerate(pages or (), 1):
        members[f"dwf/documents/doc1/sections/sec{idx}/FixedPage.fpage"] = page
    if signed:
        members["package/services/digital-signature/xml-signature/sig1.psdsxs"] = "<Signature/>"
    if extra:
        members.update(extra)
    with zipfile.ZipFile(path, "w", compression=compression) as zf:
        for member_name, body in members.items():
            zf.writestr(member_name, body)
    return path


def test_dwfx_metadata_plot_order_glyphs_and_signature_notice(tmp_path):
    sheet_b = (
        '<ePlot:Section xmlns:ePlot="http://schemas.autodesk.com/dwf/ePlot/2006" '
        'name="sec-b" title="Second Floor" plotOrder="2">'
        '<ePlot:Paper width="841" height="594" units="millimeters"/>'
        '<ePlot:Properties>'
        '<ePlot:Property name="Title" value="Level 2 Plan"/>'
        '<ePlot:Property name="Layout Name" value="A-102"/>'
        '<ePlot:Property name="File Name" value="building.dwg"/>'
        '<ePlot:Property name="Author" value="Synthetic Architect"/>'
        '<ePlot:Property name="Creator" value="Synthetic CAD 2026"/>'
        '<ePlot:Property name="Creation Time" value="2026-10-01T08:00:00Z"/>'
        '<ePlot:Property name="Modification Time" value="2026-10-02T09:30:00Z"/>'
        '</ePlot:Properties>'
        '</ePlot:Section>'
    )
    sheet_a = (
        '<ePlot:Section xmlns:ePlot="http://schemas.autodesk.com/dwf/ePlot/2006" '
        'name="sec-a" title="Ground Floor" plotOrder="1">'
        '<ePlot:Paper width="841" height="594" units="millimeters"/>'
        '<ePlot:Properties>'
        '<ePlot:Property name="Title" value="Level 1 Plan"/>'
        '<ePlot:Property name="Layout Name" value="A-101"/>'
        '</ePlot:Properties>'
        '</ePlot:Section>'
    )
    core_xml = (
        '<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/">'
        '<dc:title>Synthetic Building Set</dc:title>'
        '<dc:creator>Studio Example</dc:creator>'
        '</cp:coreProperties>'
    )
    dsd = "[DWF6Version]\nVer=1\n[DWF6Sheet:A-101]\nDWG=building.dwg\nLayout=A-101\n"
    fpage = (
        '<FixedPage xmlns="http://schemas.microsoft.com/xps/2005/06" Width="800" Height="600">'
        '<Path Data="M 0,0 L 100,100"/>'
        '<Glyphs UnicodeString="ROOM 101 CONFERENCE"/>'
        '<Glyphs UnicodeString="{}{REF-42}"/>'
        '</FixedPage>'
    )
    source = build_dwfx(tmp_path, sheets=[sheet_b, sheet_a], core_xml=core_xml, dsd=dsd,
                        pages=[fpage], signed=True)
    original = source.read_bytes()
    text = extraction.extract_text(source)
    assert "DWFx/XPS package metadata and native XPS text" in text
    assert "not rasterized or OCR'd" in text
    assert "Synthetic Building Set" in text and "Studio Example" in text
    assert "building.dwg" in text
    assert "ROOM 101 CONFERENCE" in text and "{REF-42}" in text
    assert "Digital signatures were not verified." in text
    # Sheet plotOrder=1 must appear before plotOrder=2 despite reverse order in ZIP.
    assert text.index("Level 1 Plan") < text.index("Level 2 Plan")
    assert "841" in text and "594" in text and "millimeters" in text
    assert "2026-10-01T08:00:00Z" in text
    assert source.read_bytes() == original


def test_dwfx_corrupt_encrypted_zip_bomb_and_xml_bomb_fail_loud(tmp_path, monkeypatch):
    # Corrupt non-ZIP .dwfx raises ExtractionError, never UnsupportedFormatError.
    corrupt = tmp_path / "corrupt.dwfx"
    corrupt.write_bytes(b"not a zip archive at all")
    with pytest.raises(ExtractionError) as exc_info:
        extraction.extract_text(corrupt)
    assert not isinstance(exc_info.value, UnsupportedFormatError)

    # Encrypted ZIP flag rejected.
    enc = build_dwfx(tmp_path, "encrypted.dwfx")
    raw = bytearray(enc.read_bytes())
    for sig, offset in [(b"PK\x03\x04", 6), (b"PK\x01\x02", 8)]:
        start = 0
        while (start := raw.find(sig, start)) >= 0:
            flags = struct.unpack_from("<H", raw, start + offset)[0]
            struct.pack_into("<H", raw, start + offset, flags | 1)
            start += 4
    enc.write_bytes(raw)
    with pytest.raises(DwfxError, match="encrypted"):
        dwfx_text(enc)

    # XML DOCTYPE / ENTITY bomb rejected.
    doctype = build_dwfx(
        tmp_path, "doctype.dwfx",
        pages=['<!DOCTYPE FixedPage [<!ENTITY x "canary">]><FixedPage>&x;</FixedPage>'],
    )
    with pytest.raises(DwfxError) as err:
        dwfx_text(doctype)
    assert "canary" not in str(err.value)

    # Non-UTF-8 XML rejected.
    utf16 = build_dwfx(tmp_path, "utf16.dwfx", pages=['<FixedPage/>'.encode("utf-16")])
    with pytest.raises(DwfxError):
        dwfx_text(utf16)

    # Resource limits enforced.
    normal = build_dwfx(tmp_path, "limits.dwfx", pages=['<FixedPage><Glyphs UnicodeString="OK"/></FixedPage>'])
    for limit, val in [("MAX_INPUT", 1), ("MAX_EXPANDED", 1), ("MAX_MEMBER", 1),
                       ("MAX_MEMBERS", 1), ("MAX_XML_NODES", 1), ("MAX_SECONDS", 0)]:
        with monkeypatch.context() as mp:
            mp.setattr(dwfx, limit, val)
            with pytest.raises(DwfxError):
                dwfx_text(normal)


def test_dwfx_as_email_attachment(tmp_path):
    fpage = (
        '<FixedPage xmlns="http://schemas.microsoft.com/xps/2005/06">'
        '<Glyphs UnicodeString="ATTACHMENT SHEET A-201"/>'
        '</FixedPage>'
    )
    dwfx_path = build_dwfx(tmp_path, "attach.dwfx", pages=[fpage])
    msg = EmailMessage()
    msg["From"] = "sender@example.com"
    msg["Subject"] = "Updated CAD set"
    msg.set_content("See attached DWFx.")
    msg.add_attachment(dwfx_path.read_bytes(), maintype="model", subtype="vnd.dwfx+xps", filename="set.dwfx")
    eml = tmp_path / "cad.eml"
    eml.write_bytes(msg.as_bytes())
    text = extraction.extract_text(eml)
    assert "ATTACHMENT SHEET A-201" in text
    assert "Unsupported attachment" not in text


async def test_dwfx_reference_backfill(service, tmp_path):
    await service.create("owner", "starter", "Starter")
    fpage = (
        '<FixedPage xmlns="http://schemas.microsoft.com/xps/2005/06">'
        '<Glyphs UnicodeString="BACKFILL DWG TOKEN 7788"/>'
        '</FixedPage>'
    )
    dwfx_path = build_dwfx(tmp_path, "plan.dwfx", pages=[fpage])
    row = service.state.wiki("starter")
    repo = service.git.sync(row)
    target = repo / "raw/plan.dwfx"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(dwfx_path.read_bytes())
    service.git.run(repo, "add", "--", "raw/plan.dwfx")
    service.git.run(repo, "commit", "-m", "Add synthetic dwfx")
    service.git.lfs(repo, row, "push", "origin", "HEAD")
    service.git.run(repo, "push", "origin", "HEAD:main")

    bf = await service.maintain("owner", "starter", "Backfill.", "bf-dwfx", backfill_references=True)
    await asyncio.gather(*service.tasks)
    result = await service.job("owner", bf["id"])
    assert result["status"] == "completed" and result["error"] is None
    assert result["backfill"] == {"total": 1, "completed": 1}
    ref = backfill_reference("raw/plan.dwfx")
    text = service.git.read(service.git.repo("starter"), ref).decode("utf-8")
    assert "BACKFILL DWG TOKEN 7788" in text
