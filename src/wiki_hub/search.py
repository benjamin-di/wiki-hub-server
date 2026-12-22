"""Disposable per-wiki FTS5 indexes, bound to an accepted Git revision.

Pages are indexed as heading-sized sections. Each wiki keeps its own index file and
returns per-term scores; `merge` weighs each term by how rare it is across the wikis
the caller can read, so results from different wikis are comparable.
"""

import math
import posixpath
import re
import sqlite3
import unicodedata
from bisect import bisect_left

from .gitstore import ContentError, content_path

SCHEMA = 6
TOKEN = re.compile(r"[^\W_]+")
WORD = re.compile("(?:[^\\W_]|[\u0300-\u036f])+")
CLAUSE = re.compile(r'(-?)(?:"([^"]*)"|(\S+))')
HEADING = re.compile(r" {0,3}(#{1,6})\s+(\S.*)")
FENCE = re.compile(r" {0,3}(`{3,}|~{3,})")
FM_KEY = re.compile(r"^([A-Za-z0-9_-]+)\s*:\s*(.*)$")
FM_LINE = re.compile(r"\s|#|-\s|[A-Za-z0-9_-]+\s*:|$")
SNIPPET_LINES = 8
SNIPPET_CHARS = 1500
# Long lines are searched in overlapping pieces, so a snippet can start near the match.
PIECE, PIECE_STEP = 700, 400
LABEL_CHARS = 200
SECTION_CHARS = 1500
MAX_TERMS = 32
# The longest phrase matched word for word. As many words are repeated after a cut inside a long
# passage, so a phrase across the cut still matches.
PHRASE_WORDS = 24
# Field weights: file name, title, aliases and tags, section heading, body.
WEIGHTS = (1.5, 4.0, 3.0, 2.0, 1.0)
# Maintained pages come before the raw text they cite; catalogues and logs mention everything, and
# pages kept under wiki/archive/ are history.
REFERENCE_PRIOR = 0.4
CATALOGUE_PRIOR = 0.4
CATALOGUES = ("wiki/index.md", "wiki/log.md")
ARCHIVE = "wiki/archive/"
# A page scores by its best section, and to this extent by the best match of each term anywhere on the page.
WHOLE_PAGE = 0.3
# Word and similarity rankings are fused by reciprocal rank; a small constant favours each one's top pages.
# Similarity finds other wordings but orders pages less exactly, so it counts less than the words.
FUSION = 10
SIMILARITY = 0.7
OPENING_CHARS = 700
# Scripts written without spaces are indexed by character, so any part of a run can match.
UNSPACED = re.compile("[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\U00020000-\U0003134f]+")
# Question and filler words, in the languages the bundled OCR reads. They never decide a match on their own.
FILLER = frozenset((
    "a about am an and any are as at be been but by can could did do does doing for from had has have having he "
    "her him his how i if in into is it its just like me my of on or our ours she should so some than that the "
    "their them then there these they this those to too us was we were what when where which who whom why will "
    "with would you your als auf aus bei bin das dem den der des die du ein eine einem einen einer eines er es "
    "für hat hatte ich ihr im ist kann mein meine mit nach nicht oder sich sie sind und uns unser unsere vom von "
    "vor wann welche welcher wem wen wer wie wir wird wo zu zum zur über ao aos com como da de dos e ele ela em "
    "esta este eu foi meu minha na nas no nos nosso nossa o onde os ou para pela pelo por qual quando que quem se "
    "sem ser seu sua são tem um uma é").split())
TABLES = (
    "CREATE TABLE pages (id INTEGER PRIMARY KEY, path TEXT NOT NULL UNIQUE, oid TEXT, title TEXT NOT NULL, "
    "lines INTEGER NOT NULL, text TEXT NOT NULL)",
    "CREATE TABLE spans (id INTEGER PRIMARY KEY, page INTEGER NOT NULL, first INTEGER NOT NULL, "
    "last INTEGER NOT NULL, heading TEXT, cut INTEGER NOT NULL)",
    "CREATE INDEX spans_page ON spans(page)",
    "CREATE TABLE vectors (page INTEGER PRIMARY KEY, model TEXT NOT NULL, vector BLOB NOT NULL)",
    # Section text is read back from its page, so the index does not store it twice.
    "CREATE VIRTUAL TABLE sections USING fts5(name, title, meta, heading, body, "
    "content='', contentless_delete=1, tokenize='porter unicode61')",
)


def searchable(path):
    # A name that is not UTF-8 arrives surrogate-escaped from Git; readers cannot address it.
    if (not path.startswith(("wiki/", "reference/")) or not path.endswith((".md", ".txt"))
            or any("\udc80" <= char <= "\udcff" for char in path)):
        return False
    try:
        return content_path(path) == path
    except ContentError:
        return False


def lines(text):
    """Lines as Git and editors count them: only \\n ends a line."""
    parts = text.split("\n")
    return [part + "\n" for part in parts[:-1]] + ([parts[-1]] if parts[-1] else [])


