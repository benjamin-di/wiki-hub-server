import asyncio
import base64

import pytest

from wiki_hub.citations import evidence, validate_edits
from wiki_hub.gitstore import ContentError


@pytest.mark.parametrize("text", [
    "Source: [original](../raw/a%20b.pdf), [reference](../reference/source.txt#page-2)",
    "Source: `raw/a b.pdf`; reference/source.txt",
    "Source: [original](<../raw/a b.pdf>); reference/source.txt",
])
def test_local_evidence_conventions_resolve_without_external_fetches(text):
    validate_edits({"wiki/page.md": text}, {}, {"raw/a b.pdf", "reference/source.txt"}, "reference/source.txt")


@pytest.mark.parametrize("prose", [
    "reference/date/name", "reference/date", "raw/reference", "“reference/date/name.”",
    "‘raw/reference.’", "**raw/reference.**", "»reference/date/name.«",
    "reference/control.[2]", "「reference/control.」…", "「reference/control.」と記載している。",
    "reference/v1.2版/附录", "reference/2026.11版/补充资料",
])
async def test_slash_prose_with_direct_evidence_publishes_without_a_retry(service, prose):
    await service.create("owner", "starter", "Starter")
    calls = []
    original = b"The source records the original date and name."

    async def summarize(work, job, raw, reference):
        calls.append(job["id"])
        (work / "wiki/source.md").write_text(
            f"# Source\n\nThe OCR misreads the {prose}. Sources: `{raw}`; `{reference}`.\n")

    service.runner = summarize
    job = await service.ingest("owner", "starter", "source.txt", base64.b64encode(original).decode())
    await asyncio.gather(*service.tasks)
    result = await service.job("owner", job["id"])

    assert result["status"] == "completed", result
    assert calls == [job["id"]]
    assert prose in (await service.read_page("owner", "starter", "wiki/source.md"))["content"]
    assert service.git.original(service.state.wiki("starter"), result["filed_path"]).read_bytes() == original
    assert (await service.history("owner", "starter"))[0]["revision"] == result["revision"]


@pytest.mark.parametrize(
    "prose",
    ["reference/date/name", "reference/date", "raw/reference", "`raw/emails/`", "`raw/assets`"],
)
def test_slash_prose_does_not_supply_the_required_evidence(prose):
    with pytest.raises(ContentError, match="needs an original"):
        validate_edits(
            {"wiki/page.md": f"The source uses {prose}."},
            {},
            {"raw/assets/existing.png"},
            "reference/source.txt",
        )


@pytest.mark.parametrize("folder", [
    "`raw/emails/`",
    "`raw/assets/`",
    "`raw/assets`",
    "`raw/emails/2026-11-30_example`",
    "`raw/emails/2026-11-30_example/`",
])
def test_backticked_directory_with_direct_evidence_passes(folder):
    available = {
        "raw/emails/2026-11-30_example/note.md",
        "raw/assets/diagram.png",
        "reference/source.txt",
    }
    page_text = (
        f"Filing proposed under {folder}. "
        "Direct evidence: `raw/assets/diagram.png`; `reference/source.txt`."
    )
    validate_edits({"wiki/log.md": page_text}, {}, available, "reference/source.txt")


def test_validate_edits_reports_all_errors_across_pages():
    available = {"reference/source.txt"}
    with pytest.raises(ContentError) as error:
        validate_edits(
            {
                "wiki/a.md": "See `raw/missing-a.png`.",
                "wiki/b.md": "See `raw/missing-b.png`.",
            },
            {},
            available,
            "reference/source.txt",
        )
    msg = str(error.value)
    assert "In wiki/a.md: A new evidence citation does not resolve: raw/missing-a.png" in msg
    assert "In wiki/b.md: A new evidence citation does not resolve: raw/missing-b.png" in msg


@pytest.mark.parametrize("citation", [
    "`reference/missing`", "[source](../reference/missing)", "[[reference/missing]]",
    "reference/missing.txt", "raw/missing.pdf",
])
def test_missing_explicit_or_file_like_evidence_still_refuses(citation):
    with pytest.raises(ContentError, match="does not resolve"):
        validate_edits({"wiki/page.md": f"The workshop opens at 09:30. Source: {citation}."}, {},
                       set(), "reference/source.txt")


def test_available_extensionless_plain_evidence_remains_supported():
    validate_edits({"wiki/page.md": "The workshop opens at 09:30. Source: raw/original"}, {},
                   {"raw/original"}, "reference/source.txt")


@pytest.mark.parametrize("citation", [
    '<a href="raw/missing">scan</a>',
    '<img src="reference/missing">',
    '<p>Source: <a href="../reference/missing#page-2">scan</a></p>',
])
def test_missing_html_evidence_refuses_with_another_valid_citation(citation):
    with pytest.raises(ContentError, match="does not resolve"):
        validate_edits({"wiki/page.md": f"A fact. Source: `raw/original`. {citation}"}, {},
                       {"raw/original"}, "reference/source.txt")


@pytest.mark.parametrize("citation", [
    '<a href="../raw/a%20b#page-2">scan</a>',
    "<IMG SRC='../raw/a&#32;b#page-2'>",
    '<p>Source: <a href=../raw/a%20b>scan</a></p>',
])
def test_html_destinations_resolve_complete_extensionless_paths(citation):
    validate_edits({"wiki/page.md": f"A fact. {citation}"}, {}, {"raw/a b"}, "reference/source.txt")


@pytest.mark.parametrize("citation", [
    '<img src="https://example.com/scan" alt="raw/missing.pdf">',
    '<a href="https://example.com/scan" title="raw/missing.pdf">scan</a>',
    '<a href="https://example.com/scan">raw/missing.pdf</a>',
    '<p><a href="https://example.com/scan">raw/missing.pdf</a></p>',
    '<a href="http://[">scan</a>',
    '<p>The OCR says reference/date/name. Source: raw/original</p>',
])
def test_html_prose_and_non_target_attributes_do_not_create_missing_citations(citation):
    validate_edits({"wiki/page.md": f"A fact. Source: `raw/original`. {citation}"}, {},
                   {"raw/original"}, "reference/source.txt")


def test_html_link_label_does_not_supply_required_evidence():
    with pytest.raises(ContentError, match="needs an original"):
        validate_edits({"wiki/page.md": 'A fact. <a href="https://example.com/scan">raw/original</a>'}, {},
                       {"raw/original"}, "reference/source.txt")


def test_named_html_anchor_keeps_plain_evidence_text():
    validate_edits({"wiki/page.md": '<p>A fact. <a id="source">Source: raw/original</a></p>'}, {},
                   {"raw/original"}, "reference/source.txt")


HTML_CONTEXTS = [
    'Wrap <script> and close it with [</script>](https://example.com/guide).',
    'Paste this <textarea rows="2"><span class="highlighted-example-markup" '
    'data-note="sample markup shown to readers">sample</span></textarea> before saving.',
    'Load the map with <script>document.write(\'<iframe '
    'src="https://example.com/embed?id=1234567890&zoom=12&lang=en&layer=transit" '
    'width="600" height="450"></iframe>\')</script>.',
]


@pytest.mark.parametrize("context", HTML_CONTEXTS)
def test_html_context_preserves_later_valid_evidence(context):
    validate_edits({"wiki/page.md": context + '\n\nFacts <a href="reference/doc.md">source</a>.'}, {},
                   {"reference/doc.md"}, "reference/doc.md")


