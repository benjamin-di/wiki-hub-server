"""Source-to-reference inventory shared by maintenance and raw read guidance."""

import hashlib
import json
import re

from .gitstore import ContentError, content_path
from .search import searchable

INGESTED = re.compile(r"raw/([a-f0-9]{32})(?:-[^/]+|/.+)")
GENERATED = re.compile(r"reference/(?:[a-f0-9]{32}|backfill-[a-f0-9]{64})\.txt")
SOURCE_MANIFEST = re.compile(r"reference/([a-f0-9]{32})\.json")
SOURCE_SCHEMA = "wiki-reference-sources/v1"


def source_manifest(job, sources):
    return json.dumps({"schema": SOURCE_SCHEMA, "job": job, "sources": [
        {"path": path, "sha256": digest.hex(), "reference": f"reference/{job}.txt"}
        for path, digest in sorted(sources.items())
    ]}, sort_keys=True) + "\n"


def manifest_sources(manifest, text):
    match = SOURCE_MANIFEST.fullmatch(manifest)
    if match is None or text is None:
        return []
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        return []
    job = match[1]
    if (not isinstance(data, dict) or data.get("schema") != SOURCE_SCHEMA or data.get("job") != job
            or not isinstance(data.get("sources"), list)):
        return []
    entries = []
    for entry in data["sources"]:
        if not isinstance(entry, dict) or entry.get("reference") != f"reference/{job}.txt":
            continue
        path, digest = entry.get("path"), entry.get("sha256")
        try:
            if (content_path(path) == path and path.startswith("raw/") and isinstance(digest, str)
                    and re.fullmatch(r"[a-f0-9]{64}", digest)):
                entries.append(entry)
        except ContentError:
            continue
    return entries


def backfill_reference(source):
    digest = hashlib.sha256(source.encode("utf-8")).hexdigest()
    return f"reference/backfill-{digest}.txt"


def reference_inventory(git, repo, revision):
    paths = set(git.list_files(repo, revision))
    originals = {path for path in paths if path.startswith("raw/") and not path.endswith("/.gitignore")}
    references, matched_backfills = {}, set()
    for source in sorted(originals):
        try:
            backfill = backfill_reference(source)
        except UnicodeEncodeError:
            # Keep these originals in the inventory for per-file failure reporting.
            continue
        # Ingest publishes all parts and derived visual sources with one reference.
        # Source content can quote headers, so it cannot establish coverage.
        candidates = {backfill}
        if match := INGESTED.fullmatch(source):
            candidates.add(f"reference/{match[1]}.txt")
        if covered := candidates & paths:
            references[source] = set(covered)
            if backfill in covered:
                matched_backfills.add(backfill)
    manifests = sorted(path for path in paths if SOURCE_MANIFEST.fullmatch(path))
    for manifest, text in git.texts(repo, manifests, revision):
        for entry in manifest_sources(manifest, text):
            if entry["path"] in originals and entry["reference"] in paths:
                references.setdefault(entry["path"], set()).add(entry["reference"])
    # A renamed or migrated reference names its original on its first line;
    # later lines are source content and may quote headers. Generated names are
    # already mapped above, so only the few other references are read.
    texts = sorted(path for path in paths if searchable(path) and path.startswith("reference/")
                   and (not GENERATED.fullmatch(path)
                        or path.startswith("reference/backfill-") and path not in matched_backfills))
    for reference, text in git.texts(repo, texts, revision):
        first = (text or "").lstrip("\ufeff").split("\n", 1)[0].rstrip("\r")
        # Only the first source is trusted: a one-file backfill reference and a
        # combined ingest reference look alike, and a missed part only costs a
        # duplicate extraction while a false match would hide missing text.
        if first.startswith("Source: ") and (source := first[8:]) in originals:
            references.setdefault(source, set()).add(reference)
    return sorted(originals), {source: sorted(found) for source, found in references.items()}
