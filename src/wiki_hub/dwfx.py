"""Read-only, bounded DWFx / XPS package metadata and native text extraction.

The adapter should translate DwfxError to extraction.ExtractionError.
Only the standard library is used, including for synthetic-fixture tests.
"""

import io
import json
import re
import time
import zipfile
import zlib
from collections.abc import Callable
from pathlib import Path
from xml.etree import ElementTree as ET

MAX_INPUT = 20_000_000
MAX_EXPANDED = 128_000_000
MAX_MEMBER = 32_000_000
MAX_MEMBERS = 2_000
MAX_XML_NODES = 250_000
MAX_SECONDS = 120

PACKAGE_MARKERS = frozenset({"FixedDocumentSequence.fdseq", "DWFDocumentSequence.dwfseq"})

BANNER = (
    "Extraction: DWFx/XPS package metadata and native XPS text.\n"
    "Vector and outlined drawing geometry was not rasterized or OCR'd; "
    "inspect the preserved original (or attach a PDF export) for dimensions and annotations.\n"
)

SHEET_PROPERTY_KEYS = (
    "Title",
    "Layout Name",
    "File Name",
    "Author",
    "Creator",
    "Creation Time",
    "Modification Time",
    "Source Creation Time",
    "Source Modification Time",
)


class DwfxError(ValueError):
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


def _local_name(tag):
    if "}" in tag:
        return tag.rsplit("}", 1)[1]
    return tag


def _validate_xml_text(text):
    declaration = re.match(r"\s*<\?xml\s+[^?]*encoding\s*=\s*['\"]([^'\"]+)['\"]", text, re.I)
    if declaration and declaration[1].lower() not in {"utf-8", "utf8"}:
        raise DwfxError("DWFx/XPS XML encoding is unsupported; provide a UTF-8 copy.")
    if "\x00" in text or re.search(r"<!\s*(?:DOCTYPE|ENTITY)\b", text, re.I):
        raise DwfxError("DWFx/XPS XML encoding or document declarations are unsupported.")


class _Reader:
    def __init__(self, package, check):
        self.package = package
        self.check = check
        infos = package.infolist()
        if len(infos) > MAX_MEMBERS or sum(info.file_size for info in infos) > MAX_EXPANDED:
            raise DwfxError("DWFx/XPS package exceeds the expanded size or member limit.")
        self.names = set()
        self.ordered_names = []
        for info in infos:
            check()
            if info.filename in self.names or info.flag_bits & 1:
                raise DwfxError("DWFx/XPS has duplicate members or encrypted content; provide an unlocked copy.")
            if info.compress_type not in {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED}:
                raise DwfxError("DWFx/XPS uses unsupported ZIP compression; use stored or deflated members.")
            if info.file_size > MAX_MEMBER:
                raise DwfxError("DWFx/XPS member exceeds the expanded size limit.")
            self.names.add(info.filename)
            self.ordered_names.append(info.filename)

    def read_text(self, name, *, allow_cp1252=False):
        self.check()
        with self.package.open(name) as member:
            raw = member.read(MAX_MEMBER + 1)
        if len(raw) > MAX_MEMBER:
            raise DwfxError("DWFx/XPS member exceeds the expanded size limit.")
        if b"\x00" in raw:
            raise DwfxError("DWFx/XPS text member contains invalid NUL bytes.")
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            if not allow_cp1252:
                raise
            text = raw.decode("cp1252")
        return text

    def xml(self, name):
        text = self.read_text(name)
        _validate_xml_text(text)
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
                        raise DwfxError("DWFx/XPS XML exceeds the node or nesting limit.")
                else:
                    depth -= 1
        parser.close()
        if root is None:
            raise DwfxError("DWFx/XPS package uses an invalid or empty XML structure.")
        return root

    def stream_glyphs(self, name):
        """Stream native XPS <Glyphs UnicodeString='...'/> without holding the DOM."""
        text = self.read_text(name)
        _validate_xml_text(text)
        parser = ET.XMLPullParser(events=("start", "end"))
        stack = []
        glyphs = []
        count = depth = 0
        for start in range(0, len(text), 16_384):
            self.check()
            parser.feed(text[start:start + 16_384])
            for event, element in parser.read_events():
                if event == "start":
                    count += 1
                    depth += 1
                    if count > MAX_XML_NODES or depth > 64:
                        raise DwfxError("DWFx/XPS XML exceeds the node or nesting limit.")
                    stack.append(element)
                else:
                    depth -= 1
                    if stack:
                        stack.pop()
                    if _local_name(element.tag) == "Glyphs":
                        value = element.attrib.get("UnicodeString", "")
                        if value.startswith("{}"):
                            value = value[2:]
                        if value.strip():
                            glyphs.append(value)
                    element.clear()
                    if stack:
                        stack[-1].remove(element)
        parser.close()
        return glyphs


def _core_properties(reader):
    members = sorted(
        name for name in reader.names
        if name.lower().endswith(("/coreproperties.xml", "/core.xml", ".psmdcp"))
        or name.lower() in {"coreproperties.xml", "core.xml"}
    )
    props = {}
    for member in members:
        root = reader.xml(member)
        for elem in root.iter():
            reader.check()
            if len(elem) == 0 and elem.text and elem.text.strip():
                key = _local_name(elem.tag)
                props.setdefault(key, elem.text.strip())
    return props


