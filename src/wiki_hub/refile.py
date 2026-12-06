"""Move preserved originals and their path citations without re-extraction."""

import hashlib
import json
import re
from html import unescape
from os.path import commonprefix
from urllib.parse import unquote

from markdown_it.common.utils import unescapeAll

from .citations import (
    AUTHORED_ESCAPE,
    CJK,
    PATH_LEFT,
    PERCENT,
    PLAIN_END,
    CitationInventory,
    apply_edits,
    rewrite,
    sentence_boundary,
)
from .gitstore import LFS_POINTER, ContentError, content_path
from .references import INGESTED, manifest_sources, source_manifest

WINDOWS_DEVICE = re.compile(r"(?i)(?:con|prn|aux|nul|com[1-9¹²³]|lpt[1-9¹²³]|conin\$|conout\$)")
RAW_PATH_LEFT = re.compile(PATH_LEFT)
# Data files also end a path at an anchor, query value, entity or JSON escape.
DATA_END = "#&=\\"


def data_end(char, path, inventory):
    # An entity or escape may encode the rest of a longer known filename.
    return char in DATA_END and not (char in "&\\" and inventory.extended(path))


def raw_path(path, *, destination=False):
    if content_path(path) != path or not path.startswith("raw/"):
        raise ContentError("Use an exact path below raw/.")
    try:
        valid = len(path.encode()) <= 4095 and all(
            len(part.encode()) <= 255 and not any(ord(char) < 32 or char in '<>"|?*' for char in part)
            for part in path.split("/")
        )
    except UnicodeEncodeError:
        valid = False
    if not valid or (destination and any(
        part.endswith((".", " ")) or WINDOWS_DEVICE.fullmatch(part.split(".", 1)[0].rstrip(" "))
        for part in path.split("/")
    )):
        raise ContentError("Use a safe original path without Windows device names or trailing dots or spaces.")
    return path


def moved_paths(paths, source, destination):
    moves = {path: destination + path[len(source):] for path in paths
             if path == source or path.startswith(source + "/")}
    if not moves:
        raise ContentError("The original or bundle folder is not in the accepted tree.")
    if destination == source or destination.startswith(source + "/"):
        raise ContentError("The destination must be outside the original or bundle being moved.")
    def windows_key(path):
        return "/".join(part.rstrip(" .").casefold() for part in path.split("/"))

    occupied = {}
    for path in paths:
        parts = path.split("/")
        for end in range(1, len(parts) + 1):
            prefix = "/".join(parts[:end])
            occupied.setdefault(windows_key(prefix), set()).add(prefix)
    for target in moves.values():
        raw_path(target, destination=True)
        parts = target.split("/")
        for end in range(1, len(parts) + 1):
            prefix = "/".join(parts[:end])
            aliases = occupied.get(windows_key(prefix), set())
            if aliases and (end == len(parts) or aliases != {prefix} or prefix in paths):
                raise ContentError("The refile destination would overwrite or collide with accepted content.")
    if windows_key(destination) in occupied:
        raise ContentError("The refile destination already exists.")
    target_folders = {"/".join(path.split("/")[:end]) for path in moves.values()
                      for end in range(1, path.count("/") + 2)}
    if len({path.casefold() for path in target_folders}) != len(target_folders):
        raise ContentError("The moved originals would collide on a case-insensitive file system.")
    return moves


def rewrite_text(text, page, moves, originals):
    return CitationRewrite(moves, originals).page(text, page)


class CitationRewrite:
    def __init__(self, moves, paths):
        self.moves = moves
        self.basenames = {path.rsplit("/", 1)[-1] for path in moves}
        self.spaced = any(" " in name for name in self.basenames)
        self.before = CitationInventory(paths)
        self.after = CitationInventory(self.before.paths.difference(moves).union(moves.values()))

    def possible(self, text):
        if any(name in text for name in self.basenames):
            return True
        candidates = []
        if AUTHORED_ESCAPE.search(text):
            candidates.extend((unescape(text), unescapeAll(text)))
        if PERCENT.search(text) or candidates:
            candidates = [unquote(value) for value in (text, *candidates)] + candidates
        if self.spaced:
            candidates.extend(re.sub(r"\r\n?|\n", " ", value) for value in (text, *candidates))
        return any(name in value for value in candidates for name in self.basenames)

    def page(self, text, page):
        return rewrite(text, page, self.moves, self.before, self.after) if self.possible(text) else text