@pytest.mark.parametrize("context", HTML_CONTEXTS)
def test_html_context_cannot_hide_a_later_missing_target(context):
    text = context + '\n\nSource: `reference/doc.md`.\n\n<a href="reference/missing.md">scan</a>'
    with pytest.raises(ContentError, match="does not resolve: reference/missing.md"):
        validate_edits({"wiki/page.md": text}, {}, {"reference/doc.md"}, "reference/doc.md")


def test_html_final_character_reference_keeps_the_valid_evidence():
    validate_edits({"wiki/page.md": 'Facts.\n\n<br>\nSource reference/doc.md (AT&T)'}, {},
                   {"reference/doc.md"}, "reference/doc.md")


def test_html_final_character_reference_cannot_hide_a_missing_target():
    text = 'Source: `reference/doc.md`.\n\n<br>\nScan reference/missing.md (AT&T)'
    with pytest.raises(ContentError, match="does not resolve: reference/missing.md"):
        validate_edits({"wiki/page.md": text}, {}, {"reference/doc.md"}, "reference/doc.md")


@pytest.mark.parametrize(("citation", "path"), [
    ('<a href="reference/doc.md ">source</a>', "reference/doc.md"),
    ('<a href=" \t../reference/doc.md\r\n">source</a>', "reference/doc.md"),
    ('<img src=" raw/scan\t">', "raw/scan"),
    ('<a href="reference/doc%20">source</a>', "reference/doc "),
])
def test_html_url_whitespace_keeps_encoded_filename_spaces(citation, path):
    validate_edits({"wiki/page.md": "A fact. " + citation}, {}, {path}, "reference/source.txt")


@pytest.mark.parametrize("case", ["state-missing", "buffer-missing", "eof-missing",
                                 "buffer-valid", "eof-valid", "url-valid"])
async def test_html_citation_stream_controls_publication(service, case):
    await service.create("owner", "starter", "Starter")
    baseline = (await service.history("owner", "starter"))[0]["revision"]
    original = b"The workshop opens at 09:30."

    async def summarize(work, _job, raw, reference):
        sources = f"Facts. Sources: `{raw}`; `{reference}`.\n\n"
        missing = '<a href="reference/missing.md">scan</a>'
        pages = {
            "state-missing": HTML_CONTEXTS[0] + "\n\n" + sources + missing,
            "buffer-missing": HTML_CONTEXTS[2] + "\n\n" + sources + missing,
            "eof-missing": sources + '<br>\nScan reference/missing.md (AT&T)',
            "buffer-valid": HTML_CONTEXTS[2] + f'\n\nFacts <a href="{reference}">source</a>.',
            "eof-valid": f'Facts.\n\n<br>\nSource {reference} (AT&T)',
            "url-valid": f'Facts <a href="{reference} ">source</a>.',
        }
        (work / "wiki/page.md").write_text(pages[case])

    service.runner = summarize
    job = await service.ingest("owner", "starter", "source.txt", base64.b64encode(original).decode())
    await asyncio.gather(*service.tasks)
    result = await service.job("owner", job["id"])
    revision = (await service.history("owner", "starter"))[0]["revision"]
    if case.endswith("missing"):
        assert result["status"] == "failed" and "citation does not resolve" in result["error"]
        assert revision == baseline
        retained = service.settings.workspace_dir / job["id"]
        assert (retained / "raw/unfiled/source.txt").read_bytes() == original
    else:
        assert result["status"] == "completed", result
        assert result["revision"] == revision != baseline
        preserved = service.git.original(service.state.wiki("starter"), result["filed_path"])
        assert preserved.read_bytes() == original


HTML5_CONTEXTS = [
    '<div><a href="{target}"\n\n>source</a></div>',
    '<div><script>var x = 1;</script\n\n</div>\n\nSource <a href="{target}">doc</a>.',
    '<a href="https://example.com/a">A <a href="https://example.com/b">B</a>\n\nFacts. `{target}`.',
    '[<a href="https://example.com/">guide](https://example.com/guide)\n\nFacts. `{target}`.',
    'Facts. <![CDATA[ see > <a href="{target}">source</a> ]]>',
    '<svg xmlns="http://www.w3.org/2000/svg"><style>.a{{fill:red}}</svg>\n\n'
    'Facts. <a href="{target}">source</a>.',
]


@pytest.mark.parametrize("context", HTML5_CONTEXTS)
@pytest.mark.parametrize("missing", [False, True])
@pytest.mark.parametrize("maintenance", [False, True])
def test_rendered_html_evidence_uses_browser_context(context, missing, maintenance):
    target = "reference/missing" if missing else "reference/doc.md"
    page = "Facts.\n\n" + context.format(target=target)
    if missing:
        page = "Source: `reference/doc.md`.\n\n" + page
        with pytest.raises(ContentError, match="does not resolve: reference/missing"):
            validate_edits({"wiki/page.md": page}, {}, {"reference/doc.md"}, "reference/doc.md",
                           require_evidence=maintenance)
    else:
        validate_edits({"wiki/page.md": page}, {}, {"reference/doc.md"}, "reference/doc.md",
                       require_evidence=maintenance)


def test_browser_closed_heading_anchor_cannot_hide_uncited_prose():
    page = ('# <a href="https://example.com/a">Guide <a href="https://example.com/b">B</a>\n\n'
            'The workshop opens at 09:30.')
    with pytest.raises(ContentError, match="needs an original"):
        validate_edits({"wiki/page.md": page}, {}, set(), "reference/doc.md")


@pytest.mark.parametrize("filename", ["Rules&regulations.pdf", "Rules&amp;regulations.pdf", "Rules%26regulations.pdf"])
def test_html_attribute_entities_preserve_ampersand_filenames(filename):
    validate_edits({"wiki/page.md": f'Facts. <a href="../raw/{filename}">source</a>.'}, {},
                   {"raw/Rules&regulations.pdf"}, "reference/doc.md")


@pytest.mark.parametrize("escaped", [False, True])
async def test_html_ampersand_original_citation_publishes(service, escaped):
    await service.create("owner", "starter", "Starter")
    original = b"The workshop opens at 09:30."

    async def summarize(work, _job, raw, _reference):
        target = raw.replace("&", "&amp;") if escaped else raw
        (work / "wiki/page.md").write_text(f'Facts. <a href="../{target}">original</a>.')

    service.runner = summarize
    job = await service.ingest("owner", "starter", "Rules&regulations.txt", base64.b64encode(original).decode())
    await asyncio.gather(*service.tasks)
    result = await service.job("owner", job["id"])
    assert result["status"] == "completed", result
    assert (await service.history("owner", "starter"))[0]["revision"] == result["revision"]
    preserved = service.git.original(service.state.wiki("starter"), result["filed_path"])
    assert preserved.read_bytes() == original


