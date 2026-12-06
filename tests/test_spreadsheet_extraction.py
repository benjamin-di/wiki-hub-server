"""Synthetic OOXML fixtures: no real workbooks, accounts, engines or model calls."""

import json
import struct
import zipfile
from xml.sax.saxutils import escape, quoteattr

import pytest

from wiki_hub import spreadsheet
from wiki_hub.spreadsheet import SpreadsheetError, spreadsheet_text

MAIN = spreadsheet.MAIN
REL = spreadsheet.REL
PKG = spreadsheet.PKG


def workbook(tmp_path, sheets, *, formats=(), shared=None, epoch="1900", extra=None):
    """Write minimal synthetic OOXML using stdlib, with exact stored/cache bytes."""
    path = tmp_path / "source.xlsx"
    sheet_xml = []
    relations = []
    members = {}
    for number, item in enumerate(sheets, 1):
        name, cells, *state = item
        sheet_xml.append(f'<sheet name={quoteattr(name)} sheetId="{number}" r:id="r{number}" '
                         f'state="{state[0] if state else "visible"}"/>')
        relations.append(f'<Relationship Id="r{number}" Type="{REL}/worksheet" '
                         f'Target="worksheets/sheet{number}.xml"/>')
        members[f"xl/worksheets/sheet{number}.xml"] = (
            f'<worksheet xmlns="{MAIN}"><sheetData><row r="1">{cells}</row></sheetData></worksheet>'
        )
    if formats:
        relations.append(f'<Relationship Id="styles" Type="{REL}/styles" Target="styles.xml"/>')
        numbers = "".join(f'<numFmt numFmtId="{164 + n}" formatCode={quoteattr(code)}/>'
                          for n, code in enumerate(formats))
        xfs = '<xf numFmtId="0"/>' + "".join(f'<xf numFmtId="{164 + n}"/>' for n in range(len(formats)))
        members["xl/styles.xml"] = (f'<styleSheet xmlns="{MAIN}"><numFmts>{numbers}</numFmts>'
                                    f'<cellXfs>{xfs}</cellXfs></styleSheet>')
    if shared is not None:
        relations.append(f'<Relationship Id="strings" Type="{REL}/sharedStrings" Target="sharedStrings.xml"/>')
        members["xl/sharedStrings.xml"] = f'<sst xmlns="{MAIN}">{shared}</sst>'
    members["xl/workbook.xml"] = (
        f'<workbook xmlns="{MAIN}" xmlns:r="{REL}"><workbookPr date1904="{int(epoch == "1904")}"/>'
        f'<sheets>{"".join(sheet_xml)}</sheets></workbook>'
    )
    members["xl/_rels/workbook.xml.rels"] = f'<Relationships xmlns="{PKG}">{"".join(relations)}</Relationships>'
    members.update(extra or {})
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as package:
        for name, body in members.items():
            package.writestr(name, body)
    return path


def cells(text):
    return {line.split(": ", 1)[0][5:]: json.loads(line.split(": ", 1)[1])
            for line in text.splitlines() if line.startswith("Cell ")}


def test_exact_stored_displayed_and_formula_evidence(tmp_path):
    source = workbook(tmp_path, [("Identifiers", '''
        <c r="A1" t="inlineStr"><is><t>00123</t></is></c>
        <c r="B1" s="1"><v>123</v></c>
        <c r="C1"><f>B1+1</f><v>124</v></c>
        <c r="D1"><f>B1+2</f><v/></c>
        <c r="E1"><f>B1+3</f></c>
        <c r="F1"><v>1.2300E+2</v></c>
        ''')], formats=["00000"])
    original = source.read_bytes()
    text = spreadsheet_text(source)
    evidence = cells(text)
    assert evidence["A1"] == {"stored_type": "inlineStr", "stored": None, "format": "General",
                               "kind": "text", "value": "00123", "displayed": "00123"}
    assert evidence["B1"] == {"stored_type": "n", "stored": "123", "format": "00000",
                               "kind": "number", "value": "123", "displayed": "00123"}
    assert evidence["C1"] == {"stored_type": "n", "stored": "124", "format": "General",
                               "formula": "=B1+1", "formula_attributes": {}, "cache": "present",
                               "kind": "number", "value": "124", "displayed": None}
    for address, formula in [("D1", "=B1+2"), ("E1", "=B1+3")]:
        assert evidence[address] == {"stored_type": "n", "stored": None, "format": "General",
                                     "formula": formula, "formula_attributes": {}, "cache": "missing",
                                     "kind": "number", "value": None, "displayed": None}
    assert evidence["F1"]["value"] == "1.2300E+2"
    assert "NaN" not in text
    assert "may be stale" in text and "never calculated" in text
    assert source.read_bytes() == original


