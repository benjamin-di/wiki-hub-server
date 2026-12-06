"""Synthetic review reproductions for backfill inventory."""

import base64
import shutil

import pytest
from test_reference_backfill import accept, finish

from wiki_hub.gitstore import ContentError
from wiki_hub.references import backfill_reference


async def test_quoted_source_line_is_not_extraction_coverage(service):
    await service.create("owner", "starter", "Starter")
    source = "raw/missing.txt"
    accept(service, {
        source: b"The synthetic telescope serial number is OBS-4242.",
    })
    index = await service.ingest("owner", "starter", "index.txt", base64.b64encode(
        b"Documents awaiting extraction:\nSource: raw/missing.txt\n").decode())
    await finish(service)
    assert (await service.job("owner", index["id"]))["status"] == "completed"
    job = await service.maintain("owner", "starter", "Backfill.", "quoted-source", True)
    await finish(service)
    result = await service.job("owner", job["id"])
    print("Backfill summary:", result["backfill"])
    files = service.git.list_files(service.git.repo("starter"))
    print("Backfilled reference exists:", backfill_reference(source) in files)
    try:
        await service.read_page("owner", "starter", source)
    except ContentError as error:
        print("Raw read guidance:", error)
    found = await service.search("owner", "starter", "OBS-4242")
    print("Search result count:", len(found["results"]))
    assert result["backfill"] == {"total": 1, "completed": 1}



async def test_existing_attachment_extraction_is_reported_as_covered(service):
    from email.message import EmailMessage

    if not shutil.which("tesseract"):
        pytest.skip("Local Tesseract is unavailable")

    from test_images import image_bytes

    await service.create("owner", "starter", "Starter")
    message = EmailMessage()
    message.set_content("The synthetic instrument label is attached.")
    message.add_attachment(image_bytes(text="SYNTHETIC RECEIPT 12345"), maintype="image", subtype="png",
                           filename="label.png")
    original_job = await service.ingest("owner", "starter", "message.eml",
                                        base64.b64encode(message.as_bytes()).decode())
    await finish(service)
    original_job = await service.job("owner", original_job["id"])
    assert original_job["status"] == "completed", original_job
    reference = f"reference/{original_job['id']}.txt"
    extracted = (await service.read_page("owner", "starter", reference))["content"]
    attachment = f"{original_job['filed_path']}/images/1.png"
    print("Existing reference includes attachment path:", attachment in extracted)
    print("Existing reference includes attachment OCR:", "SYNTHETIC RECEIPT 12345" in extracted)
    try:
        await service.read_page("owner", "starter", attachment)
    except ContentError as error:
        print("Raw read guidance:", error)
    job = await service.maintain("owner", "starter", "Backfill.", "already-extracted-image", True)
    await finish(service)
    result = await service.job("owner", job["id"])
    print("Backfill summary:", result["backfill"])
    assert result["backfill"] == {"total": 0}