@pytest.mark.parametrize("context", HTML5_CONTEXTS)
@pytest.mark.parametrize("missing", [False, True])
async def test_rendered_html_evidence_controls_publication(service, context, missing):
    await service.create("owner", "starter", "Starter")
    baseline = (await service.history("owner", "starter"))[0]["revision"]
    original = b"The workshop opens at 09:30."

    async def summarize(work, _job, raw, reference):
        page = "Facts.\n\n" + context.format(target="reference/missing" if missing else reference)
        if missing:
            page = f"Sources: `{raw}`; `{reference}`.\n\n" + page
        (work / "wiki/page.md").write_text(page)

    service.runner = summarize
    job = await service.ingest("owner", "starter", "Rules&regulations.txt", base64.b64encode(original).decode())
    await asyncio.gather(*service.tasks)
    result = await service.job("owner", job["id"])
    revision = (await service.history("owner", "starter"))[0]["revision"]
    if missing:
        assert result["status"] == "failed" and "citation does not resolve: reference/missing" in result["error"]
        assert revision == baseline
        retained = service.settings.workspace_dir / job["id"]
        assert (retained / "raw/unfiled/Rules&regulations.txt").read_bytes() == original
    else:
        assert result["status"] == "completed", result
        assert result["revision"] == revision != baseline
        preserved = service.git.original(service.state.wiki("starter"), result["filed_path"])
        assert preserved.read_bytes() == original


BLOCK_PROSE = [
    '<a href="https://example.com/workshop">\n\nThe workshop opens at 09:30. {citation}\n\n</a>',
    '<a href="https://example.com/workshop">Guide\n\nThe workshop opens at 09:30. {citation}',
    '<h2>Workshop\n\nThe workshop opens at 09:30. {citation}',
    '<a href="#details">\n\n- The workshop opens at 09:30. {citation}\n\n</a>',
]
TABLE_EVIDENCE = [
    '<table>\n<tr><td>Opening</td><td>09:30</td></tr>\n\nSource: [scan]({target})',
    '<table>\n<tr><td>Opening</td></tr>\n<img src="{target}">\n<tr><td>09:30</td></tr>\n</table>',
]


@pytest.mark.parametrize("page", BLOCK_PROSE)
@pytest.mark.parametrize("maintenance", [False, True])
def test_block_content_inside_links_or_headings_needs_evidence(page, maintenance):
    with pytest.raises(ContentError, match="needs an original"):
        validate_edits({"wiki/page.md": page.format(citation="")}, {}, set(), "reference/doc.md",
                       require_evidence=maintenance)
    validate_edits({"wiki/page.md": page.format(citation="`reference/doc.md`")}, {}, {"reference/doc.md"},
                   "reference/doc.md", require_evidence=maintenance)
    with pytest.raises(ContentError, match="does not resolve: reference/missing"):
        validate_edits({"wiki/page.md": page.format(citation="`reference/missing`")}, {}, set(),
                       "reference/doc.md", require_evidence=maintenance)


def test_only_a_reorganization_may_write_an_uncited_index():
    text = "# Handbook\n\nThis wiki covers the workshop and its tools.\n\n- [Tools](tools.md)\n"
    validate_edits({"wiki/index.md": text}, {}, set(), require_evidence=True)
    with pytest.raises(ContentError, match="wiki/index.md needs an original"):
        validate_edits({"wiki/index.md": text}, {}, set(), "reference/doc.md")
    with pytest.raises(ContentError, match="wiki/tools.md needs an original"):
        validate_edits({"wiki/tools.md": text}, {}, set(), require_evidence=True)
    with pytest.raises(ContentError, match="does not resolve: reference/missing.txt"):
        validate_edits({"wiki/index.md": text + "\nSource: `reference/missing.txt`\n"}, {}, set(),
                       require_evidence=True)


@pytest.mark.parametrize("table", TABLE_EVIDENCE)
@pytest.mark.parametrize("maintenance", [False, True])
def test_table_repair_keeps_explicit_evidence_destinations(table, maintenance):
    validate_edits({"wiki/page.md": "Facts.\n\n" + table.format(target="reference/doc.md")}, {},
                   {"reference/doc.md"}, "reference/doc.md", require_evidence=maintenance)
    with pytest.raises(ContentError, match="does not resolve: reference/missing"):
        validate_edits({"wiki/page.md": "Source `reference/doc.md`.\n\n" +
                       table.format(target="reference/missing")}, {}, {"reference/doc.md"},
                       "reference/doc.md", require_evidence=maintenance)


@pytest.mark.parametrize("citation", ["raw/notes.txt**", "raw/source_", "raw/notes.txt.”"])
def test_bare_existing_filenames_keep_literal_trailing_punctuation(citation):
    validate_edits({"wiki/page.md": "Facts. Source: " + citation}, {}, {citation}, "reference/doc.md")


@pytest.mark.parametrize("suffix", ["。", "）。", "?", "!", "—shows", "’s", "」）。", "…", ".[1]", ".」と記載"])
def test_sentence_punctuation_keeps_existing_bare_evidence(suffix):
    validate_edits({"wiki/page.md": "The total is 40 EUR. Source: raw/invoice.pdf" + suffix}, {},
                   {"raw/invoice.pdf"}, "reference/doc.md")


@pytest.mark.parametrize("suffix", ["。", "）。", "?", "—shows", "’s", ".[1]", ".backup"])
def test_punctuated_missing_file_still_refuses(suffix):
    with pytest.raises(ContentError, match="does not resolve: raw/invoice.pdf"):
        validate_edits({"wiki/page.md": "Source `reference/doc.md`. Scan: raw/invoice.pdf" + suffix}, {},
                       {"reference/doc.md"}, "reference/doc.md")


@pytest.mark.parametrize("path", ["raw/cost!.pdf", "raw/report.pdf?draft", "raw/notes.txt**", "raw/scan」.pdf",
                                 "raw/report|draft.pdf", "raw/report.pdf|draft"])
def test_inventory_filenames_take_priority_over_prose_punctuation(path):
    for suffix in ("", ".", "—shows", ".[1]"):
        validate_edits({"wiki/page.md": "The total is 40 EUR. Source: " + path + suffix}, {},
                       {path}, "reference/doc.md")
    with pytest.raises(ContentError, match="does not resolve"):
        validate_edits({"wiki/page.md": "The total is 40 EUR. Source: " + path + ".backup"}, {},
                       {path}, "reference/doc.md")


def test_longest_inventory_prefix_cannot_hide_an_additional_filename_suffix():
    with pytest.raises(ContentError, match=r"does not resolve: raw/report.pdf\?draft.backup"):
        validate_edits({"wiki/page.md": "Facts. Source: raw/report.pdf?draft.backup"}, {},
                       {"raw/report.pdf", "raw/report.pdf?draft"}, "reference/doc.md")


@pytest.mark.parametrize("separator", ["、", "，", "；", "：", "。", "”与“", "」と「", "（）", "—", "–",
                                       "…", "!", "?", ",", ";", ":", "・", "？", "！", "．", "和"])
@pytest.mark.parametrize("maintenance", [False, True])
def test_every_adjacent_bare_citation_is_checked(separator, maintenance):
    available = {"raw/a.pdf", "reference/b.txt"}
    validate_edits({"wiki/page.md": f"Sources: raw/a.pdf{separator}reference/b.txt。"}, {}, available,
                   "reference/b.txt", require_evidence=maintenance)
    with pytest.raises(ContentError, match="does not resolve: reference/missing.txt"):
        validate_edits({"wiki/page.md": f"Sources: raw/a.pdf{separator}reference/missing.txt。"}, {}, available,
                       "reference/b.txt", require_evidence=maintenance)


@pytest.mark.parametrize("text", ["详见raw/a.pdf。", "详见 raw/a.pdf第1页。", "出典raw/a.pdfを参照。",
                                 "见 raw/a.pdf？", "见 raw/a.pdf！", "见 raw/a.pdf．", "Source: raw/a.pdf:12."])
