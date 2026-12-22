"""Small local-evidence citation convention, without fetching external links."""

import posixpath
import re
import unicodedata
from bisect import bisect_right
from collections import Counter
from difflib import SequenceMatcher
from html import escape, unescape
from html.entities import html5
from urllib.parse import quote, unquote, urlsplit

import html5lib
from markdown_it import MarkdownIt
from markdown_it.common.html_re import HTML_OPEN_CLOSE_TAG_RE, attr_name, attr_value
from markdown_it.common.utils import escapeHtml, unescapeAll

from .gitstore import ContentError, content_path

WIKI_LINK = re.compile(r"!?\[\[([^\[\]\n]+)\]\]")
WIKI_LABEL = re.compile(r"\\?\|")
CODE = re.compile(r"`((?:raw|reference)/[^`\n]+)`")
CJK = re.compile(r"[\u1100-\u11ff\u3040-\u30ff\u3130-\u318f\u3400-\u9fff\ua960-\ua97f\uac00-\ud7ff"
                 r"\uf900-\ufaff\U00020000-\U000323af]")
PATH_LEFT = rf"(?:(?<![\w/])|(?<={CJK.pattern}))"
PLAIN = re.compile(rf"{PATH_LEFT}(?:raw|reference)/(?=[^\s\]<>\"'`()])")
PLAIN_END = re.compile(r"[\s\]<>\"'`()]")
FOOTNOTE = re.compile(r"\[\d+$")
FILE_SUFFIX = re.compile(r"\.[A-Za-z0-9]*[A-Za-z][A-Za-z0-9]*")
BLOCKS = {"address", "article", "aside", "blockquote", "dd", "details", "dialog", "div", "dl", "dt",
          "fieldset", "figcaption", "figure", "footer", "form", "header", "hgroup", "hr", "li", "main",
          "menu", "nav", "ol", "p", "pre", "section", "summary", "table", "tbody", "td", "tfoot", "th",
          "thead", "tr", "ul"}
HTML_TREE = html5lib.getTreeBuilder("etree")
MARKDOWN_DESTINATION = re.compile(r"\]\(\s*|\]:[ \t]*(?:\n[ \t]*)?")
HTML_START = re.compile(r"<(?=[A-Za-z])")
HTML_OPEN = re.compile(HTML_OPEN_CLOSE_TAG_RE.pattern.removeprefix("^"))
HTML_ATTR = re.compile(rf"\s+({attr_name})(?:\s*=\s*({attr_value}))?")
HTML_CODE = re.compile(r"<code(?:\s[^>]*)?>([^<]*)</code\s*>", re.IGNORECASE)
BACKTICKS = re.compile(r"`+")
AUTHORED_ESCAPE = re.compile(r"\\[!-~]|&(?:#[xX][0-9a-fA-F]+;?|#\d+;?|[A-Za-z][A-Za-z0-9]*;?)")
PERCENT = re.compile(r"%[fF][0-4](?:%[89aAbB][0-9a-fA-F]){3}|%[eE][0-9a-fA-F](?:%[89aAbB][0-9a-fA-F]){2}"
                     r"|%[cCdD][0-9a-fA-F]%[89aAbB][0-9a-fA-F]|%[0-9a-fA-F]{2}")
PERCENT_BYTE = re.compile(r"%[0-9a-fA-F]{2}")


class SourceDestination(str):
    """Keep one authored attribute's identity through HTML5 reconstruction."""


class EvidenceElement(HTML_TREE.elementClass):
    def insertBefore(self, node, reference):
        super().insertBefore(node, reference)
        self.childNodes.insert(self.childNodes.index(reference), node)

    @HTML_TREE.elementClass.attributes.setter
    def attributes(self, values):
        HTML_TREE.elementClass.attributes.fset(self, {
            name: SourceDestination(value) if name in {"href", "src"} and
            not isinstance(value, SourceDestination) else value for name, value in values.items()
        })


class EvidenceTree(HTML_TREE):
    elementClass = EvidenceElement


def wiki_link(state, silent):
    # Let CommonMark's label lookahead count these as literal nested brackets,
    # so wiki syntax inside a Markdown display label cannot become evidence.
    if silent:
        return False
    match = WIKI_LINK.match(state.src, state.pos)
    if not match or match.end() > state.posMax:
        return False
    if state.level and sum(token.nesting for token in state.tokens if token.tag == "a"):
        state.push("text", "", 0).content = match[0]
    else:
        token = state.push("link_open", "a", 1)
        # Markdown tables escape this separator; literal filenames use %7C.
        token.attrSet("href", WIKI_LABEL.split(match[1], maxsplit=1)[0].strip())
        state.push("link_close", "a", -1)
    state.pos = match.end()
    return True


