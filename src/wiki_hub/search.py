"""Disposable per-wiki FTS5 indexes, bound to an accepted Git revision."""

import posixpath
import re
import sqlite3
import unicodedata

from .gitstore import ContentError, content_path

SCHEMA = 5
TOKEN = re.compile(r"[^\W_]+")
CLAUSE = re.compile(r'(-?)(?:"([^"]*)"|(\S+))')
HEADING = re.compile(r" {0,3}(#{1,6})\s+(.*?)\s*#*\s*$")
FENCE = re.compile(r" {0,3}(`{3,}|~{3,})")
FM_KEY = re.compile(r"^([A-Za-z0-9_-]+)\s*:\s*(.*)$")
SNIPPET_LINES = 8
DOCUMENTS = ("CREATE VIRTUAL TABLE documents USING fts5(path UNINDEXED, name, title, meta, body, "
             "lines UNINDEXED, tokenize='porter unicode61')")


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
    raw_lines = [line.rstrip("\r") for line in text[:20000].split("\n")]
    if not raw_lines or raw_lines[0].lstrip("\ufeff").strip() != "---":
        return {}, 1
    end = next((n for n, line in enumerate(raw_lines[1:201], 1) if line.strip() in ("---", "...")), None)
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


def outline(text):
    """ATX headings outside YAML frontmatter and fenced code, with 1-based line numbers."""
    _, body_start = frontmatter(text)
    headings, fence = [], None
    for number, line in enumerate(lines(text), 1):
        if number < body_start:
            continue
        line = line.rstrip("\r\n")
        marker = FENCE.match(line)
        if marker:
            if fence is None:
                fence = marker[1]
            elif marker[1][0] == fence[0] and len(marker[1]) >= len(fence) and not line.strip()[len(marker[1]):]:
                fence = None
            continue
        heading = None if fence else HEADING.match(line)
        if heading and heading[2]:
            headings.append({"line": number, "level": len(heading[1]), "heading": heading[2]})
    return headings


def title(path, text):
    meta, body_start = frontmatter(text[:20000])
    if meta.get("title"):
        return meta["title"][:200]
    headings = outline(text[:20000])
    if headings:
        return headings[0]["heading"][:200]
    all_lines = lines(text)
    body_lines = all_lines[body_start - 1:]
    first = next((line.strip() for line in body_lines if line.strip()), "")
    if not first and body_start > 1:
        first = next((line.strip() for line in all_lines if line.strip()), "")
    return first[:200] or posixpath.basename(path)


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


def normalized(text):
    return " " + " ".join(tokens(text)) + " "


def stem(word):
    # A conservative prefix, approximating the index's Porter stemming for snippet selection.
    # Numeric identifiers retain their full prefix in FTS; trimming digits
    # conflates unrelated records during fallback and passage selection.
    return word if len(word) <= 4 or not word.isalpha() else word[:max(4, len(word) - 3)]


def bounded(score):
    # Bound scores for merged results; per-wiki BM25 remains dependent on each corpus.
    # Common terms have very small BM25 values; rounding erases their ranking.
    return score / (1 + score)