def test_inventory_evidence_next_to_cjk_prose_or_locators_resolves(text):
    validate_edits({"wiki/page.md": text}, {}, {"raw/a.pdf"}, "reference/doc.md")


def test_literal_inventory_path_can_contain_another_path_start():
    literal = "raw/说明、reference/附件.pdf"
    validate_edits({"wiki/page.md": f"详见{literal}第1页。"}, {}, {literal}, "reference/doc.md")
    with pytest.raises(ContentError, match="does not resolve: raw/missing.pdf"):
        validate_edits({"wiki/page.md": f"详见{literal}、raw/missing.pdf。"}, {}, {literal}, "reference/doc.md")


def test_last_citation_in_a_long_unspaced_list_still_refuses():
    available = {f"raw/{number}.pdf" for number in range(100)}
    text = "来源：" + "、".join(sorted(available)) + "、raw/missing.pdf。"
    with pytest.raises(ContentError, match="does not resolve: raw/missing.pdf"):
        validate_edits({"wiki/page.md": text}, {}, available, "reference/doc.md")


@pytest.mark.parametrize("template", ["详见{raw}第1页。", "来源：{raw}和{reference}。", "出典：{raw}・{reference}",
                                     "Source: {reference}:12.", "来源：{raw}、raw/missing.pdf。",
                                     "参见“{raw}”与“raw/missing.pdf”。", "来源：{raw},raw/missing.pdf",
                                     "Source `{reference}`.\n\n|Scan|Updated|\n|---|---|\n"
                                     "|raw/missing.pdf|2026/11/05|"])
async def test_adjacent_bare_evidence_controls_publication(service, template):
    await service.create("owner", "starter", "Starter")
    baseline = (await service.history("owner", "starter"))[0]["revision"]
    original = b"The workshop opens at 09:30."

    async def summarize(work, _job, raw, reference):
        (work / "wiki/page.md").write_text(template.format(raw=raw, reference=reference))

    service.runner = summarize
    job = await service.ingest("owner", "starter", "source.txt", base64.b64encode(original).decode())
    await asyncio.gather(*service.tasks)
    result = await service.job("owner", job["id"])
    revision = (await service.history("owner", "starter"))[0]["revision"]
    if "missing" in template:
        assert result["status"] == "failed" and "does not resolve: raw/missing.pdf" in result["error"]
        assert revision == baseline
        retained = service.settings.workspace_dir / job["id"]
        assert (retained / "raw/unfiled/source.txt").read_bytes() == original
    else:
        assert result["status"] == "completed", result
        assert result["revision"] == revision != baseline
        preserved = service.git.original(service.state.wiki("starter"), result["filed_path"])
        assert preserved.read_bytes() == original


async def test_adjacent_legacy_duplicate_cannot_publish(service, monkeypatch):
    await service.create("owner", "starter", "Starter")

    async def legacy(work, _job, _raw, reference):
        (work / "wiki/page.md").write_text(f"Facts `{reference}`. Legacy raw/missing.pdf\n")

    service.runner = legacy
    with monkeypatch.context() as setup:
        setup.setattr("wiki_hub.citations.validate_edits", lambda *args, **kwargs: None)
        first = await service.ingest("owner", "starter", "first.txt", base64.b64encode(b"Opens at 09:30").decode())
        await asyncio.gather(*service.tasks)
        assert (await service.job("owner", first["id"]))["status"] == "completed"
    baseline = (await service.history("owner", "starter"))[0]["revision"]
    original = b"The workshop closes at 17:00."

    async def append(work, _job, _raw, reference):
        page = work / "wiki/page.md"
        page.write_text(page.read_text() + f"\n来源：{reference}、raw/missing.pdf。\n")

    service.runner = append
    job = await service.ingest("owner", "starter", "second.txt", base64.b64encode(original).decode())
    await asyncio.gather(*service.tasks)
    result = await service.job("owner", job["id"])
    assert result["status"] == "failed" and "does not resolve: raw/missing.pdf" in result["error"]
    assert (await service.history("owner", "starter"))[0]["revision"] == baseline
    assert (service.settings.workspace_dir / job["id"] / "raw/unfiled/second.txt").read_bytes() == original


async def test_adjacent_missing_evidence_cannot_publish_during_maintenance(service):
    await service.create("owner", "starter", "Starter")
    original = b"Workshop opens at 09:30"
    seed = await service.ingest("owner", "starter", "source.txt", base64.b64encode(original).decode())
    await asyncio.gather(*service.tasks)
    assert (await service.job("owner", seed["id"]))["status"] == "completed"
    baseline = (await service.history("owner", "starter"))[0]["revision"]
    raw = (await service.job("owner", seed["id"]))["filed_path"]

    async def reorganize(work, _job, _raw, _reference):
        (work / "wiki/venue.md").write_text(f"来源：{raw}、raw/missing.pdf。")

    service.runner = reorganize
    job = await service.maintain("owner", "starter", "Create a venue page.", "venue-1")
    await asyncio.gather(*tuple(service.tasks))
    result = await service.job("owner", job["id"])
    assert result["status"] == "failed" and "does not resolve: raw/missing.pdf" in result["error"]
    assert (await service.history("owner", "starter"))[0]["revision"] == baseline
    assert service.git.original(service.state.wiki("starter"), raw).read_bytes() == original


@pytest.mark.parametrize("prose", ["第2/3页。", "于2026/11/05发布。", "は2026/11/05の議事録です。", "门票为50元/人。"])
@pytest.mark.parametrize("maintenance", [False, True])
def test_missing_bare_target_before_unspaced_slash_prose_refuses(prose, maintenance):
    with pytest.raises(ContentError, match="does not resolve: raw/missing.pdf"):
        validate_edits({"wiki/page.md": f"会议九点半开始（`reference/doc.md`）。来源：raw/missing.pdf{prose}"}, {},
                       {"reference/doc.md"}, "reference/doc.md", require_evidence=maintenance)


@pytest.mark.parametrize(("text", "missing"), [
    ("来源：raw/a.pdf.txt，门票为50元/人（`reference/doc.md`）。", "raw/a.pdf.txt"),
    ("出典：**raw/a.pdf**の3ページ、raw/missing.pdfの5ページ。2026/11/05更新（`reference/doc.md`）。",
     "raw/missing.pdf"),
    ("来源：**raw/a.pdf**第1页、raw/missing.pdf第2页，门票50元/人（`reference/doc.md`）。", "raw/missing.pdf"),
    ("출처: raw/a.pdf와raw/missing.pdf와raw/README를 참조 (`reference/doc.md`).", "raw/missing.pdf"),
    ("来源：raw/README-v2、raw/missing.pdf第2/3页（`reference/doc.md`）。", "raw/missing.pdf"),
])
@pytest.mark.parametrize("maintenance", [False, True])
def test_inventory_filename_cannot_hide_later_missing_targets(text, missing, maintenance):
    with pytest.raises(ContentError, match=f"does not resolve: {missing}"):
        validate_edits({"wiki/page.md": text}, {}, {"raw/a.pdf", "raw/README", "reference/doc.md"},
                       "reference/doc.md", require_evidence=maintenance)


@pytest.mark.parametrize("text", ["工作坊九点半开始，详见**raw/a.pdf**第1页。",
                                 "開場は9時半。出典は**raw/a.pdf**を参照。", "出典：*raw/a.pdf*の3ページ。",
                                 "자세한 내용은 raw/a.pdf를 참조.",
                                 "reference/doc.md에 따르면 워크숍은 9시 30분에 시작한다."])
