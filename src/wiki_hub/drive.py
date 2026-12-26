"""Network-drive projection of accepted wiki content, with editable wiki pages.

The application owns every projected tree. One shared tree per wiki holds the
accepted revision; each person gets a private view built from hard links to it,
containing only the wikis they may read. People with write access get a private,
writable copy of `wiki/` and `output/`. Contributors and writers can drop
sources into app-owned sticky directories under `raw/`. Saved edits publish as
attributed commits after a quiet period, with conflicting saves kept as copies. A file's owner
needs no privilege to set its ACL, so access changes apply synchronously with the
grant change that requires them. The file server's account agent only manages
device and hosted session accounts.
"""

import ctypes
import errno
import hashlib
import json
import logging
import os
import re
import shutil
import stat
import struct
import tempfile
import time
import uuid
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from functools import wraps
from pathlib import Path

from .drive_ignore import SHELL_FILES, ignored_name, ignored_paths
from .drive_storage import DriveStorage, StorageError
from .gitstore import CONTENT_DIRS, LFS_POINTER, GitError, content_path

log = logging.getLogger(__name__)

# File-server identities. Device accounts are wd<number>; people are wp<number>.
DEVICE_UID_BASE = 600000
PERSON_GID_BASE = 700000
DRIVE_GROUP_GID = 699999
DRIVE_GROUP = "wikidrive"
RUNTIME_GID_BASE = 800000
SESSION_UID_BASE = 900000
AGENT_CONTRACT = "drive-agent/3"
ACCOUNT_CONTRACT = "drive-agent/2"
VIEW_GROUP = re.compile(r"w[pr][0-9]+")
BUILD_XATTR = "user.wiki-hub.build"
PROJECTION_VERSION = 3
ACL_XATTR = "system.posix_acl_access"
LFS_BATCH_LIMIT = 1024
DEFAULT_ACL_XATTR = "system.posix_acl_default"
EDITABLE = re.compile(r"(?i)[^/]+\.md")
SET_ASIDE = re.compile(r".* \(your file, conflict [^)]*\)(?:\.[^/]+)?")
PARK_SECONDS = 600
EDIT_TOPS = ("wiki", "output")
UNDEFINED = 0xFFFFFFFF
PERMISSION_DENIED = "Permission denied reading this drive file."
HISTORY_SECONDS = 7 * 24 * 60 * 60


def editable(path):
    return path.startswith("output/") or EDITABLE.fullmatch(path.rsplit("/", 1)[-1]) is not None


def stat_key(info):
    return [info.st_size, info.st_mtime_ns, info.st_ino, info.st_ctime_ns]


def open_file_wait(report):
    return ("Waiting for the drive agent upgrade" if report is None
            else "Waiting for a fresh file-server open-file report.")


def text_content(data):
    if b"\0" in data:
        return False
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


def acl_value(users=(), groups=(), owner=7):
    """POSIX ACL xattr (version 2) for owner, named users/groups and no one else."""
    entries = [(0x01, owner, UNDEFINED), *[(0x02, perm, uid) for uid, perm in sorted(users)],
               (0x04, 0, UNDEFINED), *[(0x08, perm, gid) for gid, perm in sorted(groups)]]
    if users or groups:
        mask = 0
        for _ident, perm in (*users, *groups):
            mask |= perm
        entries.append((0x10, mask, UNDEFINED))
    entries.append((0x20, 0, UNDEFINED))
    return struct.pack("<I", 2) + b"".join(struct.pack("<HHI", *entry) for entry in entries)


def blob_oid(data):
    """Git's object ID for file content, so edits compare directly with accepted blobs."""
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


@contextmanager
def directory_beneath(root, relative):
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    with ExitStack() as opened:
        descriptor = root if isinstance(root, int) else os.open(root, flags)
        if not isinstance(root, int):
            opened.callback(os.close, descriptor)
        for name in Path(relative).parts:
            descriptor = os.open(name, flags, dir_fd=descriptor)
            opened.callback(os.close, descriptor)
        yield descriptor


def drop_tree_stats(path, limit=1024):
    """Record every retired entry without following symlinks or reading file bytes."""
    root = path.lstat()
    entries = {".": [*stat_key(root), stat.S_ISDIR(root.st_mode)]}

    def scan(directory, prefix):
        with os.scandir(directory) as children:
            for child in children:
                if len(entries) >= limit:
                    raise DriveError("The retired drop contains too many entries.")
                info = child.stat(follow_symlinks=False)
                name = prefix + child.name
                folder = stat.S_ISDIR(info.st_mode)
                entries[name] = [*stat_key(info), folder]
                if folder:
                    with directory_beneath(directory, child.name) as nested:
                        if not os.path.samestat(os.fstat(nested), info):
                            raise DriveError("A retired drop folder changed during the scan.")
                        scan(nested, name + "/")

    if stat.S_ISDIR(root.st_mode):
        with directory_beneath(path, ".") as directory:
            if not os.path.samestat(os.fstat(directory), root):
                raise DriveError("The retired drop changed during the scan.")
            scan(directory, "")
    return entries


def open_beneath(root, relative):
    """Open a regular file below root without following any symbolic link.

    Pages in a writer's view are controlled by that person; a link swapped in
    after a scan must never make the application read (and publish) another file.
    """
    parts = Path(relative).parts
    descriptor = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in parts[:-1]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        handle = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=descriptor)
    finally:
        os.close(descriptor)
    stream = os.fdopen(handle, "rb")
    if not stat.S_ISREG(os.fstat(handle).st_mode):
        stream.close()
        raise DriveError("Only regular files are read from a drive view.")
    return stream


def read_beneath(root, relative, limit=None):
    """Read a regular file below root without following links (see open_beneath).

    Beyond limit bytes, only the Git blob ID is computed, in bounded chunks.
    """
    with open_beneath(root, relative) as stream:
        info = os.fstat(stream.fileno())
        if limit is None or info.st_size <= limit:
            return stream.read()
        digest = hashlib.sha1(b"blob %d\0" % info.st_size)
        size = 0
        while chunk := stream.read(1 << 20):
            digest.update(chunk)
            size += len(chunk)
        if size != info.st_size:
            raise DriveError("The file changed while it was read.")
        return LargeFile(digest.hexdigest())


def read_stable(root, relative, key, limit):
    with open_beneath(root, relative) as stream:
        if stat_key(os.fstat(stream.fileno())) != key:
            raise DriveUnavailable("The drive file changed while being read.")
        data = stream.read(limit + 1)
        if len(data) != key[0] or stat_key(os.fstat(stream.fileno())) != key:
            raise DriveUnavailable("The drive file changed while being read.")
    return data


class LargeFile(str):
    """The blob ID of a file too large to hold in memory; it is never published."""


def current_oid(root, relative):
    """Blob ID of a regular file below root, or None when absent or not a regular file."""
    try:
        data = read_beneath(root, relative, limit=1 << 20)
    except (OSError, DriveError):
        return None
    return str(data) if isinstance(data, LargeFile) else blob_oid(data)


class DriveError(Exception):
    pass


class DriveUnavailable(DriveError):
    """The file server did not confirm a requested account change in time."""


def scan_failed(error):
    # os.walk otherwise silently skips unreadable directories. Missing their
    # pages cannot establish deletions or a complete recovery copy.
    raise DriveError("The drive folder scan could not complete; restore access and retry.") from error


def device_account(number):
    return f"wd{number}"


def person_group(number):
    return f"wp{number}"


def runtime_group(number):
    return f"wr{number}"


def session_account(number):
    return f"ws{number}"


@dataclass(frozen=True)
class Audience:
    prefix: str
    gid_base: int
    area: str
    stage_prefix: str


PEOPLE = Audience("wp", PERSON_GID_BASE, "views", "")
RUNTIMES = Audience("wr", RUNTIME_GID_BASE, "sessions", "wr")


@dataclass(frozen=True)
class EditBuffer:
    drive: "Drive"
    number: int
    subject: str
    kind: str = "drive-edit"
    title: str = "Edit wiki pages from the network drive"
    origin: str = "the drive"
    client: str | None = None


@dataclass(frozen=True)
class _ParkRestore:
    target: Path
    state_path: Path
    state: dict
    original_trees: tuple[str, ...]
    container: os.stat_result
    metadata: os.stat_result


def read_acl_groups(path, base=PERSON_GID_BASE):
    try:
        data = os.getxattr(path, ACL_XATTR)
    except OSError as exc:
        if exc.errno == errno.ENODATA:
            return set()
        raise
    groups = set()
    for offset in range(4, len(data), 8):
        tag, perm, ident = struct.unpack_from("<HHI", data, offset)
        if tag == 0x08 and perm & 4:
            groups.add(ident - base)
    return groups


def exchange(source, target):
    """Atomically swap two paths (directories or files), so readers never see a partial state."""
    libc = ctypes.CDLL(None, use_errno=True)
    renameat2 = getattr(libc, "renameat2", None)
    if renameat2 is None:
        raise DriveError("Atomic directory exchange is unavailable on this platform.")
    renameat2.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    at_fdcwd, rename_exchange = -100, 2
    if renameat2(at_fdcwd, os.fsencode(source), at_fdcwd, os.fsencode(target), rename_exchange) != 0:
        code = ctypes.get_errno()
        raise DriveError(f"Atomic exchange failed ({errno.errorcode.get(code, code)}).")


def install_file(temporary, destination, expected=False, *, keep):
    """Consume a staged file, retaining any unchecked file displaced by exchange."""
    displaced = checked = False
    try:
        if expected is False:
            os.replace(temporary, destination)
        elif expected is None:
            # A rename would overwrite a file created after the absent-path check.
            try:
                os.link(temporary, destination)
            except FileExistsError:
                return False
        else:
            try:
                exchange(temporary, destination)
            except DriveError:
                if not destination.exists():
                    return False
                raise
            displaced = True
            checked = current_oid(destination.parent, Path(temporary).name) == expected
            if not checked:
                # A second save can arrive at destination while the displaced
                # page is hashed. Keep what rollback moves out, even if it looks
                # like our staged content: an editor may still hold its inode.
                exchange(temporary, destination)
                return False
        return True
    finally:
        if displaced:
            keep(temporary, checked)
        if os.path.lexists(temporary):
            os.unlink(temporary)


def remove_tree(path):
    def writable(function, name, _info):
        os.chmod(os.path.dirname(name), 0o700)
        function(name)

    if path.exists() or path.is_symlink():
        shutil.rmtree(path, onexc=writable)


