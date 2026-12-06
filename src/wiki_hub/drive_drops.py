"""Discover and capture SMB intake without trusting device-owned directories."""

import hashlib
import os
import stat
import tempfile
from dataclasses import dataclass
from html import escape
from pathlib import Path
from urllib.parse import quote, urlencode

from .drive import (
    PERMISSION_DENIED,
    DriveError,
    DriveUnavailable,
    drop_tree_stats,
    read_stable,
    stat_key,
)
from .drive_ignore import ignored_name, ignored_paths
from .extraction_bundle import MAX_SOURCE_PARTS, source_name
from .filing import safe_path, windows_key
from .gitstore import LFS_POINTER, ContentError

DROP_LIMIT = 32 * 1024 * 1024


def status_table(rows, url):
    def cell(text):
        return escape(str(text or ""))

    def remote(route, **query):
        return escape(url.rstrip("/") + route + ("?" + urlencode(query) if query else ""), quote=True)

    def drive_link(wiki, path):
        if not path:
            return ""
        href = quote(f"./{wiki}/{path}", errors="replace")
        return f'<a href="{href}">{cell(path)}</a>'

    lines = ["<table><thead><tr><th>Item</th><th>Wiki</th><th>Status</th><th>Filed path</th>"
             "<th>Changed pages</th><th>Details</th></tr></thead><tbody>"]
    for row in rows:
        state = row["state"]
        if state == "Duplicate":
            state += " of " + row["filed_path"]
        link = ""
        filed = drive_link(row["wiki"], row.get("filed_path"))
        pages = ", ".join(drive_link(row["wiki"], path) for path in row.get("changed_pages", []))
        if row.get("job"):
            link = f' <a href="{remote("/drive/job", id=row["job"])}">Job</a>'
        if row.get("can_ingest"):
            link += f' <a href="{remote("/drive/status", path=row["selector"])}">Ingest now</a>'
        lines.append(f"<tr><td>{cell(row['path'])}</td><td>{cell(row['wiki'])}</td><td>{cell(state)}</td>"
                     f"<td>{filed}</td><td>{pages}</td>"
                     f"<td>{cell(row.get('reason'))}{link}</td></tr>")
    return "\n".join([*lines, "</tbody></table>"])


def status_html(rows, url):
    page = ('<!doctype html><html lang="en"><meta charset="utf-8">'
            '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; style-src \'unsafe-inline\'">'
            '<title>Wiki status</title><style>body{font:1rem system-ui,sans-serif;margin:2rem}'
            'table{border-collapse:collapse}th,td{text-align:left;padding:.5rem;border:1px solid #888}</style>'
            '<h1>Wiki drive status</h1><p>Pending drops and results from the last seven days. '
            'Reopen this file to refresh.</p>'
            + status_table(rows, url) + '</html>')
    return page.encode("utf-8", "replace")


@dataclass(frozen=True)
class Drop:
    path: str
    uid: int
    bundle: bool
    entries: dict
    problem: str | None = None


def entry_stat(descriptor, name):
    return os.stat(name, dir_fd=descriptor, follow_symlinks=False)


def discover(drive, number, slug, revision):
    view = drive.person_root(number) / slug
    raw = view / "raw"
    repo = drive.git.repo(slug)
    candidates = {}

    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    oversized, unreadable = set(), set()

    def collect(descriptor, prefix, parent=None, depth=0):
        with os.scandir(descriptor) as children:
            for child in children:
                name = child.name
                try:
                    info = entry_stat(descriptor, name)
                except FileNotFoundError:
                    continue
                folder = stat.S_ISDIR(info.st_mode)
                if ignored_name(name, directory=folder):
                    continue
                path = f"{prefix}/{name}"
                accepted = parent is None and folder and drive._accepted_raw_info(info)
                if not accepted:
                    if info.st_uid == os.getuid() and parent is None:
                        continue
                    key = parent or path
                    entries = candidates.setdefault(key, {})
                    if len(entries) >= 1024 or depth >= 64:
                        oversized.add(key)
                        return
                    entries[path] = (info, folder)
                if folder:
                    try:
                        nested = os.open(name, flags, dir_fd=descriptor)
                    except (FileNotFoundError, NotADirectoryError):
                        continue
                    except PermissionError:
                        if accepted:
                            raise
                        unreadable.add(key)
                        continue
                    try:
                        if not os.path.samestat(os.fstat(nested), info):
                            continue
                        collect(nested, path, None if accepted else parent or path, depth + 1)
                    finally:
                        os.close(nested)

    try:
        descriptor = os.open(raw, flags)
    except (FileNotFoundError, NotADirectoryError):
        return {}
    try:
        if not drive._accepted_raw_info(os.fstat(descriptor)):
            return {}
        collect(descriptor, "raw")
    finally:
        os.close(descriptor)
    checks = {path + ("/" if folder else "") for entries in candidates.values()
              for path, (_, folder) in entries.items()}
    ignored = {path.rstrip("/") for path in ignored_paths(drive.git, repo, revision, checks)}
    result = {}
    for path, entries in candidates.items():
        entries = {name: (info, folder) for name, (info, folder) in entries.items()
                   if not any(name == prefix or name.startswith(prefix + "/") for prefix in ignored)}
        if path not in entries:
            continue
        root, bundle = entries[path]
        files = {name: info for name, (info, folder) in entries.items() if not folder}
        problem = None
        if path in unreadable:
            problem = PERMISSION_DENIED
        elif path in oversized:
            problem = "This drop folder is too deep or contains too many entries."
        elif any(info.st_uid != root.st_uid for info, _ in entries.values()):
            problem = "A bundle must contain drops from one device account."
        elif any(not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 for info in files.values()):
            problem = "Only regular files without links can be submitted."
        elif len(files) > MAX_SOURCE_PARTS:
            problem = "A folder drop can contain at most 20 files."
        elif sum(info.st_size for info in files.values()) > min(DROP_LIMIT, drive.settings.upload_limit):
            problem = "This drop exceeds the upload limit (at most 32 MB)."
        elif not files or any(info.st_size == 0 for info in files.values()):
            problem = "A drop must contain nonempty files."
        try:
            for name, (_, folder) in entries.items():
                safe_path(name, directory=folder)
            for name in files:
                source_name(Path(name).name)
            if len({windows_key(name) for name in entries}) != len(entries):
                raise ContentError("This drop has names that collide on Windows.")
        except ContentError as exc:
            problem = str(exc)
        result[path] = Drop(path, root.st_uid, bundle,
                            {name: [*stat_key(info), folder] for name, (info, folder) in entries.items()}, problem)
    return result