@pytest.mark.parametrize("maintenance", [False, True])
def test_bare_evidence_before_cjk_particles_or_emphasis_resolves(text, maintenance):
    validate_edits({"wiki/page.md": text}, {}, {"raw/a.pdf", "reference/doc.md"}, "reference/doc.md",
                   require_evidence=maintenance)


@pytest.mark.parametrize(("legacy", "edited"), [
    ("据raw/legacy-missing.pdf显示，会议九点半开始。", "据raw/legacy-missing.pdf表明，会议九点半开始。"),
    ("会议九点半开始，详见raw/legacy-missing.pdf。", "会议九点半开始，详见raw/legacy-missing.pdf第3页。"),
    ("자세한 내용은 raw/legacy-missing.pdf를 참조.", "자세한 내용은 raw/legacy-missing.pdf에서 확인."),
])
def test_legacy_bare_citation_tolerates_rewording_next_to_cjk_prose(legacy, edited):
    source = "\n\n来源：`reference/doc.md`。\n"
    previous = {"wiki/page.md": legacy + source}
    validate_edits({"wiki/page.md": edited + source}, previous, {"reference/doc.md"}, "reference/doc.md")
    with pytest.raises(ContentError, match="does not resolve: raw/legacy-missing.pdf"):
        validate_edits({"wiki/page.md": edited + "另见raw/legacy-missing.pdf第2页。" + source}, previous,
                       {"reference/doc.md"}, "reference/doc.md")
    with pytest.raises(ContentError, match="does not resolve: raw/legacy-missing.pdf"):
        validate_edits({"wiki/page.md": edited + source}, {}, {"reference/doc.md"}, "reference/doc.md")
    with pytest.raises(ContentError, match="does not resolve: raw/legacy-missing.pdf"):
        validate_edits(previous, previous, {"reference/doc.md"}, require_evidence=True)


@pytest.mark.parametrize(("template", "missing"), [
    ("会议九点半开始（`{reference}`）。来源：raw/missing.pdf第2/3页。", "raw/missing.pdf"),
    ("出典：**{raw}**の3ページ、raw/missing.pdfの5ページ。2026/11/05更新（`{reference}`）。", "raw/missing.pdf"),
    ("来源：{raw}.txt，门票为50元/人（`{reference}`）。", "{raw}.txt"),
    ("工作坊九点半开始，详见**{raw}**第1页。", None),
    ("開場は9時半。出典は**{raw}**を参照。", None),
    ("자세한 내용은 {raw}를 참조. {reference}에 따르면 9시 30분에 시작한다.", None),
])
async def test_unspaced_cjk_bare_evidence_controls_publication(service, template, missing):
    await service.create("owner", "starter", "Starter")
    baseline = (await service.history("owner", "starter"))[0]["revision"]
    original = b"The workshop opens at 09:30."

    async def summarize(work, _job, raw, reference):
        (work / "wiki/page.md").write_text(template.format(raw=raw, reference=reference))

    service.runner = summarize
    job = await service.ingest("owner", "starter", "source.txt", base64.b64encode(original).decode())
    await asyncio.gather(*service.tasks)
    result = await service.job("owner", job["id"])
    revision = (await service.history("owner", "starter"))[0]["revision"]
    raw = f"raw/{job['id']}-source.txt"
    if missing:
        assert result["status"] == "failed", result
        assert f"does not resolve: {missing.format(raw=raw)}" in result["error"]
        assert revision == baseline
        assert (service.settings.workspace_dir / job["id"] / "raw/unfiled/source.txt").read_bytes() == original
    else:
        assert result["status"] == "completed", result
        assert result["revision"] == revision != baseline
        assert service.git.original(service.state.wiki("starter"), result["filed_path"]).read_bytes() == original


async def test_legacy_cjk_citation_rewording_publishes_but_a_duplicate_refuses(service, monkeypatch):
    await service.create("owner", "starter", "Starter")

    async def legacy(work, _job, _raw, reference):
        (work / "wiki/page.md").write_text(
            f"# 会议\n\n据raw/legacy-missing.pdf显示，会议九点半开始（`{reference}`）。\n")

    service.runner = legacy
    with monkeypatch.context() as setup:
        setup.setattr("wiki_hub.citations.validate_edits", lambda *args, **kwargs: None)
        first = await service.ingest("owner", "starter", "first.txt", base64.b64encode(b"Opens at 09:30").decode())
        await asyncio.gather(*service.tasks)
        assert (await service.job("owner", first["id"]))["status"] == "completed"
    baseline = (await service.history("owner", "starter"))[0]["revision"]
    original = b"The workshop closes at 10:00."

    async def reword(work, _job, _raw, reference):
        page = work / "wiki/page.md"
        page.write_text(page.read_text().replace("显示", "表明") + f"\n会议十点结束（`{reference}`）。\n")

    service.runner = reword
    job = await service.ingest("owner", "starter", "second.txt", base64.b64encode(original).decode())
    await asyncio.gather(*service.tasks)
    result = await service.job("owner", job["id"])
    assert result["status"] == "completed", result
    revision = (await service.history("owner", "starter"))[0]["revision"]
    assert revision == result["revision"] != baseline
    assert service.git.original(service.state.wiki("starter"), result["filed_path"]).read_bytes() == original
    duplicate_source = b"The hall is room B."

    async def duplicate(work, _job, _raw, _reference):
        page = work / "wiki/page.md"
        page.write_text(page.read_text() + "另见raw/legacy-missing.pdf第2页。\n")

    service.runner = duplicate
    job = await service.ingest("owner", "starter", "third.txt", base64.b64encode(duplicate_source).decode())
    await asyncio.gather(*service.tasks)
    result = await service.job("owner", job["id"])
    assert result["status"] == "failed" and "does not resolve: raw/legacy-missing.pdf" in result["error"]
    assert (await service.history("owner", "starter"))[0]["revision"] == revision
    assert (service.settings.workspace_dir / job["id"] / "raw/unfiled/third.txt").read_bytes() == duplicate_source


async def test_unspaced_missing_evidence_cannot_publish_during_maintenance(service):
    await service.create("owner", "starter", "Starter")
    original = b"Workshop opens at 09:30"
    seed = await service.ingest("owner", "starter", "source.txt", base64.b64encode(original).decode())
    await asyncio.gather(*service.tasks)
    assert (await service.job("owner", seed["id"]))["status"] == "completed"
    baseline = (await service.history("owner", "starter"))[0]["revision"]
    raw = (await service.job("owner", seed["id"]))["filed_path"]

    async def reorganize(work, _job, _raw, _reference):
        (work / "wiki/venue.md").write_text(
            f"開場は9時半（`{raw}`）。\n\n出典：**{raw}**の1ページ、raw/missing.pdfの2ページ。2026/11/05更新。")

    service.runner = reorganize
    job = await service.maintain("owner", "starter", "Create a venue page.", "venue-1")
    await asyncio.gather(*tuple(service.tasks))
    result = await service.job("owner", job["id"])
    assert result["status"] == "failed" and "does not resolve: raw/missing.pdf" in result["error"]
    assert (await service.history("owner", "starter"))[0]["revision"] == baseline
    assert service.git.original(service.state.wiki("starter"), raw).read_bytes() == original