def _dsd_metadata(reader):
    members = sorted(name for name in reader.names if name.lower().endswith(".dsd"))
    entries = []
    for member in members:
        text = reader.read_text(member, allow_cp1252=True)
        section = ""
        for raw_line in text.splitlines():
            reader.check()
            line = raw_line.strip()
            if not line or line.startswith((";", "#")):
                continue
            if line.startswith("[") and line.endswith("]"):
                section = line[1:-1].strip()
                continue
            if "=" in line:
                key, value = line.split("=", 1)
                key, value = key.strip(), value.strip()
                if key and value:
                    entries.append((section, key, value))
    return entries


def _parse_descriptor(reader, member):
    root = reader.xml(member)
    raw_order = root.attrib.get("plotOrder") or root.attrib.get("plotorder")
    try:
        plot_order = int(raw_order) if raw_order is not None else 10**9
    except ValueError:
        plot_order = 10**9
    info = {}
    if raw_order is not None:
        info["plotOrder"] = plot_order if plot_order != 10**9 else raw_order
    for attr in ("name", "title", "Title", "created", "modified"):
        if value := root.attrib.get(attr):
            info[attr] = value
    props = {}
    for elem in root.iter():
        reader.check()
        local = _local_name(elem.tag)
        if local == "Paper":
            paper = {}
            for key in ("width", "height", "units"):
                if value := elem.attrib.get(key):
                    paper[key] = value
            if paper:
                info["paper"] = paper
        elif local == "Property":
            prop_name = elem.attrib.get("name")
            prop_value = elem.attrib.get("value")
            if prop_name and prop_value:
                props[prop_name] = prop_value
    for key in SHEET_PROPERTY_KEYS:
        if key in props:
            info[key] = props[key]
    return plot_order, member, info


def _has_digital_signature(names):
    for name in names:
        low = name.lower()
        if low.endswith((".psdsxs", ".cer")) or low.startswith("package/services/digital-signature/"):
            return True
    return False


def dwfx_text(source: Path, *, max_text: int = 2_000_000,
              check_budget: Callable[[], None] | None = None) -> str:
    """Return bounded DWFx/XPS metadata and native XPS text or raise DwfxError."""
    deadline = time.monotonic() + MAX_SECONDS

    def check():
        if check_budget is not None:
            try:
                check_budget()
            except Exception as error:
                raise _BudgetAbort(error) from None
        if time.monotonic() >= deadline:
            raise DwfxError("DWFx/XPS extraction exceeded its time limit.")

    parts = []
    length = 0

    def emit(text):
        nonlocal length
        check()
        length += len(text) + 1
        if length > max_text:
            raise DwfxError("DWFx/XPS extraction exceeded the text limit; split the package.")
        parts.append(text)

    try:
        check()
        with source.open("rb") as stream:
            raw = stream.read(MAX_INPUT + 1)
        if len(raw) > MAX_INPUT:
            raise DwfxError("DWFx/XPS input exceeds the file size limit.")
        with zipfile.ZipFile(io.BytesIO(raw)) as package:
            reader = _Reader(package, check)
            if not (reader.names & PACKAGE_MARKERS):
                raise DwfxError("DWFx/XPS package is missing a required document sequence member.")
            emit(BANNER)
            if _has_digital_signature(reader.names):
                emit("Digital signature parts present. Digital signatures were not verified.")

            core = _core_properties(reader)
            if core:
                emit("CoreProperties: " + _quoted(core))

            dsd_entries = _dsd_metadata(reader)
            if dsd_entries:
                emit("DSD metadata:")
                for section, key, value in dsd_entries:
                    emit("  " + _quoted({"section": section, "key": key, "value": value}))

            descriptors = sorted(
                name for name in reader.names
                if name.lower().endswith("/descriptor.xml") or name.lower() == "descriptor.xml"
            )
            sheets = [_parse_descriptor(reader, member) for member in descriptors]
            sheets.sort(key=lambda item: (item[0], item[1]))
            if sheets:
                emit("Sheets (in plotOrder):")
                for _, _, info in sheets:
                    emit("  Sheet: " + _quoted(info))

            fpages = sorted(name for name in reader.names if name.lower().endswith(".fpage"))
            for index, member in enumerate(fpages, 1):
                check()
                glyphs = reader.stream_glyphs(member)
                if glyphs:
                    emit(f"FixedPage {index} ({_quoted(member)}) native XPS text:")
                    for glyph in glyphs:
                        emit("  " + _quoted(glyph))
            check()
    except _BudgetAbort as error:
        raise error.original from None
    except DwfxError:
        raise
    except (OSError, EOFError, zipfile.BadZipFile, NotImplementedError, RuntimeError,
            ET.ParseError, UnicodeError, KeyError, ValueError, zlib.error):
        raise DwfxError(
            "DWFx/XPS package is malformed, corrupt, encrypted or unsupported."
        ) from None
    return "\n".join(parts)