def rewrite_origin(value, moves):
    if value in moves:
        return moves[value]
    for old, new in sorted(moves.items(), key=lambda item: len(item[0]), reverse=True):
        suffix = value.removeprefix(old)
        if suffix != value and suffix.startswith((" [", ": ")):
            return new + suffix
    return value


def rewrite_json(value, moves, *, visuals=False):
    if isinstance(value, str):
        return moves.get(value, value)
    if isinstance(value, list):
        return [rewrite_json(item, moves, visuals=visuals) for item in value]
    if isinstance(value, dict):
        return {
            key: (rewrite_origin(item, moves) if visuals and key == "origin" and isinstance(item, str)
                  else rewrite_json(item, moves, visuals=visuals))
            for key, item in value.items()
        }
    return value


def rewrite_verbatim(text, moves, inventory, prefix):
    edits, position, stop = [], 0, len(text)
    while (start := text.find(prefix, position)) != -1:
        position = start + len("raw/")
        if not RAW_PATH_LEFT.match(text, start):
            continue
        path = inventory.longest_at(text, start, stop)
        if not path:
            continue
        end = start + len(path)
        boundary = end
        while boundary < stop and text[boundary] in ".*_":
            boundary += 1
        if (boundary == stop or PLAIN_END.match(text, boundary) or CJK.match(text, boundary)
                or data_end(text[boundary], path, inventory) or sentence_boundary(text[boundary])):
            position = end
            if path in moves:
                edits.append((start, end, moves[path]))
    return apply_edits(text, edits) if edits else text


def rewrite_references(work, paths, moves, *, targets=None):
    if not moves:
        return
    header = re.compile(r"(?m)^(\ufeff?(?:Source|Visual input): )([^\r\n]+)")
    citations = CitationRewrite(moves, paths)
    prefix = commonprefix(list(moves))
    for path in paths if targets is None else targets:
        if not path.startswith(("wiki/", "output/", "reference/")):
            continue
        target = work / path
        if not target.is_file():
            continue
        if path.startswith("reference/") and target.suffix not in {".txt", ".md", ".json"}:
            continue
        with target.open("rb") as stream:
            sample = stream.read(8192)
            if b"\0" in sample or (len(sample) <= 1024 and LFS_POINTER.fullmatch(sample)):
                continue
            data = sample + stream.read()
        try:
            text = data.decode("utf-8")
        except UnicodeError:
            continue
        if "\0" in text:
            continue
        if path.startswith("reference/") and target.suffix == ".json":
            try:
                value = json.loads(text)
                updated = rewrite_json(value, moves, visuals=path.endswith("-visuals.json"))
            except (ValueError, RecursionError):
                continue
            revised = json.dumps(updated, ensure_ascii=True, indent=2) + "\n" if updated != value else text
        elif path.startswith("reference/"):
            revised = header.sub(lambda match: match[1] + moves.get(match[2], match[2]), text)
        elif path.endswith(".md"):
            revised = citations.page(text, path)
        else:
            revised = rewrite_verbatim(text, moves, citations.before, prefix)
        if revised != text:
            target.write_bytes(revised.encode())


def legacy_manifests(work, paths, moves):
    jobs = {match[1] for path in moves if (match := INGESTED.fullmatch(path))
            and f"reference/{match[1]}.txt" in paths}
    created = []
    for job in sorted(jobs):
        path = f"reference/{job}.json"
        target = work / path
        if path in paths:
            try:
                existing = manifest_sources(path, target.read_text(encoding="utf-8"))
            except UnicodeError:
                existing = []
        else:
            existing = []
        sources = {entry["path"]: bytes.fromhex(entry["sha256"]) for entry in existing}
        for candidate in paths:
            match = INGESTED.fullmatch(candidate)
            if not match or match[1] != job or candidate in sources:
                continue
            with (work / candidate).open("rb") as stream:
                pointer = LFS_POINTER.fullmatch(stream.read(1024))
                stream.seek(0)
                sources[candidate] = (bytes.fromhex(pointer[1].decode()) if pointer
                                      else hashlib.file_digest(stream, "sha256").digest())
        if path in paths and not existing:
            raise ContentError("A legacy original's source manifest already exists but cannot be read.")
        target.write_text(source_manifest(job, {moves.get(name, name): digest for name, digest in sources.items()}),
                          encoding="utf-8")
        created.append(path)
    return created