@pytest.mark.parametrize(("legacy", "replacement"), [
    ("raw/2026.11.05会议纪要.pdf", "raw/2026.11.05董事会决议.pdf"),
    ("raw/2026.11.05議事録.pdf", "raw/2026.11.05予算案.pdf"),
    ("raw/v2.0版说明.pdf", "raw/v2.0版补充条款.pdf"),
    ("raw/report.draft会议纪要.tar.gz", "raw/report.draft董事会决议.tar.gz"),
])
def test_missing_cjk_filenames_keep_their_complete_legacy_identity(legacy, replacement):
    source = "Facts. Source: `reference/doc.md`. "
    previous = {"wiki/page.md": source + legacy + "。"}
    changed = {"wiki/page.md": source + replacement + "。"}
    for prior, strict in ((previous, False), ({}, False), ({}, True)):
        with pytest.raises(ContentError) as error:
            validate_edits(changed, prior, {"reference/doc.md"}, "reference/doc.md", require_evidence=strict)
        assert str(error.value) == f"A new evidence citation does not resolve: {replacement}"
    validate_edits({"wiki/page.md": previous["wiki/page.md"] + "会议十点结束。"}, previous,
                   {"reference/doc.md"}, "reference/doc.md")


@pytest.mark.parametrize("prose", ["reference/v1.2版/附录", "reference/2026.11版/补充资料"])
@pytest.mark.parametrize("maintenance", [False, True])
def test_numeric_dotted_directories_remain_extensionless_prose(prose, maintenance):
    validate_edits({"wiki/page.md": f"参考资料位于{prose}。来源：`reference/doc.md`。"}, {},
                   {"reference/doc.md"}, "reference/doc.md", require_evidence=maintenance)


def test_decimal_section_numbers_do_not_change_legacy_filename_identity():
    previous = {"wiki/page.md": "据raw/legacy-missing.pdf第2.5节。来源：`reference/doc.md`。"}
    validate_edits({"wiki/page.md": previous["wiki/page.md"].replace("第2.5节", "第3.6节")}, previous,
                   {"reference/doc.md"}, "reference/doc.md")


@pytest.mark.parametrize("maintenance", [False, True])
def test_table_delimiters_cannot_hide_missing_bare_evidence(maintenance):
    text = "Source `reference/doc.md`.\n\n|Scan|Updated|\n|---|---|\n|raw/missing.pdf|2026/11/05|"
    with pytest.raises(ContentError, match="does not resolve: raw/missing.pdf"):
        validate_edits({"wiki/page.md": text}, {}, {"reference/doc.md"}, "reference/doc.md",
                       require_evidence=maintenance)


async def test_replacing_dated_legacy_evidence_with_a_different_missing_file_cannot_publish(service, monkeypatch):
    await service.create("owner", "starter", "Starter")
    legacy = "raw/2026.11.05会议纪要.pdf"
    replacement = "raw/2026.11.05董事会决议.pdf"

    async def seed(work, _job, _raw, reference):
        (work / "wiki/page.md").write_text(f"来源：{legacy}。事实见`{reference}`。")

    service.runner = seed
    with monkeypatch.context() as setup:
        setup.setattr("wiki_hub.citations.validate_edits", lambda *args, **kwargs: None)
        first = await service.ingest("owner", "starter", "first.txt", base64.b64encode(b"Opens at 09:30").decode())
        await asyncio.gather(*service.tasks)
        assert (await service.job("owner", first["id"]))["status"] == "completed"
    baseline = (await service.history("owner", "starter"))[0]["revision"]
    original = b"The workshop closes at 17:00."

    async def replace(work, _job, _raw, reference):
        page = work / "wiki/page.md"
        page.write_text(page.read_text().replace(legacy, replacement) + f"\n会议十七点结束（`{reference}`）。")

    service.runner = replace
    job = await service.ingest("owner", "starter", "second.txt", base64.b64encode(original).decode())
    await asyncio.gather(*service.tasks)
    result = await service.job("owner", job["id"])
    assert result["status"] == "failed", result
    assert result["error"] == f"A new evidence citation does not resolve: {replacement}"
    assert (await service.history("owner", "starter"))[0]["revision"] == baseline
    assert (service.settings.workspace_dir / job["id"] / "raw/unfiled/second.txt").read_bytes() == original


@pytest.mark.parametrize("maintenance", [False, True])
@pytest.mark.parametrize("kind", ["uncited", "missing", "valid"])
def test_frameset_mentions_cannot_discard_markdown_content(kind, maintenance):
    page = "# <frameset> layouts\n\nThe workshop opens at 09:30."
    if kind != "uncited":
        page += " Source: [scan](../raw/" + ("missing.pdf" if kind == "missing" else "invoice.pdf") + ")."
    if kind == "valid":
        validate_edits({"wiki/page.md": page}, {}, {"raw/invoice.pdf"}, "reference/doc.md",
                       require_evidence=maintenance)
    else:
        error = "needs an original" if kind == "uncited" else "does not resolve: raw/missing.pdf"
        with pytest.raises(ContentError, match=error):
            validate_edits({"wiki/page.md": page}, {}, {"raw/invoice.pdf"}, "reference/doc.md",
                           require_evidence=maintenance)


@pytest.mark.parametrize("case", ["frameset-uncited", "frameset-missing", "frameset-valid",
                                 "cjk", "fullwidth", "question", "dash", "footnote", "long-punctuation"])
async def test_fragment_and_bare_evidence_controls_publication(service, case):
    await service.create("owner", "starter", "Starter")
    baseline = (await service.history("owner", "starter"))[0]["revision"]
    original = b"The workshop opens at 09:30."

    async def summarize(work, _job, raw, reference):
        pages = {
            "frameset-uncited": "# <frameset> layouts\n\nThe workshop opens at 09:30.",
            "frameset-missing": f"# <frameset> layouts\n\nSource `{reference}`. [scan](../raw/missing.pdf)",
            "frameset-valid": f"# <frameset> layouts\n\nThe workshop opens at 09:30. [scan](../{raw})",
            "cjk": f"出典：{raw}。",
            "fullwidth": f"Source（{raw}）。",
            "question": f"Can readers verify it in {raw}? Yes.",
            "dash": f"The original—{raw}—shows the opening time.",
            "footnote": f"The opening time is in {raw}.[1]",
            "long-punctuation": f"Facts. Source `{reference}`. Draft raw/notes" + "." * 150_000,
        }
        (work / "wiki/page.md").write_text(pages[case])

    service.runner = summarize
    job = await service.ingest("owner", "starter", "source.txt", base64.b64encode(original).decode())
    await asyncio.gather(*service.tasks)
    result = await service.job("owner", job["id"])
    revision = (await service.history("owner", "starter"))[0]["revision"]
    if case in {"frameset-uncited", "frameset-missing"}:
        error = "needs an original" if case == "frameset-uncited" else "does not resolve: raw/missing.pdf"
        assert result["status"] == "failed" and error in result["error"]
        assert revision == baseline
        retained = service.settings.workspace_dir / job["id"]
        assert (retained / "raw/unfiled/source.txt").read_bytes() == original
    else:
        assert result["status"] == "completed", result
        assert result["revision"] == revision != baseline
        preserved = service.git.original(service.state.wiki("starter"), result["filed_path"])
        assert preserved.read_bytes() == original