def _unquote_yaml(value):
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        return value[1:-1].strip()
    return value


def _parse_yaml_list(raw):
    raw = raw.strip()
    if raw.startswith("[") and raw.endswith("]"):
        inner = raw[1:-1].strip()
        if not inner:
            return []
        return [item for part in inner.split(",") if (item := _unquote_yaml(part))]
    item = _unquote_yaml(raw)
    return [item] if item else []


def frontmatter(text):
    """Extract lightweight YAML frontmatter metadata and the 1-based body start line."""
    if not text[:10].lstrip("\ufeff").startswith("---"):
        return {}, 1
    raw_lines, end = [], None
    for number, line in enumerate(text.split("\n")):
        line = line.rstrip("\r")
        if number and line.strip() in ("---", "..."):
            end = number
            break
        # A long block must still look like YAML: a document may open with a horizontal rule.
        if (not number and line.lstrip("\ufeff").strip() != "---") or (number > 200 and not FM_LINE.match(line)):
            break
        raw_lines.append(line)
    if end is None:
        return {}, 1
    meta = {}
    current_list_key = None
    for line in raw_lines[1:end]:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if current_list_key and stripped.startswith("- "):
            item = _unquote_yaml(stripped[2:])
            if item:
                meta.setdefault(current_list_key, []).append(item)
            continue
        current_list_key = None
        match = FM_KEY.match(line)
        if not match:
            continue
        key, val = match[1].lower(), match[2].strip()
        if key == "title":
            parsed = _unquote_yaml(val)
            if parsed:
                meta["title"] = parsed
        elif key in ("aliases", "tags"):
            if not val:
                current_list_key = key
                meta.setdefault(key, [])
            else:
                meta[key] = _parse_yaml_list(val)
    return meta, end + 2


def frontmatter_meta_text(meta):
    parts = []
    for key in ("aliases", "tags"):
        parts.extend(meta.get(key) or ())
    return " ".join(parts)[:2000]


def heading_text(line):
    """An ATX heading as (level, text), or None. Closing # marks are dropped, as Markdown does."""
    match = HEADING.match(line)
    if not match:
        return None
    text = match[2].rstrip()
    closed = text.rstrip("#")
    if closed != text and (not closed or closed[-1].isspace()):
        text = closed.rstrip()
    return (len(match[1]), text) if text else None


def _headings(content, first):
    headings, fence = [], None
    for number, line in enumerate(content, first):
        line = line.rstrip("\r\n")
        marker = FENCE.match(line)
        if marker:
            if fence is None:
                fence = marker[1]
            elif marker[1][0] == fence[0] and len(marker[1]) >= len(fence) and not line.strip()[len(marker[1]):]:
                fence = None
            continue
        if fence is None and (heading := heading_text(line)):
            headings.append({"line": number, "level": heading[0], "heading": heading[1][:LABEL_CHARS]})
    return headings


def outline(text):
    """ATX headings outside YAML frontmatter and fenced code, with 1-based line numbers."""
    _, body_start = frontmatter(text)
    return _headings(lines(text)[body_start - 1:], body_start)


def title(path, text):
    meta, body_start = frontmatter(text)
    if meta.get("title"):
        return meta["title"][:LABEL_CHARS]
    content = lines(text)
    opening, size = [], 0
    for line in content[body_start - 1:]:
        if size > 20000:
            break
        opening.append(line[:20000])
        size += len(line)
    headings = _headings(opening, body_start)
    if headings:
        return headings[0]["heading"]
    first = next((line.strip() for line in [*opening, *content[:body_start - 1]] if line.strip()), "")
    return first[:LABEL_CHARS] or posixpath.basename(path)


def sections(text, content):
    """Split a page at its headings, and long passages at blank lines, as (first, last, heading, cut).

    `cut` marks a section that continues the same passage rather than starting at a heading."""
    _, body_start = frontmatter(text)
    found = [(1, body_start - 1, None, False)] if body_start > 1 else []
    headings = {item["line"]: item["heading"] for item in _headings(content[body_start - 1:], body_start)}
    first, size, prose, current, cut = body_start, 0, False, None, False
    for number in range(body_start, len(content) + 1):
        line = content[number - 1]
        blank = not line.strip()
        if prose and (number in headings or size > (SECTION_CHARS if blank else 2 * SECTION_CHARS)):
            found.append((first, number - 1, current, cut))
            first, size, prose, cut = number, 0, False, number not in headings
        if number in headings:
            current = headings[number]
        elif not blank:
            prose = True
        size += len(line)
    if first <= len(content):
        found.append((first, len(content), current, cut))
    return found