class Query:
    """Quoted phrases, -exclusions and plain terms, compiled without FTS5 operator injection.

    Each clause reaches FTS5 as one quoted string, so the index tokenizer splits query and
    content identically. Python-side matching is only a last resort when FTS5 is unavailable.
    """

    def __init__(self, text):
        if "\x00" in text:
            raise ContentError("Search queries must not contain NUL bytes.")
        self.include, self.exclude = [], []
        for negated, phrase, word in CLAUSE.findall(text):
            raw = phrase or word
            words = tokens(raw)
            if words:
                clause = (raw, words, bool(phrase) or len(words) > 1)
                (self.exclude if negated else self.include).append(clause)

    @staticmethod
    def expression(raw, tokens, phrase, prefix=True):
        quoted = '"' + raw.replace('"', '""') + '"'
        return quoted + "*" if prefix and not phrase and len(tokens[0]) >= 4 else quoted

    def fts(self, any_term=False):
        positive = (" OR " if any_term else " AND ").join(self.expression(*clause) for clause in self.include)
        if not self.exclude:
            return positive
        negative = " OR ".join(self.expression(*clause, prefix=False) for clause in self.exclude)
        return f"({positive}) NOT ({negative})"

    @staticmethod
    def found(raw, tokens, phrase, text, prefix=True):
        if phrase:
            return " " + " ".join(tokens) + " " in text
        # Match expression()'s prefix threshold in fallback scans and snippets:
        # a short word such as "art" must not match "articles" or "artificial".
        partial = prefix and len(tokens[0]) >= 4
        return " " + (stem(tokens[0]) if partial else tokens[0] + " ") in text

    def matches(self, text, any_term=False, path=None):
        """A content-scan approximation of fts(), used only while the index is unavailable."""
        fields = [(normalized(text), 1)]
        if path is not None:
            meta, _ = frontmatter(text)
            fields.extend([(normalized(posixpath.splitext(posixpath.basename(path))[0]), 1.5),
                           (normalized(title(path, text)), 4),
                           (normalized(frontmatter_meta_text(meta)), 3)])
        hits = [max((weight for field, weight in fields if self.found(*clause, field)), default=0)
                for clause in self.include]
        if not any(hits) or (not any_term and not all(hits)):
            return 0
        excluded = any(self.found(*clause, field, prefix=False) for clause in self.exclude for field, _ in fields)
        return 0 if excluded else sum(hits)

    def passage(self, path, revision, text, score, match_line=None, page_title=None):
        content = lines(text)
        if not content:
            return None
        _, body_start = frontmatter(text)
        body_idx = body_start - 1 if body_start - 1 < len(content) else 0
        if match_line is None:
            # Used only by the last-resort scan, not by either FTS path.
            scores = [sum(self.found(*clause, normalized(line)) for clause in self.include) for line in content]
            body_best = max(range(body_idx, len(content)), key=scores.__getitem__)
            if scores[body_best] > 0:
                best = body_best
            elif body_idx > 0:
                best = next((i for i in range(body_idx, len(content)) if content[i].strip()), 0)
            else:
                best = max(range(len(content)), key=scores.__getitem__)
        else:
            best = match_line - 1
        min_start = body_idx if best >= body_idx else 0
        start = max(min_start, best - 2)
        if body_idx > 0 and start == body_idx:
            while start < best and not content[start].strip():
                start += 1
        # Long context lines must not consume the snippet before its matching line.
        while start < best and sum(len(line) for line in content[start:best]) >= 1000:
            start += 1
        heading = next((h["heading"] for h in reversed(outline("".join(content[:best + 1])))), None)
        return {"path": path, "title": page_title or title(path, text), "revision": revision,
                "score": bounded(score), "line": start + 1, "match_line": best + 1, "heading": heading,
                "snippet": "".join(content[start:start + SNIPPET_LINES])[:1500]}