MARKDOWN = MarkdownIt("commonmark")
# Emphasis is irrelevant to destinations and must not split plain path names.
MARKDOWN.disable("emphasis")
MARKDOWN.inline.ruler.before("link", "wiki_evidence", wiki_link)


def sentence_boundary(char):
    category = unicodedata.category(char)
    return (char in ",;:!?|" or (char != "-" and category in {"Pi", "Pf", "Ps", "Pe", "Pd"})
            or not char.isascii() and category == "Po")


def bare_path(value, floor=0):
    end = len(value)
    marker = FOOTNOTE.search(value, floor)
    if marker:
        end = marker.start()
    while end > floor and (value[end - 1] in ".*_" or sentence_boundary(value[end - 1])):
        end -= 1
    boundary = next((index for index in range(floor, end) if sentence_boundary(value[index])), end)
    prefix = boundary
    while prefix > floor and value[prefix - 1] in ".,;:*_":
        prefix -= 1
    if posixpath.splitext(value[:prefix])[1] or not posixpath.splitext(value[boundary:end])[1]:
        return value[:prefix]
    return value[:end]


class CitationInventory:
    def __init__(self, paths):
        self.paths = frozenset(paths)
        self.prefixes = {}
        directories = set()
        for path in self.paths:
            if path.startswith(("raw/", "reference/")):
                node = self.prefixes
                for char in path:
                    node = node.setdefault(char, {})
                node[None] = path
                parent = posixpath.dirname(path)
                while parent and parent != ".":
                    directories.add(parent)
                    parent = posixpath.dirname(parent)
        self.directories = frozenset(directories)

    def is_directory(self, path):
        return path.endswith("/") or path in self.directories

    def extended(self, path):
        """Whether another known path continues past this one."""
        node = self.prefixes
        for char in path:
            node = node.get(char)
            if node is None:
                return False
        return any(key is not None for key in node)

    def longest_at(self, value, start, stop):
        node, longest = self.prefixes, ""
        for index in range(start, stop):
            node = node.get(value[index])
            if node is None:
                break
            longest = node.get(None, longest)
        return longest


def bare_paths(value, inventory, *, authored=False):
    position = stop = 0
    while root := PLAIN.search(value, position):
        start = root.start()
        if start >= stop:
            boundary = PLAIN_END.search(value, start)
            stop = boundary.start() if boundary else len(value)
        path = inventory.longest_at(value, start, stop)
        position = boundary = start + len(path) if path else root.end()
        while boundary < stop and value[boundary] in ".*_":
            boundary += 1
        if authored and path and boundary < stop and value[boundary] == "[":
            yield start, path
        if path and (boundary == stop or sentence_boundary(value[boundary]) or CJK.match(value, boundary)):
            yield start, path
            continue
        following = PLAIN.search(value, position, stop)
        end = following.start() if following else stop
        suffixes = list(FILE_SUFFIX.finditer(value, position, end))
        boundary = suffixes[-1].end() if suffixes else end
        while boundary < end and value[boundary] in ".*_":
            boundary += 1
        position = boundary if CJK.match(value, boundary, end) else end
        yield start, bare_path(value[start:position], len(path))


def local_path(value, page):
    try:
        parsed = urlsplit(value.strip(" \t\r\n\f"))
    except ValueError:
        return None
    if parsed.scheme or parsed.netloc or not parsed.path:
        return None
    path = unquote(parsed.path)
    if not path.startswith(("raw/", "reference/")):
        path = posixpath.normpath(posixpath.join(posixpath.dirname(page), path))
    return path if path.startswith(("raw/", "reference/")) else None


def document(text, page, available=(), *, by_kind=False):
    """Read the rendered HTML5 tree, keeping display labels out of evidence."""
    return rendered_document(MARKDOWN.render(text), page, available, by_kind=by_kind)


