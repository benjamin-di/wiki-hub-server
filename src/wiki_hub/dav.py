"""Feature-flagged Spaces + WebDAV adapter for desktop VFS/CFAPI clients (Phase 0 spike)."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import shutil
import sqlite3
import tempfile
import time
import unicodedata
import xml.etree.ElementTree as ET
from collections.abc import Container, Iterable
from contextlib import contextmanager
from dataclasses import dataclass
from email.utils import formatdate
from pathlib import Path, PurePosixPath
from threading import Lock
from urllib.parse import quote, unquote, urlsplit
from uuid import uuid4

from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response, StreamingResponse
from starlette.routing import Route

from . import __version__
from .auth import GatewayAccessToken, PocketIDVerifier, WorkloadAccessToken, identity_subject
from .drive_ignore import ignored_name, ignored_paths
from .extraction_bundle import source_name
from .filing import exact_placement, safe_path, windows_key
from .forgejo import ForgejoError
from .gitstore import CONTENT_DIRS, LFS_POINTER, ContentError, GitError, PushRejected, content_path, is_lfs_pointer
from .service import Busy, Denied

log = logging.getLogger(__name__)

DAV_PREFIX = "/dav/spaces/wikis"
WEBFINGER_REL = "http://openid.net/specs/connect/1.0/issuer"
WEBFINGER_INSTANCE_REL = "http://webfinger.opencloud/rel/server-instance"
SPACE_ID = "wikis"
SPACE_NAME = "Wikis"
WRITER_ROLES = {"write", "admin"}
DROP_ROLES = {"contribute", "write", "admin"}
DAV_METHODS = ["OPTIONS", "PROPFIND", "GET", "HEAD", "PUT", "MKCOL", "DELETE", "MOVE"]
RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")
WINDOWS_FORBIDDEN_CHARS = set('<>:"/\\|?*')
WINDOWS_RESERVED_STEMS = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}

PERM_READONLY = " "
PERM_ADD_ONLY = "CK"
PERM_READ_WRITE = "WDNVCK"
PERM_DELETE_ONLY = "D"

MAX_USER_DROPS = 32
MAX_USER_DROP_BYTES = 128 * 1024 * 1024
MAX_TOTAL_DROPS = 128
MAX_TOTAL_DROP_BYTES = 512 * 1024 * 1024
DROP_TTL_SECONDS = 7 * 86400
DAV_SYNC_TTL_SECONDS = 5.0
DAV_POLL_INTERVAL_MS = 30000
DAV_UPLOAD_BODY_TIMEOUT_SECONDS = 60.0
BLOB_HASH_MEMORY_LIMIT = 100_000
# Bump when PROPFIND entry metadata or ETag inputs change (v2: <oc:checksums>;
# v3: role-scoped directory permissions) so desktop clients re-walk directories once.
DAV_ETAG_EPOCH = "v3"


@dataclass(frozen=True)
class DavEntry:
    href: str
    is_dir: bool
    etag: str
    file_id: str
    permissions: str
    size: int = 0
    mtime: int = 0
    sha256: str | None = None


class DavConflict(Exception):
    pass


class DavPreconditionFailed(Exception):
    pass


class DavNotFound(Exception):
    pass


class DavForbidden(Exception):
    pass


class DavMethodNotAllowed(Exception):
    pass


class DavPayloadTooLarge(Exception):
    pass


class DavRequestTimeout(Exception):
    pass


def _file_id(wiki: str, rel_path: str) -> str:
    return hashlib.sha256(f"{wiki}:{rel_path}".encode()).hexdigest()[:32]


def _normalize_etag(value: str | None) -> str:
    if not value:
        return ""
    cleaned = value.strip()
    if cleaned.startswith("W/"):
        cleaned = cleaned[2:].strip()
    return cleaned.strip('"')


def _verify_oc_checksum(header: str | None, data: bytes) -> str:
    """Compute SHA-256 of uploaded bytes and reject mismatched OC-Checksum headers."""
    actual_sha256 = hashlib.sha256(data).hexdigest()
    if not header or not header.strip():
        return actual_sha256
    for token in header.strip().split():
        algo, sep, expected = token.partition(":")
        if not sep:
            continue
        algo_upper = algo.upper()
        expected_lower = expected.strip().lower()
        if algo_upper == "SHA256":
            if expected_lower != actual_sha256:
                raise ContentError("Uploaded content did not match OC-Checksum.")
        elif algo_upper == "SHA1":
            if expected_lower != hashlib.sha1(data).hexdigest():
                raise ContentError("Uploaded content did not match OC-Checksum.")
        elif algo_upper == "MD5":
            if expected_lower != hashlib.md5(data).hexdigest():
                raise ContentError("Uploaded content did not match OC-Checksum.")
    return actual_sha256


SPOOL_LEAF_RE = re.compile(r"^(?:[a-z][a-z0-9-]{0,62}\.)?[0-9a-f]{32}\.bin$")


def _parse_if_match(header: str | None) -> tuple[bool, bool, set[str]]:
    """Parse If-Match using RFC 9110 strong comparison (weak W/ tags and empty headers never match)."""
    if header is None:
        return False, False, set()
    value = header.strip()
    if not value:
        return True, False, set()
    if value == "*":
        return True, True, set()
    strong: set[str] = set()
    for part in value.split(","):
        token = part.strip()
        if not token or token.startswith(("W/", "w/")):
            continue
        if len(token) >= 2 and token[0] == '"' and token[-1] == '"':
            inner = token[1:-1]
            if inner:
                strong.add(inner)
    return True, False, strong


def _unlink_spool_file(state_dir: Path, raw: str, *, expected_wiki: str | None = None) -> None:
    """Unlink one named spool file under dav-drops using no-follow directory FDs; never recurse."""
    from .lifecycle import _directory

    drops_dir = state_dir / "dav-drops"
    try:
        rel = Path(raw).relative_to(drops_dir)
    except ValueError as exc:
        raise ContentError("Invalid DAV drop storage path; inspect before purging.") from exc
    if len(rel.parts) == 1:
        sub_dir = drops_dir
        leaf = rel.parts[0]
        if expected_wiki is not None and "." in leaf and leaf.count(".") == 2:
            prefix_wiki = leaf.split(".", 1)[0]
            if prefix_wiki != expected_wiki:
                raise ContentError("DAV drop storage path does not match owning wiki; inspect before purging.")
    elif len(rel.parts) == 2:
        wiki_part, leaf = rel.parts
        if expected_wiki is not None and wiki_part != expected_wiki:
            raise ContentError("DAV drop storage path does not match owning wiki; inspect before purging.")
        if wiki_part in {".", ".."}:
            raise ContentError("Invalid DAV drop storage path; inspect before purging.")
        sub_dir = drops_dir / wiki_part
    else:
        raise ContentError("Invalid DAV drop storage path; inspect before purging.")
    if not SPOOL_LEAF_RE.fullmatch(leaf):
        raise ContentError("Invalid DAV drop filename; inspect before purging.")
    try:
        dir_fd = _directory(sub_dir)
    except FileNotFoundError:
        return
    try:
        try:
            os.unlink(leaf, dir_fd=dir_fd)
        except FileNotFoundError:
            pass
    finally:
        os.close(dir_fd)


def _parse_range(header: str | None, total: int) -> tuple[int, int] | None:
    if not header:
        return None
    match = RANGE_RE.fullmatch(header.strip())
    if not match:
        raise ValueError("Unsupported range.")
    start_s, end_s = match.groups()
    if not start_s and not end_s:
        raise ValueError("Empty range.")
    if total == 0:
        raise ValueError("Range not satisfiable for empty file.")
    if not start_s:
        suffix = int(end_s)
        if suffix <= 0:
            raise ValueError("Invalid suffix range.")
        start = max(0, total - suffix)
        end = total - 1
    else:
        start = int(start_s)
        end = int(end_s) if end_s else total - 1
        if start >= total or end < start:
            raise ValueError("Range out of bounds.")
        end = min(end, total - 1)
    return start, end


def _normalize_origin(url: str) -> tuple[str, str, int | None, str]:
    parsed = urlsplit(url)
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    port = parsed.port
    if (scheme == "http" and port == 80) or (scheme == "https" and port == 443):
        port = None
    path = parsed.path.rstrip("/")
    return scheme, host, port, path


def _is_acct_me_resource(resource: str, public_url: str) -> bool:
    if not resource.lower().startswith("acct:"):
        return False
    local, sep, host = resource[5:].partition("@")
    expected_host = (urlsplit(public_url).hostname or "").lower()
    return sep == "@" and local.lower() == "me" and bool(expected_host) and host.lower() == expected_host


def _validate_dav_path(rel_path: str, *, directory: bool = False) -> str:
    rel_path = content_path(rel_path)
    parts = rel_path.split("/")
    if len(parts) < 2:
        raise DavForbidden("Cannot modify top-level wiki folders directly.")
    for idx, part in enumerate(parts[1:], start=1):
        is_dir_part = directory or idx < len(parts) - 1
        if not part or len(part) > 120:
            raise ContentError("Path segments must be between 1 and 120 characters.")
        if any(unicodedata.category(ch) == "Cc" for ch in part):
            raise ContentError("Control characters are not allowed in filenames.")
        if any(ch in WINDOWS_FORBIDDEN_CHARS for ch in part) or part.endswith((" ", ".")):
            raise ContentError("Filename is incompatible with Windows filesystems.")
        stem = part.split(".", 1)[0].upper()
        if stem in WINDOWS_RESERVED_STEMS:
            raise ContentError("Reserved Windows device names are unsupported.")
        if ignored_name(part, directory=is_dir_part):
            raise DavForbidden("Temporary or ignored path is excluded.")
    if parts[0] == "raw":
        safe_path(rel_path, directory=directory)
    return rel_path


def _check_case_collision(target: str, existing: Iterable[str], *, allow_exact: bool = False,
                          allow_case_source: str | None = None) -> None:
    target_key = windows_key(target)
    source_key = windows_key(allow_case_source) if allow_case_source else None
    for path in existing:
        if allow_exact and path == target:
            continue
        if allow_case_source and path == allow_case_source and source_key == target_key:
            continue
        if windows_key(path) == target_key:
            raise DavConflict(f"Path collides with existing entry {path!r} on case-insensitive clients.")


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _encode_href(path: str, *, is_dir: bool) -> str:
    parts = [quote(segment, safe="") for segment in path.strip("/").split("/") if segment]
    encoded = "/" + "/".join(parts)
    if is_dir and not encoded.endswith("/"):
        encoded += "/"
    return encoded


def _format_http_date(timestamp: int | float) -> str:
    return formatdate(float(timestamp or 0), usegmt=True)


def _multistatus_xml(entries: list[DavEntry]) -> bytes:
    ET.register_namespace("d", "DAV:")
    ET.register_namespace("oc", "http://owncloud.org/ns")
    root = ET.Element("{DAV:}multistatus")
    for entry in entries:
        response = ET.SubElement(root, "{DAV:}response")
        ET.SubElement(response, "{DAV:}href").text = _encode_href(entry.href, is_dir=entry.is_dir)
        propstat = ET.SubElement(response, "{DAV:}propstat")
        prop = ET.SubElement(propstat, "{DAV:}prop")
        rtype = ET.SubElement(prop, "{DAV:}resourcetype")
        if entry.is_dir:
            ET.SubElement(rtype, "{DAV:}collection")
        ET.SubElement(prop, "{DAV:}getetag").text = f'"{entry.etag}"'
        ET.SubElement(prop, "{DAV:}getlastmodified").text = _format_http_date(entry.mtime)
        if not entry.is_dir:
            ET.SubElement(prop, "{DAV:}getcontentlength").text = str(entry.size)
            ET.SubElement(prop, "{http://owncloud.org/ns}size").text = str(entry.size)
        ET.SubElement(prop, "{http://owncloud.org/ns}id").text = entry.file_id
        ET.SubElement(prop, "{http://owncloud.org/ns}permissions").text = entry.permissions or PERM_READONLY
        if entry.sha256:
            checksums = ET.SubElement(prop, "{http://owncloud.org/ns}checksums")
            ET.SubElement(checksums, "{http://owncloud.org/ns}checksum").text = f"SHA256:{entry.sha256}"
        ET.SubElement(propstat, "{DAV:}status").text = "HTTP/1.1 200 OK"
    return b'<?xml version="1.0" encoding="utf-8"?>' + ET.tostring(root, encoding="utf-8")


class DavState:
    """Isolated SQLite ledger for spike pending raw/ drops and empty virtual directories."""

    def __init__(self, state_dir: Path):
        self.root = state_dir
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.drops_dir = state_dir / "dav-drops"
        self.drops_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.db_path = state_dir / "dav-spike.db"
        with self._connect() as db:
            db.executescript(
                """
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS pending_drops (
                    subject TEXT NOT NULL,
                    wiki TEXT NOT NULL,
                    path TEXT NOT NULL,
                    job_id TEXT NOT NULL,
                    sha256 TEXT NOT NULL,
                    size INTEGER NOT NULL,
                    file_id TEXT NOT NULL,
                    storage_path TEXT NOT NULL,
                    created REAL NOT NULL,
                    PRIMARY KEY (subject, wiki, path)
                );
                CREATE TABLE IF NOT EXISTS virtual_dirs (
                    subject TEXT NOT NULL,
                    wiki TEXT NOT NULL,
                    path TEXT NOT NULL,
                    created REAL NOT NULL,
                    PRIMARY KEY (subject, wiki, path)
                );
                CREATE TABLE IF NOT EXISTS blob_hashes (
                    oid TEXT PRIMARY KEY,
                    sha256 TEXT NOT NULL,
                    lfs_sha256 TEXT,
                    lfs_size INTEGER
                );
                CREATE TABLE IF NOT EXISTS drop_generations (
                    subject TEXT NOT NULL,
                    wiki TEXT NOT NULL,
                    path TEXT NOT NULL,
                    generation INTEGER NOT NULL,
                    PRIMARY KEY (subject, wiki, path)
                );
                """
            )
        self.db_path.chmod(0o600)

    @contextmanager
    def _connect(self):
        db = sqlite3.connect(self.db_path, timeout=30)
        try:
            db.row_factory = sqlite3.Row
            with db:
                yield db
        finally:
            db.close()

    def drop_usage(self, subject: str) -> tuple[int, int, int, int]:
        with self._connect() as db:
            user = db.execute(
                "SELECT COUNT(*), COALESCE(SUM(size), 0) FROM pending_drops WHERE subject=?",
                (subject,),
            ).fetchone()
            total = db.execute("SELECT COUNT(*), COALESCE(SUM(size), 0) FROM pending_drops").fetchone()
        return int(user[0]), int(user[1]), int(total[0]), int(total[1])

    def all_drops(self) -> list[dict]:
        with self._connect() as db:
            rows = db.execute("SELECT * FROM pending_drops ORDER BY created").fetchall()
        return [dict(row) for row in rows]

    def save_drop(self, subject: str, wiki: str, path: str, job_id: str, sha256: str, size: int,
                  file_id: str, data: bytes) -> dict:
        from .lifecycle import _directory

        # Keep spools directly inside dav-drops/ with a wiki-slug prefix so:
        # (1) older 6.3.3 rollback code can reap/purge them (immediate parent is dav-drops/),
        # (2) interrupted writes before DB commit remain attributable to `wiki` during purge.
        leaf = f"{wiki}.{uuid4().hex}.bin"
        target = self.drops_dir / leaf
        now = time.time()
        old_path = None
        created_file = False
        try:
            drops_fd = _directory(self.drops_dir)
            try:
                fd = os.open(leaf, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=drops_fd)
                created_file = True
                with os.fdopen(fd, "wb") as stream:
                    stream.write(data)
            finally:
                os.close(drops_fd)
            with self._connect() as db:
                existing = db.execute(
                    "SELECT storage_path FROM pending_drops WHERE subject=? AND wiki=? AND path=?",
                    (subject, wiki, path),
                ).fetchone()
                if existing:
                    old_path = existing["storage_path"]
                db.execute(
                    """INSERT INTO pending_drops(subject, wiki, path, job_id, sha256, size, file_id, storage_path,
                                                 created)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(subject, wiki, path) DO UPDATE SET
                         job_id=excluded.job_id, sha256=excluded.sha256, size=excluded.size,
                         file_id=excluded.file_id, storage_path=excluded.storage_path, created=excluded.created""",
                    (subject, wiki, path, job_id, sha256, size, file_id, str(target), now),
                )
        except Exception:
            if created_file:
                self._unlink(str(target), expected_wiki=wiki)
            raise
        if old_path and old_path != str(target):
            self._unlink(old_path, expected_wiki=wiki)
        return self.get_drop(subject, wiki, path)

    def get_drop(self, subject: str, wiki: str, path: str) -> dict | None:
        with self._connect() as db:
            row = db.execute(
                "SELECT * FROM pending_drops WHERE subject=? AND wiki=? AND path=?",
                (subject, wiki, path),
            ).fetchone()
        return dict(row) if row else None

    def list_drops(self, subject: str, wiki: str) -> list[dict]:
        with self._connect() as db:
            rows = db.execute(
                "SELECT * FROM pending_drops WHERE subject=? AND wiki=? ORDER BY path",
                (subject, wiki),
            ).fetchall()
        return [dict(row) for row in rows]

    def remove_drop(self, subject: str, wiki: str, path: str) -> bool:
        with self._connect() as db:
            existing = db.execute(
                "SELECT storage_path FROM pending_drops WHERE subject=? AND wiki=? AND path=?",
                (subject, wiki, path),
            ).fetchone()
        if not existing:
            return False
        if not self._unlink(existing["storage_path"], expected_wiki=wiki):
            return False
        with self._connect() as db:
            db.execute(
                "DELETE FROM pending_drops WHERE subject=? AND wiki=? AND path=?",
                (subject, wiki, path),
            )
        return True

    def add_virtual_dir(self, subject: str, wiki: str, path: str) -> None:
        with self._connect() as db:
            db.execute(
                "INSERT OR IGNORE INTO virtual_dirs(subject, wiki, path, created) VALUES (?, ?, ?, ?)",
                (subject, wiki, path, time.time()),
            )

    def list_virtual_dirs(self, subject: str, wiki: str) -> list[str]:
        with self._connect() as db:
            rows = db.execute(
                "SELECT path FROM virtual_dirs WHERE subject=? AND wiki=? ORDER BY path",
                (subject, wiki),
            ).fetchall()
        return [row["path"] for row in rows]

    def remove_exact_virtual_dirs(self, subject: str, wiki: str, paths: Iterable[str]) -> None:
        items = [p for p in paths if p and p not in CONTENT_DIRS]
        if not items:
            return
        with self._connect() as db:
            db.executemany(
                "DELETE FROM virtual_dirs WHERE subject=? AND wiki=? AND path=?",
                [(subject, wiki, path) for path in items],
            )

    def remove_virtual_dir(self, subject: str, wiki: str, path: str) -> None:
        clean = path.rstrip("/")
        prefix = clean + "/"
        with self._connect() as db:
            rows = db.execute(
                "SELECT path FROM virtual_dirs WHERE subject=? AND wiki=?",
                (subject, wiki),
            ).fetchall()
            to_delete = [
                (subject, wiki, row["path"])
                for row in rows
                if row["path"] == clean or row["path"].startswith(prefix)
            ]
            if to_delete:
                db.executemany(
                    "DELETE FROM virtual_dirs WHERE subject=? AND wiki=? AND path=?",
                    to_delete,
                )

    def move_virtual_dirs(self, subject: str, wiki: str, src_rel: str, dst_rel: str) -> None:
        src_clean = src_rel.rstrip("/")
        dst_clean = dst_rel.rstrip("/")
        src_prefix = src_clean + "/"
        dst_prefix = dst_clean + "/"
        now = time.time()
        with self._connect() as db:
            rows = db.execute(
                "SELECT path, created FROM virtual_dirs WHERE subject=? AND wiki=?",
                (subject, wiki),
            ).fetchall()
            to_delete = []
            remapped = []
            for row in rows:
                old = row["path"]
                if old == src_clean or old.startswith(src_prefix):
                    to_delete.append((subject, wiki, old))
                    new = dst_clean if old == src_clean else dst_clean + old[len(src_clean):]
                    remapped.append((subject, wiki, new, row["created"] or now))
                elif old == dst_clean or old.startswith(dst_prefix):
                    to_delete.append((subject, wiki, old))
            if to_delete:
                db.executemany(
                    "DELETE FROM virtual_dirs WHERE subject=? AND wiki=? AND path=?",
                    to_delete,
                )
            if remapped:
                db.executemany(
                    "INSERT OR REPLACE INTO virtual_dirs(subject, wiki, path, created) VALUES (?, ?, ?, ?)",
                    remapped,
                )

    def get_blob_hashes(self, oids: Iterable[str]) -> dict[str, tuple[str, str | None, int | None]]:
        unique = list(dict.fromkeys(oids))
        if not unique:
            return {}
        found: dict[str, tuple[str, str | None, int | None]] = {}
        with self._connect() as db:
            for idx in range(0, len(unique), 500):
                batch = unique[idx : idx + 500]
                placeholders = ",".join("?" for _ in batch)
                rows = db.execute(
                    f"SELECT oid, sha256, lfs_sha256, lfs_size FROM blob_hashes WHERE oid IN ({placeholders})",
                    batch,
                ).fetchall()
                for row in rows:
                    found[row["oid"]] = (row["sha256"], row["lfs_sha256"], row["lfs_size"])
        return found

    def save_blob_hashes(self, rows: Iterable[tuple[str, str, str | None, int | None]]) -> None:
        items = list(rows)
        if not items:
            return
        with self._connect() as db:
            db.executemany(
                "INSERT OR IGNORE INTO blob_hashes(oid, sha256, lfs_sha256, lfs_size) VALUES (?, ?, ?, ?)",
                items,
            )

    def get_drop_generation(self, subject: str, wiki: str, path: str) -> int:
        with self._connect() as db:
            row = db.execute(
                "SELECT generation FROM drop_generations WHERE subject=? AND wiki=? AND path=?",
                (subject, wiki, path),
            ).fetchone()
        return int(row["generation"]) if row else 0

    def bump_drop_generation(self, subject: str, wiki: str, path: str) -> int:
        with self._connect() as db:
            db.execute(
                """INSERT INTO drop_generations(subject, wiki, path, generation)
                   VALUES (?, ?, ?, 1)
                   ON CONFLICT(subject, wiki, path) DO UPDATE SET generation=generation+1""",
                (subject, wiki, path),
            )
            row = db.execute(
                "SELECT generation FROM drop_generations WHERE subject=? AND wiki=? AND path=?",
                (subject, wiki, path),
            ).fetchone()
        return int(row["generation"]) if row else 1

    def remove_drop_and_bump_generation(self, subject: str, wiki: str, path: str) -> bool:
        with self._connect() as db:
            existing = db.execute(
                "SELECT storage_path FROM pending_drops WHERE subject=? AND wiki=? AND path=?",
                (subject, wiki, path),
            ).fetchone()
        if not existing:
            return False
        if not self._unlink(existing["storage_path"], expected_wiki=wiki):
            return False
        with self._connect() as db:
            db.execute(
                "DELETE FROM pending_drops WHERE subject=? AND wiki=? AND path=?",
                (subject, wiki, path),
            )
            db.execute(
                """INSERT INTO drop_generations(subject, wiki, path, generation)
                   VALUES (?, ?, ?, 1)
                   ON CONFLICT(subject, wiki, path) DO UPDATE SET generation=generation+1""",
                (subject, wiki, path),
            )
        return True

    def _unlink(self, storage_path: str | None, *, expected_wiki: str | None = None) -> bool:
        if not storage_path:
            return True
        try:
            _unlink_spool_file(self.root, storage_path, expected_wiki=expected_wiki)
            return True
        except (OSError, ContentError):
            return False


def purge_dav_wiki(state_dir: Path, slug: str) -> None:
    """Remove all DAV pending drops, virtual dirs, and drop spools for a purged wiki."""
    from .lifecycle import _directory, safe_remove

    # Remove any legacy v6.3.4 per-wiki spool subdirectory via no-follow safe_remove.
    safe_remove(state_dir, f"dav-drops/{slug}")

    # Remove any flat wiki-prefixed spools (<slug>.<uuid32>.bin) via no-follow dir_fd (catches interrupted writes).
    drops_dir = state_dir / "dav-drops"
    spool_prefix = f"{slug}."
    try:
        drops_fd = _directory(drops_dir)
    except FileNotFoundError:
        drops_fd = None
    if drops_fd is not None:
        try:
            for name in os.listdir(drops_fd):
                if name.startswith(spool_prefix) and SPOOL_LEAF_RE.fullmatch(name):
                    try:
                        os.unlink(name, dir_fd=drops_fd)
                    except FileNotFoundError:
                        pass
        finally:
            os.close(drops_fd)

    db_path = state_dir / "dav-spike.db"
    if not db_path.is_file():
        return
    db = sqlite3.connect(db_path, timeout=30)
    try:
        db.row_factory = sqlite3.Row
        tables = {row["name"] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        storage_paths: list[str] = []
        if "pending_drops" in tables:
            rows = db.execute("SELECT storage_path FROM pending_drops WHERE wiki=?", (slug,)).fetchall()
            storage_paths = [row["storage_path"] for row in rows if row["storage_path"]]
        # Remove any recorded spool files (validating leaf name + owning wiki) BEFORE clearing DB rows.
        for raw in storage_paths:
            _unlink_spool_file(state_dir, raw, expected_wiki=slug)
        with db:
            if "pending_drops" in tables:
                db.execute("DELETE FROM pending_drops WHERE wiki=?", (slug,))
            if "virtual_dirs" in tables:
                db.execute("DELETE FROM virtual_dirs WHERE wiki=?", (slug,))
            if "drop_generations" in tables:
                db.execute("DELETE FROM drop_generations WHERE wiki=?", (slug,))
    finally:
        db.close()


class WikiDav:
    """Stateless Single-Space ownCloud/OpenCloud WebDAV + LibreGraph adapter."""

    def __init__(self, settings, service, verifier):
        self.settings = settings
        self.service = service
        self.verifier = verifier
        self.state = DavState(settings.state_dir) if settings.dav_enabled else None
        self._drop_locks: dict[tuple[str, str], asyncio.Lock] = {}
        self._upload_slots = asyncio.Semaphore(2)
        self._tree_cache: dict[str, dict] = {}
        self._last_synced: dict[str, float] = {}
        self._blob_hashes: dict[str, tuple[str, str | None, int | None]] = {}
        self._blob_hash_lock = Lock()
        self.dav_oidc = None
        if settings.dav_enabled and settings.dav_oidc_client_id and settings.oidc_issuer:
            self.dav_oidc = PocketIDVerifier(
                jwks_uri=settings.oidc_jwks_url or settings.oidc_issuer.rstrip("/") + "/.well-known/jwks.json",
                issuer=settings.oidc_issuer,
                audience=settings.dav_oidc_client_id,
                algorithm="RS256",
                required_scopes=["openid"],
            )

    def _drop_lock(self, caller: str, slug: str) -> asyncio.Lock:
        return self._drop_locks.setdefault((caller, slug), asyncio.Lock())

    def routes(self) -> list[Route]:
        if not self.settings.dav_enabled:
            return []
        return [
            Route("/.well-known/webfinger", self.webfinger, methods=["GET"]),
            Route("/status.php", self.status_php, methods=["GET"]),
            Route("/ocs/v1.php/cloud/capabilities", self.capabilities, methods=["GET"]),
            Route("/ocs/v2.php/cloud/capabilities", self.capabilities, methods=["GET"]),
            Route("/ocs/v1.php/cloud/user", self.ocs_user, methods=["GET"]),
            Route("/ocs/v2.php/cloud/user", self.ocs_user, methods=["GET"]),
            Route("/graph/v1.0/me", self.graph_me, methods=["GET"]),
            Route("/graph/v1.0/me/drives", self.graph_drives, methods=["GET"]),
            Route(DAV_PREFIX, self.dav_dispatch, methods=DAV_METHODS),
            Route(DAV_PREFIX + "/{subpath:path}", self.dav_dispatch, methods=DAV_METHODS),
        ]

    # --- Authentication (human-only, current-grant enforced) ---

    async def _authenticate_human(self, request: Request) -> tuple[str | None, str | None]:
        raw = request.headers.get("authorization", "")
        kind, _, bearer = raw.partition(" ")
        if kind.lower() != "bearer" or not bearer:
            return None, None
        used_dav_oidc = False
        access = None
        if self.dav_oidc is not None:
            access = await self.dav_oidc.verify_token(bearer)
            used_dav_oidc = access is not None
        if access is None:
            access = await self.verifier.verify_token(bearer)
        if access is None:
            return None, None
        if isinstance(access, (WorkloadAccessToken, GatewayAccessToken)):
            raise DavForbidden("Desktop sync is available to human accounts only.")
        try:
            caller = identity_subject(access)
        except ValueError:
            return None, None
        issuer = access.claims.get("iss")
        client_ids = {
            cid for cid in (access.client_id, access.claims.get("client_id"), access.claims.get("azp"))
            if isinstance(cid, str) and cid
        }
        explicit_cids = {
            cid for cid in (access.claims.get("client_id"), access.claims.get("azp"))
            if isinstance(cid, str) and cid
        }
        if used_dav_oidc and explicit_cids != {self.settings.dav_oidc_client_id}:
            return None, None
        if caller.startswith(("agent:", "client-")) or any(
            self.service.state.is_workload_client(issuer, cid) for cid in client_ids
        ):
            raise DavForbidden("Desktop sync is available to human accounts only.")
        try:
            self.service.require_active(caller)
        except Denied as exc:
            raise DavForbidden(str(exc)) from exc
        self.service.observe_access(access)
        return caller, access.client_id

    def _auth_challenge(self) -> dict[str, str]:
        return {"WWW-Authenticate": 'Bearer realm="Wiki Hub"', "Cache-Control": "no-store"}

    async def _require_human_json(self, request: Request) -> tuple[str | None, str | None, Response | None]:
        try:
            caller, client_id = await self._authenticate_human(request)
        except DavForbidden as exc:
            return None, None, JSONResponse({"error": str(exc)}, status_code=403, headers={"Cache-Control": "no-store"})
        except Exception:
            return None, None, JSONResponse(
                {"error": "Sign-in verification is temporarily unavailable."},
                status_code=503,
                headers={"Cache-Control": "no-store"},
            )
        if caller is None:
            return None, None, JSONResponse(
                {"error": "Authentication required."}, status_code=401, headers=self._auth_challenge()
            )
        return caller, client_id, None

    # --- Public discovery & handshake ---

    async def webfinger(self, request: Request) -> Response:
        resource = request.query_params.get("resource", "")
        rel = request.query_params.get("rel", "")
        if resource and _is_acct_me_resource(resource, self.settings.public_url):
            _, _, error = await self._require_human_json(request)
            if error is not None:
                return error
            links = [
                {"rel": WEBFINGER_REL, "href": self.settings.oidc_issuer},
                {
                    "rel": WEBFINGER_INSTANCE_REL,
                    "href": self.settings.public_url.rstrip("/"),
                    "titles": {"en": "Wiki Hub"},
                },
            ]
            if rel:
                links = [link for link in links if link["rel"] == rel]
                if not links:
                    return JSONResponse({"error": "Unsupported WebFinger relation."}, status_code=404)
            payload = {"subject": resource, "links": links}
            return JSONResponse(payload, media_type="application/json", headers={"Cache-Control": "no-store"})
        if not resource or _normalize_origin(resource) != _normalize_origin(self.settings.public_url):
            return JSONResponse({"error": "Unknown WebFinger resource."}, status_code=404)
        if rel and rel != WEBFINGER_REL:
            return JSONResponse({"error": "Unsupported WebFinger relation."}, status_code=404)
        client_id = self.settings.dav_oidc_client_id or self.settings.oidc_client_id
        payload = {
            "subject": resource,
            "links": [{"rel": WEBFINGER_REL, "href": self.settings.oidc_issuer}],
            "properties": {
                "http://opencloud.eu/ns/oidc/client_id": client_id,
                "http://opencloud.eu/ns/oidc/scopes": list(self.settings.effective_dav_oidc_scopes),
            },
        }
        # OpenCloud Desktop explicitly requires Content-Type containing application/json (oauth.cpp).
        return JSONResponse(payload, media_type="application/json", headers={"Cache-Control": "no-store"})

    async def status_php(self, _request: Request) -> Response:
        return JSONResponse(self._status_payload(), headers={"Cache-Control": "no-store"})

    def _status_payload(self) -> dict:
        return {
            "installed": True,
            "maintenance": False,
            "needsDbUpgrade": False,
            "version": "10.15.0.0",
            "versionstring": "10.15.0",
            "edition": "Community",
            "productname": "Wiki Hub",
            "product": "Wiki Hub",
            "productversion": __version__,
        }

    # --- OCS & LibreGraph ---

    @staticmethod
    def _ocs_meta(request: Request) -> dict:
        code = 100 if request.url.path.startswith("/ocs/v1.php/") else 200
        return {"status": "ok", "statuscode": code, "message": "OK"}

    async def capabilities(self, request: Request) -> Response:
        caller, _, error = await self._require_human_json(request)
        if error is not None:
            return error
        assert caller is not None
        data = {
            "version": {
                "major": 10,
                "minor": 15,
                "micro": 0,
                "string": "10.15.0",
                "edition": "Community",
                "product": "Wiki Hub",
                "productversion": __version__,
            },
            "capabilities": {
                "core": {
                    "pollinterval": DAV_POLL_INTERVAL_MS,
                    "webdav-root": DAV_PREFIX.lstrip("/"),
                    "status": self._status_payload(),
                    "check_for_updates": False,
                },
                "checksums": {
                    "supportedTypes": ["SHA256"],
                    "preferredUploadType": "SHA256",
                },
                "files": {
                    "bigfilechunking": False,
                    "privateLinks": False,
                    "undelete": False,
                    "versioning": False,
                    "blacklisted_files": [".htaccess", "desktop.ini", "Thumbs.db", ".DS_Store"],
                },
                "files_sharing": {
                    "api_enabled": False,
                    "resharing": False,
                },
                "spaces": {
                    "version": "0.0.1",
                    "enabled": True,
                },
            },
        }
        return JSONResponse({"ocs": {"meta": self._ocs_meta(request), "data": data}},
                            headers={"Cache-Control": "no-store"})

    async def ocs_user(self, request: Request) -> Response:
        caller, _, error = await self._require_human_json(request)
        if error is not None:
            return error
        assert caller is not None
        display = self.service.state.owner_profile(caller) or caller
        return JSONResponse(
            {"ocs": {"meta": self._ocs_meta(request), "data": {"id": caller, "display-name": display, "email": ""}}},
            headers={"Cache-Control": "no-store"},
        )

    async def graph_me(self, request: Request) -> Response:
        caller, _, error = await self._require_human_json(request)
        if error is not None:
            return error
        assert caller is not None
        display = self.service.state.owner_profile(caller) or caller
        return JSONResponse(
            {"id": caller, "displayName": display, "onPremisesSamAccountName": caller},
            headers={"Cache-Control": "no-store"},
        )

    async def graph_drives(self, request: Request) -> Response:
        caller, _, error = await self._require_human_json(request)
        if error is not None:
            return error
        assert caller is not None
        root_etag, _ = await self._root_state(caller)
        return JSONResponse(
            {
                "value": [
                    {
                        "id": SPACE_ID,
                        "name": SPACE_NAME,
                        "driveType": "project",
                        "root": {
                            "id": SPACE_ID,
                            "eTag": f'"{root_etag}"',
                            "webDavUrl": f"{self.settings.public_url.rstrip('/')}{DAV_PREFIX}",
                        },
                    }
                ]
            },
            headers={"Cache-Control": "no-store"},
        )

    # --- Wiki / Git snapshot helpers ---

    def _reap_stale_drops(self) -> None:
        """Reclaim completed, expired, or unauthorized drops across all users."""
        cutoff = time.time() - DROP_TTL_SECONDS
        for row in self.state.all_drops():
            job = self.service.state.job(row["job_id"])
            expired = row["created"] < cutoff
            if job is None or job["status"] == "completed" or expired:
                self.state.remove_drop(row["subject"], row["wiki"], row["path"])
                continue
            try:
                wiki_row = self.service.allowed(row["subject"], row["wiki"], "contribute")
                if wiki_row["status"] != "ready" or not self.service.copies_allowed(row["subject"], row["wiki"]):
                    self.state.remove_drop(row["subject"], row["wiki"], row["path"])
            except Denied:
                self.state.remove_drop(row["subject"], row["wiki"], row["path"])

    async def _accessible_wikis(self, caller: str) -> list[dict]:
        wikis = await self.service.list_wikis(caller, include_archived=False, include_descriptions=False)
        result = []
        for item in wikis:
            slug = item["slug"]
            if item.get("status") != "ready":
                continue
            if not self.service.copies_allowed(caller, slug):
                continue
            result.append(item)
        result.sort(key=lambda item: item["slug"])
        return result

    def _reconcile_drops(self, caller: str, slug: str, accepted_files: Container[str]) -> dict[str, dict]:
        self._reap_stale_drops()
        drops = {}
        for row in self.state.list_drops(caller, slug):
            job = self.service.state.job(row["job_id"])
            if job is None or job["status"] == "completed" or row["path"] in accepted_files:
                self.state.remove_drop(caller, slug, row["path"])
                continue
            row["job_status"] = job["status"]
            drops[row["path"]] = row
        return drops

    def _resolve_blob_hashes(
        self, repo: Path, oids: Iterable[str]
    ) -> dict[str, tuple[str, str | None, int | None]]:
        unique = list(dict.fromkeys(oids))
        if not unique:
            return {}
        resolved: dict[str, tuple[str, str | None, int | None]] = {}
        missing_mem: list[str] = []
        with self._blob_hash_lock:
            for oid in unique:
                cached = self._blob_hashes.get(oid)
                if cached is not None:
                    resolved[oid] = cached
                else:
                    missing_mem.append(oid)
        if not missing_mem:
            return resolved

        from_db = self.state.get_blob_hashes(missing_mem)
        resolved.update(from_db)
        missing_db = [oid for oid in missing_mem if oid not in from_db]
        computed: dict[str, tuple[str, str | None, int | None]] = {}
        if missing_db:
            computed = self.service.git.hash_blobs(repo, missing_db)
            if computed:
                self.state.save_blob_hashes(
                    (oid, sha256, lfs_sha256, lfs_size)
                    for oid, (sha256, lfs_sha256, lfs_size) in computed.items()
                )
                resolved.update(computed)

        newly_loaded = {**from_db, **computed}
        if newly_loaded:
            with self._blob_hash_lock:
                if len(self._blob_hashes) + len(newly_loaded) > BLOB_HASH_MEMORY_LIMIT:
                    self._blob_hashes.clear()
                self._blob_hashes.update(newly_loaded)
        return resolved

    def _build_tree_snapshot(self, repo: Path, head: str) -> dict:
        raw_time = self.service.git.run(repo, "show", "-s", "--format=%ct", head).decode().strip()
        commit_time = int(raw_time) if raw_time.isdigit() else int(time.time())

        trees: dict[str, str] = {}
        files: dict[str, dict] = {}
        dir_children_mut: dict[str, list[str]] = {}
        file_children_mut: dict[str, list[str]] = {}
        non_empty_oids: set[str] = set()

        raw_entries = self.service.git.run(
            repo, "ls-tree", "-r", "-t", "-l", "-z", head, "--", *sorted(CONTENT_DIRS)
        ).split(b"\0")
        for entry in raw_entries:
            if not entry:
                continue
            meta, raw_path = entry.split(b"\t", 1)
            try:
                rel_path = content_path(raw_path.decode("utf-8"))
            except (UnicodeDecodeError, ContentError):
                continue
            parts = meta.split()
            mode, kind, oid, size_s = parts[0], parts[1], parts[2].decode(), parts[3]
            parent = rel_path.rsplit("/", 1)[0] if "/" in rel_path else ""
            if kind == b"tree":
                trees[rel_path] = oid
                if parent:
                    dir_children_mut.setdefault(parent, []).append(rel_path)
            elif kind == b"blob" and mode in (b"100644", b"100755"):
                size = int(size_s) if size_s.isdigit() else 0
                files[rel_path] = {
                    "oid": oid,
                    "etag": oid,
                    "size": size,
                    "is_lfs": False,
                    "sha256": None,
                    "mtime": commit_time,
                }
                if parent:
                    file_children_mut.setdefault(parent, []).append(rel_path)
                if size > 0:
                    non_empty_oids.add(oid)

        if non_empty_oids:
            blob_meta = self._resolve_blob_hashes(repo, non_empty_oids)
            for rel_path, info in files.items():
                if info["size"] <= 0:
                    continue
                meta = blob_meta.get(info["oid"])
                if meta is None:
                    continue
                raw_sha256, lfs_sha256, lfs_size = meta
                if lfs_sha256 is not None and lfs_size is not None and (
                    rel_path.startswith("raw/") or rel_path.startswith("output/")
                ):
                    info["is_lfs"] = True
                    info["etag"] = lfs_sha256
                    info["sha256"] = lfs_sha256
                    info["size"] = lfs_size
                else:
                    info["sha256"] = raw_sha256

        return {
            "head": head,
            "mtime": commit_time,
            "trees": trees,
            "files": files,
            "dir_children": {k: tuple(sorted(v)) for k, v in dir_children_mut.items()},
            "file_children": {k: tuple(sorted(v)) for k, v in file_children_mut.items()},
        }

    def _wiki_snapshot_sync(self, caller: str, wiki_row: dict, role: str, force_sync: bool = False) -> dict:
        slug = wiki_row["slug"]
        repo = self.service.git.repo(slug)
        now = time.monotonic()
        last_sync = self._last_synced.get(slug)
        repo_ready = (repo / ".git").exists() or (repo / "HEAD").exists()
        if force_sync or not repo_ready or last_sync is None or (now - last_sync) >= DAV_SYNC_TTL_SECONDS:
            repo = self.service.git.sync(wiki_row)
            self._last_synced[slug] = time.monotonic()
        head = self.service.git.revision(repo)

        cached = self._tree_cache.get(slug)
        if cached is None or cached["head"] != head:
            cached = self._build_tree_snapshot(repo, head)
            self._tree_cache[slug] = cached

        trees = cached["trees"]
        files = cached["files"]
        commit_time = cached["mtime"]

        drops = self._reconcile_drops(caller, slug, files)
        virtual_dirs = set()
        stale_vdirs = []
        for vdir in self.state.list_virtual_dirs(caller, slug):
            if vdir in trees or vdir in files or any(anc in files for anc in self._ancestor_dirs(vdir)):
                stale_vdirs.append(vdir)
            else:
                virtual_dirs.add(vdir)
        if stale_vdirs:
            self.state.remove_exact_virtual_dirs(caller, slug, stale_vdirs)

        for drop_path in drops:
            parent = str(PurePosixPath(drop_path).parent)
            while parent and parent != "." and parent not in trees:
                virtual_dirs.add(parent)
                parent = str(PurePosixPath(parent).parent)

        drop_digest = hashlib.sha256(
            "|".join(
                f"{p}:{d['sha256']}:{d['job_status']}" for p, d in sorted(drops.items())
            ).encode()
            + b"|"
            + "|".join(sorted(virtual_dirs)).encode()
        ).hexdigest()[:16]
        wiki_etag = hashlib.sha256(f"{DAV_ETAG_EPOCH}:{head}:{role}:{drop_digest}".encode()).hexdigest()[:32]
        return {
            "slug": slug,
            "wiki": wiki_row,
            "role": role,
            "head": head,
            "mtime": commit_time,
            "trees": trees,
            "files": files,
            "dir_children": cached["dir_children"],
            "file_children": cached["file_children"],
            "drops": drops,
            "virtual_dirs": virtual_dirs,
            "etag": wiki_etag,
        }

    async def _wiki_snapshot_locked(self, caller: str, resolved: str, *, force_sync: bool = False) -> dict:
        try:
            row = self.service.allowed(caller, resolved)
        except Denied as exc:
            raise DavNotFound("Wiki not found or inaccessible.") from exc
        if row["status"] != "ready" or not self.service.copies_allowed(caller, resolved):
            raise DavNotFound("Wiki not available for desktop sync.")
        role = self._role_for(caller, row)
        snap = await self.service._thread(self._wiki_snapshot_sync, caller, row, role, force_sync)
        try:
            rechecked = self.service.allowed(caller, resolved)
        except Denied as exc:
            raise DavNotFound("Wiki not found or inaccessible.") from exc
        if rechecked["status"] != "ready" or not self.service.copies_allowed(caller, resolved):
            raise DavNotFound("Wiki not available for desktop sync.")
        return snap

    async def _wiki_snapshot(self, caller: str, slug: str, *, force_sync: bool = False) -> dict:
        try:
            resolved = self.service.resolve_wiki(slug)
            row = self.service.allowed(caller, resolved)
        except (Denied, ContentError) as exc:
            raise DavNotFound("Wiki not found or inaccessible.") from exc
        if row["status"] != "ready" or not self.service.copies_allowed(caller, resolved):
            raise DavNotFound("Wiki not available for desktop sync.")
        async with self.service.lock(resolved):
            return await self._wiki_snapshot_locked(caller, resolved, force_sync=force_sync)

    def _authorized_wiki(self, caller: str, name: str, minimum: str = "read") -> str:
        """Resolve and authorize in one step, so a private name is answered like a missing one."""
        resolved = self.service.resolve_wiki(name)
        self.service.allowed(caller, resolved, minimum)
        return resolved

    def _role_for(self, caller: str, wiki_row: dict) -> str:
        if wiki_row["owner"] == caller:
            return "admin"
        return self.service.state.role(caller, wiki_row["slug"]) or "read"

    async def _root_state(self, caller: str) -> tuple[str, list[dict]]:
        wikis = await self._accessible_wikis(caller)
        snapshots = []
        hasher = hashlib.sha256()
        for item in wikis:
            try:
                snap = await self._wiki_snapshot(caller, item["slug"])
            except DavNotFound:
                continue
            snapshots.append(snap)
            hasher.update(f"{snap['slug']}:{snap['etag']}\n".encode())
        return hasher.hexdigest()[:32], snapshots

    # --- Permission & ETag rules ---

    def _dir_permissions(self, role: str, rel_path: str) -> str:
        if not rel_path:
            return PERM_READONLY
        top = rel_path.split("/", 1)[0]
        if top in ("wiki", "output"):
            if role not in WRITER_ROLES:
                return PERM_READONLY
            # Top-level wiki/ and output/ roots allow adding files/folders but cannot be deleted/renamed.
            return PERM_ADD_ONLY if "/" not in rel_path else PERM_READ_WRITE
        if top == "raw":
            return PERM_ADD_ONLY if role in DROP_ROLES else PERM_READONLY
        return PERM_READONLY

    def _file_permissions(self, role: str, rel_path: str, *, drop: dict | None = None) -> str:
        if drop is not None:
            if drop.get("job_status") in ("failed", "cancelled", "interrupted", "uncertain"):
                return PERM_DELETE_ONLY
            return PERM_READONLY
        top = rel_path.split("/", 1)[0]
        if top in ("wiki", "output"):
            return PERM_READ_WRITE if role in WRITER_ROLES else PERM_READONLY
        return PERM_READONLY

    def _dir_etag(self, snap: dict, rel_path: str) -> str:
        if not rel_path:
            return snap["etag"]
        base_oid = snap["trees"].get(rel_path, f"empty-{snap['slug']}-{rel_path}")
        prefix = rel_path + "/"
        extras = [
            f"{p}:{d['sha256']}:{d['job_status']}"
            for p, d in sorted(snap["drops"].items())
            if p.startswith(prefix)
        ] + [
            f"d:{d}" for d in sorted(snap["virtual_dirs"]) if d == rel_path or d.startswith(prefix)
        ]
        perms = self._dir_permissions(snap["role"], rel_path)
        parts = [DAV_ETAG_EPOCH, perms, base_oid, *extras]
        return hashlib.sha256("|".join(parts).encode()).hexdigest()[:32]

    def _worktree_dir_etag(self, work: Path, rev: str, slug: str, rel_path: str, role: str,
                           vdirs: Iterable[str]) -> str:
        entry = self.service.git.run(work, "ls-tree", "-z", rev, "--", ":(literal)" + rel_path)
        base_oid = f"empty-{slug}-{rel_path}"
        if entry:
            meta = entry.split(b"\t", 1)[0].split()
            if meta[1] == b"tree":
                base_oid = meta[2].decode()
        prefix = rel_path + "/"
        extras = [f"d:{d}" for d in sorted(vdirs) if d == rel_path or d.startswith(prefix)]
        perms = self._dir_permissions(role, rel_path)
        return hashlib.sha256("|".join([DAV_ETAG_EPOCH, perms, base_oid, *extras]).encode()).hexdigest()[:32]

    def _collect_dir_entries(self, snap: dict, rel_path: str, depth: int) -> list[DavEntry]:
        slug, role = snap["slug"], snap["role"]
        href_base = f"{DAV_PREFIX}/{slug}" + (f"/{rel_path}" if rel_path else "")
        dir_entry = DavEntry(
            href=href_base,
            is_dir=True,
            etag=self._dir_etag(snap, rel_path),
            file_id=_file_id(slug, rel_path or "/"),
            permissions=self._dir_permissions(role, rel_path),
            mtime=snap["mtime"],
        )
        entries = [dir_entry]
        if depth == 0:
            return entries

        if not rel_path:
            for top in sorted(CONTENT_DIRS):
                entries.append(
                    DavEntry(
                        href=f"{DAV_PREFIX}/{slug}/{top}",
                        is_dir=True,
                        etag=self._dir_etag(snap, top),
                        file_id=_file_id(slug, top),
                        permissions=self._dir_permissions(role, top),
                        mtime=snap["mtime"],
                    )
                )
            return entries

        prefix = rel_path + "/"
        child_dirs: set[str] = set(snap["dir_children"].get(rel_path, ()))
        child_files: dict[str, DavEntry] = {}

        for vdir in snap["virtual_dirs"]:
            if vdir.startswith(prefix):
                rest = vdir[len(prefix):]
                if "/" not in rest:
                    child_dirs.add(vdir)

        for file_path in snap["file_children"].get(rel_path, ()):
            info = snap["files"][file_path]
            child_files[file_path] = DavEntry(
                href=f"{DAV_PREFIX}/{slug}/{file_path}",
                is_dir=False,
                etag=info["etag"],
                file_id=_file_id(slug, file_path),
                permissions=self._file_permissions(role, file_path),
                size=info["size"],
                mtime=info["mtime"],
                sha256=info["sha256"],
            )

        for drop_path, drop in snap["drops"].items():
            if drop_path.startswith(prefix):
                rest = drop_path[len(prefix):]
                if "/" not in rest and drop_path not in child_files:
                    child_files[drop_path] = DavEntry(
                        href=f"{DAV_PREFIX}/{slug}/{drop_path}",
                        is_dir=False,
                        etag=drop["sha256"],
                        file_id=drop["file_id"],
                        permissions=self._file_permissions(role, drop_path, drop=drop),
                        size=drop["size"],
                        mtime=int(drop["created"]),
                        sha256=drop["sha256"],
                    )

        for dpath in sorted(child_dirs):
            entries.append(
                DavEntry(
                    href=f"{DAV_PREFIX}/{slug}/{dpath}",
                    is_dir=True,
                    etag=self._dir_etag(snap, dpath),
                    file_id=_file_id(slug, dpath),
                    permissions=self._dir_permissions(role, dpath),
                    mtime=snap["mtime"],
                )
            )
        for fpath in sorted(child_files):
            entries.append(child_files[fpath])
        return entries

    # --- Path splitting ---

    @staticmethod
    def _split_subpath(subpath: str) -> tuple[str | None, str]:
        cleaned = subpath.strip("/")
        if not cleaned:
            return None, ""
        parts = cleaned.split("/", 1)
        if len(parts) == 1:
            return parts[0], ""
        return parts[0], parts[1].strip("/")

    # --- Main WebDAV dispatcher ---

    async def dav_dispatch(self, request: Request) -> Response:
        if request.method == "OPTIONS":
            return Response(
                status_code=200,
                headers={
                    "DAV": "1",
                    "Allow": ", ".join(DAV_METHODS),
                    "MS-Author-Via": "DAV",
                    "Cache-Control": "no-store",
                },
            )
        try:
            caller, client_id = await self._authenticate_human(request)
        except DavForbidden as exc:
            return PlainTextResponse(str(exc), status_code=403, headers={"Cache-Control": "no-store"})
        except Exception:
            return PlainTextResponse(
                "Sign-in verification is temporarily unavailable.",
                status_code=503,
                headers={"Cache-Control": "no-store"},
            )
        if caller is None:
            return PlainTextResponse("Authentication required.", status_code=401, headers=self._auth_challenge())

        subpath = request.path_params.get("subpath", "")
        slug, rel_path = self._split_subpath(subpath)
        try:
            if request.method == "PROPFIND":
                return await self._handle_propfind(request, caller, slug, rel_path)
            if request.method in ("GET", "HEAD"):
                return await self._handle_get(request, caller, slug, rel_path, head_only=request.method == "HEAD")
            if request.method == "PUT":
                return await self._handle_put(request, caller, client_id, slug, rel_path)
            if request.method == "MKCOL":
                return await self._handle_mkcol(caller, slug, rel_path)
            if request.method == "DELETE":
                return await self._handle_delete(request, caller, slug, rel_path)
            if request.method == "MOVE":
                return await self._handle_move(request, caller, slug, rel_path)
            return PlainTextResponse("Method not allowed.", status_code=405)
        except DavNotFound as exc:
            return PlainTextResponse(str(exc), status_code=404, headers={"Cache-Control": "no-store"})
        except (DavForbidden, Denied) as exc:
            return PlainTextResponse(str(exc), status_code=403, headers={"Cache-Control": "no-store"})
        except DavPreconditionFailed as exc:
            return PlainTextResponse(str(exc), status_code=412, headers={"Cache-Control": "no-store"})
        except DavConflict as exc:
            return PlainTextResponse(str(exc), status_code=409, headers={"Cache-Control": "no-store"})
        except DavMethodNotAllowed as exc:
            return PlainTextResponse(str(exc), status_code=405, headers={"Cache-Control": "no-store"})
        except DavPayloadTooLarge as exc:
            return PlainTextResponse(str(exc), status_code=413, headers={"Cache-Control": "no-store"})
        except DavRequestTimeout as exc:
            return PlainTextResponse(str(exc), status_code=408, headers={"Cache-Control": "no-store"})
        except Busy as exc:
            return PlainTextResponse(str(exc), status_code=429, headers={"Retry-After": "30"})
        except (ContentError, ValueError) as exc:
            return PlainTextResponse(str(exc), status_code=400, headers={"Cache-Control": "no-store"})
        except (GitError, ForgejoError) as exc:
            return PlainTextResponse(str(exc), status_code=502, headers={"Cache-Control": "no-store"})

    # --- PROPFIND ---

    async def _handle_propfind(self, request: Request, caller: str, slug: str | None, rel_path: str) -> Response:
        depth_raw = request.headers.get("depth", "1").strip().lower()
        if depth_raw == "0":
            depth = 0
        elif depth_raw == "1":
            depth = 1
        else:
            raise DavForbidden("Only Depth 0 and Depth 1 are supported.")

        if slug is None:
            root_etag, snapshots = await self._root_state(caller)
            now_ts = max((s["mtime"] for s in snapshots), default=int(time.time()))
            entries = [
                DavEntry(
                    href=DAV_PREFIX,
                    is_dir=True,
                    etag=root_etag,
                    file_id=SPACE_ID,
                    permissions=PERM_READONLY,
                    mtime=now_ts,
                )
            ]
            if depth == 1:
                for snap in snapshots:
                    entries.append(
                        DavEntry(
                            href=f"{DAV_PREFIX}/{snap['slug']}",
                            is_dir=True,
                            etag=snap["etag"],
                            file_id=_file_id(snap["slug"], "/"),
                            permissions=PERM_READONLY,
                            mtime=snap["mtime"],
                        )
                    )
            return Response(
                content=_multistatus_xml(entries),
                status_code=207,
                headers={"Content-Type": "application/xml; charset=utf-8", "Cache-Control": "no-store"},
            )

        snap = await self._wiki_snapshot(caller, slug)
        resolved = snap["slug"]
        if not rel_path:
            entries = self._collect_dir_entries(snap, "", depth)
        else:
            rel_path = content_path(rel_path)
            if rel_path in snap["files"]:
                info = snap["files"][rel_path]
                entries = [
                    DavEntry(
                        href=f"{DAV_PREFIX}/{resolved}/{rel_path}",
                        is_dir=False,
                        etag=info["etag"],
                        file_id=_file_id(resolved, rel_path),
                        permissions=self._file_permissions(snap["role"], rel_path),
                        size=info["size"],
                        mtime=info["mtime"],
                        sha256=info["sha256"],
                    )
                ]
            elif rel_path in snap["drops"]:
                drop = snap["drops"][rel_path]
                entries = [
                    DavEntry(
                        href=f"{DAV_PREFIX}/{resolved}/{rel_path}",
                        is_dir=False,
                        etag=drop["sha256"],
                        file_id=drop["file_id"],
                        permissions=self._file_permissions(snap["role"], rel_path, drop=drop),
                        size=drop["size"],
                        mtime=int(drop["created"]),
                        sha256=drop["sha256"],
                    )
                ]
            elif rel_path in CONTENT_DIRS or rel_path in snap["trees"] or rel_path in snap["virtual_dirs"]:
                entries = self._collect_dir_entries(snap, rel_path, depth)
            else:
                raise DavNotFound("Path not found.")

        return Response(
            content=_multistatus_xml(entries),
            status_code=207,
            headers={"Content-Type": "application/xml; charset=utf-8", "Cache-Control": "no-store"},
        )

    # --- GET / HEAD ---

    async def _handle_get(self, request: Request, caller: str, slug: str | None, rel_path: str, *,
                          head_only: bool) -> Response:
        if not slug or not rel_path:
            raise DavMethodNotAllowed("Cannot GET a directory.")
        rel_path = content_path(rel_path)
        snap = await self._wiki_snapshot(caller, slug)
        resolved = snap["slug"]

        if rel_path in snap["drops"] and rel_path not in snap["files"]:
            drop = snap["drops"][rel_path]
            file_path = Path(drop["storage_path"])
            if not file_path.is_file():
                raise DavNotFound("Pending drop bytes unavailable.")
            return self._serve_file_path(
                request,
                file_path,
                etag=drop["sha256"],
                file_id=drop["file_id"],
                mtime=int(drop["created"]),
                head_only=head_only,
                sha256=drop["sha256"],
            )

        info = snap["files"].get(rel_path)
        if info is None:
            snap = await self._wiki_snapshot(caller, slug, force_sync=True)
            resolved = snap["slug"]
            if rel_path in snap["drops"] and rel_path not in snap["files"]:
                drop = snap["drops"][rel_path]
                file_path = Path(drop["storage_path"])
                if not file_path.is_file():
                    raise DavNotFound("Pending drop bytes unavailable.")
                return self._serve_file_path(
                    request,
                    file_path,
                    etag=drop["sha256"],
                    file_id=drop["file_id"],
                    mtime=int(drop["created"]),
                    head_only=head_only,
                    sha256=drop["sha256"],
                )
            info = snap["files"].get(rel_path)
            if info is None:
                raise DavNotFound("File not found.")

        file_id = _file_id(resolved, rel_path)
        if info["is_lfs"]:
            async with self.service.lock(resolved):
                wiki_row = self.service.allowed(caller, resolved)
                if wiki_row["status"] != "ready" or not self.service.copies_allowed(caller, resolved):
                    raise DavForbidden("Local copies are disabled.")
                local_file = await self.service._thread(self._smudge_lfs_file, wiki_row, rel_path, snap["head"], info)
                rechecked = self.service.allowed(caller, resolved)
                if rechecked["status"] != "ready" or not self.service.copies_allowed(caller, resolved):
                    raise DavForbidden("Local copies are disabled.")
            return self._serve_file_path(
                request,
                local_file,
                etag=info["etag"],
                file_id=file_id,
                mtime=info["mtime"],
                head_only=head_only,
                sha256=info["sha256"],
            )

        async with self.service.lock(resolved):
            wiki_row = self.service.allowed(caller, resolved)
            if wiki_row["status"] != "ready" or not self.service.copies_allowed(caller, resolved):
                raise DavForbidden("Local copies are disabled.")
            data = await self.service._thread(self._read_blob, wiki_row, rel_path, snap["head"])
            rechecked = self.service.allowed(caller, resolved)
            if rechecked["status"] != "ready" or not self.service.copies_allowed(caller, resolved):
                raise DavForbidden("Local copies are disabled.")
        return self._serve_bytes(
            request,
            data,
            etag=info["etag"],
            file_id=file_id,
            mtime=info["mtime"],
            head_only=head_only,
            sha256=info["sha256"],
        )

    def _read_blob(self, wiki_row: dict, rel_path: str, head: str) -> bytes:
        repo = self.service.git.repo(wiki_row["slug"])
        return self.service.git.run(repo, "show", f"{head}:{rel_path}")

    def _smudge_lfs_file(self, wiki_row: dict, rel_path: str, head: str, info: dict) -> Path:
        if rel_path.startswith("raw/"):
            return self.service.git.original(wiki_row, rel_path, head)
        repo = self.service.git.repo(wiki_row["slug"])
        pointer = self.service.git.run(repo, "show", f"{head}:{rel_path}")
        digest, size = info["sha256"], info["size"]
        target = self.settings.state_dir / "originals" / wiki_row["slug"] / digest
        if target.is_file() and target.stat().st_size == size:
            return target
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, temporary = tempfile.mkstemp(dir=target.parent)
        try:
            with os.fdopen(fd, "w+b") as stream:
                self.service.git.lfs(
                    repo, wiki_row, "smudge", "--", rel_path, input_data=pointer, smudge=True,
                    timeout=600, output_file=stream,
                )
                stream.flush()
                stream.seek(0)
                actual = hashlib.file_digest(stream, "sha256").hexdigest()
                if os.fstat(stream.fileno()).st_size != size or actual != digest:
                    raise ContentError("LFS object did not match its stored hash and size.")
            os.replace(temporary, target)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
        return target

    def _serve_bytes(self, request: Request, data: bytes, *, etag: str, file_id: str, mtime: int,
                     head_only: bool, sha256: str | None = None) -> Response:
        total = len(data)
        base_headers = {
            "ETag": f'"{etag}"',
            "OC-ETag": f'"{etag}"',
            "OC-FileID": file_id,
            "Last-Modified": _format_http_date(mtime),
            "Accept-Ranges": "bytes",
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        }
        range_header = request.headers.get("range")
        if range_header:
            try:
                start, end = _parse_range(range_header, total)
            except ValueError:
                return Response(status_code=416, headers={**base_headers, "Content-Range": f"bytes */{total}"})
            sliced = data[start : end + 1]
            headers = {
                **base_headers,
                "Content-Range": f"bytes {start}-{end}/{total}",
                "Content-Length": str(len(sliced)),
            }
            return Response(content=b"" if head_only else sliced, status_code=206, headers=headers)
        headers = {**base_headers, "Content-Length": str(total)}
        if sha256 and total > 0:
            headers["OC-Checksum"] = f"SHA256:{sha256}"
        return Response(content=b"" if head_only else data, status_code=200, headers=headers)

    def _serve_file_path(self, request: Request, file_path: Path, *, etag: str, file_id: str, mtime: int,
                         head_only: bool, sha256: str | None = None) -> Response:
        total = file_path.stat().st_size
        base_headers = {
            "ETag": f'"{etag}"',
            "OC-ETag": f'"{etag}"',
            "OC-FileID": file_id,
            "Last-Modified": _format_http_date(mtime),
            "Accept-Ranges": "bytes",
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        }
        range_header = request.headers.get("range")
        start, end, status_code = 0, total - 1, 200
        if range_header:
            try:
                start, end = _parse_range(range_header, total)
            except ValueError:
                return Response(status_code=416, headers={**base_headers, "Content-Range": f"bytes */{total}"})
            status_code = 206
            base_headers["Content-Range"] = f"bytes {start}-{end}/{total}"
        elif sha256 and total > 0:
            base_headers["OC-Checksum"] = f"SHA256:{sha256}"
        length = (end - start + 1) if total > 0 else 0
        base_headers["Content-Length"] = str(length)
        if head_only:
            return Response(status_code=status_code, headers=base_headers)

        def iterator():
            remaining = length
            with file_path.open("rb") as stream:
                stream.seek(start)
                while remaining > 0:
                    chunk = stream.read(min(65536, remaining))
                    if not chunk:
                        break
                    remaining -= len(chunk)
                    yield chunk

        return StreamingResponse(iterator(), status_code=status_code, headers=base_headers)

    # --- PUT (wiki/ & output/ direct commit, raw/ drop-to-ingest) ---

    async def _read_bounded_body(self, request: Request) -> bytes:
        length = request.headers.get("content-length")
        if length is not None:
            if not length.isascii() or not length.isdigit():
                raise ContentError("Content-Length must be a nonnegative integer.")
            if int(length) > self.settings.upload_limit:
                raise DavPayloadTooLarge("Upload exceeds the configured size limit.")
        data = bytearray()
        async for chunk in request.stream():
            if len(data) + len(chunk) > self.settings.upload_limit:
                raise DavPayloadTooLarge("Upload exceeds the configured size limit.")
            data.extend(chunk)
        return bytes(data)

    @staticmethod
    def _ancestor_dirs(rel_path: str) -> list[str]:
        parts = PurePosixPath(rel_path).parts
        return ["/".join(parts[:i]) for i in range(1, len(parts))]

    async def _handle_put(self, request: Request, caller: str, client_id: str | None, slug: str | None,
                          rel_path: str) -> Response:
        if not slug or not rel_path:
            raise DavForbidden("Cannot write outside a wiki content folder.")
        rel_path = _validate_dav_path(rel_path, directory=False)
        top = rel_path.split("/", 1)[0]
        if top == "reference":
            raise DavForbidden("This location is read-only.")
        if top not in ("raw", "wiki", "output"):
            raise DavForbidden("Unsupported wiki path.")

        # Pre-check authorization and copy policy BEFORE buffering upload bytes in RAM.
        resolved = self.service.resolve_wiki(slug)
        min_role = "contribute" if top == "raw" else "write"
        wiki_row = self.service.allowed(caller, resolved, min_role)
        if wiki_row["status"] != "ready" or not self.service.copies_allowed(caller, resolved):
            raise DavForbidden("Wiki is not writable for desktop sync.")

        async with self._upload_slots:
            try:
                async with asyncio.timeout(DAV_UPLOAD_BODY_TIMEOUT_SECONDS):
                    data = await self._read_bounded_body(request)
            except TimeoutError as exc:
                raise DavRequestTimeout("Timed out reading upload body.") from exc
            digest = _verify_oc_checksum(request.headers.get("oc-checksum"), data)
            if top == "raw":
                return await self._handle_raw_drop(request, caller, client_id, resolved, rel_path, data, digest)
            return await self._handle_editable_put(request, caller, resolved, rel_path, data, digest)

    def _worktree_tracked_entries(self, work: Path, rev: str) -> tuple[set[str], set[str]]:
        trees, files = set(), set()
        for entry in self.service.git.run(
            work, "ls-tree", "-r", "-t", "-z", rev, "--", *sorted(CONTENT_DIRS)
        ).split(b"\0"):
            if not entry:
                continue
            meta, raw_path = entry.split(b"\t", 1)
            try:
                path = raw_path.decode("utf-8")
            except UnicodeDecodeError:
                continue
            kind = meta.split()[1]
            if kind == b"tree":
                trees.add(path)
            elif kind == b"blob":
                files.add(path)
        return trees, files

    async def _handle_editable_put(self, request: Request, caller: str, slug: str, rel_path: str,
                                   data: bytes, digest: str) -> Response:
        has_if_match, if_match_any, expected_etags = _parse_if_match(request.headers.get("if-match"))
        if_none_match = (request.headers.get("if-none-match") or "").strip()

        async with self.service.write_lock(slug), self.service.access_lock(slug), self.service.lock(slug):
            wiki_row = self.service.allowed(caller, slug, "write")
            if wiki_row["status"] != "ready" or not self.service.copies_allowed(caller, slug):
                raise DavForbidden("Wiki is not writable for desktop sync.")

            vdirs = set(self.state.list_virtual_dirs(caller, slug))

            def commit_put():
                repo, work, base = self.service.git.worktree(wiki_row, "dav-" + uuid4().hex)
                try:
                    self.service.git.validate_modes(work)
                    if ignored_paths(self.service.git, repo, base, {rel_path}):
                        raise DavForbidden("Path is excluded by wiki ignore rules.")
                    trees, files = self._worktree_tracked_entries(work, base)
                    if rel_path in trees or rel_path in vdirs:
                        raise DavMethodNotAllowed("Cannot overwrite a directory with a file.")
                    existing_paths = trees | files | vdirs
                    for anc in self._ancestor_dirs(rel_path):
                        if anc in files:
                            raise DavConflict("An ancestor path is an existing file.")
                        if "/" in anc:
                            _check_case_collision(anc, existing_paths, allow_exact=True)
                    _check_case_collision(rel_path, existing_paths, allow_exact=True)

                    existing_etag = self._worktree_file_etag(work, base, rel_path)
                    if if_none_match == "*" and existing_etag is not None:
                        raise DavPreconditionFailed("File already exists.")
                    if has_if_match:
                        if existing_etag is None:
                            raise DavPreconditionFailed("Target file no longer exists.")
                        if not if_match_any and existing_etag not in expected_etags:
                            raise DavPreconditionFailed("File changed on server.")
                    target = work / rel_path
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(data)
                    self.service.git.validate(work)
                    self.service.git.run(work, "add", "--", rel_path)
                    self.service.git.validate_modes(work, staged=True)
                    created = existing_etag is None
                    committed = False
                    if self.service.git.run(work, "diff", "--cached", "--name-only").strip():
                        action = "Add" if created else "Update"
                        self.service.git.run(
                            work, "commit", "-m",
                            f"{action} {rel_path}\n\nPrincipal: {caller}\nClient: dav",
                        )
                        try:
                            self.service.git._push_commit(
                                wiki_row, repo, work, base, validate_content=True, merge_concurrent=False,
                            )
                        except (PushRejected, ContentError) as exc:
                            if isinstance(exc, PushRejected) or "changed during publication" in str(exc):
                                raise DavPreconditionFailed("Concurrent update on server.") from exc
                            raise
                        committed = True
                    new_etag = self._worktree_file_etag(work, "HEAD", rel_path)
                    return created, committed, new_etag
                finally:
                    try:
                        self.service.git.cleanup(repo, work)
                    except (GitError, ContentError):
                        log.warning("Failed to clean up DAV worktree %s", work)

            created, committed, new_etag = await self.service._thread(commit_put)

        if committed:
            self._last_synced.pop(slug, None)
            if len(data) > 0 and new_etag and len(new_etag) == 40 and not is_lfs_pointer(data):
                self.state.save_blob_hashes([(new_etag, digest, None, None)])
                with self._blob_hash_lock:
                    if len(self._blob_hashes) >= BLOB_HASH_MEMORY_LIMIT:
                        self._blob_hashes.clear()
                    self._blob_hashes[new_etag] = (digest, None, None)
            self.service._schedule_drive(slug)
        self.state.remove_exact_virtual_dirs(caller, slug, self._ancestor_dirs(rel_path))
        headers = {
            "ETag": f'"{new_etag}"',
            "OC-ETag": f'"{new_etag}"',
            "OC-FileID": _file_id(slug, rel_path),
            "Cache-Control": "no-store",
        }
        if len(data) > 0:
            headers["OC-Checksum"] = f"SHA256:{digest}"
        return Response(status_code=201 if created else 204, headers=headers)

    def _worktree_file_etag(self, work: Path, rev: str, rel_path: str) -> str | None:
        entry = self.service.git.run(work, "ls-tree", "-l", "-z", rev, "--", ":(literal)" + rel_path)
        if not entry:
            return None
        meta = entry.split(b"\t", 1)[0].split()
        if meta[1] != b"blob":
            raise DavConflict("Target path is a directory.")
        oid = meta[2].decode()
        size = int(meta[3]) if meta[3].isdigit() else 0
        if size <= 1024 and rel_path.startswith(("raw/", "output/")):
            payload = self.service.git.run(work, "cat-file", "blob", oid)
            match = LFS_POINTER.fullmatch(payload)
            if match:
                return match[1].decode()
        return oid

    async def _handle_raw_drop(self, request: Request, caller: str, client_id: str | None, slug: str, rel_path: str,
                               data: bytes, digest: str) -> Response:
        if not data:
            raise ContentError("The source is empty.")
        if is_lfs_pointer(data):
            raise ContentError("Git LFS pointer files cannot be submitted as original documents.")
        parts = PurePosixPath(rel_path).parts
        filename = source_name(parts[-1])
        has_if_match, if_match_any, expected_etags = _parse_if_match(request.headers.get("if-match"))
        if_none_match = (request.headers.get("if-none-match") or "").strip()

        async with self._drop_lock(caller, slug):
            wiki_row = self.service.allowed(caller, slug, "contribute")
            if wiki_row["status"] != "ready" or not self.service.copies_allowed(caller, slug):
                raise DavForbidden("Wiki is not open for source drops.")

            snap = await self._wiki_snapshot(caller, slug, force_sync=True)
            if rel_path in snap["trees"] or rel_path in snap["virtual_dirs"]:
                raise DavMethodNotAllowed("Cannot overwrite a directory with a source drop.")
            existing_all = set(snap["files"]) | set(snap["trees"]) | set(snap["drops"]) | set(snap["virtual_dirs"])
            for anc in self._ancestor_dirs(rel_path):
                if anc in snap["files"] or anc in snap["drops"]:
                    raise DavConflict("An ancestor path is an existing file.")
                if "/" in anc:
                    _check_case_collision(anc, existing_all, allow_exact=True)
            if rel_path in snap["files"]:
                raise DavForbidden("Accepted originals under raw/ cannot be overwritten.")
            _check_case_collision(
                rel_path,
                set(snap["files"]) | set(snap["trees"]) | set(snap["virtual_dirs"]),
                allow_exact=False,
            )

            existing_drop = snap["drops"].get(rel_path)
            if existing_drop is not None:
                if if_none_match == "*":
                    raise DavPreconditionFailed("A pending drop already exists at this path.")
                if has_if_match and not if_match_any and existing_drop["sha256"] not in expected_etags:
                    raise DavPreconditionFailed("Pending drop ETag mismatch.")
                if existing_drop["sha256"] == digest:
                    headers = {
                        "ETag": f'"{digest}"',
                        "OC-ETag": f'"{digest}"',
                        "OC-FileID": existing_drop["file_id"],
                        "Cache-Control": "no-store",
                    }
                    if len(data) > 0:
                        headers["OC-Checksum"] = f"SHA256:{digest}"
                    return Response(status_code=201, headers=headers)
                raise DavPreconditionFailed("A different pending drop already exists at this path.")
            if has_if_match:
                raise DavPreconditionFailed("Target drop does not exist.")
            _check_case_collision(rel_path, snap["drops"].keys(), allow_exact=False)

            user_cnt, user_bytes, total_cnt, total_bytes = self.state.drop_usage(caller)
            if (user_cnt >= MAX_USER_DROPS or user_bytes + len(data) > MAX_USER_DROP_BYTES
                    or total_cnt >= MAX_TOTAL_DROPS or total_bytes + len(data) > MAX_TOTAL_DROP_BYTES):
                raise Busy("Pending desktop drops reached capacity; wait for active ingests or remove failed drops.")

            placement = {"mode": "auto"} if len(parts) == 2 else exact_placement("/".join(parts[:-1]))

            drop_gen = self.state.get_drop_generation(caller, slug, rel_path)
            gen_suffix = f":{drop_gen}" if drop_gen else ""
            submission_id = "dav-" + hashlib.sha256(
                f"{caller}:{slug}:{rel_path}:{digest}{gen_suffix}".encode()
            ).hexdigest()[:32]
            job = await self.service._ingest_sources(
                caller,
                slug,
                [(filename, data)],
                "",
                submission_id,
                client_id=client_id or "dav",
                placement=placement,
                drive_drop=True,
            )
            file_id = _file_id(slug, f"drop:{rel_path}:{digest[:12]}")
            self.state.save_drop(caller, slug, rel_path, job["id"], digest, len(data), file_id, data)
            headers = {
                "ETag": f'"{digest}"',
                "OC-ETag": f'"{digest}"',
                "OC-FileID": file_id,
                "X-Wiki-Job-Id": job["id"],
                "Cache-Control": "no-store",
            }
            if len(data) > 0:
                headers["OC-Checksum"] = f"SHA256:{digest}"
            return Response(status_code=201, headers=headers)

    # --- MKCOL ---

    async def _handle_mkcol(self, caller: str, slug: str | None, rel_path: str) -> Response:
        if not slug or not rel_path:
            raise DavForbidden("Cannot create top-level folders.")
        rel_path = _validate_dav_path(rel_path, directory=True)
        top = rel_path.split("/", 1)[0]
        if top == "reference":
            raise DavForbidden("Cannot create folders under reference/.")
        resolved = self._authorized_wiki(caller, slug)
        async with self.service.lock(resolved):
            snap = await self._wiki_snapshot_locked(caller, resolved, force_sync=True)
            if top in ("wiki", "output"):
                if snap["role"] not in WRITER_ROLES:
                    raise DavForbidden("Write access required.")
            elif top == "raw":
                if snap["role"] not in DROP_ROLES:
                    raise DavForbidden("Contribute access required.")
            else:
                raise DavForbidden("Unsupported folder.")

            if rel_path in snap["trees"] or rel_path in snap["virtual_dirs"]:
                raise DavMethodNotAllowed("Directory already exists.")
            if rel_path in snap["files"] or rel_path in snap["drops"]:
                raise DavMethodNotAllowed("A file already exists at this path.")
            _check_case_collision(
                rel_path,
                set(snap["trees"]) | set(snap["files"]) | set(snap["virtual_dirs"]) | set(snap["drops"]),
                allow_exact=False,
            )

            parent = str(PurePosixPath(rel_path).parent)
            if parent not in CONTENT_DIRS and parent not in snap["trees"] and parent not in snap["virtual_dirs"]:
                raise DavConflict("Parent directory does not exist.")

            self.state.add_virtual_dir(caller, resolved, rel_path)
        return Response(status_code=201, headers={"Cache-Control": "no-store"})

    # --- DELETE ---

    async def _handle_delete(self, request: Request, caller: str, slug: str | None, rel_path: str) -> Response:
        if not slug or not rel_path:
            raise DavForbidden("Cannot delete a wiki root.")
        rel_path = content_path(rel_path)
        top = rel_path.split("/", 1)[0]
        if "/" not in rel_path or top == "reference":
            raise DavForbidden("This path cannot be deleted.")
        resolved = self._authorized_wiki(caller, slug)

        if top == "raw":
            async with self._drop_lock(caller, resolved):
                snap = await self._wiki_snapshot(caller, resolved, force_sync=True)
                if rel_path in snap["files"] or rel_path in snap["trees"]:
                    raise DavForbidden("Accepted raw/ originals and folders cannot be deleted.")
                if rel_path in snap["drops"]:
                    drop = snap["drops"][rel_path]
                    if drop.get("job_status") in ("failed", "cancelled", "interrupted", "uncertain"):
                        if not self.state.remove_drop_and_bump_generation(caller, resolved, rel_path):
                            raise ContentError("Could not remove pending drop storage; retry shortly.")
                        return Response(status_code=204, headers={"Cache-Control": "no-store"})
                    raise DavForbidden("An active raw/ ingest cannot be deleted.")
                if rel_path in snap["virtual_dirs"]:
                    prefix = rel_path + "/"
                    if any(drop_path.startswith(prefix) for drop_path in snap["drops"]):
                        raise DavForbidden("Cannot delete a raw/ folder with active drops.")
                    self.state.remove_virtual_dir(caller, resolved, rel_path)
                    return Response(status_code=204, headers={"Cache-Control": "no-store"})
                raise DavNotFound("Path not found.")

        if top not in ("wiki", "output"):
            raise DavForbidden("This path cannot be deleted.")

        has_if_match, if_match_any, expected_etags = _parse_if_match(request.headers.get("if-match"))
        async with self.service.write_lock(resolved), self.service.access_lock(resolved), self.service.lock(resolved):
            wiki_row = self.service.allowed(caller, resolved, "write")
            if wiki_row["status"] != "ready" or not self.service.copies_allowed(caller, resolved):
                raise DavForbidden("Wiki is not writable for desktop sync.")
            vdirs = set(self.state.list_virtual_dirs(caller, resolved))
            role = self._role_for(caller, wiki_row)

            def commit_delete():
                repo, work, base = self.service.git.worktree(wiki_row, "dav-" + uuid4().hex)
                try:
                    self.service.git.validate_modes(work)
                    target = work / rel_path
                    if not target.exists():
                        if rel_path in vdirs:
                            if has_if_match:
                                current = self._worktree_dir_etag(work, base, resolved, rel_path, role, vdirs)
                                if not if_match_any and current not in expected_etags:
                                    raise DavPreconditionFailed("Directory changed on server.")
                            return False
                        raise DavNotFound("Path not found.")
                    if has_if_match:
                        if target.is_file():
                            current = self._worktree_file_etag(work, base, rel_path)
                        else:
                            current = self._worktree_dir_etag(work, base, resolved, rel_path, role, vdirs)
                        if not if_match_any and current not in expected_etags:
                            raise DavPreconditionFailed(
                                "File changed on server." if target.is_file() else "Directory changed on server."
                            )
                    if target.is_dir():
                        shutil.rmtree(target)
                    else:
                        target.unlink()
                    self.service.git.run(work, "add", "--all", "--", rel_path)
                    self.service.git.validate_modes(work, staged=True)
                    committed = False
                    if self.service.git.run(work, "diff", "--cached", "--name-only").strip():
                        self.service.git.run(
                            work, "commit", "-m",
                            f"Delete {rel_path}\n\nPrincipal: {caller}\nClient: dav",
                        )
                        try:
                            self.service.git._push_commit(
                                wiki_row, repo, work, base, validate_content=True, merge_concurrent=False,
                            )
                        except (PushRejected, ContentError) as exc:
                            if isinstance(exc, PushRejected) or "changed during publication" in str(exc):
                                raise DavPreconditionFailed("Concurrent update on server.") from exc
                            raise
                        committed = True
                    return committed
                finally:
                    try:
                        self.service.git.cleanup(repo, work)
                    except (GitError, ContentError):
                        log.warning("Failed to clean up DAV worktree %s", work)

            committed = await self.service._thread(commit_delete)

        if committed:
            self._last_synced.pop(resolved, None)
            self.service._schedule_drive(resolved)
        self.state.remove_virtual_dir(caller, resolved, rel_path)
        return Response(status_code=204, headers={"Cache-Control": "no-store"})

    # --- MOVE ---

    async def _handle_move(self, request: Request, caller: str, slug: str | None, rel_path: str) -> Response:
        if not slug or not rel_path:
            raise DavForbidden("Cannot move a wiki root.")
        dest_header = request.headers.get("destination", "").strip()
        if not dest_header:
            raise ContentError("MOVE requires a Destination header.")
        parsed_dest = urlsplit(dest_header)
        if parsed_dest.scheme or parsed_dest.netloc:
            pub_scheme, pub_host, pub_port, _ = _normalize_origin(self.settings.public_url)
            dst_scheme, dst_host, dst_port, _ = _normalize_origin(dest_header)
            if (dst_scheme, dst_host, dst_port) != (pub_scheme, pub_host, pub_port):
                raise DavForbidden("MOVE destination must target this server.")
        dest_url_path = unquote(parsed_dest.path)
        if not dest_url_path.startswith(DAV_PREFIX + "/"):
            raise DavForbidden("Destination must remain inside the Wikis space.")
        dest_slug, dest_rel = self._split_subpath(dest_url_path[len(DAV_PREFIX):])
        if not dest_slug or not dest_rel:
            raise DavForbidden("Invalid move destination.")

        src_rel = content_path(rel_path)
        dst_rel = _validate_dav_path(dest_rel, directory=True)
        src_top, dst_top = src_rel.split("/", 1)[0], dst_rel.split("/", 1)[0]
        if (src_top not in ("wiki", "output") or dst_top not in ("wiki", "output")
                or "/" not in src_rel or "/" not in dst_rel):
            raise DavForbidden("Only files and folders inside wiki/ and output/ can be moved.")

        # Reject self-moves and ancestor/descendant moves before touching the worktree.
        if src_rel == dst_rel:
            raise DavForbidden("Source and destination are identical.")
        if dst_rel.startswith(src_rel + "/") or src_rel.startswith(dst_rel + "/"):
            raise DavConflict("Cannot move a directory into or over its own hierarchy.")

        resolved_src = self._authorized_wiki(caller, slug, "write")
        if resolved_src != self._authorized_wiki(caller, dest_slug):
            raise DavForbidden("Moving files across wikis is unsupported.")

        overwrite = request.headers.get("overwrite", "T").strip().upper() != "F"
        has_if_match, if_match_any, expected_etags = _parse_if_match(request.headers.get("if-match"))
        async with (
            self.service.write_lock(resolved_src),
            self.service.access_lock(resolved_src),
            self.service.lock(resolved_src),
        ):
            wiki_row = self.service.allowed(caller, resolved_src, "write")
            if wiki_row["status"] != "ready" or not self.service.copies_allowed(caller, resolved_src):
                raise DavForbidden("Wiki is not writable for desktop sync.")

            vdirs = set(self.state.list_virtual_dirs(caller, resolved_src))
            role = self._role_for(caller, wiki_row)

            def commit_move():
                repo, work, base = self.service.git.worktree(wiki_row, "dav-" + uuid4().hex)
                try:
                    self.service.git.validate_modes(work)
                    trees, files = self._worktree_tracked_entries(work, base)
                    src_path = work / src_rel
                    dst_path = work / dst_rel
                    src_is_virtual_only = not src_path.exists()
                    if src_is_virtual_only and src_rel not in vdirs:
                        raise DavNotFound("Source path not found.")
                    src_is_dir = True if src_is_virtual_only else src_path.is_dir()
                    if not src_is_dir:
                        _validate_dav_path(dst_rel, directory=False)
                    if has_if_match:
                        if not src_is_dir:
                            current = self._worktree_file_etag(work, base, src_rel)
                        else:
                            current = self._worktree_dir_etag(work, base, resolved_src, src_rel, role, vdirs)
                        if not if_match_any and current not in expected_etags:
                            raise DavPreconditionFailed(
                                "Source directory changed on server." if src_is_dir
                                else "Source file changed on server."
                            )

                    if src_is_virtual_only:
                        dst_parent = str(PurePosixPath(dst_rel).parent)
                        if dst_parent not in CONTENT_DIRS and dst_parent not in trees and dst_parent not in vdirs:
                            raise DavConflict("Destination parent directory does not exist.")

                    for anc in self._ancestor_dirs(dst_rel):
                        if anc in files and anc != src_rel:
                            raise DavConflict("Destination ancestor is an existing file.")

                    # Build resulting destination file and directory paths and reject ignore matches.
                    src_prefix = src_rel + "/"
                    if src_is_dir:
                        moved_files = {
                            dst_rel + "/" + p[len(src_prefix):]
                            for p in files
                            if p.startswith(src_prefix)
                        }
                        moved_dirs = {
                            dst_rel + "/" + p[len(src_prefix):]
                            for p in (trees | vdirs)
                            if p.startswith(src_prefix)
                        }
                        moved_dirs.add(dst_rel)
                    else:
                        moved_files = {dst_rel}
                        moved_dirs = set()
                    if moved_files and ignored_paths(self.service.git, repo, base, moved_files):
                        raise DavForbidden("Move destination is excluded by wiki ignore rules.")
                    if moved_dirs:
                        if any(ignored_name(d.rsplit("/", 1)[-1], directory=True) for d in moved_dirs):
                            raise DavForbidden("Move destination is excluded by wiki ignore rules.")
                        if self.service.git.check_ignore(repo, base, {d + "/" for d in moved_dirs}):
                            raise DavForbidden("Move destination is excluded by wiki ignore rules.")

                    existed = dst_path.exists()
                    existed_vdir = dst_rel in vdirs
                    if (existed or existed_vdir) and not overwrite:
                        raise DavPreconditionFailed("Destination already exists.")

                    # Reject case collisions with unrelated paths (allow pure case-only rename of src_rel).
                    remaining = {
                        p for p in (trees | files | vdirs)
                        if p != src_rel and not p.startswith(src_prefix)
                    }
                    if existed or existed_vdir:
                        remaining = {p for p in remaining if p != dst_rel and not p.startswith(dst_rel + "/")}
                    for anc in self._ancestor_dirs(dst_rel):
                        if "/" in anc:
                            _check_case_collision(anc, remaining, allow_exact=True, allow_case_source=src_rel)
                    _check_case_collision(dst_rel, remaining, allow_exact=False, allow_case_source=src_rel)

                    committed = False
                    if src_is_virtual_only:
                        if existed:
                            if dst_path.is_dir():
                                shutil.rmtree(dst_path)
                            else:
                                dst_path.unlink()
                            self.service.git.run(work, "add", "--all", "--", dst_rel)
                            self.service.git.validate_modes(work, staged=True)
                            if self.service.git.run(work, "diff", "--cached", "--name-only").strip():
                                self.service.git.run(
                                    work, "commit", "-m",
                                    f"Replace {dst_rel} with empty folder from {src_rel}\n\n"
                                    f"Principal: {caller}\nClient: dav",
                                )
                                try:
                                    self.service.git._push_commit(
                                        wiki_row, repo, work, base, validate_content=True, merge_concurrent=False,
                                    )
                                except (PushRejected, ContentError) as exc:
                                    if isinstance(exc, PushRejected) or "changed during publication" in str(exc):
                                        raise DavPreconditionFailed("Concurrent update on server.") from exc
                                    raise
                                committed = True
                        remapped_vdirs = {
                            (dst_rel if d == src_rel else dst_rel + d[len(src_rel):])
                            for d in vdirs
                            if d == src_rel or d.startswith(src_prefix)
                        }
                        existing_vdirs = remaining & vdirs
                        extra_ancestors: list[str] = []
                        if committed:
                            head_trees, _ = self._worktree_tracked_entries(work, "HEAD")
                            extra_ancestors = [
                                anc for anc in self._ancestor_dirs(dst_rel)
                                if anc not in CONTENT_DIRS and anc not in head_trees and anc not in existing_vdirs
                            ]
                        post_vdirs = existing_vdirs | remapped_vdirs | set(extra_ancestors)
                        new_etag = self._worktree_dir_etag(work, "HEAD", resolved_src, dst_rel, role, post_vdirs)
                        # Apply virtual-dir remap inside the shielded worker so cancellation cannot split Git/SQLite.
                        self.state.move_virtual_dirs(caller, resolved_src, src_rel, dst_rel)
                        for anc in extra_ancestors:
                            self.state.add_virtual_dir(caller, resolved_src, anc)
                        return existed or existed_vdir, committed, new_etag

                    if existed:
                        if dst_path.is_dir():
                            shutil.rmtree(dst_path)
                        else:
                            dst_path.unlink()
                    dst_path.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(src_path), str(dst_path))
                    self.service.git.validate(work)
                    self.service.git.run(work, "add", "--all", "--", src_rel, dst_rel)
                    self.service.git.validate_modes(work, staged=True)
                    self.service.git.run(
                        work, "commit", "-m",
                        f"Move {src_rel} to {dst_rel}\n\nPrincipal: {caller}\nClient: dav",
                    )
                    try:
                        self.service.git._push_commit(
                            wiki_row, repo, work, base, validate_content=True, merge_concurrent=False,
                        )
                    except (PushRejected, ContentError) as exc:
                        if isinstance(exc, PushRejected) or "changed during publication" in str(exc):
                            raise DavPreconditionFailed("Concurrent update on server.") from exc
                        raise
                    committed = True
                    if (work / dst_rel).is_file():
                        new_etag = self._worktree_file_etag(work, "HEAD", dst_rel)
                        self.state.remove_virtual_dir(caller, resolved_src, src_rel)
                        self.state.remove_virtual_dir(caller, resolved_src, dst_rel)
                        self.state.remove_exact_virtual_dirs(
                            caller, resolved_src, self._ancestor_dirs(dst_rel)
                        )
                    else:
                        head_trees, _ = self._worktree_tracked_entries(work, "HEAD")
                        ancestors = set(self._ancestor_dirs(dst_rel))
                        remapped_children = {
                            dst_rel + d[len(src_rel):]
                            for d in vdirs
                            if d.startswith(src_prefix)
                        }
                        post_vdirs = {
                            d for d in ((remaining & vdirs) | remapped_children)
                            if d not in ancestors and d not in head_trees
                        }
                        tracked_vdirs = [d for d in ((remaining & vdirs) | remapped_children) if d in head_trees]
                        new_etag = self._worktree_dir_etag(work, "HEAD", resolved_src, dst_rel, role, post_vdirs)
                        self.state.move_virtual_dirs(caller, resolved_src, src_rel, dst_rel)
                        self.state.remove_exact_virtual_dirs(
                            caller, resolved_src, [*self._ancestor_dirs(dst_rel), *tracked_vdirs]
                        )
                    return existed or existed_vdir, committed, new_etag
                finally:
                    try:
                        self.service.git.cleanup(repo, work)
                    except (GitError, ContentError):
                        log.warning("Failed to clean up DAV worktree %s", work)

            existed, committed, new_etag = await self.service._thread(commit_move)

        if committed:
            self._last_synced.pop(resolved_src, None)
            self.service._schedule_drive(resolved_src)
        return Response(
            status_code=204 if existed else 201,
            headers={
                "ETag": f'"{new_etag}"',
                "OC-ETag": f'"{new_etag}"',
                "OC-FileID": _file_id(resolved_src, dst_rel),
                "Cache-Control": "no-store",
            },
        )
