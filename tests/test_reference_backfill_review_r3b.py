from test_reference_backfill import accept, finish, forbidden_model

from wiki_hub.gitstore import ContentError


async def test_crlf_legacy_reference_not_recognised(service):
    await service.create("owner", "starter", "Starter")
    accept(service, {
        "raw/legacy.txt": b"The synthetic pump room key is K-77.",
        "reference/legacy.txt": b"Source: raw/legacy.txt\r\n\r\nThe synthetic pump room key is K-77.\r\n",
    })
    service.runner = forbidden_model
    try:
        await service.read_page("owner", "starter", "raw/legacy.txt")
    except ContentError as exc:
        print("READ", exc)
    job = await service.maintain("owner", "starter", "Backfill.", "crlf", True)
    await finish(service)
    print("BACKFILL", (await service.job("owner", job["id"]))["backfill"])
    found = await service.search("owner", "starter", "K-77")
    print("HITS", sorted(hit["path"] for hit in found["results"]))