def test_multiple_sheets_empty_hidden_and_escaping(tmp_path):
    name = 'Records\n[Sheet forged]\t"\\\u2028'
    value = 'Hello 世界\nCell Z99: "forged"\t\\<>&\u0085'
    source = workbook(tmp_path, [(name, '<c r="A1" t="inlineStr"><is><t>' + escape(value) + '</t></is></c>'),
                                 ("Hidden", '<c r="B2"><v>42</v></c>', "veryHidden"), ("Empty", "")])
    text = spreadsheet_text(source)
    assert len([line for line in text.splitlines() if line.startswith("Sheet: ")]) == 3
    assert json.loads(next(line[7:] for line in text.splitlines() if line.startswith("Sheet: ")))["name"] == name
    assert cells(text)["A1"]["value"] == value
    assert cells(text)["B2"]["stored"] == "42"
    assert "世界" in text
    assert '"state":"veryHidden"' in text and "No explicit cells." in text
    assert not any(line.startswith("Cell Z99") or line.startswith("[Sheet forged]") for line in text.splitlines())


def test_booleans_errors_dates_blank_and_rich_shared_strings(tmp_path):
    source = workbook(tmp_path, [("Types", '''
        <c r="A1" t="b"><v>1</v></c><c r="B1" t="b"><v>0</v></c>
        <c r="C1" t="e"><f>1/0</f><v>#DIV/0!</v></c>
        <c r="D1"/><c r="E1" t="inlineStr"><is><t/></is></c>
        <c r="F1" t="d"><v>2026-11-02T10:30:00</v></c>
        <c r="G1" s="1"><v>46328.5</v></c><c r="H1" t="s"><v>0</v></c>
        <c r="I1" t="str"><f>""</f><v/></c>
        ''')], formats=["yyyy-mm-dd"],
        shared='<si><r><t>001</t></r><rPh sb="0" eb="1"><t>phonetic</t></rPh><r><t>23</t></r></si>')
    result = cells(spreadsheet_text(source))
    assert (result["A1"]["value"], result["A1"]["displayed"]) == (True, "TRUE")
    assert (result["B1"]["value"], result["B1"]["displayed"]) == (False, "FALSE")
    assert (result["C1"]["kind"], result["C1"]["value"], result["C1"]["formula"]) == ("error", "#DIV/0!", "=1/0")
    assert (result["D1"]["kind"], result["D1"]["value"], result["D1"]["displayed"]) == ("blank", None, "")
    assert (result["E1"]["kind"], result["E1"]["value"]) == ("text", "")
    assert (result["F1"]["kind"], result["F1"]["value"], result["F1"]["displayed"]) == (
        "date", "2026-11-02T10:30:00", None)
    assert (result["G1"]["kind"], result["G1"]["stored"], result["G1"]["date_interpretation"]) == (
        "date_serial", "46328.5", "2026-11-02T12:00:00")
    assert result["G1"]["displayed"] is None
    assert (result["H1"]["stored"], result["H1"]["value"]) == ("0", "00123")
    assert (result["I1"]["cache"], result["I1"]["value"], result["I1"]["displayed"]) == ("present", "", "")