def summary(text):
    """The opening paragraph of an index page: what a wiki covers."""
    content = text.splitlines()
    if content and content[0].lstrip("\ufeff").strip() == "---":
        # Existing wiki maps may start with YAML metadata. It is not the overview.
        end = next((n for n, line in enumerate(content[1:], 1) if line.strip() in ("---", "...")), None)
        if end is None:
            return ""
        content = content[end + 1:]
    paragraph = []
    for line in content:
        if HEADING.match(line) or line.lstrip().startswith(("-", "*", "|", ">")):
            if paragraph:
                break
            continue
        if not line.strip():
            if paragraph:
                break
            continue
        paragraph.append(line.strip())
    return " ".join(paragraph)[:300]


def tokens(text):
    # unicode61 folds common Latin accents and ignores combining accents.
    # Preserve precomposed multi-accent characters to match its default
    # remove_diacritics=1 tokenizer.
    text = text.lower()
    if text.isascii():
        return TOKEN.findall(text)
    folded = []
    for char in text:
        if "\u0300" <= char <= "\u036f":
            continue
        if char > "\x7f":
            parts = unicodedata.normalize("NFD", char)
            if len(parts) == 2 and "a" <= parts[0] <= "z" and unicodedata.combining(parts[1]):
                char = parts[0]
        folded.append(char)
    return TOKEN.findall("".join(folded))


def spaced(text):
    """Separate the characters of unspaced scripts, for the index and queries alike."""
    return text if text.isascii() else UNSPACED.sub(lambda run: " " + " ".join(run[0]) + " ", text)


def opening_words(text):
    """The start of a long phrase, within the length that is matched word for word."""
    kept, count = [], 0
    for word in text.split():
        size = len(tokens(word))
        if count + size > PHRASE_WORDS:
            # Keep the part of a hyphenated word that still fits, with any symbols before it.
            ends = [match.end() for match in WORD.finditer(word)][:PHRASE_WORDS - count]
            kept.append(word[:ends[-1]] if ends else "")
            break
        count += size
        kept.append(word)
    return " ".join(kept).rstrip()


def tail(text):
    """The end of an indexed passage: enough words to complete any phrase that continues after it."""
    # The original text is kept: the index also counts symbols, such as emoji, that `tokens` leaves out.
    words, start, count = text.split(), None, 0
    for start in range(len(words) - 1, -1, -1):
        count += len(tokens(words[start]))
        if count >= PHRASE_WORDS:
            break
    return " ".join(words[start:])[-20_000:] if words else ""


def word_edges(text):
    """A function moving a position inside a word to that word's end, so its rest is not taken for a word."""
    spans = [match.span() for match in WORD.finditer(text)]
    starts = [start for start, _ in spans]

    def edge(at):
        index = bisect_left(starts, at) - 1
        inside = index >= 0 and at < min(spans[index][1], len(text)) and not UNSPACED.match(text[at])
        return spans[index][1] if inside else at

    return edge


def normalized(text):
    text = spaced(text)
    return " " + " ".join(tokens(text)) + " "


def stem(word):
    # A conservative prefix, approximating the index's Porter stemming for snippet selection.
    # Numeric identifiers retain their full prefix in FTS; trimming digits
    # conflates unrelated records during fallback and passage selection.
    return word if len(word) <= 4 or not word.isalpha() else word[:max(4, len(word) - 3)]


def bounded(score):
    # Common terms have very small scores; rounding would erase their ranking.
    return score / (1 + score)


def rarity(sections, matching):
    return math.log(1 + (sections - matching + 0.5) / (matching + 0.5))


def prior(path):
    if path in CATALOGUES or path.startswith(ARCHIVE):
        return CATALOGUE_PRIOR
    return REFERENCE_PRIOR if path.startswith("reference/") else 1.0


PRIOR_SQL = (f"CASE WHEN path IN ('wiki/index.md','wiki/log.md') OR path LIKE '{ARCHIVE}%' THEN {CATALOGUE_PRIOR} "
             f"WHEN path LIKE 'reference/%' THEN {REFERENCE_PRIOR} ELSE 1 END")
# Pages with a section matching one FTS expression.
MATCHING = "SELECT page FROM spans WHERE id IN (SELECT rowid FROM sections WHERE sections MATCH ?)"