def rendered_document(rendered, page, available, *, by_kind=False):
    found, prose = [], False
    origins = set()
    inventory = available if isinstance(available, CitationInventory) else CitationInventory(available)

    def record(path, kind):
        found.append((path, kind) if by_kind else path)

    def target(value):
        if id(value) in origins:
            return
        origins.add(id(value))
        if path := local_path(value, page):
            record(path, "link")

    def code(match):
        if not inventory.is_directory(match[1]):
            record(match[1], "code")
        return " "

    def content(value, heading, linked, inline_code=False):
        nonlocal prose
        if not value or linked:
            return
        if inline_code and value.startswith(("raw/", "reference/")):
            if not inventory.is_directory(value):
                record(value, "code")
        else:
            remainder = CODE.sub(code, value)
            for _, path in bare_paths(remainder, inventory):
                if path in inventory.paths or posixpath.splitext(path)[1]:
                    record(path, "bare")
        if not heading and value.strip(" \t\n-*+0123456789.)"):
            prose = True

    parser = html5lib.HTMLParser(tree=EvidenceTree, namespaceHTMLElements=False)
    root = parser.parseFragment(rendered, scripting=True)
    pending = [(root, False, False, False)]
    while pending:
        node, heading, linked, preformatted = pending.pop()
        if not isinstance(node.tag, str):
            continue
        tag = node.tag.rsplit("}", 1)[-1]
        for name in ("href", "src"):
            if name in node.attrib:
                target(node.attrib[name])
        if tag in {"script", "style"}:
            continue
        if tag in BLOCKS:
            heading = linked = False
        heading = heading or tag in {"h1", "h2", "h3", "h4", "h5", "h6"}
        linked = linked or tag == "a" and "href" in node.attrib
        preformatted = preformatted or tag == "pre"
        content(node.text, heading, linked, tag == "code" and not preformatted)
        for child in reversed(node):
            content(child.tail, heading, linked)
            pending.append((child, heading, linked, preformatted))
    return Counter(found), prose


def evidence(text, page):
    """Resolve citation targets independently of their labels and anchors."""
    return document(text, page)[0]


def decoded_spans(text, pattern, decode):
    """Map decoded characters back to source offsets without indexing unchanged text."""
    parts, ends, changes, cursor, delta = [], [], [], 0, 0
    for match in pattern.finditer(text):
        start, end = match.span()
        value = decode(match[0])
        if value == match[0]:
            continue
        parts.extend((text[cursor:start], value))
        decoded_start = start + delta
        delta += len(value) - (end - start)
        ends.append(decoded_start)
        changes.append((decoded_start + len(value), start, end))
        cursor = end

    def position(index, *, end=False):
        change = bisect_right(ends, index) - 1
        if change < 0:
            return index + int(end)
        decoded_end, raw_start, raw_end = changes[change]
        if index < decoded_end:
            return raw_end if end else raw_start
        return raw_end + index - decoded_end + int(end)

    return "".join((*parts, text[cursor:])), position


def replace_url_path(spelling, decoded, spans, replacement, context):
    source = spelling[:spans[-1][1]]
    slashes = [source[start:end] for char, (start, end) in zip(decoded, spans, strict=True) if char == "/"]
    encoded_slash = next((slash for slash in slashes if slash.lower() == "%2f"), "/")
    if "/" in slashes:
        encoded_slash = "/"
    lowercase = any(code != code.upper() and code == code.lower() for code in PERCENT_BYTE.findall(source))
    fully_encoded = not PERCENT_BYTE.sub("", source[spans[0][0]:])
    safe = "/-._~!$+,;=@:"
    if context in {"wiki", "angle", "html-quoted"}:
        safe += " ()"
    elif decoded.count("(") == decoded.count(")") and "\\(" not in source and "%28" not in source:
        safe += "()"

    def encode(value):
        encoded = ("".join(f"%{byte:02X}" for byte in value.encode()) if fully_encoded
                   else quote(value, safe=safe).replace("/", encoded_slash))
        if lowercase:
            encoded = PERCENT_BYTE.sub(lambda match: match[0].lower(), encoded)
        return escape(encoded, quote=True) if context.startswith("html") else encoded

    pieces = []
    for operation, left, right, new_start, new_end in SequenceMatcher(
        None, decoded, replacement, autojunk=False,
    ).get_opcodes():
        if operation == "equal":
            pieces.append(source[spans[left][0]:spans[right - 1][1]])
        else:
            pieces.append(encode(replacement[new_start:new_end]))
    revised = "".join(pieces)
    if context == "markdown":
        parsed = MARKDOWN.helpers.parseLinkDestination(revised, 0, len(revised))
        if not parsed.ok or parsed.pos != len(revised):
            revised = re.sub(r"\\?([()])", lambda match: quote(match[1], safe=""), revised)
    return revised