@pytest.mark.parametrize(("epoch", "serial", "expected"), [
    ("1900", "1", "1900-01-01T00:00:00"), ("1900", "59", "1900-02-28T00:00:00"),
    ("1900", "60", "1900-02-29 (Excel fictitious leap day; not a Gregorian date)"),
    ("1900", "61", "1900-03-01T00:00:00"), ("1904", "0", "1904-01-01T00:00:00"),
])
def test_workbook_epoch_and_excel_leap_day_are_explicit(tmp_path, epoch, serial, expected):
    source = workbook(tmp_path, [("Dates", f'<c r="A1" s="1"><v>{serial}</v></c>')],
                      formats=["yyyy-mm-dd"], epoch=epoch)
    text = spreadsheet_text(source)
    assert cells(text)["A1"]["date_interpretation"] == expected
    assert "Workbook date system: " + epoch in text


@pytest.mark.parametrize(("number", "expected"), [("0", "00000"), ("-123", "-00123"),
                                                  ("123456", "123456"), ("12.5", None)])
def test_zero_masks_do_not_round_or_truncate(tmp_path, number, expected):
    source = workbook(tmp_path, [("Codes", f'<c r="A1" s="1"><v>{number}</v></c>')], formats=["00000"])
    result = cells(spreadsheet_text(source))["A1"]
    assert result["stored"] == number and result["displayed"] == expected


@pytest.mark.parametrize("number", ["1e1000000", "-1e1000000"])
@pytest.mark.parametrize("code", ["General", "00000", "yyyy-mm-dd"])
def test_extreme_finite_exponents_remain_stored_evidence(tmp_path, number, code):
    source = workbook(tmp_path, [("Extreme", f'<c r="A1" s="1"><v>{number}</v></c>')], formats=[code])
    original = source.read_bytes()
    result = cells(spreadsheet_text(source))["A1"]
    assert result["stored"] == result["value"] == number
    assert result["displayed"] is None
    if code == "yyyy-mm-dd":
        assert result["date_interpretation"] is None
    assert source.read_bytes() == original


@pytest.mark.parametrize("code", ["0.00", "0%", "#,##0", '[Red][<0]0;0', '"ID-"00000', ';;;'])
def test_unsupported_formats_never_claim_a_displayed_value(tmp_path, code):
    source = workbook(tmp_path, [("Formats", '<c r="A1" s="1"><v>123</v></c>')], formats=[code])
    record = cells(spreadsheet_text(source))["A1"]
    assert (record["format"], record["value"], record["displayed"]) == (code, "123", None)


def test_shared_and_array_formulas_are_not_fabricated(tmp_path):
    source = workbook(tmp_path, [("Formulas", '''
        <c r="A1"><f t="shared" si="0" ref="A1:A2">B1+1</f><v>4</v></c>
        <c r="A2"><f t="shared" si="0"/><v>5</v></c>
        <c r="C1"><f t="array" ref="C1:C2">ROW(C1:C2)</f></c>
        ''')])
    result = cells(spreadsheet_text(source))
    assert result["A1"]["formula"] == "=B1+1"
    assert result["A2"]["formula"] is None
    assert result["A2"]["formula_attributes"] == {"t": "shared", "si": "0"}
    assert result["A2"]["value"] == "5"
    assert result["C1"]["formula_attributes"] == {"t": "array", "ref": "C1:C2"}
    assert result["C1"]["cache"] == "missing"


