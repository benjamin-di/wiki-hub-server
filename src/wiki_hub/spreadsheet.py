"""Read-only, bounded XLSX evidence extraction; never evaluate workbook formulas.

The adapter should translate SpreadsheetError to extraction.ExtractionError.
Only the standard library is used, including for synthetic-fixture tests.
"""

import io
import json
import posixpath
import re
import time
import zipfile
import zlib
from collections.abc import Callable
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from xml.etree import ElementTree as ET

MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PKG = "http://schemas.openxmlformats.org/package/2006/relationships"
MAX_INPUT = 20_000_000
MAX_EXPANDED = 32_000_000
MAX_MEMBER = 8_000_000
MAX_MEMBERS = 2_000
MAX_CELLS = 100_000
MAX_XML_NODES = 100_000
MAX_SECONDS = 120
BUILTINS = {
    0: "General", 1: "0", 2: "0.00", 3: "#,##0", 4: "#,##0.00", 9: "0%", 10: "0.00%",
    11: "0.00E+00", 12: "# ?/?", 13: "# ??/??", 14: "mm-dd-yy", 15: "d-mmm-yy", 16: "d-mmm",
    17: "mmm-yy", 18: "h:mm AM/PM", 19: "h:mm:ss AM/PM", 20: "h:mm", 21: "h:mm:ss",
    22: "m/d/yy h:mm", 45: "mm:ss", 46: "[h]:mm:ss", 47: "mmss.0", 48: "##0.0E+0", 49: "@",
}
DATE_FORMATS = {"yyyy-mm-dd", "yyyy-mm-dd hh:mm:ss", "yyyy-mm-dd h:mm:ss", "yyyy/mm/dd"}
BANNER = (
    "Extraction: XLSX cell evidence; verify against the preserved native original.\n"
    "Stored XML values, typed values, number formats and formulas are separate. Formula caches may be stale; "
    "missing caches are null, never calculated. Displayed text is supported only for text with General/@ formats, "
    "boolean, error, blank and integer zero masks; null displayed means unavailable, including General numbers "
    "and date formats. "
    "Date interpretations use the workbook epoch, not locale rendering. Explicit blank cells are listed; "
    "absent cells are not expanded.\n"
    "Rendering is incomplete: no layout, charts, images, comments, hyperlinks, conditional/row/column formatting, "
    "base-style inheritance, merged-cell expansion, formula translation or recalculation. "
    "Hidden sheets/rows/cells are included. "
    "Shared/array/data-table formula metadata is retained without expanding results. "
    "Only transitional UTF-8 SpreadsheetML worksheets are supported; other sheet types fail. "
    "Source strings are JSON-escaped on single lines.\n"
)


class SpreadsheetError(ValueError):
    """Safe operational error: no source text, paths or underlying parser details."""


class _BudgetAbort(Exception):
    def __init__(self, original):
        self.original = original


def _quoted(value):
    # Keep multilingual text searchable, but never let source text forge a new line.
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    for code in (*range(0x7F, 0xA0), 0x2028, 0x2029, *range(0x202A, 0x202F), *range(0x2066, 0x206A)):
        text = text.replace(chr(code), f"\\u{code:04x}")
    return text