def test_parser_created_legacy_anchors_do_not_count_as_new_citations():
    previous = {"wiki/page.md": 'Facts `reference/doc.md`.\n\n'
                '<a href="../raw/legacy-missing.pdf">Scan\n\nMore facts.\n'}
    text = previous["wiki/page.md"]
    validate_edits({"wiki/page.md": text + "\nSee [doc](../reference/doc.md)."}, previous,
                   {"reference/doc.md"}, "reference/doc.md")
    for extra in ('\n<a href="../raw/legacy-missing.pdf">Another scan</a>',
                  '\nSee [scan](../raw/legacy-missing.pdf).'):
        with pytest.raises(ContentError, match="does not resolve: raw/legacy-missing.pdf"):
            validate_edits({"wiki/page.md": text + extra}, previous, {"reference/doc.md"}, "reference/doc.md")
    with pytest.raises(ContentError, match="does not resolve: raw/legacy-missing.pdf"):
        validate_edits(previous, previous, {"reference/doc.md"}, require_evidence=True)


@pytest.mark.parametrize("page", BLOCK_PROSE)
async def test_uncited_block_content_never_publishes(service, page):
    await service.create("owner", "starter", "Starter")
    baseline = (await service.history("owner", "starter"))[0]["revision"]
    original = b"The workshop opens at 09:30."

    async def summarize(work, _job, _raw, _reference):
        (work / "wiki/page.md").write_text(page.format(citation=""))

    service.runner = summarize
    job = await service.ingest("owner", "starter", "source.txt", base64.b64encode(original).decode())
    await asyncio.gather(*service.tasks)
    result = await service.job("owner", job["id"])
    assert result["status"] == "failed" and "needs an original" in result["error"]
    assert (await service.history("owner", "starter"))[0]["revision"] == baseline
    retained = service.settings.workspace_dir / job["id"]
    assert (retained / "raw/unfiled/source.txt").read_bytes() == original


@pytest.mark.parametrize("table", TABLE_EVIDENCE)
@pytest.mark.parametrize("missing", [False, True])
async def test_table_evidence_controls_publication(service, table, missing):
    await service.create("owner", "starter", "Starter")
    baseline = (await service.history("owner", "starter"))[0]["revision"]
    original = b"The workshop opens at 09:30."

    async def summarize(work, _job, _raw, reference):
        page = "Facts.\n\n" + table.format(target="reference/missing" if missing else reference)
        if missing:
            page = f"Source `{reference}`.\n\n" + page
        (work / "wiki/page.md").write_text(page)

    service.runner = summarize
    job = await service.ingest("owner", "starter", "source.txt", base64.b64encode(original).decode())
    await asyncio.gather(*service.tasks)
    result = await service.job("owner", job["id"])
    revision = (await service.history("owner", "starter"))[0]["revision"]
    if missing:
        assert result["status"] == "failed" and "does not resolve: reference/missing" in result["error"]
        assert revision == baseline
        retained = service.settings.workspace_dir / job["id"]
        assert (retained / "raw/unfiled/source.txt").read_bytes() == original
    else:
        assert result["status"] == "completed", result
        assert result["revision"] == revision != baseline
        preserved = service.git.original(service.state.wiki("starter"), result["filed_path"])
        assert preserved.read_bytes() == original


async def test_unrelated_ingest_preserves_legacy_link_tolerance(service, monkeypatch):
    await service.create("owner", "starter", "Starter")

    async def legacy(work, _job, _raw, reference):
        (work / "wiki/page.md").write_text(
            f'Facts `{reference}`.\n\n<a href="../raw/legacy-missing.pdf">Scan\n\nMore facts.\n')

    service.runner = legacy
    with monkeypatch.context() as setup:
        setup.setattr("wiki_hub.citations.validate_edits", lambda *args, **kwargs: None)
        first = await service.ingest("owner", "starter", "first.txt", base64.b64encode(b"Opens at 09:30").decode())
        await asyncio.gather(*service.tasks)
        assert (await service.job("owner", first["id"]))["status"] == "completed"
    baseline = (await service.history("owner", "starter"))[0]["revision"]
    original = b"The workshop closes at 17:00."

    async def append(work, _job, _raw, reference):
        page = work / "wiki/page.md"
        page.write_text(page.read_text() + f"\nThe workshop closes at 17:00. See [source](../{reference}).\n")

    service.runner = append
    job = await service.ingest("owner", "starter", "second.txt", base64.b64encode(original).decode())
    await asyncio.gather(*service.tasks)
    result = await service.job("owner", job["id"])
    assert result["status"] == "completed", result
    revision = (await service.history("owner", "starter"))[0]["revision"]
    assert revision == result["revision"] != baseline
    assert service.git.original(service.state.wiki("starter"), result["filed_path"]).read_bytes() == original


def test_new_broken_evidence_is_rejected_without_blocking_old_legacy_links():
    previous = {"wiki/page.md": "Legacy evidence: raw/missing.pdf\n"}
    validate_edits({"wiki/page.md": previous["wiki/page.md"] + "An unrelated correction.\n"}, previous, set())
    with pytest.raises(ContentError, match="does not resolve"):
        validate_edits({"wiki/page.md": previous["wiki/page.md"] + "Source: reference/new-missing.txt"},
                       previous, set())
    validate_edits({"wiki/topics.md": "# Topics\n\n- [Workshop](workshop.md)\n"}, {}, set(), "reference/source.txt")
    with pytest.raises(ContentError, match="needs an original"):
        validate_edits({"wiki/page.md": "The workshop opens at 18:00."}, {}, set(), "reference/source.txt")


@pytest.mark.parametrize("link", [
    "[[raw/example/image.png|Bar rendering reference]]",
    r"| ![[raw/example/image.png\|Bar rendering reference]] |",
    "[[../raw/example/image.png#View|reference/missing.txt]]",
    "![[raw/example/image.png#^detail]]",
    "[[reference/a%20b.txt|the original text]]",
])
def test_wiki_link_citations_resolve_targets_without_scanning_labels(link):
    available = {"raw/example/image.png", "reference/a b.txt"}
    citations = evidence(link, "wiki/page.md")
    assert len(citations) == 1 and set(citations) <= available
    validate_edits({"wiki/page.md": link}, {}, available, "reference/a b.txt")


def test_changed_alias_preserves_legacy_target_identity_but_new_target_still_refuses():
    previous = {"wiki/page.md": "[[raw/missing.png|Old label]]"}
    validate_edits({"wiki/page.md": "[[raw/missing.png|New label]]"}, previous, set())
    with pytest.raises(ContentError, match="raw/new.png"):
        validate_edits({"wiki/page.md": "[[raw/new.png|Old label]]"}, previous, set())
    assert evidence("`raw/literal|pipe.txt`", "wiki/page.md") == {"raw/literal|pipe.txt": 1}
    assert evidence("[[raw/literal%7Cpipe.txt|Label]]", "wiki/page.md") == {"raw/literal|pipe.txt": 1}