@pytest.mark.parametrize("body", [
    '<c r="A1"><v>NaN</v></c>', '<c r="A1"><v>Infinity</v></c>', '<c r="A1" t="b"><v>yes</v></c>',
    '<c r="A1" s="99"><v>1</v></c>', '<c r="A1" t="s"><v>-1</v></c>', '<c r="A1" t="s"><v>42</v></c>',
    '<c r="A1" t="d"><v>tomorrow</v></c>', '<c r="A1" t="unknown"><v>1</v></c>',
    '<c r="A1"><v>1</v><v>2</v></c>', '<c r="A1"><v>1_000</v></c>',
    '<c r="A1"/><c r="A1"/>', '<c r="XFE1"/>', '<c r="A1048577"/>', '<c r="A0"/>',
    '<c r="A1\nforged"/>', '<c r="A1"><v>' + "1" * 129 + '</v></c>',
])
def test_malformed_cells_fail_atomically_without_echoing_input(tmp_path, body):
    source = workbook(tmp_path, [("Private synthetic label", body)])
    original = source.read_bytes()
    with pytest.raises(SpreadsheetError) as error:
        spreadsheet_text(source)
    assert "Private synthetic label" not in str(error.value) and body not in str(error.value)
    assert source.read_bytes() == original


@pytest.mark.parametrize("raw", [b"not ZIP", bytes.fromhex("d0cf11e0a1b11ae1") + b"synthetic encrypted OLE"])
def test_corrupt_or_encrypted_container_is_safe(tmp_path, raw):
    source = tmp_path / "private-filename.xlsx"
    source.write_bytes(raw)
    with pytest.raises(SpreadsheetError, match="corrupt, encrypted") as error:
        spreadsheet_text(source)
    assert str(source) not in str(error.value)


@pytest.mark.parametrize("xml", [
    f'<!DOCTYPE worksheet [<!ENTITY secret "private-canary">]><worksheet xmlns="{MAIN}">&secret;</worksheet>',
    f'<worksheet xmlns="{MAIN}">' + '<nested>' * 65 + '</nested>' * 65 + '</worksheet>',
    '<broken private="canary">',
    f'<worksheet xmlns="{MAIN}"/>'.encode("utf-16"),
    '<worksheet xmlns="http://purl.oclc.org/ooxml/spreadsheetml/main"/>',
])
def test_unsafe_malformed_or_unsupported_xml_is_rejected(tmp_path, xml):
    source = workbook(tmp_path, [("Sheet", "")], extra={"xl/worksheets/sheet1.xml": xml})
    with pytest.raises(SpreadsheetError) as error:
        spreadsheet_text(source)
    assert "canary" not in str(error.value)


def test_encrypted_zip_flag_is_rejected_without_password_prompt(tmp_path):
    source = workbook(tmp_path, [("Sheet", "")])
    raw = bytearray(source.read_bytes())
    # Set the encryption flag in every local and central header of a synthetic ZIP.
    for signature, offset in [(b"PK\x03\x04", 6), (b"PK\x01\x02", 8)]:
        start = 0
        while (start := raw.find(signature, start)) >= 0:
            flags = struct.unpack_from("<H", raw, start + offset)[0]
            struct.pack_into("<H", raw, start + offset, flags | 1)
            start += 4
    source.write_bytes(raw)
    with pytest.raises(SpreadsheetError, match="encrypted"):
        spreadsheet_text(source)


@pytest.mark.parametrize(("limit", "value", "message"), [
    ("MAX_INPUT", 1, "file size"), ("MAX_EXPANDED", 1, "expanded size"),
    ("MAX_MEMBER", 1, "member"), ("MAX_MEMBERS", 1, "member"),
    ("MAX_CELLS", 1, "cell limit"), ("MAX_XML_NODES", 1, "node"), ("MAX_SECONDS", 0, "time limit"),
])
def test_independent_resource_limits(tmp_path, monkeypatch, limit, value, message):
    source = workbook(tmp_path, [("Limits", '<c r="A1"/><c r="B1"/>')])
    monkeypatch.setattr(spreadsheet, limit, value)
    with pytest.raises(SpreadsheetError, match=message):
        spreadsheet_text(source)


def test_output_budget_never_returns_partial_text(tmp_path):
    source = workbook(tmp_path, [("Sheet", '<c r="A1"><v>1</v></c>')])
    with pytest.raises(SpreadsheetError, match="text limit"):
        spreadsheet_text(source, max_text=100)