def link_spans(text):
    for match in WIKI_LINK.finditer(text):
        target = WIKI_LABEL.split(match[1], maxsplit=1)[0]
        start = match.start(1) + len(target) - len(target.lstrip())
        yield start, match.start(1) + len(target.rstrip()), "wiki"
    for match in MARKDOWN_DESTINATION.finditer(text):
        start = match.end()
        target = MARKDOWN.helpers.parseLinkDestination(text, start, len(text))
        if target.ok:
            if text[start] == "<":
                yield start + 1, target.pos - 1, "angle"
            else:
                yield start, target.pos, "markdown"
    for match in HTML_START.finditer(text):
        tag = HTML_OPEN.match(text, match.start())
        if not tag:
            continue
        for attr in HTML_ATTR.finditer(tag[0]):
            if attr[1].lower() in {"href", "src"} and attr[2] is not None:
                start, end = (match.start() + offset for offset in attr.span(2))
                if text[start] in "\"'":
                    yield start + 1, end - 1, "html-quoted"
                else:
                    yield start, end, "html"


def link_edits(text, page, moves):
    for start, end, context in link_spans(text):
        spelling = text[start:end]
        decode = unescapeAll
        if context.startswith("html"):
            def decode(value):
                return unescape(value) if value.startswith("&#") else html5.get(value[1:], value)
        if context == "wiki":
            value = spelling

            def position(index, *, end=False):
                return index + int(end)
        else:
            value, position = decoded_spans(spelling, AUTHORED_ESCAPE, decode)
        path = local_path(value, page)
        if path not in moves:
            continue
        offset = len(value) - len(value.lstrip(" \t\r\n\f"))
        url_path = re.split(r"[?#]", value.strip(" \t\r\n\f"), maxsplit=1)[0]
        decoded, decoded_position = decoded_spans(url_path, PERCENT, unquote)
        positions = [(position(offset + decoded_position(index)),
                      position(offset + decoded_position(index, end=True) - 1, end=True))
                     for index in range(len(decoded))]
        replacement = moves[path]
        if not decoded.startswith(("raw/", "reference/")):
            replacement = posixpath.relpath(replacement, posixpath.dirname(page))
        yield (start + positions[0][0], start + positions[-1][1], "link",
               replace_url_path(spelling, decoded, positions, replacement, context))


def code_spelling(path, width=1):
    fence = "`" * max(width, 1 + max((len(run[0]) for run in BACKTICKS.finditer(path)), default=0))
    return f"{fence} {path} {fence}" if path.endswith("`") else f"{fence}{path}{fence}"


def text_edits(text, moves, inventory):
    for match in HTML_CODE.finditer(text):
        path = unescape(match[1])
        if path in moves:
            yield match.start(1), match.end(1), "html-code", escape(moves[path])

    value, position = decoded_spans(text, AUTHORED_ESCAPE, lambda value: unescape(unescapeAll(value)))
    for match in CODE.finditer(value):
        if match[1] in moves:
            start, end = position(match.start()), position(match.end() - 1, end=True)
            if text[start:end] != match[0]:
                path_start, path_end = position(match.start(1)), position(match.end(1) - 1, end=True)
                replacement = moves[match[1]]
                if "`" not in replacement:
                    yield path_start, path_end, "html-code", escape(replacement)

    runs = list(BACKTICKS.finditer(text))
    following = {}
    for run in reversed(runs):
        width = len(run[0])
        close = following.get(width)
        following[width] = run
        if close is None:
            continue
        path = text[run.end():close.start()].replace("\r\n", "\n").replace("\r", "\n").replace("\n", " ")
        if path.startswith(" ") and path.endswith(" "):
            path = path[1:-1]
        if path in moves:
            yield run.start(), close.end(), "code", code_spelling(moves[path], width)
    for start, path in bare_paths(value, inventory, authored=True):
        if path in moves:
            replacement = moves[path]
            if (list(bare_paths(replacement, CitationInventory({replacement}))) != [(0, replacement)]
                    or any(char in replacement for char in "&\\`<[]>")):
                replacement = code_spelling(replacement)
            yield position(start), position(start + len(path) - 1, end=True), "bare", replacement


def apply_edits(text, edits):
    parts, cursor = [], 0
    for start, end, value in edits:
        parts.extend((text[cursor:start], value))
        cursor = end
    return "".join((*parts, text[cursor:]))


def render_matches(rendered, template, spellings, markers):
    """Require an exact render except where a selected citation probe appears.

    Compares segment by segment instead of compiling the whole page into a
    regular expression, which would hold large patterns in re's cache.
    """
    literals, slots, cursor = [], [], 0
    for match in markers.finditer(template):
        literals.append(template[cursor:match.start()])
        slots.append(sorted(spellings[match[0]], key=lambda value: (-len(value), value)))
        cursor = match.end()
    literals.append(template[cursor:])
    if not rendered.startswith(literals[0]):
        return False
    stack = [(0, len(literals[0]), 0)]
    while stack:
        slot, position, choice = stack.pop()
        if slot == len(slots):
            if position == len(rendered):
                return True
            continue
        alternatives = slots[slot]
        if choice + 1 < len(alternatives):
            stack.append((slot, position, choice + 1))
        value = alternatives[choice]
        if rendered.startswith(value, position):
            after = position + len(value)
            if rendered.startswith(literals[slot + 1], after):
                stack.append((slot + 1, after + len(literals[slot + 1]), 0))
    return False


