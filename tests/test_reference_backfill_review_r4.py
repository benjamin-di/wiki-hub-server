"""Synthetic adversarial review probes; local only."""

import pytest
from test_reference_backfill import accept, finish

from wiki_hub.extraction import ExtractionError
from wiki_hub.extraction_bundle import extract_bundle
from wiki_hub.gitstore import ContentError
from wiki_hub.references import backfill_reference


async def test_renamed_single_part_backfill_hides_missing_sibling(service):
    await service.create("owner", "starter", "Starter")
    identifier = "a" * 32
    first = f"raw/{identifier}-first.txt"
    second = f"raw/{identifier}-second.txt"
    accept(service, {
        first: b"Synthetic first part: invoice overview.",
        second: b"Synthetic second part: telescope serial OBS-4242.",
    })

    def fail_second(request):
        if b"second part" in (request.work / request.filename).read_bytes():
            raise ExtractionError("Synthetic temporary extraction outage.")
        return extract_bundle(request)

    service.extractor = fail_second
    started = await service.maintain("owner", "starter", "Backfill.", "before-archive", True)
    await finish(service)
    print("INITIAL_BACKFILL:", (await service.job("owner", started["id"]))["backfill"])
    git = service.git
    repo = git.sync(service.state.wiki("starter"))
    renamed = "reference/invoice-overview.txt"
    git.run(repo, "mv", backfill_reference(first), renamed)
    git.run(repo, "commit", "-m", "Give extracted invoice overview a descriptive name")
    git.run(repo, "push", "origin", "HEAD:main")
    print("RENAMED_REFERENCE_HAS_SECOND_PART:", "OBS-4242" in git.read(repo, renamed).decode())
    with pytest.raises(ContentError) as hint:
        await service.read_page("owner", "starter", second)
    print("SECOND_PART_HINT:", str(hint.value))
    calls = []

    def repaired(request):
        calls.append(request.filename)
        return extract_bundle(request)

    service.extractor = repaired
    retry = await service.maintain("owner", "starter", "Backfill.", "after-archive", True)
    await finish(service)
    summary = (await service.job("owner", retry["id"]))["backfill"]
    print("RETRY_BACKFILL:", summary)
    print("RETRY_EXTRACTIONS:", len(calls))
    print("SECOND_PART_SEARCH_HITS:", len((await service.search("owner", "starter", "OBS-4242"))["results"]))
    assert summary == {"total": 1, "completed": 1}
