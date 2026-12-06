"""Fail-first regression tests for bounded citation-validation retry during ingest."""
from __future__ import annotations

import asyncio
import base64


def _b64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


async def _complete(service, job):
    await asyncio.gather(*service.tasks)
    return await service.job("owner", job["id"])


async def test_directory_citation_alone_triggers_correction_retry_and_succeeds(service):
    await service.create("owner", "starter", "Starter")
    attempts: list[str | None] = []

    async def runner(work, job, raw_path, reference_path):
        attempts.append(job.get("citation_feedback"))
        if len(attempts) == 1:
            # Citing only a folder path in backticks supplies no evidence.
            (work / "wiki/insurance.md").write_text(
                "# Works Insurance\n\n"
                "Quote updated; see `raw/emails/2026-11-11_example-insurance-extension/`.\n",
                encoding="utf-8",
            )
        else:
            # Correction pass replaces the directory mention with exact file paths.
            (work / "wiki/insurance.md").write_text(
                "# Works Insurance\n\n"
                f"Quote updated; see `{raw_path}` and `{reference_path}`.\n",
                encoding="utf-8",
            )
        return False

    service.runner = runner
    job = await service.ingest("owner", "starter", "example-quote.txt", _b64("Quote EUR 15,604."))
    finished = await _complete(service, job)

    assert finished["status"] == "completed", finished
    assert len(attempts) == 2
    assert attempts[0] is None
    assert attempts[1] is not None
    assert "Source-derived page wiki/insurance.md needs an original or reference citation." in attempts[1]
    page = await service.read_page("owner", "starter", "wiki/insurance.md")
    assert "2026-11-11_example-insurance-extension/" not in page["content"]
    assert "raw/" in page["content"] and "reference/" in page["content"]


async def test_multi_page_citation_errors_are_all_reported_in_single_retry(service):
    await service.create("owner", "starter", "Starter")
    attempts: list[str | None] = []

    async def runner(work, job, raw_path, reference_path):
        attempts.append(job.get("citation_feedback"))
        if len(attempts) == 1:
            # Two different pages each contain an unresolved file citation.
            (work / "wiki/index.md").write_text(
                "# Starter\n\n"
                "Updated quote; see `raw/emails/2026-11-11_example/proposed-future-name.txt`.\n",
                encoding="utf-8",
            )
            (work / "wiki/sources/quote.md").parent.mkdir(parents=True, exist_ok=True)
            (work / "wiki/sources/quote.md").write_text(
                "# Quote\n\n"
                f"Direct evidence: `{raw_path}` and `raw/assets/wrong-name.png`.\n",
                encoding="utf-8",
            )
        else:
            # Single retry receives BOTH pages' errors and fixes both at once.
            (work / "wiki/index.md").write_text(
                "# Starter\n\n"
                f"Updated quote; see `{raw_path}` and `{reference_path}`.\n",
                encoding="utf-8",
            )
            (work / "wiki/sources/quote.md").write_text(
                "# Quote\n\n"
                f"Direct evidence: `{raw_path}` and `{reference_path}`.\n",
                encoding="utf-8",
            )
        return False

    service.runner = runner
    job = await service.ingest("owner", "starter", "example-quote.txt", _b64("Quote EUR 15,604."))
    finished = await _complete(service, job)

    assert finished["status"] == "completed", finished
    assert len(attempts) == 2
    assert attempts[0] is None
    assert attempts[1] is not None
    assert (
        "In wiki/index.md: A new evidence citation does not resolve: "
        "raw/emails/2026-11-11_example/proposed-future-name.txt"
    ) in attempts[1]
    assert (
        "In wiki/sources/quote.md: A new evidence citation does not resolve: "
        "raw/assets/wrong-name.png"
    ) in attempts[1]


async def test_persistent_bad_citation_fails_after_one_bounded_retry(service):
    await service.create("owner", "starter", "Starter")
    attempts: list[str | None] = []

    async def always_bad_runner(work, job, raw_path, reference_path):
        attempts.append(job.get("citation_feedback"))
        (work / "wiki/insurance.md").write_text(
            "# Works Insurance\n\n"
            "See `raw/emails/2026-11-11_example-insurance-extension/missing.txt`.\n",
            encoding="utf-8",
        )
        return False

    service.runner = always_bad_runner
    job = await service.ingest("owner", "starter", "example-quote.txt", _b64("Quote EUR 15,604."))
    finished = await _complete(service, job)

    assert finished["status"] == "failed"
    assert len(attempts) == 2
    expected_err = (
        "A new evidence citation does not resolve: "
        "raw/emails/2026-11-11_example-insurance-extension/missing.txt"
    )
    assert expected_err in (finished.get("error") or "")