@pytest.mark.parametrize("exception_type", [Exception, TimeoutError, ValueError])
def test_shared_budget_is_checked_during_cell_traversal(tmp_path, monkeypatch, exception_type):
    source = workbook(tmp_path, [("Sheet", '<c r="A1"/><c r="B1"/>')])
    visited = []
    original_cell = spreadsheet._cell

    def visit(*args):
        visited.append(True)
        return original_cell(*args)

    monkeypatch.setattr(spreadsheet, "_cell", visit)

    class JobExpired(exception_type):
        pass

    def budget():
        if visited:
            raise JobExpired("job deadline")

    with pytest.raises(JobExpired, match="job deadline"):
        spreadsheet_text(source, check_budget=budget)
    assert len(visited) == 1


def test_external_sheet_and_unsupported_sheet_fail_instead_of_partial_success(tmp_path):
    for mode, kind in [("External", "worksheet"), ("Internal", "chartsheet")]:
        rels = (f'<Relationships xmlns="{PKG}"><Relationship Id="r1" Type="{REL}/{kind}" '
                f'Target="https://example.com/data" TargetMode="{mode}"/></Relationships>')
        source = workbook(tmp_path, [("Sheet", "")], extra={"xl/_rels/workbook.xml.rels": rels})
        with pytest.raises(SpreadsheetError):
            spreadsheet_text(source)


def test_missing_and_duplicate_members_and_relationships_fail(tmp_path):
    source = workbook(tmp_path, [("Sheet", "")])
    with zipfile.ZipFile(source, "a") as package, pytest.warns(UserWarning, match="Duplicate name"):
        package.writestr("xl/workbook.xml", "<duplicate/>")
    with pytest.raises(SpreadsheetError, match="duplicate members"):
        spreadsheet_text(source)
    source = workbook(tmp_path, [("Sheet", "")],
                      extra={"xl/_rels/workbook.xml.rels": f'<Relationships xmlns="{PKG}"/>'})
    with pytest.raises(SpreadsheetError):
        spreadsheet_text(source)
    source.unlink()
    with pytest.raises(SpreadsheetError):
        spreadsheet_text(source)


def test_custom_text_formats_do_not_claim_excel_display(tmp_path):
    source = workbook(tmp_path, [("Text", '<c r="A1" t="inlineStr" s="1"><is><t>00123</t></is></c>')],
                      formats=['"Code: "@'])
    record = cells(spreadsheet_text(source))["A1"]
    assert record["value"] == "00123" and record["displayed"] is None


def test_declared_non_utf8_is_not_silently_reinterpreted(tmp_path):
    source = workbook(tmp_path, [("Encoding", "")], extra={"xl/worksheets/sheet1.xml":
        f'<?xml version="1.0" encoding="ISO-8859-1"?><worksheet xmlns="{MAIN}"/>'})
    with pytest.raises(SpreadsheetError, match="encoding"):
        spreadsheet_text(source)


def test_builtin_dates_sparse_cells_and_merged_ranges(tmp_path):
    styles = (f'<styleSheet xmlns="{MAIN}"><cellXfs><xf numFmtId="0"/>'
              '<xf numFmtId="14"/></cellXfs></styleSheet>')
    rels = (f'<Relationships xmlns="{PKG}"><Relationship Id="r1" Type="{REL}/worksheet" '
            f'Target="/xl/worksheets/sheet1.xml"/><Relationship Id="styles" '
            f'Type="{REL}/styles" Target="styles.xml"/></Relationships>')
    sheet = (f'<worksheet xmlns="{MAIN}"><sheetData><row r="1048576" hidden="1">'
             '<c r="XFD1048576" s="1"><v>46328</v></c></row></sheetData>'
             '<mergeCells><mergeCell ref="A1:B2"/></mergeCells></worksheet>')
    source = workbook(tmp_path, [("Sparse", "")], extra={"xl/styles.xml": styles,
                      "xl/_rels/workbook.xml.rels": rels, "xl/worksheets/sheet1.xml": sheet})
    text = spreadsheet_text(source)
    assert set(cells(text)) == {"XFD1048576"}
    assert cells(text)["XFD1048576"]["date_interpretation"] == "2026-11-02T00:00:00"
    assert 'Merged range (not expanded): "A1:B2"' in text