class SearchIndex:
    def __init__(self, settings, slug):
        self.path = settings.state_dir / "indexes" / (slug + ".db")

    def discard(self):
        # Only derived state is discarded; accepted Git/LFS and the job journal remain intact.
        self.path.unlink(missing_ok=True)

    def connect(self, git, repo, revision):
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.path.is_symlink():
            raise OSError("Derived search index must not be a symlink")
        db = sqlite3.connect(self.path)
        try:
            self.path.chmod(0o600)
            if db.execute("PRAGMA user_version").fetchone()[0] != SCHEMA:
                with db:
                    db.execute("DROP TABLE IF EXISTS documents")
                    db.execute("DROP TABLE IF EXISTS indexed_revision")
                    db.execute("CREATE TABLE indexed_revision (revision TEXT NOT NULL)")
                    # Only the file name is searchable: folder names and extensions match every page.
                    db.execute(DOCUMENTS)
                    db.execute(f"PRAGMA user_version = {SCHEMA}")
            current = db.execute("SELECT revision FROM indexed_revision").fetchone()
            if not current or current[0] != revision:
                names = [path for path in git.list_files(repo, revision) if searchable(path)]
                with db:
                    db.execute("DELETE FROM documents")
                    self.populate(db, git.texts(repo, names, revision))
                    db.execute("DELETE FROM indexed_revision")
                    db.execute("INSERT INTO indexed_revision VALUES(?)", (revision,))
            return db
        except BaseException:
            db.close()
            raise

    @staticmethod
    def _row(path, text):
        meta, _ = frontmatter(text)
        return (path, posixpath.splitext(posixpath.basename(path))[0], title(path, text),
                frontmatter_meta_text(meta), text, len(lines(text)))

    @classmethod
    def populate(cls, db, documents):
        db.executemany(
            "INSERT INTO documents(path,name,title,meta,body,lines) VALUES(?,?,?,?,?,?)",
            (cls._row(path, text) for path, text in documents if text is not None),
        )

    @staticmethod
    def _first_body_line(text, body_start):
        if body_start <= 1:
            return 1
        content = lines(text)
        if body_start - 1 >= len(content):
            return 1
        for idx in range(body_start - 1, len(content)):
            if content[idx].strip():
                return idx + 1
        return 1

    @classmethod
    def match_line(cls, db, rowid, query, text):
        # Ask FTS itself which line range matches. Whole-document highlight/snippet
        # renderers are quadratic for dense matches on supported SQLite versions.
        _, body_start = frontmatter(text)
        positive = " OR ".join(query.expression(*clause) for clause in query.include)
        body_query = f"body : ({positive})"
        if not db.execute("SELECT 1 FROM documents WHERE rowid=? AND documents MATCH ?",
                          (rowid, body_query)).fetchone():
            return cls._first_body_line(text, body_start)  # Filename/title/meta-only match: show the opening.
        starts = [0] + [match.end() for match in re.finditer("\n", text) if match.end() < len(text)]
        if len(starts) == 1:
            return 1
        body_idx = body_start - 1 if body_start - 1 < len(starts) else 0
        passage = sqlite3.connect(":memory:")
        try:
            passage.execute("CREATE VIRTUAL TABLE passages USING fts5(body, tokenize='porter unicode61')")

            def matches(first, last):
                passage.execute("DELETE FROM passages")
                passage.execute("INSERT INTO passages VALUES(?)", (text[first:last],))
                return bool(passage.execute("SELECT 1 FROM passages WHERE passages MATCH ?", (positive,)).fetchone())

            if body_idx > 0 and not matches(starts[body_idx], len(text)):
                return cls._first_body_line(text, body_start)
            base_offset = starts[body_idx]
            # The earliest matching prefix ends where a positive clause completes.
            low, high = body_idx, len(starts) - 1
            while low < high:
                middle = (low + high) // 2
                if matches(base_offset, starts[middle + 1]):
                    high = middle
                else:
                    low = middle + 1
            end = starts[low + 1] if low + 1 < len(starts) else len(text)
            # Removing leading whole lines is also monotone. The last matching
            # suffix starts on an actual match, including cross-line phrases.
            low, high = body_idx, low
            while low < high:
                middle = (low + high + 1) // 2
                if matches(starts[middle], end):
                    low = middle
                else:
                    high = middle - 1
            return low + 1
        finally:
            passage.close()

    @classmethod
    def select(cls, db, revision, query, limit, any_term=False):
        expression = query.fts(any_term)
        rows = db.execute(
            "SELECT rowid,path,title,bm25(documents,0,1.5,4.0,3.0,1.0,0) AS score FROM documents "
            "WHERE documents MATCH ? "
            "ORDER BY (CASE WHEN path LIKE 'wiki/%' THEN 0 ELSE 1 END), score, path LIMIT ?",
            (expression, limit),
        ).fetchall()
        hits = []
        for rowid, path, page_title, score in rows:
            body = db.execute("SELECT body FROM documents WHERE rowid=?", (rowid,)).fetchone()[0]
            if hit := query.passage(path, revision, body, -score, cls.match_line(db, rowid, query, body),
                                    page_title=page_title):
                hits.append(hit)
        return hits

    def search(self, git, repo, revision, query, limit, any_term=False):
        db = self.connect(git, repo, revision)
        try:
            return self.select(db, revision, query, limit, any_term)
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

    def fallback(self, git, repo, revision, query, limit):
        try:
            db = sqlite3.connect(":memory:")
            try:
                db.execute(DOCUMENTS)
            except BaseException:
                db.close()
                raise
        except sqlite3.Error:
            return self.scan(git, repo, revision, query, limit)
        try:
            self.populate(db, self.accepted_texts(git, repo, revision))
            hits = self.select(db, revision, query, limit)
            loose = [] if hits or len(query.include) < 2 else self.select(db, revision, query, limit, True)
            return hits, loose, "memory"
        except sqlite3.Error:
            # Once FTS is available, a matching failure must not silently change engines.
            raise ContentError("Search matching is temporarily unavailable for this wiki.") from None
        finally:
            db.close()

    def scan(self, git, repo, revision, query, limit):
        # Used only when an in-memory FTS engine cannot be created.
        hits, loose = [], []
        for path, text in self.accepted_texts(git, repo, revision):
            for target, any_term in ((hits, False), (loose, True)):
                score = query.matches(text, any_term, path)
                if score and (hit := query.passage(path, revision, text, score)):
                    target.append(hit)
        for target in (hits, loose):
            target.sort(key=lambda item: (0 if item["path"].startswith("wiki/") else 1, -item["score"], item["path"]))
        return hits[:limit], [] if hits else loose[:limit], "scan"

    def files(self, git, repo, revision):
        db = self.connect(git, repo, revision)
        try:
            return [{"path": path, "title": title, "lines": count} for path, title, count in db.execute(
                "SELECT path,title,lines FROM documents ORDER BY path")]
        finally:
            db.close()