class Query:
    """Quoted phrases, -exclusions and plain terms, compiled without FTS5 operator injection.

    Each clause reaches FTS5 as one quoted string, so the index tokenizer splits query and
    content identically. Python-side matching is only a last resort when FTS5 is unavailable.
    """

    def __init__(self, text):
        if "\x00" in text:
            raise ContentError("Search queries must not contain NUL bytes.")
        self.include, self.exclude, quoted = [], [], []
        for negated, phrase, word in CLAUSE.findall(text):
            for raw in [phrase or word] if phrase or negated else self.pieces(word):
                words = tokens(spaced(raw))
                if len(words) > PHRASE_WORDS:
                    raw = opening_words(spaced(raw))
                    words = tokens(raw)
                clause = (raw, words, bool(phrase) or len(words) > 1)
                target = self.exclude if negated else self.include
                if words and clause not in target:
                    target.append(clause)
                if words and phrase and not negated:
                    quoted.append(clause)
        self.include = [clause for clause in self.include if clause[2] or clause[1][0] not in FILLER] or self.include
        if len(self.include) > MAX_TERMS:
            # A pasted paragraph: keep quoted phrases, then the longest words, which are usually the rarest.
            kept = sorted(self.include, key=lambda clause: (clause not in quoted, -len(clause[0])))[:MAX_TERMS]
            self.include = [clause for clause in self.include if clause in kept]
        # An Embedding of the question, when the similarity service is available.
        self.similar = None
        # Only pages holding every quoted phrase are returned, unless no page does.
        self.required = {n for n, clause in enumerate(self.include) if clause in quoted}

    @staticmethod
    def pieces(word):
        """A run of an unspaced script has no word boundaries: match its overlapping character pairs."""
        found, end = [], 0
        for run in UNSPACED.finditer(word):
            found.append(word[end:run.start()])
            found.extend(run[0][n:n + 2] for n in range(max(1, len(run[0]) - 1)))
            end = run.end()
        return [*found, word[end:]] if found else [word]

    @property
    def descriptive(self):
        """Whether similarity can help: identifiers and quoted phrases are matched exactly."""
        return any(n not in self.required and (UNSPACED.fullmatch(raw) or len(words) == 1 and words[0].isalpha())
                   for n, (raw, words, _) in enumerate(self.include))

    @staticmethod
    def expression(raw, tokens, phrase, prefix=True):
        quoted = '"' + spaced(raw).replace('"', '""') + '"'
        return quoted + "*" if prefix and not phrase and len(tokens[0]) >= 4 else quoted

    @staticmethod
    def found(raw, tokens, phrase, text, prefix=True):
        if phrase:
            return " " + " ".join(tokens) + " " in text
        # Match expression()'s prefix threshold in fallback scans and snippets:
        # a short word such as "art" must not match "articles" or "artificial".
        partial = prefix and len(tokens[0]) >= 4
        return " " + (stem(tokens[0]) if partial else tokens[0] + " ") in text

    def matches(self, text, path=None):
        """Approximate per-term scores for one page, used only while FTS5 is unavailable."""
        fields = [(normalized(text), 1)]
        if path is not None:
            meta, _ = frontmatter(text)
            fields.extend([(normalized(posixpath.splitext(posixpath.basename(path))[0]), 1.5),
                           (normalized(title(path, text)), 4),
                           (normalized(frontmatter_meta_text(meta)), 3)])
        if any(self.found(*clause, field, prefix=False) for clause in self.exclude for field, _ in fields):
            return {}
        scores = {n: max((weight for field, weight in fields if self.found(*clause, field)), default=0)
                  for n, clause in enumerate(self.include)}
        return {n: score for n, score in scores.items() if score}

    def scan_line(self, text):
        """The page line that holds most of the query's terms, or its opening line."""
        _, body_start = frontmatter(text)
        content = lines(text)
        scores = [sum(self.found(*clause, normalized(line)) for clause in self.include) for line in content]
        body = range(min(body_start - 1, len(content) - 1), len(content))
        best = max(body, key=scores.__getitem__)
        return best + 1 if scores[best] else opening_line(content, body_start)


def opening_line(content, body_start):
    return next((n for n in range(body_start, len(content) + 1) if content[n - 1].strip()), 1)


def passage(path, revision, content, best, page_title, heading, floor=1, offset=0):
    """A result snippet around 1-based line `best`, whose match lies within PIECE characters of `offset`.

    It never starts before line `floor`, and context never crowds out the match itself."""
    if not content:
        return {"path": path, "title": page_title, "revision": revision, "line": 1, "match_line": 1,
                "heading": heading, "snippet": ""}
    needed = min(len(content[best - 1]), offset + PIECE)
    if needed > SNIPPET_CHARS:
        shown = "…" + content[best - 1][offset:] + "".join(content[best:best - 1 + SNIPPET_LINES])
        return {"path": path, "title": page_title, "revision": revision, "line": best, "match_line": best,
                "heading": heading, "snippet": shown[:SNIPPET_CHARS]}
    start = max(floor, best - 2)
    while floor > 1 and start == floor and start < best and not content[start - 1].strip():
        start += 1
    while start < best and sum(len(line) for line in content[start - 1:best - 1]) + needed > SNIPPET_CHARS:
        start += 1
    return {"path": path, "title": page_title, "revision": revision, "line": start, "match_line": best,
            "heading": heading, "snippet": "".join(content[start - 1:start - 1 + SNIPPET_LINES])[:SNIPPET_CHARS]}


def term_weights(statistics):
    """Each term's rarity over the sections of every wiki in `statistics` together."""
    total = sum(stats["sections"] for stats in statistics)
    return [rarity(total, sum(counts)) for counts in zip(*(stats["counts"] for stats in statistics), strict=True)]