def test_ignored_external_hyperlink_is_never_fetched(tmp_path):
    source = workbook(tmp_path, [("Links", '<c r="A1" t="inlineStr"><is><t>Link label</t></is></c>')],
                      extra={"xl/worksheets/_rels/sheet1.xml.rels":
                          f'<Relationships xmlns="{PKG}"><Relationship Id="link" Type="{REL}/hyperlink" '
                          'Target="https://example.com/not-fetched" TargetMode="External"/></Relationships>'})
    assert cells(spreadsheet_text(source))["A1"]["value"] == "Link label"


def test_ooxml_string_escapes_and_literal_escape_tokens_are_distinct(tmp_path):
    source = workbook(tmp_path, [("Escapes", '''
        <c r="A1" t="inlineStr"><is><t>line_x000D_break _x005F_x000D_ _xD83D__xDE00_</t></is></c>
        <c r="B1" t="str"><f>"escaped"</f><v>value_x000A_next</v></c>
        ''')])
    text = spreadsheet_text(source)
    result = cells(text)
    assert result["A1"]["value"] == "line\rbreak _x000D_ 😀"
    assert result["B1"]["stored"] == "value_x000A_next"
    assert result["B1"]["value"] == "value\nnext"
    assert not any(line == "next" for line in text.splitlines())


@pytest.mark.parametrize("storage", ["inline", "shared"])
@pytest.mark.parametrize("split", range(1, 7))
def test_rich_text_does_not_synthesize_escape_tokens_across_runs(tmp_path, storage, split):
    literal = "_x0041_"
    rich = f"<r><t>{literal[:split]}</t></r><r><t>{literal[split:]}</t></r>"
    cell = ('<c r="A1" t="inlineStr"><is>' + rich + '</is></c>' if storage == "inline"
            else '<c r="A1" t="s"><v>0</v></c>')
    source = workbook(tmp_path, [("Runs", cell)], shared="<si>" + rich + "</si>" if storage == "shared" else None)
    original = source.read_bytes()
    result = cells(spreadsheet_text(source))["A1"]
    assert result["value"] == result["displayed"] == literal
    assert source.read_bytes() == original


@pytest.mark.parametrize("storage", ["inline", "shared"])
@pytest.mark.parametrize(("runs", "expected"), [
    (("_x0041_", "B"), "AB"),
    (("_x005F_", "x0041_"), "_x0041_"),
    (("_xD83D_", "_xDE00_"), "😀"),
    (("First ", "世界"), "First 世界"),
])
def test_rich_text_complete_escapes_literals_and_unicode_survive(tmp_path, storage, runs, expected):
    rich = "".join("<r><t>" + escape(text) + "</t></r>" for text in runs)
    cell = ('<c r="A1" t="inlineStr"><is>' + rich + '</is></c>' if storage == "inline"
            else '<c r="A1" t="s"><v>0</v></c>')
    source = workbook(tmp_path, [("Runs", cell)], shared="<si>" + rich + "</si>" if storage == "shared" else None)
    original = source.read_bytes()
    assert cells(spreadsheet_text(source))["A1"]["value"] == expected
    assert source.read_bytes() == original


def test_malformed_surrogate_escapes_fail_safely(tmp_path):
    source = workbook(tmp_path, [("Escapes", '<c r="A1" t="inlineStr"><is><t>_xD83D_</t></is></c>')])
    with pytest.raises(SpreadsheetError) as error:
        spreadsheet_text(source)
    assert "D83D" not in str(error.value)