def rendered_spellings(spelling, kind):
    """Allow path spellings in Markdown text, raw HTML, and link destinations."""
    if kind == "code":
        inline = MARKDOWN.renderInline(spelling)
        return {inline.removeprefix("<code>").removesuffix("</code>")}
    decoded = unescapeAll(spelling)
    variants = {spelling, escapeHtml(spelling), escapeHtml(decoded), escapeHtml(unescape(decoded))}
    if kind == "link":
        variants.add(escapeHtml(MARKDOWN.normalizeLink(decoded)))
    return variants


def render_probes(text, edits):
    return MARKDOWN.render(apply_edits(text, [
        (start, end, code_spelling(marker) if kind == "code" else marker)
        for start, end, kind, _, marker in edits
    ]))


def rewrite(text, page, moves, before, after):
    """Probe source spans, then verify the rendered page and citation multiset.

    Markers distinguish real evidence from identical text in a link label,
    script, or unused link definition without reserializing the document.
    """
    rendered = MARKDOWN.render(text)
    citations, _ = rendered_document(rendered, page, before)
    if not moves.keys() & citations.keys():
        return text
    prefix = "raw/wiki-refile-citation-"
    while prefix in text or prefix in rendered or any(prefix in path for path in moves.values()):
        prefix += "-"
    markers = re.compile(rf"{re.escape(prefix)}[0-9]+\.txt")
    for collect in (lambda value: link_edits(value, page, moves), lambda value: text_edits(value, moves, before)):
        edits, stop = [], 0
        for start, end, kind, replacement in sorted(set(collect(text)), key=lambda item: (
            item[0], -item[1], item[2] == "bare", item[2], item[3],
        )):
            if start < stop:
                continue
            marker = f"{prefix}{len(edits)}.txt"
            edits.append((start, end, kind, replacement, marker))
            stop = end
        if not edits:
            continue

        template = render_probes(text, edits)
        found, _ = rendered_document(template, page, before, by_kind=True)
        selected = [edit for edit in edits if (edit[4], "code" if edit[2] == "html-code" else edit[2]) in found]
        if not selected:
            continue
        if len(selected) != len(edits):
            template = render_probes(text, selected)
        revised_text = apply_edits(text, [(start, end, value) for start, end, _, value, _ in selected])
        revised_render = MARKDOWN.render(revised_text)
        old_spellings, new_spellings = {}, {}
        for start, end, kind, value, marker in selected:
            old_spellings[marker] = rendered_spellings(text[start:end], kind)
            new_spellings[marker] = (
                {MARKDOWN.renderInline(value)} if kind == "bare" and value.startswith("`")
                else rendered_spellings(value, kind)
            )
        if (not render_matches(rendered, template, old_spellings, markers)
                or not render_matches(revised_render, template, new_spellings, markers)):
            raise ContentError(f"Refile would change rendered Markdown outside evidence citations in {page}.")
        text, rendered = revised_text, revised_render
    revised, _ = rendered_document(rendered, page, after)
    expected = Counter()
    for path, count in citations.items():
        expected[moves.get(path, path)] += count
    if moves.keys() & revised.keys() or revised != expected:
        raise ContentError(f"Refile could not safely rewrite all evidence citations in {page}.")
    return text


def validate_edits(changed, previous, available, source_reference=None, *, require_evidence=False):
    if not changed:
        return
    inventory = CitationInventory(available)
    errors = []
    for page, text in changed.items():
        citations, prose = document(text, page, inventory)
        old, _ = document(previous.get(page, ""), page, inventory)
        for target in sorted(citations if require_evidence else citations - old):
            try:
                content_path(target)
            except ContentError as exc:
                errors.append((page, str(exc)))
                continue
            if target not in available:
                errors.append((page, f"A new evidence citation does not resolve: {target}"))
        if ((require_evidence or source_reference and page.startswith("wiki/")) and prose
                and text.strip() and text != previous.get(page) and not citations
                # A reorganized index is a map of the wiki: the pages it links to carry the evidence.
                and not (require_evidence and page == "wiki/index.md")):
            errors.append((page, f"Source-derived page {page} needs an original or reference citation."))
    if not errors:
        return
    if len(errors) == 1:
        raise ContentError(errors[0][1])
    raise ContentError("; ".join(f"In {page}: {message}" for page, message in errors))
