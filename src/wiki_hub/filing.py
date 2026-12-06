"""Validate original placement and exchange filing declarations with workers."""

import json
import os
import stat
import unicodedata
from collections import Counter
from pathlib import PurePosixPath

from .drive_ignore import ignored_name
from .gitstore import ContentError
from .lifecycle import safe_remove
from .refile import raw_path

JOB_DIR = ".wiki-job"
REQUEST = "filing-request.json"
DECLARATION = "filing.json"
REQUEST_SCHEMA = "wiki-filing-request/v1"
DECLARATION_SCHEMA = "wiki-filing/v1"
FILING_CAPABILITY = "filing-v1"
UNFILED = "raw/unfiled"
MAX_DECLARATION = 16_384
PROMPT = (
    "Read `.wiki-job/filing-request.json` and any filing rules in `AGENTS.md`. Choose an existing raw/ folder "
    "or one new level below an existing folder. Cite each original by its provisional path. "
    "Do not move or copy originals; the Hub files them after your edits."
)


def safe_path(path, *, directory=False):
    raw_path(path, destination=True)
    parts = path.split("/")
    if any(len(part) > 120 or ignored_name(part, directory=directory or idx < len(parts) - 1)
           or any(unicodedata.category(char) == "Cc" for char in part) for idx, part in enumerate(parts)):
        raise ContentError("Use safe path segments of at most 120 characters, not excluded by intake rules.")
    return path


def exact_placement(folder):
    return {"mode": "exact", "folder": folder}


def parse_placement(value):
    if value is None or value == {"mode": "auto"}:
        return {"mode": "auto"}
    if isinstance(value, dict) and set(value) == {"mode", "folder"} and value["mode"] == "exact":
        folder = value["folder"]
        if isinstance(folder, str):
            return exact_placement(safe_path(folder.removesuffix("/"), directory=True))
    raise ContentError("Placement must be auto or name an exact folder below raw/.")


def windows_key(path):
    return "/".join(part.rstrip(" .").casefold() for part in path.split("/"))


def folder_counts(paths):
    counts = Counter()
    for path in paths:
        if not path.startswith("raw/"):
            continue
        parts = path.split("/")
        for depth in range(2, min(len(parts), 5)):
            counts["/".join(parts[:depth])] += int(parts[-1] != ".gitignore")
    return counts


def folder_suggestions(paths, git, repo, revision):
    candidates = {}
    for folder, count in folder_counts(paths).items():
        try:
            safe_path(folder, directory=True)
        except ContentError:
            continue
        candidates[folder + "/"] = count
    ignored = git.check_ignore(repo, revision, candidates)
    folders, remaining = [], 24_000
    for path, count in sorted(candidates.items(), key=lambda item: (item[0].count("/"), item[0])):
        if path in ignored:
            continue
        entry = {"path": path[:-1], "files": count}
        remaining -= len(json.dumps(entry)) + 2
        if remaining < 0 or len(folders) == 100:
            return folders, True
        folders.append(entry)
    return folders, False