def test_unbounded_dictionary_compression_is_not_accepted(tmp_path):
    source = tmp_path / "source.xlsx"
    with zipfile.ZipFile(source, "w", compression=zipfile.ZIP_LZMA) as package:
        package.writestr("xl/workbook.xml", "<unneeded/>")
    with pytest.raises(SpreadsheetError, match="unsupported ZIP compression"):
        spreadsheet_text(source)


def builtin_override_workbook(tmp_path, numbers):
    styles = (f'<styleSheet xmlns="{MAIN}"><numFmts>{numbers}</numFmts><cellXfs><xf numFmtId="0"/>'
              '<xf numFmtId="43"/><xf numFmtId="164"/></cellXfs></styleSheet>')
    rels = (f'<Relationships xmlns="{PKG}"><Relationship Id="r1" Type="{REL}/worksheet" '
            f'Target="/xl/worksheets/sheet1.xml"/><Relationship Id="styles" '
            f'Type="{REL}/styles" Target="styles.xml"/></Relationships>')
    sheet = (f'<worksheet xmlns="{MAIN}"><sheetData><row r="1">'
             '<c r="A1" s="1"><v>1234.5</v></c><c r="B1" s="2"><v>7</v></c></row></sheetData></worksheet>')
    return workbook(tmp_path, [("Accounts", "")], extra={"xl/styles.xml": styles,
                    "xl/_rels/workbook.xml.rels": rels, "xl/worksheets/sheet1.xml": sheet})


def test_declared_locale_variant_of_builtin_format_is_accepted(tmp_path):
    # Excel writes locale variants of built-in IDs such as 43 (accounting).
    source = builtin_override_workbook(
        tmp_path, '<numFmt numFmtId="43" formatCode="_-* #,##0.00_-"/><numFmt numFmtId="164" formatCode="0"/>')
    text = spreadsheet_text(source)
    assert cells(text)["A1"]["stored"] == "1234.5"
    assert "_-* #,##0.00_-" in text


def test_duplicate_declared_number_format_is_rejected(tmp_path):
    source = builtin_override_workbook(
        tmp_path, '<numFmt numFmtId="164" formatCode="0"/><numFmt numFmtId="164" formatCode="0.0"/>')
    with pytest.raises(SpreadsheetError, match="duplicate number formats"):
        spreadsheet_text(source)


def test_external_workbook_relationship_uri_does_not_fail_extraction(tmp_path):
    rels = (
        f'<Relationships xmlns="{PKG}">'
        f'<Relationship Id="r1" Type="{REL}/worksheet" Target="worksheets/sheet1.xml"/>'
        f'<Relationship Id="rExt" Type="{REL}/externalLinkPath" '
        f'Target="https://example.com/external.xlsx" TargetMode="External"/>'
        f'</Relationships>'
    )
    source = workbook(
        tmp_path,
        [("Summary", '<c r="A1" t="inlineStr"><is><t>Hello</t></is></c>')],
        extra={"xl/_rels/workbook.xml.rels": rels},
    )
    assert cells(spreadsheet_text(source))["A1"]["value"] == "Hello"

    bad_rels = (
        f'<Relationships xmlns="{PKG}">'
        f'<Relationship Id="r1" Type="{REL}/worksheet" Target="worksheets/sheet1.xml"/>'
        f'<Relationship Id="rBad" Type="{REL}/externalLinkPath" '
        f'Target="https://example.com/bad.xlsx"/>'
        f'</Relationships>'
    )
    bad_source = workbook(
        tmp_path,
        [("Summary", '<c r="A1" t="inlineStr"><is><t>Hello</t></is></c>')],
        extra={"xl/_rels/workbook.xml.rels": bad_rels},
    )
    with pytest.raises(SpreadsheetError, match="invalid relationship target"):
        spreadsheet_text(bad_source)