class _Reader:
    def __init__(self, package, check):
        self.package = package
        self.check = check
        infos = package.infolist()
        if len(infos) > MAX_MEMBERS or sum(info.file_size for info in infos) > MAX_EXPANDED:
            raise SpreadsheetError("XLSX package exceeds the expanded size or member limit.")
        self.names = set()
        for info in infos:
            check()
            if info.filename in self.names or info.flag_bits & 1:
                raise SpreadsheetError("XLSX has duplicate members or encrypted content; provide an unlocked copy.")
            if info.compress_type not in {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED}:
                raise SpreadsheetError("XLSX uses unsupported ZIP compression; use stored or deflated members.")
            if info.file_size > MAX_MEMBER:
                raise SpreadsheetError("XLSX member exceeds the expanded size limit.")
            self.names.add(info.filename)

    def xml(self, name, expected):
        self.check()
        if name not in self.names:
            raise SpreadsheetError("XLSX is missing a required package member.")
        with self.package.open(name) as member:
            raw = member.read(MAX_MEMBER + 1)
        if len(raw) > MAX_MEMBER:
            raise SpreadsheetError("XLSX member exceeds the expanded size limit.")
        text = raw.decode("utf-8-sig")
        declaration = re.match(r"\s*<\?xml\s+[^?]*encoding\s*=\s*['\"]([^'\"]+)['\"]", text, re.I)
        if declaration and declaration[1].lower() not in {"utf-8", "utf8"}:
            raise SpreadsheetError("XLSX XML encoding is unsupported; provide a UTF-8 copy.")
        if "\x00" in text or re.search(r"<!\s*(?:DOCTYPE|ENTITY)\b", text, re.I):
            raise SpreadsheetError("XLSX XML encoding or document declarations are unsupported.")
        parser = ET.XMLPullParser(events=("start", "end"))
        root = None
        count = depth = 0
        for start in range(0, len(text), 16_384):
            self.check()
            parser.feed(text[start:start + 16_384])
            for event, element in parser.read_events():
                if event == "start":
                    root = element if root is None else root
                    count += 1
                    depth += 1
                    if count > MAX_XML_NODES or depth > 64:
                        raise SpreadsheetError("XLSX XML exceeds the node or nesting limit.")
                else:
                    depth -= 1
        parser.close()
        if root is None or root.tag != expected:
            raise SpreadsheetError("XLSX package uses an invalid or unsupported XML structure.")
        return root

    def relationships(self):
        root = self.xml("xl/_rels/workbook.xml.rels", f"{{{PKG}}}Relationships")
        result = {}
        for rel in root:
            identifier = rel.attrib["Id"]
            if identifier in result:
                raise SpreadsheetError("XLSX has duplicate relationship identifiers.")
            target = rel.attrib["Target"]
            mode = rel.get("TargetMode", "Internal")
            path = posixpath.normpath(target.lstrip("/") if target.startswith("/") else "xl/" + target)
            if mode == "Internal" and ("\\" in target or path.startswith("../") or ":" in path):
                raise SpreadsheetError("XLSX contains an invalid relationship target.")
            result[identifier] = (rel.attrib["Type"], path, mode)
        return result


def _xstring(text):
    return _xstrings((text,))


def _xstrings(texts):
    # One pass preserves escaped literal tokens (_x005F_x000D_ -> _x000D_).
    # Decode each ST_Xstring separately: concatenating rich-text runs first
    # could invent an escape from literal fragments in adjacent elements.
    decoded = "".join(re.sub(r"_x([0-9a-fA-F]{4})_", lambda match: chr(int(match[1], 16)), text)
                      for text in texts)
    # OOXML can encode a non-BMP character as two UTF-16 escape tokens.
    return decoded.encode("utf-16", "surrogatepass").decode("utf-16")


def _rich_text(element):
    # Ignore phonetic annotations; retain all ordinary rich-text runs in order.
    return _xstrings(node.text or "" for child in element
                     for node in ([child] if child.tag == f"{{{MAIN}}}t" else child.findall(f"{{{MAIN}}}t"))
                     if child.tag in {f"{{{MAIN}}}t", f"{{{MAIN}}}r"})


def _styles(reader, relationships):
    found = []
    for kind, path, mode in relationships.values():
        if kind == REL + "/styles":
            if mode != "Internal":
                raise SpreadsheetError("XLSX contains unsupported external styles.")
            found.append(path)
    if not found:
        return [(0, "General")]
    if len(found) != 1:
        raise SpreadsheetError("XLSX contains ambiguous styles.")
    root = reader.xml(found[0], f"{{{MAIN}}}styleSheet")
    formats = dict(BUILTINS)
    declared = set()
    for item in root.findall(f"{{{MAIN}}}numFmts/{{{MAIN}}}numFmt"):
        identifier = int(item.attrib["numFmtId"])
        # Excel declares locale variants of built-in IDs (e.g. 43, accounting);
        # the declared code then governs display, as in Excel.
        if identifier < 0 or identifier in declared:
            raise SpreadsheetError("XLSX contains invalid or duplicate number formats.")
        declared.add(identifier)
        formats[identifier] = item.attrib["formatCode"]
    result = []
    for item in root.findall(f"{{{MAIN}}}cellXfs/{{{MAIN}}}xf"):
        identifier = int(item.get("numFmtId", "0"))
        if identifier < 0 or (identifier >= 164 and identifier not in formats):
            raise SpreadsheetError("XLSX references an unknown number format.")
        result.append((identifier, formats.get(identifier, f"builtin:{identifier} (locale dependent)")))
    return result or [(0, "General")]