def merge(outcomes, query, limit):
    """Rank page candidates from every readable wiki together, using their combined term statistics."""
    weights = term_weights([stats for _, stats in outcomes.values()])
    hits = [{"wiki": slug, **hit} for slug, (found, _) in outcomes.items() for hit in found]
    if any(query.required <= hit["page_terms"] for hit in hits):
        hits = [hit for hit in hits if query.required <= hit["page_terms"]]
    for hit in hits:
        terms = hit.pop("terms")
        hit["score"] = bounded(sum(weights[n] * value for n, value in terms.items()) * prior(hit["path"]))
    hits.sort(key=lambda hit: (-hit["score"], prior(hit["path"]) != 1, hit["wiki"], hit["path"]))
    similar = sorted((hit for hit in hits if hit.get("similarity") is not None),
                     key=lambda hit: -hit["similarity"])
    if similar:
        # A page matching few of the question's terms earns little from its place in the word ranking.
        fused = [sum(weights[n] for n in hit["page_terms"]) / sum(weights) / (FUSION + rank)
                 for rank, hit in enumerate(hits)]
        for hit, score in zip(hits, fused, strict=True):
            hit["score"] = score * FUSION / (1 + SIMILARITY)
        for rank, hit in enumerate(similar):
            hit["score"] += SIMILARITY / (FUSION + rank) * FUSION / (1 + SIMILARITY)
        hits.sort(key=lambda hit: -hit["score"])
    hits = hits[:limit]
    match = "all" if not hits else "similar"
    for hit in hits:
        present = hit.pop("page_terms")
        hit.pop("similarity", None)
        if missing := [clause[0] for n, clause in enumerate(query.include) if n not in present]:
            hit["missing"] = missing
        if not missing:
            match = "all"
        elif present and match == "similar":
            match = "any"
    return match, hits


# Raw extracted text, catalogues and archived pages are matched by words alone.
EMBEDDED = (f"lines > 0 AND path LIKE 'wiki/%' AND path NOT LIKE '{ARCHIVE}%' "
            "AND path NOT IN ('wiki/index.md','wiki/log.md')")