def is_held(drop, report, slug):
    if not isinstance(report, dict):
        return True
    opened = report.get(slug, {})
    inodes = set(opened.values())
    return (any(path in opened or key[2] in inodes for path, key in drop.entries.items())
            or drop.bundle and any(path.startswith(drop.path + "/") for path in opened))


def capture(drive, number, slug, drop, revision):
    view = drive.person_root(number) / slug
    files = {name: read_stable(view, name, key[:-1], DROP_LIMIT)
             for name, key in sorted(drop.entries.items()) if not key[-1]}
    if discover(drive, number, slug, revision).get(drop.path) != drop or is_held(drop, drive.open_files(number), slug):
        raise DriveUnavailable("This drop changed before intake.")
    digests = {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}
    if not drop.bundle:
        return [(Path(drop.path).name, files[drop.path])], None, digests
    sources, paths = [], {}
    for index, (name, content) in enumerate(files.items(), 1):
        basename = Path(name).name
        staged = f"part-{index:02d}{Path(basename).suffix}"
        paths[staged] = name.removeprefix(drop.path + "/")
        sources.append((staged, content))
    return sources, {"name": Path(drop.path).name, "paths": paths}, digests


def accepted_digests(git, repo, revision, cache):
    entries = {}
    for row in git.run(repo, "ls-tree", "-r", "-z", revision, "--", "raw").split(b"\0"):
        if row:
            metadata, path = row.split(b"\t", 1)
            mode, _, oid = metadata.decode().split()
            if mode in ("100644", "100755"):
                entries[path.decode("utf-8", "surrogateescape")] = oid
    needed = set(entries.values()) - cache.keys()
    if needed:
        with tempfile.TemporaryFile() as stream:
            git.run(repo, "cat-file", "--batch", input_data="".join(oid + "\n" for oid in needed).encode(),
                    output_file=stream)
            stream.seek(0)
            for oid in needed:
                header = stream.readline().split()
                if len(header) != 3 or header[0].decode() != oid or header[1] != b"blob":
                    raise DriveUnavailable("Could not verify accepted originals for deduplication.")
                remaining = int(header[2])
                head = stream.read(min(remaining, 1024))
                pointer = LFS_POINTER.fullmatch(head) if remaining == len(head) else None
                digest = hashlib.sha256(head)
                remaining -= len(head)
                while remaining:
                    block = stream.read(min(remaining, 1 << 20))
                    if not block:
                        raise DriveUnavailable("Could not read an accepted original.")
                    digest.update(block)
                    remaining -= len(block)
                if stream.read(1) != b"\n":
                    raise DriveUnavailable("Could not read an accepted Git object.")
                cache[oid] = pointer[1].decode() if pointer else digest.hexdigest()
    return {cache[oid]: path for path, oid in sorted(entries.items(), reverse=True)}


def retired_matches(retired, drop, digests):
    try:
        if drop.bundle:
            actual = drop_tree_stats(retired)
            prefix = drop.path + "/"
            expected = {path.removeprefix(prefix) if path != drop.path else ".": key
                        for path, key in drop.entries.items()}
            if actual.keys() != expected.keys():
                return False
            # Renaming the directory itself changes ctime.
            actual["."][3] = expected["."][3]
            if actual != expected:
                return False
        for path, digest in digests.items():
            key = drop.entries[path][:-1]
            if path == drop.path:
                actual = stat_key(retired.lstat())
                if actual[:3] != key[:3]:
                    return False
                data = read_stable(retired.parent, retired.name, actual, DROP_LIMIT)
            else:
                data = read_stable(retired, path.removeprefix(drop.path + "/"), key, DROP_LIMIT)
            if hashlib.sha256(data).hexdigest() != digest:
                return False
        return True
    except (OSError, DriveError, RecursionError):
        return False