class FilingTree:
    def __init__(self, git, repo, revision):
        self.git, self.repo, self.revision = git, repo, revision
        self.paths = set(git.list_files(repo, revision))
        self.folders = {"raw"}
        self.occupied = {}
        for path in self.paths:
            if path != "raw" and not path.startswith("raw/"):
                continue
            parent = path
            while parent != "raw":
                self.occupied.setdefault(windows_key(parent), set()).add(parent)
                parent = parent.rsplit("/", 1)[0]
                self.folders.add(parent)

    def folder(self, folder, *, fallback=False):
        for prefix in (folder, *(str(parent) for parent in PurePosixPath(folder).parents if str(parent) != ".")):
            if prefix in self.paths or self.occupied.get(windows_key(prefix), {prefix}) != {prefix}:
                raise ContentError("The filing folder would collide with accepted content.")
        if folder not in self.folders and folder.rsplit("/", 1)[0] not in self.folders:
            raise ContentError("The filing folder must exist or be one new level under an existing folder.")
        if not fallback and self.git.check_ignore(self.repo, self.revision, {folder + "/"}):
            raise ContentError("The filing folder is excluded by the file intake rules.")

    def destination(self, folder, filename, children=(), *, fallback=False, folder_name=False, bundle_name=None):
        self.folder(folder, fallback=fallback)
        stem, extension = (filename, "") if folder_name else os.path.splitext(filename)
        if children:
            if bundle_name is not None:
                stem = bundle_name
            elif not valid_bundle_stem(stem):
                cleaned = stem.strip(" .")
                stem = ("Bundle " + cleaned).rstrip()
                if not valid_bundle_stem(stem):
                    stem = (f"Bundle {cleaned} files"
                            if cleaned and valid_bundle_stem(f"Bundle {cleaned} files") else "Bundle")
            extension = ""
        for number in range(1, 1001):
            suffix = "" if number == 1 else f" ({number})"
            tail = suffix + extension
            characters = 120 - len(tail)
            available = 255 - len(tail.encode())
            name = stem[:max(characters, 0)]
            while name and len(name.encode()) > available:
                name = name[:-1]
            if not name:
                raise ContentError("The filename has no room for a stem and a collision suffix.")
            destination = safe_path(f"{folder}/{name}{tail}", directory=bool(children))
            if windows_key(destination) not in self.occupied:
                break
        else:
            raise ContentError("No available filing name within 1,000 candidates.")
        targets = {safe_path(f"{destination}/{child}") for child in children} if children else {destination}
        if children:
            targets.add(destination + "/")
            targets.update(str(parent) + "/" for path in tuple(targets) if not path.endswith("/")
                           for parent in PurePosixPath(path).parents if str(parent).startswith(destination + "/"))
        if not fallback and self.git.check_ignore(self.repo, self.revision, targets):
            raise ContentError("The filed original is excluded by the file intake rules.")
        return destination


def valid_bundle_stem(stem):
    try:
        safe_path(f"raw/{stem}", directory=True)
    except ContentError:
        return False
    return True


def read_job_json(directory, name, limit):
    try:
        descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            with os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=descriptor), "rb") as file:
                info = os.fstat(file.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
                    return None
                data = file.read(limit + 1)
        finally:
            os.close(descriptor)
        return json.loads(data) if len(data) <= limit else None
    except (OSError, ValueError, RecursionError):
        return None


def write_request(work, request):
    directory = work / JOB_DIR
    directory.mkdir()
    (directory / REQUEST).write_text(json.dumps(request), encoding="utf-8")


def take_declaration(work, request):
    directory = work / JOB_DIR
    if directory.is_symlink() or not directory.is_dir():
        if directory.exists() or directory.is_symlink():
            safe_remove(work, JOB_DIR)
            if request is None:
                raise ContentError("The worker wrote outside wiki/ and output/.")
        return None
    try:
        if request is None or any(entry.name not in {REQUEST, DECLARATION} or
                                  (not entry.is_symlink() and entry.is_dir()) for entry in directory.iterdir()):
            raise ContentError("The worker wrote an unexpected filing control path.")
        original = read_job_json(directory, REQUEST, 65_536)
        if original is None:
            return None
        if original != request:
            raise ContentError("The worker changed the filing request.")
        return read_job_json(directory, DECLARATION, MAX_DECLARATION)
    finally:
        safe_remove(work, JOB_DIR)


def declaration(value, filename, *, folder_name=False):
    if not isinstance(value, dict) or set(value) - {"schema", "folder", "name", "reason"} or (
        value.get("schema") != DECLARATION_SCHEMA or not isinstance(value.get("reason"), str)
        or not value["reason"].strip() or "folder" not in value
    ):
        raise ContentError("The worker did not provide a valid filing declaration.")
    folder = parse_placement(exact_placement(value["folder"]))["folder"]
    name = value.get("name", filename)
    if not isinstance(name, str) or "/" in name:
        raise ContentError("The declared name must be a filename with the original extension.")
    stem, extension = os.path.splitext(name)
    if folder_name:
        return folder, safe_path(f"raw/{name}", directory=True).removeprefix("raw/")
    original_extension = os.path.splitext(filename)[1]
    if unicodedata.normalize("NFC", extension) != unicodedata.normalize("NFC", original_extension):
        raise ContentError("The declared name must be a filename with the original extension.")
    name = stem + original_extension
    safe_path(f"raw/{name}")
    return folder, name