def _serial_date(raw, epoch):
    number = Decimal(raw)
    if number.copy_abs() > 3_000_000:
        return None  # Preserve the number even when outside the datetime range.
    days = int(number // 1)
    if epoch == "1900" and days == 60:
        return "1900-02-29 (Excel fictitious leap day; not a Gregorian date)"
    base = datetime(1904, 1, 1) if epoch == "1904" else datetime(1899, 12, 31)
    if epoch == "1900" and number >= 60:
        number -= 1
    try:
        return (base + timedelta(microseconds=int(number * 86_400_000_000))).isoformat()
    except OverflowError:
        return None


def _cell(cell, strings, styles, epoch):
    for tag in ("v", "f", "is"):
        if len(cell.findall(f"{{{MAIN}}}{tag}")) > 1:
            raise SpreadsheetError("XLSX contains duplicate cell value or formula elements.")
    stored_type = cell.get("t", "n")
    style = int(cell.get("s", "0"))
    if not 0 <= style < len(styles):
        raise SpreadsheetError("XLSX references an invalid cell style.")
    format_id, format_code = styles[style]
    node = cell.find(f"{{{MAIN}}}v")
    stored = None if node is None else node.text
    formula = cell.find(f"{{{MAIN}}}f")
    record = {"stored_type": stored_type, "stored": stored, "format": format_code}
    if formula is not None:
        record["formula"] = "=" + formula.text if formula.text is not None else None
        record["formula_attributes"] = dict(formula.attrib)
        record["cache"] = "missing" if node is None or (stored is None and stored_type != "str") else "present"
    displayed = None
    value = stored
    kind = "number"
    if stored_type == "inlineStr":
        inline = cell.find(f"{{{MAIN}}}is")
        if inline is None or formula is not None:
            raise SpreadsheetError("XLSX contains an invalid inline string cell.")
        kind = "text"
        value = _rich_text(inline)
        displayed = value if format_code in {"General", "@"} else None
    elif stored_type == "s":
        index = int(stored) if stored is not None else -1
        if not 0 <= index < len(strings):
            raise SpreadsheetError("XLSX references an invalid shared string.")
        kind = "text"
        value = strings[index]
        displayed = value if format_code in {"General", "@"} else None
    elif stored_type == "str":
        kind = "text"
        value = _xstring(stored or "") if node is not None else None
        displayed = value if format_code in {"General", "@"} else None
    elif stored_type == "b":
        kind = "boolean"
        if stored is not None:
            if stored not in {"0", "1"}:
                raise SpreadsheetError("XLSX contains an invalid boolean value.")
            value = stored == "1"
            displayed = "TRUE" if value else "FALSE"
    elif stored_type == "e":
        kind = "error"
        displayed = stored
    elif stored_type == "d":
        kind = "date"
        if stored is not None:
            datetime.fromisoformat(stored)
    elif stored_type == "n":
        if stored is None:
            kind = "blank" if formula is None else "number"
            displayed = "" if formula is None else None
        else:
            if len(stored) > 128:
                raise SpreadsheetError("XLSX numeric value exceeds the digit limit.")
            number = Decimal(stored)
            if not number.is_finite():
                raise SpreadsheetError("XLSX contains a non-finite numeric value.")
            if not re.fullmatch(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?", stored):
                raise SpreadsheetError("XLSX contains an invalid numeric value.")
            if re.fullmatch(r"0{1,100}", format_code) and number == number.to_integral_value():
                if number.copy_abs() < Decimal("1e100"):
                    displayed = ("-" if number < 0 else "") + str(abs(int(number))).zfill(len(format_code))
            if 14 <= format_id <= 22 or format_code.lower() in DATE_FORMATS:
                kind = "date_serial"
                record["date_interpretation"] = _serial_date(stored, epoch)
    else:
        raise SpreadsheetError("XLSX contains an unsupported cell value type.")
    record.update(kind=kind, value=value, displayed=displayed)
    return record


def spreadsheet_text(source: Path, *, max_text: int = 2_000_000,
                     check_budget: Callable[[], None] | None = None) -> str:
    """Return searchable cell evidence or raise a safe SpreadsheetError, atomically.

    ``check_budget`` may enforce a caller's shared job deadline; its exception
    propagates. The module also enforces its own time, ZIP/XML, cell and output
    limits. It does not extract ZIP members to disk or follow external links.
    """
    deadline = time.monotonic() + MAX_SECONDS

    def check():
        if check_budget is not None:
            try:
                check_budget()
            except Exception as error:
                raise _BudgetAbort(error) from None
        if time.monotonic() >= deadline:
            raise SpreadsheetError("XLSX extraction exceeded its time limit.")

    parts = []
    length = 0

    def emit(text):
        nonlocal length
        check()
        length += len(text) + 1
        if length > max_text:
            raise SpreadsheetError("XLSX extraction exceeded the text limit; split the workbook.")
        parts.append(text)

    try:
        check()
        with source.open("rb") as stream:
            raw = stream.read(MAX_INPUT + 1)
        if len(raw) > MAX_INPUT:
            raise SpreadsheetError("XLSX input exceeds the file size limit.")
        with zipfile.ZipFile(io.BytesIO(raw)) as package:
            reader = _Reader(package, check)
            workbook = reader.xml("xl/workbook.xml", f"{{{MAIN}}}workbook")
            relationships = reader.relationships()
            styles = _styles(reader, relationships)
            strings = []
            found_strings = False
            for kind, path, mode in relationships.values():
                if kind == REL + "/sharedStrings":
                    if mode != "Internal" or found_strings:
                        raise SpreadsheetError("XLSX contains invalid shared string relationships.")
                    found_strings = True
                    root = reader.xml(path, f"{{{MAIN}}}sst")
                    strings = [_rich_text(item) for item in root.findall(f"{{{MAIN}}}si")]
            properties = workbook.find(f"{{{MAIN}}}workbookPr")
            epoch = "1904" if properties is not None and properties.get("date1904") in {"1", "true"} else "1900"
            emit(BANNER)
            emit("Workbook date system: " + epoch)
            sheets = workbook.findall(f"{{{MAIN}}}sheets/{{{MAIN}}}sheet")
            if not sheets:
                raise SpreadsheetError("XLSX workbook has no worksheets.")
            total_cells = 0
            seen_sheets = set()
            for sheet in sheets:
                check()
                name = _xstring(sheet.attrib["name"])
                if name in seen_sheets:
                    raise SpreadsheetError("XLSX contains duplicate sheet names.")
                seen_sheets.add(name)
                kind, path, mode = relationships[sheet.attrib[f"{{{REL}}}id"]]
                if kind != REL + "/worksheet" or mode != "Internal":
                    raise SpreadsheetError("XLSX contains an unsupported or external sheet; inspect the original.")
                root = reader.xml(path, f"{{{MAIN}}}worksheet")
                emit("Sheet: " + _quoted({"name": name, "state": sheet.get("state", "visible")}))
                seen_cells = set()
                for row in root.findall(f"{{{MAIN}}}sheetData/{{{MAIN}}}row"):
                    for cell in row.findall(f"{{{MAIN}}}c"):
                        check()
                        total_cells += 1
                        if total_cells > MAX_CELLS:
                            raise SpreadsheetError("XLSX extraction exceeded the cell limit.")
                        address = cell.attrib["r"]
                        if not re.fullmatch(r"[A-Z]{1,3}[1-9][0-9]{0,6}", address) or address in seen_cells:
                            raise SpreadsheetError("XLSX contains invalid or duplicate cell addresses.")
                        column, row_number = re.fullmatch(r"([A-Z]+)([0-9]+)", address).groups()
                        column_number = 0
                        for char in column:
                            column_number = column_number * 26 + ord(char) - ord("A") + 1
                        if column_number > 16_384 or int(row_number) > 1_048_576:
                            raise SpreadsheetError("XLSX contains an out-of-range cell address.")
                        seen_cells.add(address)
                        emit("Cell " + address + ": " + _quoted(_cell(cell, strings, styles, epoch)))
                if not seen_cells:
                    emit("No explicit cells.")
                for merged in root.findall(f"{{{MAIN}}}mergeCells/{{{MAIN}}}mergeCell"):
                    emit("Merged range (not expanded): " + _quoted(merged.attrib["ref"]))
            check()
    except _BudgetAbort as error:
        raise error.original from None
    except SpreadsheetError:
        raise
    except (OSError, EOFError, zipfile.BadZipFile, NotImplementedError, RuntimeError,
            ET.ParseError, UnicodeError, KeyError, ValueError, InvalidOperation, zlib.error):
        raise SpreadsheetError(
            "XLSX is malformed, corrupt, encrypted or unsupported; provide an unlocked copy."
        ) from None
    return "\n".join(parts)