@pytest.mark.parametrize("citation", [
    "raw/nonexistent.txt", "`reference/missing`", "[source](../reference/missing)", "[[reference/missing]]",
    '<a href="raw/missing">scan</a>', '<img src="reference/missing">',
    '<p>Source: <a href="../reference/missing#page-2">scan</a></p>',
])
async def test_nonexistent_model_citation_never_publishes(service, citation):
    await service.create("owner", "starter", "Starter")
    baseline = (await service.history("owner", "starter"))[0]["revision"]

    async def broken(work, _job, raw, reference):
        (work / "wiki/page.md").write_text(
            f"The workshop uses reference/date/name. Sources: `{raw}`; `{reference}`; {citation}\n")

    service.runner = broken
    job = await service.ingest("owner", "starter", "source.txt", base64.b64encode(b"Opens at 09:30").decode())
    await asyncio.gather(*service.tasks)
    result = await service.job("owner", job["id"])
    assert result["status"] == "failed" and "citation does not resolve" in result["error"]
    missing = "raw/nonexistent.txt" if citation.startswith("raw/") else (
        "raw/missing" if 'href="raw/' in citation else "reference/missing")
    assert missing in result["error"]
    assert (await service.history("owner", "starter"))[0]["revision"] == baseline
    retained = service.settings.workspace_dir / job["id"]
    assert (retained / "raw/unfiled/source.txt").read_bytes() == b"Opens at 09:30"


@pytest.mark.parametrize("cite_overview", [False, True])
async def test_source_overview_needs_its_own_citation_even_with_a_cited_detail(service, cite_overview):
    await service.create("owner", "starter", "Starter")
    baseline = (await service.history("owner", "starter"))[0]["revision"]

    async def summarize(work, _job, raw, reference):
        citations = f"\n\nSources: `{raw}` and `{reference}`.\n"
        (work / "wiki/workshop.md").write_text("# Workshop\n\nThe workshop opens at 09:30." + citations)
        (work / "wiki/index.md").write_text(
            "# Starter\n\nThis wiki records the workshop opening time.\n\n"
            "- [Workshop](workshop.md) — opening time.\n" + (citations if cite_overview else "")
        )

    service.runner = summarize
    job = await service.ingest("owner", "starter", "source.txt", base64.b64encode(b"Opens at 09:30").decode())
    await asyncio.gather(*service.tasks)
    result = await service.job("owner", job["id"])
    tip = (await service.history("owner", "starter"))[0]["revision"]
    if cite_overview:
        assert result["status"] == "completed", result
        assert tip == result["revision"] != baseline
        overview = await service.read_page("owner", "starter", "wiki/index.md")
        assert f"`{result['filed_path']}`" in overview["content"]
        assert f"`reference/{job['id']}.txt`" in overview["content"]
    else:
        assert result["status"] == "failed"
        assert result["error"] == "Source-derived page wiki/index.md needs an original or reference citation."
        assert result["revision"] is None and tip == baseline
        retained = service.settings.workspace_dir / job["id"]
        assert (retained / "raw/unfiled/source.txt").read_bytes() == b"Opens at 09:30"
        assert (retained / "wiki/index.md").exists()


@pytest.mark.parametrize("citation", [
    "[rendering](../raw/room(final).png)",
    r"[rendering](../raw/room\(final\).png)",
    "[scan [final copy]](../raw/room(final).png)",
    "![rendering](../raw/room(final).png)",
    "[rendering][original]\n\n[original]: ../raw/room(final).png \"Original image\"",
    "[original]\n\n[original]: <../raw/room(final).png>",
    "[original][]\n\n[original]: ../raw/room(final).png",
])
def test_commonmark_destinations_resolve_the_complete_evidence_path(citation):
    path = "raw/room(final).png"
    assert evidence(citation, "wiki/page.md") == {path: 1}
    validate_edits({"wiki/page.md": "# Room\n\nThe room has a bar. " + citation}, {}, {path},
                   "reference/source.txt")
    with pytest.raises(ContentError, match=r"raw/room\(final\)\.png"):
        validate_edits({"wiki/page.md": citation}, {}, set(), "reference/source.txt")


def test_reference_destinations_decode_entities_and_ignore_unused_definitions():
    citation = ("[original][proof]\n\n[proof]: ../raw/final%20scan&amp;notes.pdf#page-2\n"
                "[unused]: ../raw/missing.pdf\n")
    assert evidence(citation, "wiki/page.md") == {"raw/final scan&notes.pdf": 1}


@pytest.mark.parametrize("citation", ["raw/_draft_.pdf", "raw/a*b*.pdf", "[[raw/_draft_.pdf|draft]]"])
def test_plain_and_wiki_filenames_keep_literal_emphasis_characters(citation):
    expected = "raw/a*b*.pdf" if "*" in citation else "raw/_draft_.pdf"
    assert evidence(citation, "wiki/page.md") == {expected: 1}


def test_changed_reference_label_preserves_broken_legacy_destination():
    previous = {"wiki/page.md": "[Old label][proof]\n\n[proof]: ../raw/missing(final).pdf\n"}
    changed = {"wiki/page.md": "[New label][proof]\n\n[proof]: ../raw/missing(final).pdf\n"}
    validate_edits(changed, previous, set())
    with pytest.raises(ContentError, match="does not resolve"):
        validate_edits({"wiki/page.md": changed["wiki/page.md"].replace("missing(final)", "new(final)")},
                       previous, set())


@pytest.mark.parametrize("label", ["raw/missing.pdf", "`raw/missing.pdf`", "[[raw/missing.pdf|label]]"])
def test_external_markdown_link_labels_are_not_evidence(label):
    text = f"The room has a bar. [{label}](https://example.com/proof)"
    assert evidence(text, "wiki/page.md") == {}
    with pytest.raises(ContentError, match="needs an original"):
        validate_edits({"wiki/page.md": text}, {}, set(), "reference/source.txt")


def test_reference_navigation_is_allowed_but_linked_prose_still_needs_evidence():
    navigation = "# Map\n\n- [Room][room]\n\n[room]: room(final).md\n"
    validate_edits({"wiki/index.md": navigation}, {}, set(), "reference/source.txt")
    with pytest.raises(ContentError, match="needs an original"):
        validate_edits({"wiki/index.md": navigation + "\nThe room has a bar."}, {}, set(), "reference/source.txt")


async def test_reference_evidence_links_publish_without_a_model_retry(service):
    await service.create("owner", "starter", "Starter")

    async def summarize(work, _job, raw, _reference):
        (work / "wiki/room.md").write_text(
            f"# Room\n\nThe room has a bar. [Original image][proof]\n\n[proof]: ../{raw}\n", encoding="utf-8")

    service.runner = summarize
    job = await service.ingest("owner", "starter", "room(final).txt", base64.b64encode(b"A bar.").decode())
    await asyncio.gather(*service.tasks)
    result = await service.job("owner", job["id"])
    assert result["status"] == "completed", result
    assert (await service.read_page("owner", "starter", "wiki/room.md"))["revision"] == result["revision"]
    assert service.git.read(service.git.repo("starter"), result["filed_path"]).startswith(
        b"version https://git-lfs.github.com/spec/v1\n")


@pytest.mark.parametrize("tag", ["script", "style"])
def test_svg_script_and_style_do_not_supply_or_trigger_citations(tag):
    uncited = f'Facts.\n\n<svg xmlns="http://www.w3.org/2000/svg"><{tag}>raw/doc.pdf</{tag}></svg>'
    assert evidence(uncited, "wiki/page.md") == {}
    with pytest.raises(ContentError, match="needs an original"):
        validate_edits({"wiki/page.md": uncited}, {}, {"raw/doc.pdf"}, "reference/doc.md")

    cited = (
        f'Facts. Source: `raw/doc.pdf`.\n\n'
        f'<svg xmlns="http://www.w3.org/2000/svg"><{tag}>raw/missing.pdf</{tag}></svg>'
    )
    validate_edits({"wiki/page.md": cited}, {}, {"raw/doc.pdf"}, "reference/doc.md")