class SearchIndex:
    def __init__(self, settings, slug):
        self.path = settings.state_dir / "indexes" / (slug + ".db")

    def discard(self):
        # Only derived state is discarded; accepted Git/LFS and the job journal remain intact.
        self.path.unlink(missing_ok=True)

    @staticmethod
    def create(db):
        for statement in TABLES:
            db.execute(statement)

    def connect(self, git, repo, revision):
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.path.is_symlink():
            raise OSError("Derived search index must not be a symlink")
        db = sqlite3.connect(self.path)
        try:
            if db.execute("PRAGMA user_version").fetchone()[0] != SCHEMA:
                # Start another file: dropping large tables would leave their space allocated.
                db.close()
                self.discard()
                db = sqlite3.connect(self.path)
                with db:
                    self.create(db)
                    db.execute("CREATE TABLE indexed_revision (revision TEXT NOT NULL)")
                    db.execute(f"PRAGMA user_version = {SCHEMA}")
            self.path.chmod(0o600)
            current = db.execute("SELECT revision FROM indexed_revision").fetchone()
            if not current or current[0] != revision:
                self.update(db, git, repo, revision)
            return db
        except BaseException:
            db.close()
            raise

    def update(self, db, git, repo, revision):
        """Index only files whose Git blob changed: an entry depends on nothing but its path and text."""
        blobs = {path: oid for path, oid in git.blob_ids(repo, revision) if searchable(path)}
        known = dict(db.execute("SELECT path,oid FROM pages"))
        changed = [path for path, oid in blobs.items() if known.get(path) != oid]
        with db:
            self.remove(db, [path for path, oid in known.items() if blobs.get(path) != oid])
            self.populate(db, git.texts(repo, changed, revision))
            db.executemany("UPDATE pages SET oid=? WHERE path=?", [(blobs[path], path) for path in changed])
            db.execute("DELETE FROM indexed_revision")
            db.execute("INSERT INTO indexed_revision VALUES(?)", (revision,))

    @staticmethod
    def remove(db, paths):
        for path in paths:
            page = db.execute("SELECT id FROM pages WHERE path=?", (path,)).fetchone()[0]
            db.execute("DELETE FROM sections WHERE rowid IN (SELECT id FROM spans WHERE page=?)", (page,))
            db.execute("DELETE FROM spans WHERE page=?", (page,))
            db.execute("DELETE FROM vectors WHERE page=?", (page,))
            db.execute("DELETE FROM pages WHERE id=?", (page,))

    @staticmethod
    def populate(db, documents):
        for path, text in documents:
            if text is None:
                continue
            meta, _ = frontmatter(text)
            page_title, content = title(path, text), lines(text)
            page = db.execute("INSERT INTO pages(path,title,lines,text) VALUES(?,?,?,?)",
                              (path, page_title, len(content), text)).lastrowid
            name = posixpath.splitext(posixpath.basename(path))[0]
            fields = [spaced(value) for value in (name, page_title, frontmatter_meta_text(meta))]
            before, spans = "", sections(text, content)
            for number, (first, last, heading, cut) in enumerate(spans, 1):
                span = db.execute("INSERT INTO spans(page,first,last,heading,cut) VALUES(?,?,?,?,?)",
                                  (page, first, last, heading, cut)).lastrowid
                body = spaced("".join(content[first - 1:last]))
                if cut:
                    body = before + " " + body
                before = tail(body) if number < len(spans) and spans[number][3] else ""
                db.execute("INSERT INTO sections(rowid,name,title,meta,heading,body) VALUES(?,?,?,?,?,?)",
                           (span, *fields, spaced(heading or ""), body))

    @staticmethod
    def locate(query, content):
        """The first line holding most of the query's terms and where in it they start, or None."""
        found = sqlite3.connect(":memory:")
        try:
            found.execute("CREATE VIRTUAL TABLE passages USING fts5(body, tokenize='porter unicode61')")

            def best(rows):
                found.execute("DELETE FROM passages")
                found.executemany("INSERT INTO passages(rowid,body) VALUES(?,?)", rows)
                terms = {}
                for clause in query.include:
                    for (row,) in found.execute("SELECT rowid FROM passages WHERE passages MATCH ?",
                                                (query.expression(*clause),)):
                        terms[row] = terms.get(row, 0) + 1
                return min(terms, key=lambda row: (-terms[row], row)) if terms else None

            line = best((n, spaced(text)) for n, text in enumerate(content))
            if line is None:
                # A phrase may cross line breaks. The last window that holds it starts where it begins.
                line = best((-n, spaced("".join(content[n:n + 4]))) for n in range(len(content)))
                if line is None:
                    return None
                line = -line
            if len(content[line]) <= PIECE:
                return line, 0
            text = content[line] + "".join(content[line + 1:line + 4])[:PIECE]
            edge = word_edges(text)
            # Positions inside one long word share its end: search from there once.
            starts = sorted({edge(start) for start in range(0, len(content[line]), PIECE_STEP)})
            starts = [start for start in starts if start < len(content[line])]
            piece = best((n, spaced(text[start:edge(min(start + PIECE, len(text)))]))
                         for n, start in enumerate(starts))
            return line, starts[piece or 0]
        finally:
            found.close()

    @staticmethod
    def statistics(db, query):
        """How many sections this wiki has, and how many match each term."""
        return {"sections": db.execute("SELECT count(*) FROM spans").fetchone()[0],
                "counts": [db.execute("SELECT count(*) FROM sections WHERE sections MATCH ?",
                                      (query.expression(*clause),)).fetchone()[0] for clause in query.include]}

    @classmethod
    def select(cls, db, revision, query, limit, weights=None):
        """This wiki's best pages with per-term scores, and its term statistics, for `merge`.

        `weights` are the terms' weights across all searched wikis; without them, this wiki stands alone."""
        stats = cls.statistics(db, query)
        total, counts = stats["sections"], stats["counts"]
        weights = weights or term_weights([stats])
        terms = [n for n, count in enumerate(counts) if count]
        if not terms and query.similar is None:
            return [], stats
        # Exclusions and quoted phrases apply to whole pages, whichever sections hold them.
        conditions, values = [], []
        for clause in query.exclude:
            conditions.append(f"page NOT IN ({MATCHING})")
            values.append(query.expression(*clause, prefix=False))
        phrases = [query.expression(*query.include[n]) for n in sorted(query.required)]
        quoted = " INTERSECT ".join([MATCHING] * len(phrases))
        phrased = bool(phrases) and db.execute(quoted + " LIMIT 1", phrases).fetchone() is not None
        if phrased:
            conditions.append(f"page IN ({quoted})")
            values.extend(phrases)
        eligible = " AND ".join(conditions) or "1"
        fields, arms = ",".join(map(str, WEIGHTS)), []
        for n in terms:
            # FTS5 multiplies a term's frequency score by its rarity in this index alone; undo that.
            local = math.log((total - counts[n] + 0.5) / (counts[n] + 0.5))
            local = local if local > 0 else 1e-6
            arms.append(f"SELECT rowid AS id, {n} AS term, -bm25(sections,{fields})/{local!r} AS score "
                        "FROM sections WHERE sections MATCH ?")
        db.execute("DROP TABLE IF EXISTS temp.hits")
        db.execute("CREATE TEMP TABLE hits (id INTEGER, term INTEGER, score REAL)")
        try:
            for n, arm in zip(terms, arms, strict=True):
                db.execute("INSERT INTO hits " + arm, (query.expression(*query.include[n]),))
            weighted = "CASE term " + " ".join(f"WHEN {n} THEN {weights[n]!r}" for n in terms) + " END"
            # Each eligible page is represented by its best section; `hit` blends the term scores the same way.
            best = dict(db.execute(
                "WITH ranked AS (SELECT s.page, s.id, h.score, "
                "row_number() OVER (PARTITION BY s.page ORDER BY h.score DESC, s.id) AS place "
                f"FROM (SELECT id, sum(score * {weighted}) AS score FROM hits GROUP BY id) h "
                "JOIN spans s ON s.id=h.id), "
                f"whole AS (SELECT page, sum(score * {weighted}) AS score FROM (SELECT s.page, h.term, "
                "max(h.score) AS score FROM hits h JOIN spans s ON s.id=h.id GROUP BY s.page, h.term) GROUP BY page) "
                "SELECT page, ranked.id FROM ranked JOIN whole USING (page) JOIN pages p ON p.id=page "
                f"WHERE place=1 AND {eligible} "
                f"ORDER BY ({1 - WHOLE_PAGE} * ranked.score + {WHOLE_PAGE} * whole.score) * {PRIOR_SQL} DESC, path "
                "LIMIT ?",
                (*values, limit + 10)).fetchall()) if terms else {}
            db.execute("CREATE INDEX temp.hits_id ON hits(id)")
            similarity = {}
            if query.similar is not None and (phrased or not phrases):
                similarity, stats["pending"] = cls.similarity(db, query.similar, eligible, values)
                close = 0
                for page, value in sorted(similarity.items(), key=lambda item: -item[1]):
                    if close >= limit + 10:
                        break
                    if page not in best:
                        span = db.execute(
                            "SELECT h.id FROM spans s CROSS JOIN temp.hits h ON h.id=s.id WHERE s.page=? "
                            f"GROUP BY h.id ORDER BY sum(h.score * {weighted}) DESC, h.id LIMIT 1",
                            (page,)).fetchone() if terms else None
                        if not span and value < query.similar.floor:
                            continue
                        best[page] = span[0] if span else None
                    close += 1
            return [{**cls.hit(db, revision, query, page, span), "similarity": similarity.get(page)}
                    for page, span in best.items()], stats
        finally:
            db.execute("DROP TABLE temp.hits")

    @staticmethod
    def similarity(db, question, eligible, values):
        """Each embedded page's cosine similarity to the question, and whether pages still lack a vector."""
        import numpy

        embedded = db.execute("SELECT count(*) FROM vectors WHERE model=?", (question.model,)).fetchone()[0]
        pending = db.execute("SELECT count(*) FROM pages WHERE " + EMBEDDED).fetchone()[0] > embedded
        rows = db.execute(f"SELECT page, vector FROM vectors WHERE model=? AND {eligible}",
                          (question.model, *values)).fetchall()
        size = len(question.vectors[0])
        rows = [row for row in rows if len(row[1]) == size]
        if not rows:
            return {}, pending
        matrix = numpy.frombuffer(b"".join(row[1] for row in rows), dtype=numpy.int8).reshape(len(rows), size)
        matrix = matrix.astype(numpy.float32)
        target = numpy.frombuffer(question.vectors[0], dtype=numpy.int8).astype(numpy.float32)
        scale = numpy.linalg.norm(matrix, axis=1) * numpy.linalg.norm(target)
        values = matrix @ target / numpy.maximum(scale, 1e-9)
        return {row[0]: float(value) for row, value in zip(rows, values, strict=True)}, pending

    def refresh(self, git, repo, revision):
        self.connect(git, repo, revision).close()

    def outdated(self):
        """Whether a previous version built this index, so the next search would wait for a full rebuild."""
        if self.path.is_symlink() or not self.path.exists():
            return False
        db = sqlite3.connect(self.path.absolute().as_uri() + "?mode=ro", uri=True)
        try:
            return db.execute("PRAGMA user_version").fetchone()[0] != SCHEMA
        finally:
            db.close()

    def existing(self):
        """Open the current index for background work, never creating one that was removed."""
        if self.path.is_symlink() or not self.path.exists():
            return None
        db = sqlite3.connect(self.path.absolute().as_uri() + "?mode=rw", uri=True)
        if db.execute("PRAGMA user_version").fetchone()[0] == SCHEMA:
            return db
        db.close()
        return None

    def pending(self, model, limit):
        """Pages without a vector from `model` (any model while it is unknown), as (page, blob, text, path)."""
        db = self.existing()
        if db is None:
            return []
        try:
            found = []
            for page, oid, path, page_title, text in db.execute(
                    "SELECT id,oid,path,title,text FROM pages p WHERE " + EMBEDDED + " AND NOT EXISTS "
                    "(SELECT 1 FROM vectors v WHERE v.page=p.id AND (? IS NULL OR v.model=?)) ORDER BY id LIMIT ?",
                    (model, model, limit)):
                meta, body_start = frontmatter(text)
                place = path.removeprefix("wiki/").removesuffix(".md").replace("/", " ").replace("-", " ")
                opening = "".join(lines(text)[body_start - 1:])[:OPENING_CHARS]
                found.append((page, oid, f"{page_title} ({self.path.stem} {place}) "
                                         f"{frontmatter_meta_text(meta)[:100]}\n{opening}", path))
            return found
        finally:
            db.close()

    def store(self, rows, model):
        """Keep vectors only for pages that have not changed since they were read."""
        db = self.existing()
        if db is None:
            return
        try:
            with db:
                db.executemany("INSERT OR REPLACE INTO vectors(page,model,vector) "
                               "SELECT id,?,? FROM pages WHERE id=? AND oid IS ? AND path=?",
                               [(model, vector, page, oid, path) for page, oid, path, vector in rows])
        finally:
            db.close()

    @classmethod
    def hit(cls, db, revision, query, page, span):
        path, page_title, text = db.execute("SELECT path,title,text FROM pages WHERE id=?", (page,)).fetchone()
        content = lines(text)
        meta, body_start = frontmatter(text)
        labels = normalized(page_title + " " + frontmatter_meta_text(meta))
        place = None
        if span is not None:
            first, last, heading, cut = db.execute(
                "SELECT first,last,heading,cut FROM spans WHERE id=?", (span,)).fetchone()
            place = cls.locate(query, content[first - 1:last])
            if place is None and cut:
                # Only a phrase that began before this section's cut can match here.
                first = max(body_start, first - 4)
                place = cls.locate(query, content[first - 1:last])
        offset = 0
        if place is None or (last < body_start and any(query.found(*clause, labels) for clause in query.include)):
            # Only the name, title, metadata or overall meaning matched: show the opening prose.
            line, heading = opening_line(content, body_start), None
            for item in _headings(content[body_start - 1:line], body_start):
                heading = item["heading"]
        else:
            line, offset = first + place[0], place[1]
        found = passage(path, revision, content, line, page_title, heading,
                        body_start if line >= body_start else 1, offset)
        found["terms"] = {term: (1 - WHOLE_PAGE) * (own or 0) + WHOLE_PAGE * whole for term, own, whole in db.execute(
            "SELECT term, max(CASE WHEN id=? THEN score END), max(score) FROM temp.hits "
            "WHERE id IN (SELECT id FROM spans WHERE page=?) GROUP BY term", (span, page))}
        found["page_terms"] = set(found["terms"])
        return found

    def search(self, git, repo, revision, query, limit, weights=None):
        db = self.connect(git, repo, revision)
        try:
            return self.select(db, revision, query, limit, weights)
        finally:
            db.close()

    def count(self, git, repo, revision, query):
        db = self.connect(git, repo, revision)
        try:
            return self.statistics(db, query)
        finally:
            db.close()

    @staticmethod
    def accepted_texts(git, repo, revision):
        # Avoid the batch/spool path that may have caused the disk cache failure.
        for path in git.blobs(repo, revision):
            if not searchable(path):
                continue
            try:
                yield path, git.read(repo, path, revision).decode("utf-8")
            except UnicodeError:
                continue

    def fallback(self, git, repo, revision, query, limit, weights=None):
        try:
            db = sqlite3.connect(":memory:")
            try:
                self.create(db)
            except BaseException:
                db.close()
                raise
        except sqlite3.Error:
            return self.scan(git, repo, revision, query, limit), "scan"
        try:
            self.populate(db, self.accepted_texts(git, repo, revision))
            return self.select(db, revision, query, limit, weights), "memory"
        except sqlite3.Error:
            # Once FTS is available, a matching failure must not silently change engines.
            raise ContentError("Search matching is temporarily unavailable for this wiki.") from None
        finally:
            db.close()

    def scan(self, git, repo, revision, query, limit):
        # Used only when an in-memory FTS engine cannot be created.
        hits, total, counts = [], 0, [0] * len(query.include)
        for path, text in self.accepted_texts(git, repo, revision):
            total += 1
            scores = query.matches(text, path)
            if not scores or not text.strip():
                continue
            for n in scores:
                counts[n] += 1
            content, line = lines(text), query.scan_line(text)
            heading = next((h["heading"] for h in reversed(outline("".join(content[:line])))), None)
            hits.append({**passage(path, revision, content, line, title(path, text), heading),
                         "terms": scores, "page_terms": set(scores)})
        hits.sort(key=lambda hit: (-sum(hit["terms"].values()) * prior(hit["path"]), hit["path"]))
        return hits[:limit + 10], {"sections": total, "counts": counts}

    def files(self, git, repo, revision):
        db = self.connect(git, repo, revision)
        try:
            return [{"path": path, "title": title, "lines": count} for path, title, count in db.execute(
                "SELECT path,title,lines FROM pages ORDER BY path")]
        finally:
            db.close()