def display_name(title):
    """Normalize display text without allowing Shell indirect resource syntax."""
    clean = re.sub(r"[\x00-\x1f]", " ", title).strip() or "Wiki"
    return "Wiki " + clean if clean.startswith("@") else clean


def desktop_ini(title):
    # Win32 removes one outer quote pair. Wrap even quote-bearing titles so
    # Explorer receives the same literal label as the other surfaces.
    clean = display_name(title)
    return ('\ufeff[.ShellClassInfo]\r\nLocalizedResourceName="' + clean + '"\r\n').encode("utf-16-le")


def hosted_write(function):
    @wraps(function)
    def qualified(self, number, *args, **kwargs):
        self.qualify_write(number)
        return function(self, number, *args, **kwargs)
    return qualified


class Drive:
    def __init__(self, settings, git, audience=PEOPLE):
        self.settings, self.git, self.audience = settings, git, audience
        self.hosted_write_gate = None
        self.enabled = settings.drive_enabled
        self.hosted = self if audience is RUNTIMES else Drive(settings, git, RUNTIMES)
        if not self.enabled:
            return
        self.root = Path(settings.drive_dir)
        self.shared = self.root / "shared"
        self.views = self.root / audience.area
        self.inbox = self.root / "inbox"
        self.staging = self.root / "staging"
        # A writer's pages moved out of reach while their access changes.
        self.parked = self.root / "parked"
        # Source-filesystem recovery trees preserve writes through held handles.
        self.retained = self.root / "retained"
        # Derived LFS objects live with the trees, outside backed-up state.
        self.lfs_root = self.root / "lfs"
        self.control = Path(settings.drive_control_dir)
        self.meta = settings.state_dir / "drive-manifests"
        # Backed up: edits that could not be published stay recoverable here.
        self.unpublished = settings.state_dir / "drive-unpublished"

    # Filesystem layout ---------------------------------------------------

    def prepare(self):
        # Record the original roots durably before any served tree or account file.
        try:
            DriveStorage(self.settings).prepare()
        except StorageError as exc:
            raise DriveError(str(exc)) from exc
        for path, mode in ((self.root, 0o755), (self.inbox, 0o711), (self.shared, 0o700), (self.views, 0o711),
                           (self.staging, 0o700), (self.lfs_root, 0o700), (self.parked, 0o700), (self.retained, 0o700),
                           (self.meta, 0o700), (self.meta / "views", 0o700), (self.meta / "parked", 0o700),
                           (self.unpublished, 0o700), (self.control, 0o700), (self.control / "secrets", 0o700)):
            path.mkdir(parents=True, exist_ok=True)
            os.chmod(path, mode)
        self._verify_storage_receipt()
        for leftover in self.staging.iterdir():
            if re.match(r"(?:view|person)-wr[0-9]+-", leftover.name):
                continue  # Historical hosted buffers wait for explicit copied-state adoption.
            # A crash while restoring a parked writer can leave their only copy
            # in an unfinished view. Retain it before cleaning derived staging.
            match = re.fullmatch(r"view-(wr)?([0-9]+)-([a-z][a-z0-9-]*)-[a-f0-9]{32}", leftover.name)
            if match and not leftover.is_symlink() and self._has_writable_tree(leftover):
                views = self.hosted if match[1] else self
                for top in EDIT_TOPS:
                    views.retain(int(match[2]), match[3], "View creation was interrupted.", live=leftover / top)
                views._retire_tree(leftover, int(match[2]), match[3])
            else:
                remove_tree(leftover)
        for group in self.retained.iterdir():
            if re.fullmatch(r"wp[0-9]+", group.name) and group.is_dir() and not group.is_symlink():
                views = self
                for folder in group.iterdir():
                    if folder.name.startswith("."):
                        continue
                    views._finish_retirements(int(group.name[2:]), folder.name)

    def group(self, number):
        return f"{self.audience.prefix}{number}"

    def stage(self, number):
        return f"{self.audience.stage_prefix}{number}"

    @property
    def storage_receipt(self):
        return self.settings.state_dir / "drive-storage-receipt.json"

    def _verify_storage_receipt(self):
        try:
            DriveStorage(self.settings).verify()
        except StorageError as exc:
            raise DriveError(str(exc)) from exc

    def prepare_inbox(self, number):
        self._verify_storage_receipt()
        path = self.inbox / person_group(number)
        if path.is_symlink():
            raise DriveError("The inbox must not be a symlink.")
        path.mkdir(mode=0o700, exist_ok=True)
        # The service owns the folder. Only this person's primary Samba group
        # may use it; defaults preserve that boundary for new files/directories.
        value = acl_value(users=[(os.getuid(), 7)], groups=[(PERSON_GID_BASE + number, 7)])
        os.setxattr(path, ACL_XATTR, value)
        os.setxattr(path, DEFAULT_ACL_XATTR, value)
        return path.name

    def manifest(self, slug):
        self._verify_storage_receipt()
        path = self.meta / (slug + ".json")
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            return None
        try:
            build = os.getxattr(self.shared / slug, BUILD_XATTR).decode()
        except OSError:
            return None
        # A crash between exchange and manifest update must not let a later
        # build link files whose recorded identities describe another tree.
        return data if data.get("build") == build else None

    def _save_json(self, path, data, *, durable=False):
        durable = durable or self.audience is RUNTIMES
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, temporary = tempfile.mkstemp(dir=path.parent)
        with os.fdopen(fd, "w") as stream:
            json.dump(data, stream)
            if durable:
                stream.flush()
                os.fsync(stream.fileno())
        os.replace(temporary, path)
        if durable:
            descriptor = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)

    def projected(self, slug):
        data = self.manifest(slug)
        return {"revision": data["revision"]} if data and data.get("version") == PROJECTION_VERSION else None

    # Accepted content ----------------------------------------------------

    def snapshot(self, wiki, projected=None):
        """Return the accepted revision and its readable content entries.

        Entries are omitted when the revision is already ``projected``.
        """
        self._verify_storage_receipt()
        repo = self.git.sync(wiki)
        revision = self.git.revision(repo)
        if revision == projected:
            return {"revision": revision, "entries": None, "repo": str(repo)}
        entries = {}
        guide_oid = None
        raw = self.git.run(repo, "ls-tree", "-r", "-z", "--full-tree", revision)
        for entry in raw.split(b"\0"):
            if not entry:
                continue
            metadata, path = entry.split(b"\t", 1)
            mode, kind, oid = metadata.decode().split()
            path = path.decode("utf-8", "surrogateescape")
            if path == "AGENTS.md" and kind == "blob" and mode in ("100644", "100755"):
                guide_oid = oid
            if (kind != "blob" or mode not in ("100644", "100755") or path.split("/", 1)[0] not in CONTENT_DIRS
                    or path.endswith("/.gitignore")):
                continue
            try:
                content_path(path)
            except ValueError:
                log.warning("Drive skipped an unsupported path in %s", wiki["slug"])
                continue
            if SHELL_FILES.fullmatch(path.rsplit("/", 1)[-1]):
                log.warning("Drive skipped a file Windows Explorer would act on in %s", wiki["slug"])
                continue
            entries[path] = oid
        for path in self.git.check_ignore(repo, revision, entries):
            del entries[path]
        return {"revision": revision, "entries": entries, "repo": str(repo), "guide_oid": guide_oid}

    def _write_blobs(self, wiki, snapshot, target, needed):
        """Write Git blobs; LFS pointers become their verified original bytes."""
        by_oid = {}
        for path, oid in needed.items():
            by_oid.setdefault(oid, []).append(path)
        pointers = {}
        if not by_oid:
            return
        repo = snapshot["repo"]
        requests = "".join(oid + "\n" for oid in by_oid).encode()
        with tempfile.TemporaryFile(dir=self.settings.state_dir) as stream:
            self.git.run(repo, "cat-file", "--batch", input_data=requests, output_file=stream, timeout=3600)
            stream.seek(0)
            for oid, paths in by_oid.items():
                header = stream.readline().split()
                if len(header) != 3 or header[0].decode() != oid or header[1] != b"blob":
                    raise DriveError("Git returned an unexpected object for the drive projection.")
                size = int(header[2])
                head = stream.read(min(size, LFS_BATCH_LIMIT))
                match = LFS_POINTER.fullmatch(head) if size <= LFS_BATCH_LIMIT else None
                if match:
                    pointers[oid] = (match[1].decode(), int(match[2]), paths)
                else:
                    first = target / paths[0]
                    with open(first, "xb") as output:
                        output.write(head)
                        remaining = size - len(head)
                        while remaining:
                            chunk = stream.read(min(remaining, 1 << 20))
                            if not chunk:
                                raise DriveError("Git returned incomplete content for the drive projection.")
                            output.write(chunk)
                            remaining -= len(chunk)
                    for other in paths[1:]:
                        os.link(first, target / other)
                if stream.read(1) != b"\n":
                    raise DriveError("Git returned incomplete content for the drive projection.")
        if pointers:
            self._write_originals(wiki, repo, snapshot["revision"], target, pointers)

    def _write_originals(self, wiki, repo, revision, target, pointers):
        """Link verified originals from this wiki's drive object store, fetching missing ones."""
        storage = self.lfs_root / wiki["slug"]
        cache = Path(repo) / ".git" / "lfs" / "objects"
        for digest, size, paths in pointers.values():
            stored = storage / "objects" / digest[:2] / digest[2:4] / digest
            if not (stored.is_file() and stored.stat().st_size == size):
                stored.parent.mkdir(parents=True, exist_ok=True)
                cached = cache / digest[:2] / digest[2:4] / digest
                existed = cached.exists()
                pointer = f"version https://git-lfs.github.com/spec/v1\noid sha256:{digest}\nsize {size}\n"
                fd, temporary = tempfile.mkstemp(dir=stored.parent)
                try:
                    with os.fdopen(fd, "w+b") as stream:
                        self.git.lfs(repo, wiki, "smudge", "--", paths[0], input_data=pointer.encode(), smudge=True,
                                     timeout=3600, output_file=stream)
                        stream.flush()
                        stream.seek(0)
                        if (os.fstat(stream.fileno()).st_size != size
                                or hashlib.file_digest(stream, "sha256").hexdigest() != digest):
                            raise DriveError("An original's stored bytes did not match its recorded hash and size.")
                    os.replace(temporary, stored)
                finally:
                    if os.path.exists(temporary):
                        os.unlink(temporary)
                    if not existed:
                        # Smudging caches the object; the drive keeps its own copy instead.
                        cached.unlink(missing_ok=True)
            for path in paths:
                os.link(stored, target / path)

    def build(self, wiki, snapshot):
        """Build a complete shared tree beside the live one; unchanged files are hard links."""
        self._verify_storage_receipt()
        slug = wiki["slug"]
        current = self.manifest(slug)
        live = self.shared / slug
        build = uuid.uuid4().hex
        target = self.staging / f"{slug}.{build}"
        target.mkdir(mode=0o700)
        try:
            needed = {}
            known = current["files"] if current else {}
            directories = set()
            for path, oid in sorted(snapshot["entries"].items()):
                destination = target / path
                parent = destination.parent
                if parent not in directories:
                    parent.mkdir(parents=True, exist_ok=True)
                    directories.add(parent)
                if known.get(path) == oid:
                    try:
                        os.link(live / path, destination)
                        continue
                    except OSError:
                        pass
                needed[path] = oid
            self._write_blobs(wiki, snapshot, target, needed)
            if snapshot.get("guide_oid"):
                with (target / "AGENTS.md").open("wb") as guide:
                    self.git.run(snapshot["repo"], "cat-file", "blob", snapshot["guide_oid"], output_file=guide)
            for directory, subdirectories, files in os.walk(target):
                for name in files:
                    os.chmod(os.path.join(directory, name), 0o444)
                for name in subdirectories:
                    os.chmod(os.path.join(directory, name), 0o755)
            os.setxattr(target, BUILD_XATTR, build.encode())
            return {"build": build, "path": target, "revision": snapshot["revision"],
                    "files": snapshot["entries"], "title": wiki["title"]}
        except BaseException:
            remove_tree(target)
            raise

    def install(self, slug, built):
        """Publish a finished shared tree atomically; views are relinked afterwards."""
        self._verify_storage_receipt()
        live = self.shared / slug
        if live.exists():
            exchange(built["path"], live)
        else:
            os.rename(built["path"], live)
        self._save_json(self.meta / (slug + ".json"), {
            "build": built["build"], "revision": built["revision"], "title": built["title"],
            "version": PROJECTION_VERSION, "files": built["files"]})
        remove_tree(built["path"])

    def collect(self, slug):
        """Delete fetched originals that no projected tree links to any more."""
        self._verify_storage_receipt()
        store = self.lfs_root / slug / "objects"
        if not store.is_dir():
            return
        for directory, _subdirectories, files in os.walk(store):
            for name in files:
                path = os.path.join(directory, name)
                if re.fullmatch(r"[0-9a-f]{64}", name) and os.lstat(path).st_nlink == 1:
                    os.unlink(path)


    # People's and runtimes' views -------------------------------------------

    def person_root(self, number):
        return self.views / self.group(number)

    def qualify_write(self, number):
        if self.audience is RUNTIMES:
            if self.hosted_write_gate is None:
                raise DriveUnavailable("Hosted storage has not been qualified.")
            self.hosted_write_gate(number)

    def storage_area(self, number, area):
        if self.audience is RUNTIMES:
            return self.person_root(number) / ("." + area)
        root = getattr(self, area)
        return root / self.group(number) if area in {"retained", "unpublished"} else root

    def _state_path(self, number, slug):
        return self.meta / "views" / self.group(number) / (slug + ".json")

    def view_state(self, number, slug):
        self._verify_storage_receipt()
        return self._read_view_state(self._state_path(number, slug))

    def _read_view_state(self, path):
        try:
            state = json.loads(path.read_text())
        except (OSError, ValueError):
            return None
        if (not isinstance(state, dict) or state.get("mode") not in ("read", "contribute", "write")
                or not isinstance(state.get("base"), dict) or not isinstance(state.get("stat", {}), dict)):
            return None
        return state

    @hosted_write
    def save_view_state(self, number, slug, state):
        self._verify_storage_receipt()
        self._save_json(self._state_path(number, slug), state, durable=True)

    def view_people(self):
        self._verify_storage_receipt()
        if not self.views.is_dir():
            return []
        return sorted(int(path.name[2:]) for path in self.views.iterdir()
                      if re.fullmatch(self.audience.prefix + r"[0-9]+", path.name) and not path.is_symlink())

    def view_wikis(self, number):
        self._verify_storage_receipt()
        root = self.person_root(number)
        if not root.is_dir():
            return []
        return sorted(path.name for path in root.iterdir()
                      if not path.name.startswith(".") and not path.is_symlink() and path.is_dir())

    @hosted_write
    def ensure_person(self, number):
        self._verify_storage_receipt()
        return self._ensure_person(number)

    @hosted_write
    def _ensure_person(self, number):
        if self.audience is RUNTIMES:
            legacy = (self.parked / f"wr{number}", self.retained / f"wr{number}", self.unpublished / f"wr{number}")
            if (any(path.exists() for path in legacy)
                    or any(path.name.startswith((f"view-wr{number}-", f"person-wr{number}-"))
                           for path in self.staging.iterdir())
                    or any(path.name.startswith(f"wr{number}-") for path in self.parked.iterdir())):
                raise DriveError("Historical hosted buffers need verified copied-state adoption before reuse.")
        if not self.views.exists():
            self.views.mkdir(exist_ok=True)
            os.chmod(self.views, 0o711)
        root = self.person_root(number)
        if root.is_symlink():
            raise DriveError("A drive view must not be a symlink.")
        if self.audience is not RUNTIMES:
            root.mkdir(mode=0o700, exist_ok=True)
        os.chmod(root, 0o700)
        # Only this group's accounts may enter; they cannot add top-level entries.
        os.setxattr(root, ACL_XATTR, acl_value(groups=[(self.audience.gid_base + number, 5)]))
        if self.audience is RUNTIMES:
            for area in ("staging", "parked", "retained", "unpublished"):
                private = self.storage_area(number, area)
                if private.is_symlink():
                    raise DriveError("Hosted private storage must not be a symlink.")
                private.mkdir(mode=0o700, exist_ok=True)
                os.chmod(private, 0o700)
        return root

    @hosted_write
    def recover_hosted(self, number):
        """Recover private stages only after the caller qualifies this runtime's storage."""
        if self.audience is not RUNTIMES:
            raise DriveError("Hosted recovery requires a runtime view.")
        root = self.storage_area(number, "staging")
        if not root.exists():
            return
        for staged in root.iterdir():
            match = re.fullmatch(rf"view-wr{number}-([a-z][a-z0-9-]*)-[a-f0-9]{{32}}", staged.name)
            if staged.is_symlink() or not staged.is_dir():
                raise DriveError("Hosted staging needs copied-state recovery.")
            if match:
                slug = match[1]
                if self._has_writable_tree(staged):
                    for top in EDIT_TOPS:
                        self.retain(number, slug, "Hosted view creation was interrupted.", live=staged / top)
                    self._retire_tree(staged, number, slug)
                else:
                    remove_tree(staged)
            elif re.fullmatch(rf"part-wr{number}-[a-z][a-z0-9-]*-[a-f0-9]{{32}}", staged.name):
                remove_tree(staged)
            else:
                raise DriveError("Hosted staging identity is unknown; retain it for copied-state recovery.")

    @hosted_write
    def archive_epoch(self, number, slug, previous_epoch, target_epoch, scope):
        """Preserve original trees after writer closure; replay renames without overwriting."""
        if self.audience is not RUNTIMES:
            raise DriveError("Epoch archives are only for hosted projections.")
        self._ensure_person(number)
        archive = self.storage_area(number, "retained") / slug / f"epoch-{previous_epoch}-to-{target_epoch}"
        metadata = archive / "EPOCH.json"
        sources = [(self.person_root(number) / slug, "projection"),
                   (self.storage_area(number, "parked") / slug, "parked"),
                   (self.storage_area(number, "unpublished") / slug, "unpublished"),
                   (self._state_path(number, slug), "view-state.json"),
                   (self._park_state_path(number, slug), "parked-state.json")]
        stage_pattern = re.compile(
            rf"(?:view-wr{number}-{re.escape(slug)}|"
            rf"part-wr{number}-{re.escape(slug)}-(?:wiki|output|raw|reference))-[a-f0-9]{{32}}"
        )
        sources.extend((path, "stage-" + path.name) for path in self.storage_area(number, "staging").iterdir()
                       if stage_pattern.fullmatch(path.name))
        if not archive.exists() and not any(path.exists() or path.is_symlink() for path, _ in sources):
            return
        archive.mkdir(mode=0o700, parents=True, exist_ok=True)
        document = {"runtime": number, "previous_epoch": previous_epoch, "target_epoch": target_epoch,
                    "scope": scope, "sources": [[str(path.relative_to(self.root)) if path.is_relative_to(self.root)
                                                  else str(path.relative_to(self.settings.state_dir)), name]
                                                 for path, name in sources]}
        if metadata.exists():
            saved = json.loads(metadata.read_text())
            if any(saved[key] != document[key] for key in ("runtime", "previous_epoch", "target_epoch", "scope")):
                raise DriveError("An epoch archive has conflicting provenance.")
        else:
            self._save_json(metadata, document)
        for source, name in sources:
            self.qualify_write(number)
            destination = archive / name
            if source.exists() or source.is_symlink():
                if destination.exists() or destination.is_symlink():
                    if (source in (self._state_path(number, slug), self._park_state_path(number, slug))
                            and not source.is_symlink() and not destination.is_symlink()
                            and source.read_bytes() == destination.read_bytes()):
                        source.unlink()
                        fd = os.open(source.parent, os.O_RDONLY | os.O_DIRECTORY)
                        try:
                            os.fsync(fd)
                        finally:
                            os.close(fd)
                        continue
                    raise DriveError("Epoch archive has both old and replacement trees; manual recovery is required.")
                # State manifests can live on a different filesystem. Copy those
                # small metadata files durably; projection bytes are same-project renames.
                if source in (self._state_path(number, slug), self._park_state_path(number, slug)):
                    self._save_json(destination, json.loads(source.read_text()))
                    source.unlink()
                else:
                    os.rename(source, destination)
                for parent in {source.parent, destination.parent}:
                    fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
                    try:
                        os.fsync(fd)
                    finally:
                        os.close(fd)
        self._save_json(archive / "PRESERVED.json", {"complete": True})

    def _writable_acl(self, number, directory):
        perm = 7 if directory else 6
        value = acl_value(users=[(os.getuid(), perm)], groups=[(self.audience.gid_base + number, perm)],
                          owner=7 if directory else 6)
        return value

    def _link_subtree(self, slug, top, target):
        """Materialize immutable files; hosted projects cannot share source inodes."""
        source = self.shared / slug / top
        number = int(target.relative_to(self.views).parts[0][2:]) if self.audience is RUNTIMES else None
        self.qualify_write(number)
        # Explicit modes: mkdir's mode is reduced by the process umask.
        target.mkdir()
        os.chmod(target, 0o755)
        if not source.is_dir():
            return
        for directory, subdirectories, files in os.walk(source):
            relative = Path(directory).relative_to(source)
            for name in subdirectories:
                self.qualify_write(number)
                (target / relative / name).mkdir()
                os.chmod(target / relative / name, 0o755)
            for name in files:
                destination = target / relative / name
                if self.audience is RUNTIMES:
                    self.qualify_write(number)
                    shutil.copyfile(Path(directory) / name, destination)
                    os.chmod(destination, 0o444)
                else:
                    os.link(Path(directory) / name, destination)

    @hosted_write
    def _sync_raw(self, number, slug, view, shared, refresh, copies):
        raw = view / "raw"
        group = self.audience.gid_base + number
        permissions = acl_value(groups=[(group, 7)])
        drop_permissions = acl_value(users=[(os.getuid(), 7)])
        directories = {"raw": raw}
        originals = {path: oid for path, oid in shared["files"].items() if path.startswith("raw/")}
        def qualify(folder):
            info = folder.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
                raise DriveError("An accepted original needs an application-owned directory.")
            if stat.S_IMODE(info.st_mode) != 0o3770:
                os.chmod(folder, 0o3700)
                os.setxattr(folder, DEFAULT_ACL_XATTR, drop_permissions)
                os.setxattr(folder, ACL_XATTR, permissions)
                os.chmod(folder, 0o3770)

        qualify(raw)
        if not refresh:
            return False
        deferred = False
        previous_copies = dict(copies)
        copies.clear()
        for path, oid in sorted(originals.items()):
            parent = "raw"
            blocked = False
            for part in Path(path).parts[1:-1]:
                name = parent + "/" + part
                if name not in directories:
                    folder = view / name
                    try:
                        info = folder.lstat()
                    except FileNotFoundError:
                        info = None
                    if info and (info.st_uid != os.getuid() or not stat.S_ISDIR(info.st_mode)):
                        blocked = deferred = True
                        break
                    if info is None:
                        folder.mkdir(mode=0o700)
                    qualify(folder)
                    directories[name] = folder
                parent = name
            if blocked:
                continue
            destination = view / path
            source = self.shared / slug / path
            try:
                info = destination.lstat()
            except FileNotFoundError:
                info = None
            if info and (info.st_uid != os.getuid() or not stat.S_ISREG(info.st_mode)):
                deferred = True
                continue
            if self.audience is PEOPLE and info and os.path.samestat(info, source.stat()):
                continue
            if self.audience is RUNTIMES and info and previous_copies.get(path) == [oid, stat_key(info)]:
                copies[path] = previous_copies[path]
                continue
            if info:
                destination.unlink()
            if self.audience is PEOPLE:
                os.link(source, destination)
            else:
                stage_dir = self.storage_area(number, "staging") / f"part-wr{number}-{slug}-raw-{uuid.uuid4().hex}"
                stage_dir.mkdir(mode=0o700)
                staged_file = stage_dir / "original"
                try:
                    with source.open("rb") as incoming, staged_file.open("wb") as staged:
                        shutil.copyfileobj(incoming, staged)
                        staged.flush()
                    os.chmod(staged_file, 0o444)
                    os.link(staged_file, destination)
                finally:
                    remove_tree(stage_dir)
                # Removing the staged hard link updates destination ctime before recording stat_key.
                copies[path] = [oid, stat_key(destination.lstat())]
        obsolete = []
        for directory, children, names in os.walk(raw, topdown=True):
            folder = Path(directory)
            children[:] = [name for name in children if self._accepted_raw_dir(folder / name)]
            if folder.relative_to(view).as_posix() not in directories:
                obsolete.append(folder)
            for name in names:
                file = folder / name
                info = file.lstat()
                if (stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
                        and stat.S_IMODE(info.st_mode) == 0o444 and file.relative_to(view).as_posix() not in originals):
                    file.unlink()
        for folder in reversed(obsolete):
            try:
                folder.rmdir()
            except OSError as exc:
                if exc.errno not in (errno.ENOTEMPTY, errno.EEXIST):
                    raise
        return deferred

    @staticmethod
    def _accepted_raw_dir(path):
        return Drive._accepted_raw_info(path.lstat())

    @staticmethod
    def _accepted_raw_info(info):
        return (stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid()
                and stat.S_IMODE(info.st_mode) == 0o3770)

    @hosted_write
    def _copy_writable(self, number, slug, target, files=None, *, top="wiki"):
        """A private writable content tree for one writer."""
        source = self.shared / slug / top
        target.mkdir(mode=0o770)
        self._set_writable(number, target, True)
        base = {}
        if source.is_dir():
            for directory, subdirectories, names in os.walk(source):
                relative = Path(directory).relative_to(source)
                for name in subdirectories:
                    (target / relative / name).mkdir(mode=0o770)
                    self._set_writable(number, target / relative / name, True)
                for name in names:
                    path = top + "/" + (relative / name).as_posix()
                    self._place(number, Path(directory) / name, target / relative / name, path)
                    if files is not None:
                        base[path] = files.get(path)
        return base

    @hosted_write
    def _set_writable(self, number, path, directory):
        os.chmod(path, 0o770 if directory else 0o660)
        os.setxattr(path, ACL_XATTR, self._writable_acl(number, directory))
        if directory:
            os.setxattr(path, DEFAULT_ACL_XATTR, self._writable_acl(number, True))

    @staticmethod
    def _write_generated(path, data):
        try:
            info = path.lstat()
            if (stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and info.st_nlink == 1
                    and stat.S_IMODE(info.st_mode) == 0o444 and path.read_bytes() == data):
                return
        except FileNotFoundError:
            pass
        descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=".generated-")
        try:
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(data)
                os.fchmod(stream.fileno(), 0o444)
            os.replace(temporary, path)
        finally:
            Path(temporary).unlink(missing_ok=True)

    @staticmethod
    def _folder_guide(mode):
        rules = ["- `reference/` is read-only."]
        if mode == "write":
            rules += ["- Edit Markdown under `wiki/` and files under `output/`. "
                      "Saved edits publish after the quiet period.",
                      "- If an edit conflicts, your version stays in a conflict copy and is not published."]
        else:
            rules += ["- `wiki/` and `output/` are read-only."]
        if mode == "read":
            rules += ["- `raw/` is read-only."]
        else:
            rules += ["- Copy new source files or a folder into `raw/`, then close them. "
                      "Accepted originals are read-only.",
                      "- A top-level drop or folder is filed automatically. "
                      "A file or bundle dropped into an accepted folder stays in that folder."]
        return "\n".join(rules)

    @hosted_write
    def root_guides(self, number, wikis, status_html=None):
        root = self.person_root(number)
        if not root.is_dir() or root.is_symlink():
            return
        lines = ["# Working on the Wiki drive", "", "This drive gives you access to your Wiki Hub wikis.", "",
                 "## Your wikis", ""]
        lines += [f"- `{slug}/` — {label} ({role})" + (f" · {mode} view" if mode != role else "")
                  for slug, label, role, mode in wikis]
        lines += ["", "## Folder rules", ""]
        for mode in dict.fromkeys(mode for _, _, _, mode in wikis):
            lines += [f"### {mode}", "", self._folder_guide(mode), ""]
        lines += ["Open `Wiki status.html` for source drop status. "
                  "Use `wiki status JOB_ID --wait` to wait for a job.",
                  "Never run Git on this drive; use a separate local clone if you need Git.", ""]
        self._write_generated(root / "AGENTS.md", "\n".join(lines).encode())
        if status_html is not None:
            self._write_generated(root / "Wiki status.html", status_html)

    def _wiki_guide(self, slug, view, role, mode):
        accepted = self.shared / slug / "AGENTS.md"
        header = (f"# Working on this drive\n\nDrive role: **{role}**. View mode: **{mode}**.\n\n"
                  f"{self._folder_guide(mode)}\n\n"
                  "Open `../Wiki status.html` for drops, or use `wiki status JOB_ID --wait` for jobs. "
                  "Never run Git on this drive.\n\n---\n\n")
        guide = accepted.read_bytes() if accepted.is_file() else b""
        self._write_generated(view / "AGENTS.md", header.encode() + guide)

    @hosted_write
    def _place(self, number, source, destination, path, expected=False):
        """Copy an accepted file into a writer's view; only pages become writable."""
        fd, temporary = tempfile.mkstemp(dir=destination.parent, prefix=".drive-")
        handed_off = False
        try:
            with os.fdopen(fd, "wb") as output, open(source, "rb") as stream:
                shutil.copyfileobj(stream, output)
            if editable(path):
                self._set_writable(number, temporary, False)
            else:
                os.chmod(temporary, 0o444)
            handed_off = True
            return install_file(temporary, destination, expected,
                                keep=lambda staged, checked: self._keep_staged(number, destination, staged, checked))
        finally:
            if not handed_off and os.path.lexists(temporary):
                os.unlink(temporary)

    @hosted_write
    def _make_parents(self, number, slug, path):
        """Create missing folders inside a writer's wiki/ with the writable ACL."""
        live = self.person_root(number) / slug
        folder = live
        for part in Path(path).parts[:-1]:
            folder = folder / part
            if folder.is_symlink() or (folder.exists() and not folder.is_dir()):
                self._set_aside(folder)  # The person's own file where accepted content needs a folder.
            if not folder.exists():
                folder.mkdir(mode=0o770)
                self._set_writable(number, folder, True)

    def _set_aside(self, path):
        """Keep a person's conflicting entry under a visible, never-published name."""
        stamp = time.strftime("%Y-%m-%d %H%M%S", time.gmtime())
        for counter in range(100):
            suffix = f" (your file, conflict {stamp}{'' if not counter else f' {counter}'})"
            target = path.with_name(path.name + suffix)
            if not target.exists() and not target.is_symlink():
                os.rename(path, target)
                return target
        raise DriveError("Too many conflicting copies of one drive entry.")

    @hosted_write
    def _retirement_path(self, number, slug, state=None):
        folder = self.storage_area(number, "retained") / slug / uuid.uuid4().hex
        folder.mkdir(parents=True, mode=0o700)
        self._save_json(folder / "STATE.json", state)
        return folder / "incoming"

    def _drain_retired(self, source, entries, parent):
        """Move one directory into a flat inode store; return new pending entries."""
        descriptor = os.open(source, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        pending = []
        try:
            with os.scandir(descriptor) as children:
                names = [entry.name for entry in children]
            for name in names:
                folder = entries / uuid.uuid4().hex
                folder.mkdir(mode=0o700)
                # JSON's ASCII escapes round-trip surrogateescaped byte names.
                # Parent IDs reconstruct names without expanding on-disk paths.
                self._save_json(folder / "NAME.json", {"parent": parent, "name": name})
                os.rename(name, folder / "incoming", src_dir_fd=descriptor)
                pending.append(folder)
        finally:
            os.close(descriptor)
        source.rmdir()
        return pending

    @hosted_write
    def _finish_retirements(self, number, slug):
        root = self.storage_area(number, "retained") / slug
        if not root.exists():
            return
        for folder in root.iterdir():
            if folder.name.startswith("epoch-"):
                continue
            entries = folder / "entries"
            entries.mkdir(mode=0o700, exist_ok=True)
            # A parent can already be empty/removed while children are pending.
            # Scan flat entries independently of the original incoming root.
            pending = [folder, *entries.iterdir()]
            try:
                while pending:
                    entry = pending.pop()
                    source = entry / "incoming"
                    try:
                        info = source.lstat()
                    except FileNotFoundError:
                        continue
                    if stat.S_ISDIR(info.st_mode):
                        parent = None if entry == folder else entry.name
                        pending.extend(self._drain_retired(source, entries, parent))
                    else:
                        # The private parent prevents directory-handle swaps.
                        os.rename(source, entry / "FILE")
            except OSError as exc:
                # Concurrent creation can make rmdir fail. All moved nodes are
                # flat and replayable; never delete the remaining incoming data.
                raise DriveError("Drive recovery is incomplete; close editors and retry.") from exc

    def _retire_tree(self, path, number, slug, state=None):
        self._finish_retirements(number, slug)
        os.rename(path, self._retirement_path(number, slug, state))
        self._finish_retirements(number, slug)

    def _swap_in(self, staged, live, retirement=None):
        if live.exists():
            if retirement is not None:
                # Put staging in private recovery BEFORE exchange, so the old
                # writer's tree moves directly out of the served namespace.
                retained = self._retirement_path(*retirement)
                os.rename(staged, retained)
                exchange(retained, live)
                self._finish_retirements(retirement[0], retirement[1])
            else:
                exchange(staged, live)
                remove_tree(staged)
        else:
            os.rename(staged, live)

    @hosted_write
    def materialize(self, number, wiki, mode, *, label=None, role=None):
        """Refresh accepted content and this viewer's independent Explorer metadata."""
        self._verify_storage_receipt()
        if self.audience is RUNTIMES:
            self._ensure_person(number)
            self.recover_hosted(number)
        slug = wiki["slug"]
        role = role or mode
        self._finish_retirements(number, slug)
        shared = self.manifest(slug)
        if shared is None:
            return False
        metadata = desktop_ini(wiki.get("title", shared.get("title", slug)) if label is None else label)
        root = self._ensure_person(number)
        live = root / slug
        files = shared["files"]
        state = self.view_state(number, slug) if self._is_real_dir(live) else None
        finish_parked = False
        if state is None and live.exists():
            if mode == "write" and self._is_real_dir(live):
                state = self._recover_published_unpark(number, slug, live)
                finish_parked = state is not None
            if state is None:
                self.withdraw(number, slug, park=False)
        if mode != "write":
            self.settle(number, slug)
        if not live.exists():
            # Withdrawal can stop between retiring the old view and unlinking
            # its state. Never let that base describe a newly published tree.
            self._state_path(number, slug).unlink(missing_ok=True)
            staged = self.storage_area(number, "staging") / f"view-{self.stage(number)}-{slug}-{uuid.uuid4().hex}"
            staged.mkdir()
            os.chmod(staged, 0o755)
            base, restore, copies = {}, None, {}
            try:
                ini = staged / "desktop.ini"
                ini.write_bytes(metadata)
                os.chmod(ini, 0o444)
                self._link_subtree(slug, "reference", staged / "reference")
                if self.audience is RUNTIMES and mode != "read":
                    (staged / "raw").mkdir()
                else:
                    self._link_subtree(slug, "raw", staged / "raw")
                if mode != "read":
                    self._sync_raw(number, slug, staged, shared, True, copies)
                if mode == "write":
                    restore = self._prepare_unpark(number, slug, staged, files)
                    if restore is None:
                        for top in EDIT_TOPS:
                            base.update(self._copy_writable(number, slug, staged / top, files, top=top))
                    else:
                        for top in restore.original_trees:
                            os.rename(restore.target / top, staged / top)
                else:
                    for top in EDIT_TOPS:
                        self._link_subtree(slug, top, staged / top)
                self._wiki_guide(slug, staged, role, mode)
                os.rename(staged, live)
            except BaseException:
                if restore is None or self._rollback_unpark(number, restore, staged):
                    remove_tree(staged)
                raise
            state = dict(restore.state) if restore is not None else {"base": base, "stat": {}}
            state.pop("parked", None)
            state.pop("restoring", None)
            state.update(mode=mode, revision=shared["revision"], build=shared["build"], writable_trees=True,
                         raw_copies=copies)
            if restore is not None:
                # Access came back (a role or setting change in progress): the
                # person's pages return unchanged and follow accepted content.
                self._sync_writable(number, slug, state, files, revision=shared["revision"])
            self.save_view_state(number, slug, state)
            if restore is not None:
                self._finish_unpark(number, slug)
            return True
        # Any rebuild of the shared tree, even at the same revision, relinks views.
        stale = state.get("build") != shared["build"]
        try:
            ini = live / "desktop.ini"
            info = ini.lstat()
            relabel = (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                       or stat.S_IMODE(info.st_mode) != 0o444 or ini.read_bytes() != metadata)
        except OSError:
            relabel = True
        prefix = "part" if self.audience is RUNTIMES else "view"

        def replace_top(top, writable=False, retire=False):
            name = f"{prefix}-{self.stage(number)}-{slug}-{top}-{uuid.uuid4().hex}"
            staged = self.storage_area(number, "staging") / name
            base = self._copy_writable(number, slug, staged, files, top=top) if writable else {}
            if not writable:
                self._link_subtree(slug, top, staged)
            self._swap_in(staged, live / top, retirement=(number, slug, state) if retire else None)
            return base

        if stale:
            replace_top("reference")
        if mode == "read":
            if stale or state["mode"] != "read":
                replace_top("raw", retire=state["mode"] != "read")
                state.pop("raw_copies", None)
        else:
            state["raw_pending"] = self._sync_raw(
                number, slug, live, shared,
                stale or finish_parked or state["mode"] == "read" or state.get("raw_pending"),
                state.setdefault("raw_copies", {}))
        if stale or relabel:
            temporary = live / f".desktop-{uuid.uuid4().hex}"
            try:
                temporary.write_bytes(metadata)
                os.chmod(temporary, 0o444)
                os.replace(temporary, live / "desktop.ini")
            finally:
                temporary.unlink(missing_ok=True)
        if mode != "write" and (stale or state["mode"] == "write"):
            if state["mode"] == "write":
                self.retain(number, slug, "Write access ended before these edits were published.")
            for top in EDIT_TOPS:
                replace_top(top, retire=state["mode"] == "write")
            state["base"], state["stat"] = {}, {}
        elif mode == "write" and state["mode"] != "write":
            self._begin_writable_sync(number, slug)
            base = {path: oid for top in EDIT_TOPS for path, oid in replace_top(top, writable=True).items()}
            state["base"], state["stat"] = base, {}
        elif mode == "write":
            if not state.get("writable_trees"):
                self._begin_writable_sync(number, slug)
                self._forget_top(state, "output")
                state["base"].update(replace_top("output", writable=True))
                state["writable_trees"] = True
            self._sync_writable(number, slug, state, files, revision=shared["revision"])
        state["writable_trees"] = True
        self._wiki_guide(slug, live, role, mode)
        state["mode"], state["revision"], state["build"] = mode, shared["revision"], shared["build"]
        self.save_view_state(number, slug, state)
        if mode == "write" and (finish_parked or self._park_state_path(number, slug).exists()
                                or self._park_path(number, slug).exists()):
            self._finish_unpark(number, slug)
        return True

    @staticmethod
    def _forget_top(state, top):
        for key in ("base", "stat", "pending", "rejected", "attention"):
            if key in state:
                state[key] = {p: v for p, v in state[key].items() if not p.startswith(top + "/")}

    @hosted_write
    def _begin_writable_sync(self, number, slug):
        # A partial refresh has no trustworthy publication base. Replace the
        # old state before the first mutation. Until save_view_state commits,
        # publishers see no writer and retries retain both trees privately.
        self._save_json(self._state_path(number, slug), {"syncing": True}, durable=True)

    @hosted_write
    def _sync_writable(self, number, slug, state, files, *, revision=None):
        """Follow accepted changes for pages this person has not changed; keep their edits."""
        live = self.person_root(number) / slug
        scan = self.scan(number, slug, state, revision=revision)
        current, ignored = scan["files"], set(scan["ignored"])
        accepted = {path: oid for path, oid in files.items() if path.startswith(("wiki/", "output/"))}
        excluded = ignored_paths(self.git, self.git.repo(slug), revision,
                                 state["base"].keys() - accepted.keys())
        syncing = False
        moved = []  # Folders set aside for an accepted file; the person's copy keeps their pages.
        for path in sorted(set(accepted) | set(state["base"])):
            if path.startswith(tuple(moved)):
                state["base"].pop(path, None)
                state["stat"].pop(path, None)
                continue
            if path in scan["invalid"] or path.startswith(tuple(scan["unavailable"])):
                continue
            new, base, mine = accepted.get(path), state["base"].get(path), current.get(path)
            if path in excluded or path in ignored:
                mine = current_oid(live, path)
            page = editable(path)
            if mine != base and page:
                if path in excluded:
                    state["base"].pop(path, None)
                continue  # The person's own page edit (or deletion); the publisher merges it.
            destination = live / path
            if mine != new:
                if not syncing:
                    self._begin_writable_sync(number, slug)
                    syncing = True
                # Re-check just before replacing: a save may have landed since the scan.
                if current_oid(live, path) != mine:
                    continue
                if mine is not None and base is None and not page:
                    self._set_aside(destination)  # Their own file at a path accepted content now uses.
                elif destination.is_dir() and not destination.is_symlink():
                    self._set_aside(destination)
                    moved.append(path + "/")
                if new is None:
                    if destination.is_file() and not destination.is_symlink():
                        destination.unlink()
                else:
                    self._make_parents(number, slug, path)
                    if not self._place(number, self.shared / slug / path, destination, path,
                                       expected=mine if page else False):
                        continue
                state["stat"].pop(path, None)
            if new is None:
                state["base"].pop(path, None)
            else:
                state["base"][path] = new

    def scan(self, number, slug, state, live=None, *, revision=None):
        """Current pages in a writer's view, hashing only files whose metadata changed.

        Hidden folders, editor temporaries and links are skipped. A page that could
        not be published as it is (an invalid path, not UTF-8, too large) is reported
        instead of blocking the person's other edits, and is not taken as a deletion.
        """
        self._verify_storage_receipt()
        revision = (revision or state.get("revision")) if live is None else None
        root = live.parent if live is not None else self.person_root(number) / slug
        trees = [live] if live is not None else [root / top for top in EDIT_TOPS
                                                 if top == "wiki" or state.get("writable_trees")]
        cache = state.setdefault("stat", {})
        output_kinds = state.get("output_kinds", {})
        rejected = state.get("rejected", {})
        seen, files, ignored, unpublishable, invalid, present = {}, {}, [], [], {}, set()
        unavailable, binaries = [], set()

        def unreadable(error):
            folder = Path(error.filename) if error.filename else root
            relative = folder.relative_to(root).as_posix()
            unavailable.append(relative + "/")
            invalid[relative] = "This folder could not be read; its pages were kept."

        candidates = {}
        for tree in trees:
            if not tree.is_dir() or tree.is_symlink():
                unavailable.append(tree.name + "/")
                continue
            for directory, subdirectories, names in os.walk(tree, onerror=unreadable):
                kept = []
                for name in subdirectories:
                    full = Path(directory) / name
                    if full.is_symlink() or name.startswith(".") or SET_ASIDE.fullmatch(name):
                        unavailable.append(full.relative_to(root).as_posix() + "/")
                    else:
                        kept.append(name)
                subdirectories[:] = kept
                for name in names:
                    full = Path(directory) / name
                    path = full.relative_to(root).as_posix()
                    present.add(path)
                    try:
                        info = full.lstat()
                    except FileNotFoundError:
                        continue
                    if not stat.S_ISREG(info.st_mode):
                        continue
                    candidates[path] = info
        base_paths = {path for path in state["base"] if path.split("/", 1)[0] in {tree.name for tree in trees}}
        omitted = ignored_paths(self.git, self.git.repo(slug), revision, candidates.keys() | base_paths)
        omitted.update(path for path in candidates
                       if any(ignored_name(part, directory=True) for part in path.split("/")[:-1])
                       and path not in base_paths)
        ignored.extend(sorted(omitted & candidates.keys()))
        for path, info in candidates.items():
            if path in omitted:
                continue
            key = stat_key(info)
            cached = cache.get(path)
            if cached and len(cached) == 7 and [*cached[:3], cached[5]] == key:
                oid, problem, binary = cached[3], cached[4], cached[6]
            else:
                try:
                    data = read_beneath(root, path, limit=self.settings.upload_limit)
                except PermissionError:
                    invalid[path] = PERMISSION_DENIED
                    seen[path] = [*key[:3], None, PERMISSION_DENIED, key[3], False]
                    continue
                except (OSError, DriveError):
                    continue
                if isinstance(data, LargeFile):
                    oid, problem, binary = str(data), "This file is larger than the server accepts.", False
                else:
                    oid, problem = blob_oid(data), self._page_problem(path, data) if editable(path) else None
                    binary = path.startswith("output/") and not text_content(data)
            seen[path] = [*key[:3], oid, problem, key[3], binary]
            if oid is None:
                invalid[path] = problem
                continue
            files[path] = oid
            if binary:
                binaries.add(path)
            if not editable(path):
                if state["base"].get(path) != oid:
                    unpublishable.append(path)
            elif problem and state["base"].get(path) != oid:
                invalid[path] = problem
            elif rejected.get(path) == oid:
                invalid[path] = "Publication was refused; change the file to retry."
        state["stat"] = seen
        edits = {path: oid for path, oid in files.items()
                 if editable(path) and state["base"].get(path) != oid
                 and path not in invalid}
        # Only a page that is really gone is a deletion; a link or unreadable
        # entry in its place (or in place of a folder above it) is not.
        edits.update({path: None for path in base_paths
                      if path not in present and path not in omitted and editable(path)
                      and not path.startswith(tuple(unavailable))})
        # An output deletion or a text replacement can still change an accepted binary.
        base_kinds = {}
        for path in edits:
            base = state["base"].get(path)
            if not path.startswith("output/") or not base or path in binaries:
                continue
            old = cache.get(path)
            if base in output_kinds:
                binary = output_kinds[base]
            elif old and len(old) == 7 and old[3] == base:
                binary = old[6]
            else:
                repo = self.git.repo(slug)
                try:
                    size = int(self.git.run(repo, "cat-file", "-s", base))
                    binary = size > self.settings.upload_limit or not text_content(
                        self.git.run(repo, "cat-file", "blob", base))
                except GitError:
                    binary = True
            base_kinds[base] = binary
            if binary:
                binaries.add(path)
        state["output_kinds"] = base_kinds
        state["binary_edits"] = sorted(edits.keys() & binaries)
        # Track content, including deletions, independently of the stat cache.
        # Rehashing after publication or changing another page must not delay it.
        pending, stamp = state.get("pending", {}), time.time()
        state["pending"] = {}
        report = self.open_files(number)
        open_files = report.get(slug, {}) if isinstance(report, dict) else report
        for path, oid in edits.items():
            signature = seen.get(path) if path in binaries else oid
            previous = pending.get(path, [])
            held = path in binaries and (not isinstance(open_files, dict)
                                         or path in open_files or (signature and signature[2] in open_files.values()))
            state["pending"][path] = (previous if previous and previous[0] == signature and not held
                                      else [signature, stamp])
        state["attention"] = invalid | ({path: open_file_wait(open_files) for path in edits.keys() & binaries}
                                        if not isinstance(open_files, dict) else {})
        return {"files": files, "edits": edits, "ignored": ignored, "unpublishable": sorted(unpublishable),
                "invalid": invalid, "unavailable": unavailable, "binary": binaries, "open_files": open_files}

    def ready_edits(self, scan, state, force=False):
        now, quiet = time.time(), self.settings.drive_edit_quiet_seconds
        return {path: oid for path, oid in scan["edits"].items()
                if (path not in scan["binary"] and (force or state["pending"][path][1] <= now - quiet))
                or (path in scan["binary"] and isinstance(scan["open_files"], dict)
                    and path not in scan["open_files"]
                    and (oid is None or state["stat"][path][2] not in scan["open_files"].values())
                    and state["pending"][path][1] <= now - quiet)}

    def verify_binary_outputs(self, number, slug, state, paths):
        if not paths:
            return
        report = self.open_files(number)
        if not isinstance(report, dict):
            raise DriveUnavailable(open_file_wait(report))
        held = report.get(slug, {})
        deadline = time.time() - self.settings.drive_edit_quiet_seconds
        root = self.person_root(number) / slug
        for path in paths:
            cached = state["stat"].get(path)
            if (path in held or (cached and cached[2] in held.values())
                    or state["pending"][path][1] > deadline):
                raise DriveUnavailable("An output file is not ready to publish.")
            try:
                with open_beneath(root, path) as stream:
                    current = stat_key(os.fstat(stream.fileno()))
            except FileNotFoundError:
                if cached is None:
                    continue
                raise DriveUnavailable("An output file changed before publication.") from None
            except (OSError, DriveError) as exc:
                raise DriveUnavailable("An output file changed before publication.") from exc
            if cached is None or current != [*cached[:3], cached[5]]:
                raise DriveUnavailable("An output file changed before publication.")

    def _page_problem(self, path, data):
        try:
            path.encode("utf-8")
            content_path(path)
        except (ValueError, UnicodeError):
            return "This page name or folder cannot be published."
        if len(data) > self.settings.upload_limit:
            return "This page is larger than the server accepts."
        if path.startswith("wiki/") and not text_content(data):
            return "Save this page as UTF-8 to publish it."
        return None

    def read_page(self, number, slug, path):
        self._verify_storage_receipt()
        return read_beneath(self.person_root(number) / slug, path)

    def page_oid(self, number, slug, path):
        self._verify_storage_receipt()
        return current_oid(self.person_root(number) / slug, path)

    @hosted_write
    def write_page(self, number, slug, path, data, expected=False):
        """Replace one page in a writer's view (merged result or accepted version).

        With expected (a blob ID, or None for absent), install only against that
        version. Concurrent saves stay visible or in never-published conflict copies.
        """
        self._verify_storage_receipt()
        if expected is not False and self.page_oid(number, slug, path) != expected:
            return False
        destination = self.person_root(number) / slug / path
        if data is None:
            if destination.is_file() and not destination.is_symlink():
                destination.unlink()
            return True
        self._make_parents(number, slug, path)
        fd, temporary = tempfile.mkstemp(dir=destination.parent, prefix=".drive-")
        handed_off = False
        try:
            with os.fdopen(fd, "wb") as output:
                output.write(data)
            self._set_writable(number, temporary, False)
            handed_off = True
            return install_file(temporary, destination, expected,
                                keep=lambda staged, checked: self._keep_staged(number, destination, staged, checked))
        finally:
            if not handed_off and os.path.lexists(temporary):
                os.unlink(temporary)

    @hosted_write
    def _keep_staged(self, number, destination, temporary, checked=False):
        """Retain the inode: even a checked version can have an open editor handle."""
        stamp = time.strftime("%Y-%m-%d %H%M%S", time.gmtime())
        relative = destination.relative_to(self.person_root(number))
        slug = relative.parts[0]
        if checked:
            # Keep normal refreshes out of the person's conflict list. A hardlink
            # in private backed-up state follows later writes to the same inode.
            folder = self.storage_area(number, "unpublished") / slug / ("held-" + uuid.uuid4().hex)
            folder.mkdir(parents=True, mode=0o700)
            try:
                os.link(temporary, folder / "HELD", follow_symlinks=False)
            except OSError as exc:
                folder.rmdir()
                if exc.errno != errno.EXDEV:
                    raise
                # Separate filesystems cannot retain an inode in private state;
                # keep a reachable link in the view and stream a backup below.
            else:
                (folder / "PAGE.txt").write_text(relative.as_posix() + "\n")
                return
        wiki_path = Path(*relative.parts[1:]).as_posix()
        stem, extension = os.path.splitext(destination.name)
        label = "your file" if wiki_path.startswith("output/") else "your edit"
        while len(f"{stem} ({label}, conflict {stamp} 99){extension}".encode()) > 255 and stem:
            stem = stem[:-1]
        for counter in range(100):
            name = f"{stem} ({label}, conflict {stamp}{'' if not counter else f' {counter}'}){extension}"
            target = destination.with_name(name)
            try:
                os.link(temporary, target, follow_symlinks=False)
            except FileExistsError:
                continue
            # The link keeps writes through an editor's existing handle visible.
            relative = target.relative_to(self.person_root(number))
            slug, path = relative.parts[0], Path(*relative.parts[1:]).as_posix()
            folder = (self.storage_area(number, "unpublished") / slug
                      / (stamp.replace(" ", "T") + "-" + uuid.uuid4().hex))
            retained = folder / path
            retained.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            with open_beneath(self.person_root(number) / slug, path) as source, open(retained, "wb") as output:
                shutil.copyfileobj(source, output)
            os.chmod(retained, 0o600)
            return
        raise DriveError("Too many conflict copies of one page; staged content was kept.")

    @hosted_write
    def conflict_copy(self, number, slug, path, data, stamp):
        self._verify_storage_receipt()
        name = path.rsplit("/", 1)[-1]
        stem, extension = os.path.splitext(name)
        label = "your file" if path.startswith("output/") else "your edit"
        # Keep the copy's name within the 255-byte file name limit.
        while len(f"{stem} ({label}, conflict {stamp} 99){extension}".encode()) > 255 and stem:
            stem = stem[:-1]
        folder = path.rsplit("/", 1)[0] + "/" if "/" in path else ""
        for counter in range(100):
            name = f"{stem} ({label}, conflict {stamp}{'' if not counter else f' {counter}'}){extension}"
            if self.page_oid(number, slug, folder + name) is None and not (
                    self.person_root(number) / slug / (folder + name)).exists():
                if self.write_page(number, slug, folder + name, data, expected=None):
                    self._keep(number, slug, stamp, {folder + name: data})
                    return folder + name
        raise DriveError("Too many conflict copies of one page.")

    @hosted_write
    def _keep(self, number, slug, stamp, pages):
        folder = self.storage_area(number, "unpublished") / slug / (stamp.replace(" ", "T") + "-" + uuid.uuid4().hex)
        for path, data in pages.items():
            destination = folder / path
            destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            destination.write_bytes(data)
            os.chmod(destination, 0o600)

    @hosted_write
    def retain(self, number, slug, reason, live=None, state=None):
        """Keep everything a writer saved and did not publish in backed-up state.

        That is changed pages, pages that could not be published and any other
        file they saved under wiki/, before their folder becomes read-only or goes.
        """
        self._verify_storage_receipt()
        if state is None and live is None:
            state = self.view_state(number, slug)
        if state is not None and state.get("mode") != "write":
            return []
        if live is None:
            root = self.person_root(number) / slug
            trees = EDIT_TOPS if not state or state.get("writable_trees") else ("wiki",)
            return [path for top in trees for path in self.retain(number, slug, reason, root / top, state)]
        if not live.is_dir() or live.is_symlink():
            return []
        has_deletions = False
        if state is None:
            # With no trustworthy base, every regular file may be someone's work.
            paths, scanned = set(), set()
            reason = "View metadata was missing or invalid; retained files require manual recovery. " + reason
        else:
            scan = self.scan(number, slug, state, live)
            paths = {path for path, oid in scan["edits"].items() if oid is not None}
            paths.update(scan["invalid"], scan["unpublishable"])
            scanned = set(scan["files"])
            has_deletions = any(oid is None for oid in scan["edits"].values())
        # Publication deliberately skips conflicts, hidden stages and editor
        # temporaries. Recovery must retain their CURRENT bytes, including files
        # in ignored folders, before any view is removed or replaced.
        for directory, subdirectories, names in os.walk(live, onerror=scan_failed):
            subdirectories[:] = [name for name in subdirectories if not (Path(directory) / name).is_symlink()]
            for name in names:
                full = Path(directory) / name
                path = live.name + "/" + full.relative_to(live).as_posix()
                if path not in scanned and stat.S_ISREG(full.lstat().st_mode):
                    paths.add(path)
        if not paths and not has_deletions:
            return []
        stamp = time.strftime("%Y-%m-%d %H%M%S", time.gmtime())
        folder = self.storage_area(number, "unpublished") / slug / (stamp.replace(" ", "T") + "-" + uuid.uuid4().hex)
        kept = []
        for path in sorted(paths):
            destination = folder / path
            try:
                with open_beneath(live.parent, path) as stream:
                    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                    with open(destination, "wb") as output:
                        shutil.copyfileobj(stream, output)
                os.chmod(destination, 0o600)
                kept.append(path)
            except (OSError, DriveError) as exc:
                raise DriveError("Unpublished drive files could not be retained; retry before rebuilding.") from exc
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        (folder / "REASON.txt").write_text(reason + "\n")
        self._save_json(folder / "STATE.json", state)
        log.warning("Retained %d unpublished drive files for %s", len(kept), slug)
        return kept

    def _drop_retirements(self, number, area):
        if self.audience is PEOPLE:
            return self.retained / (".drop-" + area) / self.group(number)
        return self.storage_area(number, "retained") / (".drop-" + area)

    @hosted_write
    def retire_drop(self, number, slug, relative, key, verify, *, duplicate=False, parent_inode=None):
        """Remove accepted bytes from the view, restoring unverified entries when possible."""
        root = self.person_root(number) / slug
        path = Path(relative)
        with directory_beneath(root, path.parent) as parent:
            info = os.fstat(parent)
            if (not self._accepted_raw_info(info) if parent_inode is None else info.st_ino != parent_inode):
                return False
            try:
                current = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
            except FileNotFoundError:
                return False
            if stat_key(current) != key:
                return False
            recovery = self._drop_retirements(number, "recovery") / uuid.uuid4().hex
            recovery.mkdir(parents=True, mode=0o700)
            retired = recovery / "incoming"
            self._save_json(recovery / "STATE.json", {"wiki": slug, "path": relative})
            os.rename(path.name, retired, src_dir_fd=parent)
            try:
                before = drop_tree_stats(retired)
                verified = verify(retired) and drop_tree_stats(retired) == before
            except (OSError, DriveError, RecursionError):
                verified = False
            if not verified:
                if self._restore_without_replace(retired, path.name, parent):
                    remove_tree(recovery)
                return False
            if duplicate:
                remove_tree(recovery)
            else:
                self._save_json(recovery / "HOLD.json", {"expires": time.time() + HISTORY_SECONDS, "entries": before})
                holds = self._drop_retirements(number, "hold")
                holds.mkdir(parents=True, exist_ok=True, mode=0o700)
                recovery.rename(holds / recovery.name)
        return True

    def drop_retirement_people(self):
        self._verify_storage_receipt()
        if self.audience is RUNTIMES:
            return self.view_people()
        holds = self.retained / ".drop-hold"
        if not holds.is_dir():
            return []
        return [int(path.name[2:]) for path in holds.iterdir()
                if re.fullmatch(r"wp[0-9]+", path.name) and path.is_dir() and not path.is_symlink()]

    def prune_drop_retirements(self, number, now):
        holds = self._drop_retirements(number, "hold")
        if not holds.is_dir():
            return
        self.qualify_write(number)
        for folder in holds.iterdir():
            try:
                receipt = json.loads((folder / "HOLD.json").read_text())
                if receipt["expires"] > now:
                    continue
                if drop_tree_stats(folder / "incoming") == receipt["entries"]:
                    remove_tree(folder)
                    continue
            except (OSError, ValueError, KeyError, TypeError, DriveError, RecursionError):
                pass  # Keep anything that no longer meets the deletion receipt.
            recovery = self._drop_retirements(number, "recovery")
            recovery.mkdir(parents=True, exist_ok=True, mode=0o700)
            folder.rename(recovery / folder.name)

    @staticmethod
    def _restore_without_replace(source, name, parent=-100):
        renameat2 = ctypes.CDLL(None, use_errno=True).renameat2
        if renameat2(-100, os.fsencode(source), parent, os.fsencode(name), 1) == 0:
            return True
        if ctypes.get_errno() != errno.EEXIST:
            raise DriveError("Could not restore a moved entry; the recovery copy was retained.")
        return False

    def _park_path(self, number, slug):
        if self.audience is RUNTIMES:
            return self.storage_area(number, "parked") / slug
        return self.parked / f"{self.group(number)}-{slug}"

    def _park_state_path(self, number, slug):
        return self.meta / "parked" / self.group(number) / (slug + ".json")

    @hosted_write
    def _park(self, number, slug):
        """Move a writer's pages out of reach, kept briefly in case access returns."""
        live = self.person_root(number) / slug / "wiki"
        state = self.view_state(number, slug)
        if not state or state.get("mode") != "write" or live.is_symlink() or not live.is_dir():
            return False
        self.settle(number, slug)
        target = self._park_path(number, slug)
        target.mkdir(mode=0o700)
        self._save_json(self._park_state_path(number, slug), {**state, "parked": time.time()}, durable=True)
        for top in EDIT_TOPS if state.get("writable_trees") else ("wiki",):
            os.rename(live.parent / top, target / top)
        return True

    @staticmethod
    def _is_real_dir(path):
        return path.is_dir() and not path.is_symlink()

    @classmethod
    def _has_writable_tree(cls, root):
        return any(cls._is_real_dir(root / top) for top in EDIT_TOPS)

    def _parked_state(self, target, path):
        state = self._read_view_state(path)
        if not state or state["mode"] != "write":
            return None
        # A competing parked tree must never inherit a failed restore's base.
        if "restoring" in state:
            owned = state["restoring"]
            if not isinstance(owned, dict) or any(
                    os.path.lexists(target / top) and (target / top).lstat().st_ino != owned.get(top)
                    for top in EDIT_TOPS):
                return None
        return state

    @hosted_write
    def _prepare_unpark(self, number, slug, staged, files):
        """Record the exact base and ownership before moving any parked tree."""
        target, path = self._park_path(number, slug), self._park_state_path(number, slug)
        if target.is_symlink() or path.is_symlink():
            raise DriveError("Parked drive view must not be a symlink.")
        state = self._parked_state(target, path)
        trees = tuple(top for top in EDIT_TOPS if self._is_real_dir(target / top))
        if not state or "wiki" not in trees:
            self.settle(number, slug)
            return None
        owned = {"view": staged.lstat().st_ino}
        for top in EDIT_TOPS:
            if top not in trees:
                self._forget_top(state, top)
                state["base"].update(self._copy_writable(number, slug, staged / top, files, top=top))
            owned[top] = ((target if top in trees else staged) / top).lstat().st_ino
        state.update(writable_trees=True, restoring=owned)
        self._save_json(path, state, durable=True)
        return _ParkRestore(target, path, state, trees, target.lstat(), path.lstat())

    @hosted_write
    def _rollback_unpark(self, number, restore, staged):
        """Validate the entire move set before returning any tree to parked storage."""
        try:
            owned = restore.state["restoring"]
            if (not self._is_real_dir(staged) or staged.lstat().st_ino != owned["view"]
                    or not os.path.samestat(restore.container, restore.target.lstat())
                    or not os.path.samestat(restore.metadata, restore.state_path.lstat())):
                return False
            moves = []
            for top in EDIT_TOPS:
                source, destination = staged / top, restore.target / top
                if os.path.lexists(destination):
                    if (top not in restore.original_trees or os.path.lexists(source)
                            or destination.lstat().st_ino != owned[top]):
                        return False
                elif source.lstat().st_ino != owned[top]:
                    return False
                elif top in restore.original_trees:
                    moves.append((source, destination))
            for source, destination in reversed(moves):
                if not self._restore_without_replace(source, destination):
                    return False
            return True
        except (OSError, DriveError):
            log.warning("Drive restore could not return all trees. Keeping the stage for recovery.")
            return False

    @hosted_write
    def _finish_unpark(self, number, slug):
        """Remove empty parked container and metadata after live state is durable."""
        target, path = self._park_path(number, slug), self._park_state_path(number, slug)
        if target.exists() or target.is_symlink():
            if target.is_symlink() or self._has_writable_tree(target):
                return False
            target.rmdir()
        path.unlink(missing_ok=True)
        return True

    def _recover_published_unpark(self, number, slug, live):
        """Only the recorded stage can inherit the parked base, before sync begins."""
        target, path = self._park_path(number, slug), self._park_state_path(number, slug)
        if (os.path.lexists(self._state_path(number, slug)) or target.is_symlink()
                or self._has_writable_tree(target) or path.is_symlink()):
            return None
        state = self._parked_state(target, path)
        if not state or "restoring" not in state:
            return None
        owned = state.pop("restoring")
        if (owned.get("view") != live.lstat().st_ino
                or any(not self._is_real_dir(live / top) or (live / top).lstat().st_ino != owned.get(top)
                       for top in EDIT_TOPS)):
            return None
        state.pop("parked", None)
        return state

    def parked_views(self):
        self._verify_storage_receipt()
        prefix = self.audience.prefix
        views = {(int(path.parent.name[2:]), path.stem) for path in (self.meta / "parked").glob(prefix + "*/*.json")
                 if re.fullmatch(prefix + r"[0-9]+", path.parent.name)}
        if self.audience is RUNTIMES:
            for number in self.view_people():
                root = self.storage_area(number, "parked")
                if root.is_dir() and not root.is_symlink():
                    views.update((number, path.name) for path in root.iterdir()
                                 if re.fullmatch(r"[a-z][a-z0-9-]*", path.name)
                                 and path.is_dir() and not path.is_symlink())
            return sorted(views)
        for path in self.parked.iterdir():
            match = re.fullmatch(prefix + r"([0-9]+)-([a-z][a-z0-9-]*)", path.name)
            if match and path.is_dir() and not path.is_symlink():
                views.add((int(match[1]), match[2]))
        return sorted(views)

    @hosted_write
    def settle(self, number, slug, older_than=None):
        """Retain parked pages whose access did not return, then remove them."""
        self._verify_storage_receipt()
        self._finish_retirements(number, slug)
        target, path = self._park_path(number, slug), self._park_state_path(number, slug)
        state = self._parked_state(target, path)
        if state is None and not target.exists():
            path.unlink(missing_ok=True)
            return
        if state and older_than is not None:
            if time.time() - state.get("parked", 0) < older_than:
                return
            if self._is_real_dir(self.person_root(number) / slug) and self.view_state(number, slug) is None:
                return  # Publication interrupted before live state was committed.
        for top in EDIT_TOPS:
            if (target / top).is_dir():
                self.retain(number, slug, "Access to this wiki ended before these edits were published.",
                            live=target / top, state=state)
        if target.exists():
            self._retire_tree(target, number, slug, state)
        path.unlink(missing_ok=True)

    @hosted_write
    def withdraw(self, number, slug, park=True):
        """Remove a wiki from one person's view; held directory handles stop resolving.

        A writer's pages are parked out of reach first: an access change in
        progress (such as a promotion) restores them; otherwise they are retained.
        """
        self._verify_storage_receipt()
        self._finish_retirements(number, slug)
        live = self.person_root(number) / slug
        if live.exists() or live.is_symlink():
            if not live.is_symlink() and not (park and self._park(number, slug)):
                self.retain(number, slug, "Access to this wiki ended before these edits were published.")
            if live.is_symlink():
                live.unlink()
            else:
                self._retire_tree(live, number, slug, self.view_state(number, slug))
        self._state_path(number, slug).unlink(missing_ok=True)

    @hosted_write
    def remove_person(self, number):
        self._verify_storage_receipt()
        for folder in self.storage_area(number, "retained").glob("*"):
            self._finish_retirements(number, folder.name)
        for slug in self.view_wikis(number):
            self.withdraw(number, slug, park=False)
        for parked, slug in self.parked_views():
            if parked == number:
                self.settle(number, slug)
        root = self.person_root(number)
        if root.exists() and self.audience is not RUNTIMES:
            retired = self.staging / f"person-{self.stage(number)}-{uuid.uuid4().hex}"
            os.rename(root, retired)
            remove_tree(retired)

    # Device and hosted session accounts --------------------------------------

    def publish_accounts(self, generation, people, devices, runtimes=(), sessions=()):
        self._verify_storage_receipt()
        lines = [f"generation\t{generation}", f"contract\t{ACCOUNT_CONTRACT}"]
        lines += [f"person\t{PERSON_GID_BASE + p['number']}\t{person_group(p['number'])}" for p in people]
        for device in devices:
            lines.append("device\t{}\t{}\t{}\t{}".format(
                DEVICE_UID_BASE + device["number"], device_account(device["number"]),
                PERSON_GID_BASE + device["person"], "active" if device["active"] else "disabled"))
        lines += [f"runtime\t{RUNTIME_GID_BASE + number}\t{runtime_group(number)}" for number in runtimes]
        for session in sessions:
            lines.append("session\t{}\t{}\t{}\t{}".format(
                SESSION_UID_BASE + session["number"], session_account(session["number"]),
                RUNTIME_GID_BASE + session["runtime"], "active" if session["active"] else "disabled"))
        fd, temporary = tempfile.mkstemp(dir=self.control, prefix=".accounts-")
        with os.fdopen(fd, "w") as stream:
            stream.write("\n".join(lines) + "\n")
        os.chmod(temporary, 0o644)
        os.replace(temporary, self.control / "accounts.tsv")

    def write_secret(self, number, password, account=device_account):
        self._verify_storage_receipt()
        path = self.control / "secrets" / account(number)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as stream:
            stream.write(password + "\n")

    def discard_secret(self, number, account=device_account):
        self._verify_storage_receipt()
        try:
            os.unlink(self.control / "secrets" / account(number))
        except FileNotFoundError:
            pass

    def secret_pending(self, number, account=device_account):
        self._verify_storage_receipt()
        return (self.control / "secrets" / account(number)).exists()

    def observed(self):
        """The agent's last applied state, or None if it has not reported recently."""
        self._verify_storage_receipt()
        path = self.settings.drive_observed_file or self.control / "observed.tsv"
        try:
            text = path.read_text()
            age = time.time() - path.stat().st_mtime
        except OSError:
            return None
        result = {"generation": -1, "devices": {}, "sessions": {}, "agent": None, "age": age}
        for line in text.splitlines():
            fields = line.split("\t")
            if fields[0] == "generation" and len(fields) == 2 and fields[1].isdigit():
                result["generation"] = int(fields[1])
            elif fields[0] == "device" and len(fields) == 5 and re.fullmatch(r"wd[0-9]+", fields[1]):
                result["devices"][fields[1]] = {"password": fields[2] == "1", "enabled": fields[3] == "1",
                                                "connected": fields[4] == "1"}
            elif (fields[0] == "agent" and len(fields) == 3 and fields[1] in (ACCOUNT_CONTRACT, AGENT_CONTRACT)
                  and re.fullmatch(r"[0-9a-f]{64}", fields[2])):
                result["agent"] = fields[2]
                result["contract"] = fields[1]
            elif (fields[0] == "session" and len(fields) == 5 and re.fullmatch(r"ws[0-9]+", fields[1])
                  and all(value in ("0", "1") for value in fields[2:])):
                result["sessions"][fields[1]] = {"password": fields[2] == "1", "enabled": fields[3] == "1",
                                                 "connected": fields[4] == "1"}
        return result

    def open_files(self, number):
        """None is legacy/unknown; a missing v3 snapshot never proves a file closed."""
        observed = self.observed()
        if not observed or not 0 <= observed["age"] <= 60:
            return False
        if observed.get("contract") == ACCOUNT_CONTRACT:
            return None
        if observed.get("contract") != AGENT_CONTRACT:
            return False
        path = (self.settings.drive_observed_file or self.control / "observed.tsv").with_name("open-files.json")
        result = {}
        try:
            with path.open("rb") as stream:
                info = os.fstat(stream.fileno())
                if not 0 <= time.time() - info.st_mtime <= 10 or info.st_size > 16 * 1024 * 1024:
                    raise ValueError
                report = json.loads(stream.read())
            if report["contract"] != AGENT_CONTRACT or not isinstance(report["files"], list):
                raise ValueError
            group = self.group(number)
            for entry in report["files"]:
                view, inode = entry["view"], entry["inode"]
                parts = entry["path"].split("/")
                if (not VIEW_GROUP.fullmatch(view) or any(part in ("", ".", "..") for part in parts)
                        or type(inode) is not int or inode < 0):
                    raise ValueError
                if view == group and len(parts) > 1:
                    result.setdefault(parts[0], {})["/".join(parts[1:])] = inode
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            return False
        return result
